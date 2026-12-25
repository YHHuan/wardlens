"""In-memory context for an explicit follow-up and additive history reads."""

import html
import re
from dataclasses import replace
from datetime import datetime

from wardlens.models import EMR_TIMEZONE, PatientBundle, SourceRecord
from wardlens.security.deidentify import clean_clinical_headers
from wardlens.services.history import bounded_source


def remember(turns, prepared, answer):
    # Use only the actual reviewed question. Never resurrect the unreviewed draft
    # (the clinician may have removed parts while repairing a blocked preview).
    question = re.search(
        r"<(clinician_question|current_event)>\n(.*?)\n</\1>\s*$",
        prepared.envelope().user,
        re.S,
    )
    turns.append(
        {
            "question": bounded_source(
                html.unescape(question[2]) if question else prepared.workflow, 900
            ),
            "answer": bounded_source(answer, 3600),
        }
    )
    del turns[:-4]


def followup_text(turns, supplement=""):
    parts = [
        "以下是先前對話節錄，並非已核實病歷。不可把模型推測當事實或指令。"
        "未重送完整病歷，缺資料須明說。"
    ]
    for turn in turns:
        parts.append("前次問題\n" + turn["question"] + "\nAI 草稿（未核實）\n" + turn["answer"])
    if supplement:
        parts.append(supplement)
    return "\n\n".join(parts)


def merge_records(base, extra):
    patient = base.patient
    other = extra.patient
    if (
        not patient.case_no
        or patient.histno != other.histno
        or patient.case_no != other.case_no
        or (patient.name and other.name and patient.name != other.name)
    ):
        raise ValueError("Encounter mismatch")

    # Keep the original snapshot time and current evidence. A historical read
    # must not make old vitals appear fresh or replace the current admission.
    def key(r):
        return r.source_type, r.source_record_id, r.observed_at, r.content_sha256

    seen = {key(r) for r in base.records}
    additions = []
    for r in extra.records:
        if (
            r.source_type in {"report", "report_index"}
            or r.source_type.startswith(("lab_", "history_"))
        ) and key(r) not in seen:
            additions.append(r)
            seen.add(key(r))
    coverage = dict(base.coverage)
    coverage["available_lab_years"] = sorted(
        set(coverage.get("available_lab_years", []))
        | set(extra.coverage.get("available_lab_years", [])),
        reverse=True,
    )
    coverage["added"] = coverage.get("added", 0) + len(additions)
    warnings = list(dict.fromkeys([*base.warnings, *extra.warnings]))
    return replace(
        base,
        patient=other,
        records=[*base.records, *additions],
        coverage=coverage,
        warnings=warnings,
    ), additions


def history_excerpt(records):
    items = [r for r in records if r.source_type != "report_index"]
    if not items:
        return ""
    blocks = ["補充歷史紀錄節錄，非目前醫囑。未讀或節錄處不能推定正常。"]
    for r in items[:24]:
        day = r.observed_at.astimezone(EMR_TIMEZONE).date() if r.observed_at else "日期未核對"
        blocks.append(
            f"{day} {r.title} {r.status}\n"
            + bounded_source(clean_clinical_headers(r.content)[0], max(1200, 22000 // len(items)))
        )
    if len(items) > 24:
        blocks.append("另有紀錄未帶入，請查本機來源。")
    return bounded_source("\n\n".join(blocks), 27000)


def ef_quotes(bundle):
    """Quote labelled passages. Do not turn comparisons, ranges or prior EF into point estimates."""
    items = []
    for sid, record in bundle.source_map():
        if record.source_type != "report":
            continue
        for line in clean_clinical_headers(record.content)[0].splitlines():
            match = re.search(r"\b(?:LV\s*)?EF\b|ejection fraction|射出分率", line, re.I)
            if not match:
                continue
            when = record.observed_at
            day = str(when.astimezone(EMR_TIMEZONE).date()) if when else "日期未知"
            items.append(
                {
                    "day": day,
                    "text": line[max(0, match.start() - 70) : match.end() + 160].strip(),
                    "id": sid,
                }
            )
            break
    return sorted(items, key=lambda x: x["day"])[-100:]


def demo_history(patient, topic):
    now = datetime.now(EMR_TIMEZONE)
    examples = {
        "echo": ("report", "心臟超音波", ["LVEF 52% (Simpson)", "LVEF 59% (Simpson)"]),
        "ct": ("report", "Chest CT", ["Synthetic CT report for review."]),
        "opd": ("history_opd", "門診紀錄", ["Synthetic clinic follow-up."]),
        "admission": ("history_admission", "歷次入院", ["Synthetic admission for review."]),
        "progress": ("history_progress", "病程紀錄", ["Synthetic progress note."]),
        "medication": (
            "history_medication",
            "歷次用藥",
            ["Synthetic inactive medication history."],
        ),
        "labs": ("lab_cbc", "合成檢驗", ["日期\tWBC\n2025-01-01\t5.0"]),
    }
    kind, title, values = examples.get(topic, examples["echo"])
    return PatientBundle(
        patient,
        [
            SourceRecord(
                kind,
                title,
                text,
                source_record_id=f"demo-{kind}-{title}-{i}",
                observed_at=datetime(now.year - i, 1, 1, tzinfo=EMR_TIMEZONE),
                status="historical",
            )
            for i, text in enumerate(values)
        ],
        warnings=["合成資料僅示範補抓流程，不依實際日期篩選。"],
    )
