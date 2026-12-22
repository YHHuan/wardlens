from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary, SourceRecord
from wardlens.services import shift_cache
from wardlens.services.shift_cache import ShiftCache

STAMP = datetime(2026, 11, 16, 10, tzinfo=EMR_TIMEZONE)
PATIENT = PatientSummary(
    "98765432", "Private Example", "TESTWARD", "TESTBED", case_no="PRIVATE-VISIT"
)
LOGIN = "synthetic-operator"


def snapshot():
    return PatientBundle(
        PATIENT,
        [
            SourceRecord("admission_note", "Private chart", "TODO: private action"),
            SourceRecord(
                "lab_cbc",
                "Private heading",
                "Date\tWBC (10^3/uL)\tHb (g/dL)\tPLT (10^3/uL)\tPrivateColumn\n"
                "2026-11-15\t8.5\t9.7\t321\tprivate text\n"
                "2026-11-16\t7.20\t<8\t98765432\t91",
                source_url="https://private.example.test",
                source_record_id="Private-ID",
            ),
            SourceRecord(
                "vital_signs", "TPR", "Date\tT (°C)\tHR (bpm)\n2026-11-16 09:00\t37.1\t88"
            ),
        ],
        fetched_at=STAMP,
    )


@pytest.fixture
def location(monkeypatch, tmp_path):
    path = tmp_path / "cache.bin"
    monkeypatch.setattr(shift_cache, "_location", lambda: path)
    monkeypatch.setattr(shift_cache, "utc_now", lambda: STAMP)
    return path


@pytest.fixture
def inspect_payload(location, monkeypatch):
    # Inspect only synthetic data on the plaintext side of the API boundary.
    monkeypatch.setattr(shift_cache, "_dpapi", lambda data, *, encrypt: data)
    return location


def test_no_consent_or_no_platform_never_writes(location, monkeypatch):
    assert not ShiftCache().save(LOGIN, snapshot())
    monkeypatch.setattr(shift_cache, "_location", lambda: None)
    cache = ShiftCache(enabled=True)
    assert not cache.available
    assert not cache.save(LOGIN, snapshot())
    assert cache.load(LOGIN, PATIENT) is None
    assert not location.exists()


def test_strict_allowlist_excludes_headers_identifiers_raw_dates_and_ambiguous_values(
    inspect_payload,
):
    assert ShiftCache(enabled=True).save(LOGIN, snapshot())
    data = inspect_payload.read_text(encoding="utf-8")
    for forbidden in (
        LOGIN,
        PATIENT.case_no,
        PATIENT.histno,
        PATIENT.ward,
        PATIENT.bed,
        "private",
        "http",
        "todo",
        "98765432",
        "<8",
    ):
        assert forbidden.lower() not in data.lower()
    previous = ShiftCache(enabled=True).load(LOGIN, PATIENT)
    assert previous["historical"] is True
    assert previous["fetched_at"] == STAMP.isoformat()
    assert previous["expires_at"] == (STAMP + timedelta(hours=24)).isoformat()
    assert previous["values"] == [
        {
            "label": "WBC",
            "unit": "10^3/uL",
            "value": "7.20",
            "time": "2026-11-16",
            "time_basis": "observation",
        },
        {
            "label": "T",
            "unit": "°C",
            "value": "37.1",
            "time": "2026-11-16T09:00+08:00",
            "time_basis": "observation",
        },
        {
            "label": "HR",
            "unit": "bpm",
            "value": "88",
            "time": "2026-11-16T09:00+08:00",
            "time_basis": "observation",
        },
    ]


def test_reject_incomplete_identity_different_user_bed_patient_or_readmission(inspect_payload):
    cache = ShiftCache(enabled=True)
    assert not cache.save("", snapshot())
    for field in ("histno", "ward", "bed", "case_no"):
        assert not cache.save(LOGIN, replace(snapshot(), patient=replace(PATIENT, **{field: ""})))
    assert cache.save(LOGIN, snapshot())
    assert cache.load("other", PATIENT) is None
    assert ShiftCache().load(LOGIN, PATIENT) is None
    for field in ("histno", "ward", "bed", "case_no"):
        assert cache.load(LOGIN, replace(PATIENT, **{field: "other"})) is None
    assert ShiftCache().purge()
    assert not inspect_payload.exists()


def test_no_untrusted_units_or_uncertain_time_or_cross_sample_merging(inspect_payload):
    for text in (
        "Date\tNa (mmol/L)\n2026-11-16\t139\n2026-11-16\t135",
        "Date\tNa (mmol/L)\nunknown\t138",
        "Date\tNa (mmol/L)\n2026-11-16\t9\nunavailable\t138",
        "Date\tTest\tValue\tUnit\n2026-11-16\tHb\t1\tPrivate-Ward",
        "Date\tTest\tValue\tUnit\n2026-11-16\tHb\t1\tg/L\n2026-11-15\tHb\t2\tg/dL",
    ):
        sample = replace(snapshot(), records=[SourceRecord("lab_test", "", text)])
        assert not ShiftCache(enabled=True).save(LOGIN, sample)
    assert not inspect_payload.exists()


def test_expiry_from_fetch_never_extends_on_reads(inspect_payload, monkeypatch):
    cache = ShiftCache(enabled=True)
    assert cache.save(LOGIN, snapshot())
    monkeypatch.setattr(shift_cache, "utc_now", lambda: STAMP + timedelta(hours=23))
    assert cache.load(LOGIN, PATIENT)
    monkeypatch.setattr(shift_cache, "utc_now", lambda: STAMP + timedelta(hours=24))
    assert cache.load(LOGIN, PATIENT) is None
    assert not inspect_payload.exists()
    assert not cache.save(LOGIN, snapshot())


def test_corrupt_payload_and_binding_change_are_not_served(inspect_payload):
    cache = ShiftCache(enabled=True)
    assert cache.save(LOGIN, snapshot())
    payload = json.loads(inspect_payload.read_bytes())
    payload[0]["record"]["values"][0]["value"] = "22.1"
    inspect_payload.write_text(json.dumps(payload), encoding="utf-8")
    assert cache.load(LOGIN, PATIENT) is None
    inspect_payload.write_bytes(b"invalid")
    assert cache.load(LOGIN, PATIENT) is None
    assert not cache.save(LOGIN, snapshot())


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows user-profile DPAPI")
def test_native_windows_dpapi_roundtrip_and_tamper_rejection(location):
    cache = ShiftCache(enabled=True)
    assert cache.save(LOGIN, snapshot())
    encrypted = location.read_bytes()
    assert b"7.20" not in encrypted and b"fetched_at" not in encrypted
    assert ShiftCache(enabled=True).load(LOGIN, PATIENT)["values"][0]["value"] == "7.20"
    location.write_bytes(encrypted[:-10])
    assert cache.load(LOGIN, PATIENT) is None
    assert cache.purge()


def test_pressure_pairs_are_numeric_and_free_text_is_never_saved(inspect_payload):
    cache = ShiftCache(enabled=True)
    first = snapshot()
    first.records.append(
        SourceRecord("vital_signs", "TPR", "Date\tBP (mmHg)\n2026-11-16 09:00\t112/66")
    )
    assert cache.save(LOGIN, first)
    assert any(v["value"] == "112/66" for v in cache.load(LOGIN, PATIENT)["values"])
    first.records.append(
        SourceRecord("vital_signs", "TPR", "Date\tBP (mmHg)\n2026-11-16 09:30\t123/74 private")
    )
    assert cache.save(LOGIN, first)
    assert not any(v["label"] == "BP" for v in cache.load(LOGIN, PATIENT)["values"])
    assert b"private" not in inspect_payload.read_bytes()


def test_protection_failure_does_not_enable_cache(location, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("DPAPI failure")

    monkeypatch.setattr(shift_cache, "_dpapi", fail)
    cache = ShiftCache(enabled=True)
    assert not cache.available and not cache.save(LOGIN, snapshot())
    assert not location.exists()
