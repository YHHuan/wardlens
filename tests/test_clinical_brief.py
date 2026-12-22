"""Synthetic QEMR-style examples. Never require credentials or network."""

from datetime import datetime

import pytest

from wardlens.llm.prompts import PromptBuilder
from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary, SourceRecord, content_hash
from wardlens.services.clinical_brief import clinical_brief, filtered_bundle

HEADER = "學名\t劑量\t途徑\t頻次\t開始日\t狀態"
CURRENT = "Generic-A\t1 g\tIV\tQD\t2026/12/19\t使用中"
CANCELLED = "OldOrder\t1 g\tIV\tQD\t2026/12/01\t已取消"
PLAIN = "Normal Saline\t100 mL\tIV\t\t2026/12/19\t使用中"


def bundle(*records):
    return PatientBundle(PatientSummary(histno="synthetic"), list(records))


def med(*rows):
    return SourceRecord(
        "medication",
        "目前用藥",
        "\n".join(rows),
        source_record_id="synthetic-med",
        observed_at=datetime(2026, 12, 1, tzinfo=EMR_TIMEZONE),
    )


def test_order_fields_keep_start_separate_from_first_administration_and_disclose_omissions():
    source = med(
        HEADER + "\t首劑時間\t用途",
        CURRENT + "\t2026/12/20 03:10\t明載用途",
        CANCELLED + "\t\t",
        CURRENT.replace("使用中", "暫停") + "\t\t",
    )
    record = SourceRecord("progress_note", "note", "OldOrder was stopped.")
    original = bundle(source, record)
    brief = clinical_brief(original)
    assert brief["cancelled"] == 1
    assert len(brief["medications"]) == 2
    assert (
        brief["medications"][0]
        == "明載用途 · Generic-A 1 g IV QD · 醫囑起 2026/12/19 · 首次給藥欄 2026/12/20 03:10"
    )
    assert "待核 · 暫停" in brief["medications"][1]
    draft = filtered_bundle(original)
    assert draft.records[1] is record and "OldOrder" in record.content
    assert "OldOrder" not in draft.records[0].content
    assert CURRENT in draft.records[0].content and "暫停" in draft.records[0].content
    assert "略去" in draft.records[0].content
    assert CANCELLED in source.content
    assert draft.records[0].content_sha256 == content_hash(draft.records[0].content)
    assert draft.records[0].observed_at is None
    assert draft.records[0].source_record_id == source.source_record_id
    assert draft.patient is original.patient and draft.fetched_at == original.fetched_at


def test_cancelled_and_uncertain_statuses_are_not_equivalent():
    original = bundle(
        med(
            "Drug name\tstatus\tNotes",
            "Removed\tDiscontinued\told",
            "NotCancelled\tactive\t曾經取消",
            "Suspended\ton hold\tReevaluate",
            "Unknown\tD/C\t",
            "Shifted\tIV\tcancelled\textra",
            "Drug name\tstatus\t醫囑狀態",
            "Disagreement\tCancelled\tactive",
        )
    )
    brief = clinical_brief(original)
    assert brief["cancelled"] == 1
    text = filtered_bundle(original).records[0].content
    assert "Removed" not in text
    assert all(
        name in text for name in ["NotCancelled", "Suspended", "Unknown", "Shifted", "Disagreement"]
    )
    assert not any("醫囑起" in item for item in brief["medications"])


@pytest.mark.parametrize("name", ["NS", "Normal saline", "0.9% NaCl", "NaCl 0.9%", "生理食鹽水"])
def test_saline_only_collapsed_for_standalone_product_and_explicit_draft_choice(name):
    original = bundle(
        med(
            HEADER,
            PLAIN.replace("Normal Saline", name),
            PLAIN.replace("Normal Saline", "Added drug in NS"),
            PLAIN.replace("100 mL", "100 mL/h"),
            PLAIN.replace("\t\t", "\tSTAT\t"),
            PLAIN.replace("IV", "IV drip"),
            PLAIN.replace("IV", "Flush"),
        )
    )
    brief = clinical_brief(original)
    assert len(brief["saline"]) == 1 and len(brief["medications"]) == 5
    assert not clinical_brief(original, collapse_saline=False)["saline"]
    assert len(clinical_brief(original, collapse_saline=False)["medications"]) == 6
    assert filtered_bundle(original).records[0] is original.records[0]
    filtered = filtered_bundle(original, collapse_saline=True).records[0].content
    assert "單獨生理食鹽水 1 筆" in filtered
    assert all(word in filtered for word in ["Added drug", "mL/h", "STAT", "IV drip", "Flush"])


def test_indication_rate_free_text_and_unknown_columns_are_retained():
    for col in ["使用說明", "速率", "備註", "用途"]:
        original = bundle(med(HEADER + "\t" + col, PLAIN + "\tflush"))
        assert filtered_bundle(original, collapse_saline=True).records[0] is original.records[0]
    b = bundle(
        med("[已取消] removed", "not cancelled", "NS + medication", "normal saline flush", "NS")
    )
    assert clinical_brief(b)["cancelled"] == 1 and len(clinical_brief(b)["saline"]) == 1
    assert len(clinical_brief(b)["medications"]) == 3


def test_reports_include_diverse_index_only_rows_and_never_inherit_status():
    content = (
        "報告名稱\t報告日期\t開單醫師\n"
        + "\n".join(f"Other {i}\t2026-12-19\tDoctor" for i in range(10))
        + "\nCXR\t2026-12-19 06:05\tDoctor\nUrine Routine\t2026-12-19\tDoctor\nBlood Culture\t2026-12-19\tDoctor"
    )
    b = bundle(SourceRecord("report_index", "Results", content, status="final"))
    reports = clinical_brief(b)["reports"]
    assert all(
        name in " ".join(reports) for name in ("CXR", "Urine Routine", "Blood Culture", "Other")
    )
    assert all("索引" in item and "內文" in item and "2026-12-19" in item for item in reports)
    assert all("終報" not in item and "Doctor" not in item for item in reports)
    assert len(reports) == 8 and clinical_brief(b)["warnings"]


def test_reports_mark_uncertain_stage_and_day_precision_without_inventing_a_result():
    b = bundle(
        SourceRecord(
            "report",
            "Urine culture",
            "REQ: 12345678\nNo growth to date",
            observed_at=datetime(2026, 12, 19, tzinfo=EMR_TIMEZONE),
            observed_precision="day",
            status="preliminary",
        ),
        SourceRecord(
            "report", "CXR", "Patient Name: PrivateTest\nStable", status="status_unverified"
        ),
        SourceRecord("report_index", "Index", "Culture", status="final"),
    )
    reports = clinical_brief(b)["reports"]
    assert "初報" in reports[0] and "2026/12/19" in reports[0] and "No growth to date" in reports[0]
    assert "階段未核實" in reports[1] and "Stable" in reports[1]
    assert not any(
        word in str(reports) for word in ["00:00", "PrivateTest", "12345678", "陰性", "終報"]
    )


def test_device_and_procedure_mentions_preserve_negations_and_source():
    b = bundle(
        SourceRecord(
            "treatment", "治療", "處置\t狀態\nPICC\t已移除\nIV\t取消\n約束\t未執行\nCRITICAL\t待核"
        ),
        SourceRecord("progress_note", "Note", "No CVC present\nPlan ENDO\nDose 1 g IV QD"),
        SourceRecord("admission_note", "Note", "IV access not needed"),
    )
    brief = clinical_brief(b)
    assert any("核對目前狀態" in item for item in brief["warnings"])
    entries = brief["procedures"]
    assert "治療處置摘錄 · PICC 已移除" in entries
    assert "治療處置摘錄 · IV 取消" in entries
    assert "病程摘錄 · No CVC present" in entries
    assert "病程摘錄 · Plan ENDO" in entries and "入院摘錄 · IV access not needed" in entries
    assert "Dose" not in str(entries)
    assert any("約束 未執行" in x for x in entries) and any("CRITICAL" in x for x in entries)


def test_prompt_separates_history_from_active_therapy():
    p = PromptBuilder().system_prompt("rounding")
    assert "抗生素" in p and "首劑實際給藥時間" in p and "用途待核" in p
    assert "不得由單一關鍵字推定目前留置" in p


def test_index_stage_requires_explicit_row_field():
    source = SourceRecord(
        "report_index",
        "Reports",
        "報告名稱\t報告日期\t報告狀態\nBlood Culture\t2026-12-19\t初報\nUrine Culture\t2026-12-19\tunknown",
        status="final",
    )
    rows = clinical_brief(bundle(source))["reports"]
    assert "索引標記初報" in rows[0] and "內文另核" in rows[0]
    assert "終報" not in str(rows) and "標記" not in rows[1]


def test_urinalysis_cumulative_is_identified_separately_from_signed_report():
    cumulative = SourceRecord(
        "lab_durin", "尿液", "Test\tValue\nProtein\tTrace", status="available"
    )
    reports = clinical_brief(bundle(cumulative))["reports"]
    assert "尿液常規" in reports[0] and "累積檢驗" in reports[0]
    assert "終報" not in reports[0]
    empty = SourceRecord("lab_durin", "尿液", "Not available", status="empty_unverified")
    assert clinical_brief(bundle(empty))["reports"] == []
