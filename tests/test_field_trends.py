"""Synthetic examples of sparse hospital observation tables and safe compact views."""

from datetime import datetime

from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary, SourceRecord
from wardlens.services import shift_cache
from wardlens.services.rounding import build_rounding_view
from wardlens.services.shift import summary


def bundle(text, source="vital_signs"):
    return PatientBundle(
        PatientSummary("00000001", "demo", "XX", "03", case_no="DEMOCASE"),
        records=[SourceRecord(source, "synthetic", text)],
        fetched_at=datetime(2026, 12, 22, 7, tzinfo=EMR_TIMEZONE),
    )


def test_split_chemistry_skips_only_numeric_panel_placeholders():
    for source in ("lab_chemistry", "lab_dchm"):
        patient = bundle(
            "日期\t時間\tNa (mmol/L)\tK (mmol/L)\tCr (mg/dL)\tCRP (mg/dL)\n"
            "115/12/21\t0615\t132\t3.7\t0.95\t-\n"
            "115/12/21\t0615\t-\t--\t—\t4.0\n"
            "115/12/22\t0620\t133\t-\t-\t3.0",
            source,
        )
        card = summary(patient)
        metrics = {m["label"]: m for m in card["metrics"]}
        assert metrics["K"]["value"] == "3.7"
        assert metrics["K"]["time"] == "115/12/21 06:15"
        assert metrics["Cr"]["value"] == "0.95"
        assert [v["numeric"] for v in metrics["Na"]["history"]] == [132, 133]
        assert metrics["Na"]["chartable"] and not metrics["K"]["chartable"]
        assert card["_extraction_counts"]["missing_panel_cells"] == 6
        assert [v["value"] for v in metrics["CRP"]["history"]] == ["4.0", "3.0"]


def test_compact_tpr_times_split_sparse_rows_and_attached_units():
    patient = bundle(
        "測量日期\t測量時間\t體溫（℃）\tPR (bpm)\tSpO₂（％）\tBW（Kg）\n"
        "1151221\t2220\t37.7\t80\t-\t-\n"
        "1151221\t2220\t-\t-\t94%\t-\n"
        "1151222\t5:30\t38.2℃\t83\t97%\t64.30kg\n"
        "1151222\t063015\t-\t-\t99%\t-"
    )
    card = summary(patient)
    metrics = {m["label"]: m for m in card["metrics"]}
    assert metrics["體重"]["value"] == "64.30kg"
    assert metrics["體重"]["unit"] == "kg"
    assert metrics["SpO₂"]["chartable"]
    assert [p["numeric"] for p in metrics["SpO₂"]["history"]] == [94, 97, 99]
    assert metrics["SpO₂"]["history"][-1]["time_precision"] == "second"
    assert metrics["HR"]["value"] == "83"
    assert "38.2" in card["notes"][0]
    assert card["_extraction_counts"]["latest_conflicts"] == 0


def test_true_tie_visible_on_card_without_choosing_a_winner_or_chart():
    patient = bundle("日期\t時間\tSpO2 %\n2026/12/22\t0540\t95\n2026/12/22\t0540\t96")
    row = build_rounding_view(patient)["vitals"][0]
    assert row["latest_known"] is None and row["latest_conflicts_count"] == 2
    card = summary(patient)
    metric = card["metrics"][0]
    assert metric["value"] == "95 / 96"
    assert "先後不明" in metric["note"]
    assert not metric["chartable"] and metric["history"] == []
    assert card["_extraction_counts"]["latest_conflicts"] == 1


def test_unknown_times_and_qualitative_minus_not_interpreted_as_missing_labs():
    patient = bundle("Date\tWBC\n2026-12-21\t-\n2026-12-22\t+", "lab_urine")
    row = build_rounding_view(patient)["trends"][0]
    assert row["missing_count"] == 0 and row["values"][0]["value"] == "-"
    patient = bundle("Date\tSpO2 %\n2026-12-20\t91\n2026-12-21\t92\nunknown\t93")
    metric = summary(patient)["metrics"][0]
    assert not metric["chartable"] and metric["value"] == "92"
    assert "時間未明" in metric["note"]


def test_weight_source_explicit_time_transposed_compact_hours_and_units():
    patient = bundle(
        "日期\t單位\t115/12/21\t115/12/22\n時間\t\t1810\t0620\n體重\t公斤\t60.7\t60.2\n身高\tcm\t170\t170",
        "weight",
    )
    row = next(m for m in summary(patient)["metrics"] if m["label"] == "體重")
    assert row["time"] == "115/12/22 06:20" and row["unit"] == "kg"
    assert row["chartable"] and [p["numeric"] for p in row["history"]] == [60.7, 60.2]


def test_shift_history_is_bounded_and_has_no_fake_duplicated_endpoints():
    data = ["Date\tTime\tHR bpm"]
    data.extend(f"2026-12-21\t12:{i:02}\t{90 + i}" for i in range(15))
    data.append(data[-1])
    item = summary(bundle("\n".join(data)))["metrics"][0]
    assert len(item["history"]) == 8 and item["history"][0]["numeric"] == 97
    assert item["history"][-1]["timestamp"] == "2026-12-21T12:14:00+08:00"


def test_cache_explains_absent_eligible_values_and_saves_only_allowlisted_numeric_cells(
    tmp_path, monkeypatch
):
    patient = bundle("Date\t體重\n2026-12-21\t68.2kg", "weight")
    monkeypatch.setattr(shift_cache, "_location", lambda: tmp_path / "fixture.bin")
    monkeypatch.setattr(shift_cache, "utc_now", lambda: patient.fetched_at)
    monkeypatch.setattr(shift_cache, "_dpapi", lambda data, *, encrypt: data)
    cache = shift_cache.ShiftCache(enabled=True)
    assert not cache.save("", patient) and cache.save_status == "cache_scope"
    assert cache.save("test", patient)
    assert cache.load("test", patient.patient)["values"][0]["value"] == "68.2"
    assert not cache.save("test", bundle("Date\tSpO₂\n2026/12/21\t98"))
    assert cache.save_status == "cache_no_values"
    assert not cache.save("test", bundle("Date\tSpO₂ %\n2026/12/21\t98% private"))
    assert b"private" not in (tmp_path / "fixture.bin").read_bytes()


def test_equivalent_formatted_readings_are_not_clinical_conflicts():
    patient = bundle(
        "日期\t時間\tSpO2 %\n115/12/21\t1030\t96\n115/12/21\t1030\t96.0%\n115/12/22\t0630\t98"
    )
    row = build_rounding_view(patient)["vitals"][0]
    assert row["chartable"] and not row["has_time_conflict"]
    history = summary(patient)["metrics"][0]["history"]
    assert [p["numeric"] for p in history] == [96, 98]


def test_invalid_tpr_clock_never_becomes_newest_or_plottable():
    patient = bundle("日期\t時間\tSpO2 %\n115/12/21\t1030\t96\n115/12/22\t2460\t88")
    row = build_rounding_view(patient)["vitals"][0]
    assert not row["chartable"]
    assert row["latest_known"]["value"] == "96" and row["unknown_values"][0]["value"] == "88"
    assert any("時間格式" in warning for warning in build_rounding_view(patient)["warnings"])


def test_sole_time_column_with_explicit_date_is_supported_without_inventing_day():
    patient = bundle("時間\t血氧飽和度 (%)\n115/12/21 0742\t96\n115/12/21 0842\t98")
    card = summary(patient)
    assert card["metrics"][0]["chartable"] and card["metrics"][0]["time"] == "115/12/21 08:42"
    assert not summary(bundle("時間\t血氧 (%)\n0742\t95"))["metrics"]
