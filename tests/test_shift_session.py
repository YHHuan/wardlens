"""Integration checks with no real credentials, network, or model calls."""

import json
import threading
import time
from dataclasses import replace
from datetime import datetime

import pytest

from wardlens.config import AppSettings
from wardlens.emr.base import LoginError
from wardlens.emr.demo import DemoEMRAdapter
from wardlens.models import EMR_TIMEZONE, PatientBundle, SourceRecord
from wardlens.security.secrets import MemorySecretStore
from wardlens.services.session import ClinicalSession, UserError
from wardlens.services.shift import summary


def wait_for(test):
    deadline = time.monotonic() + 4
    while not test():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.fixture
def app(tmp_path):
    s = ClinicalSession(
        settings=AppSettings(),
        settings_path=tmp_path / "settings.json",
        secret_store=MemorySecretStore(),
        adapter_factory=lambda _: DemoEMRAdapter(),
    )
    s.action("login", dict(demo=True, username="", password="", pin="654321"))
    wait_for(lambda: not s.busy)
    s.action("search", dict(doctor_id="TESTCODE", role="attending"))
    wait_for(lambda: not s.busy)
    yield s
    s.close()


def queue(s, *ids, urgent=False):
    return s.action(
        "shift_enqueue",
        dict(epoch=s.epoch, patient_ids=[f"patient-{i}" for i in ids], urgent=urgent),
    )


def finished(s):
    wait_for(lambda: not s.busy and not s.shift.working)
    return s.state()["shift"]["jobs"]


def test_fresh_reuse_revalidates_encounter_and_never_rebinds_on_transfer(app):
    queue(app, 1)
    finished(app)
    queue(app, 1)
    assert finished(app)[0]["summary"]["cached"]
    app.adapter.validate_shift = lambda p: replace(p, case_no="NEW-ADMISSION")
    queue(app, 1)
    blocked = finished(app)[0]
    assert blocked["status"] == "blocked" and "metrics" not in blocked["summary"]
    with pytest.raises(UserError):
        app.action("shift_open", dict(id=blocked["id"]))


def test_selected_only_and_urgent_yield_in_serial_order(app):
    entered, release = threading.Event(), threading.Event()
    order = []

    def read(p, *, urgent, on_vitals, should_yield):
        order.append(p.bed)
        bundle = app.adapter.fetch_patient_bundle(p)
        on_vitals(bundle)
        if len(order) == 1:
            entered.set()
            assert release.wait(3)
            bundle.coverage["yielded"] = should_yield()
        return bundle

    app.adapter.fetch_shift = read
    queue(app, 1, 2, 3)
    assert entered.wait(2)
    assert any(j["summary"].get("metrics") for j in app.state()["shift"]["jobs"])
    with pytest.raises(UserError):
        queue(app, 4)
    with pytest.raises(UserError):
        app.action("search", {})
    assert queue(app, 2)["added"] == 0
    queue(app, 4, urgent=True)
    release.set()
    assert len(finished(app)) == 4
    assert order == ["01", "04", "01", "02", "03"]


def test_locked_session_suppresses_payload_and_preserves_todo(app):
    queue(app, 1)
    j = finished(app)[0]
    app.action("shift_todo", dict(id=j["id"], minutes=15, text="SENSITIVE_TODO"))
    app._activity -= 125
    assert app.state() == {"locked": True, "epoch": app.epoch}
    for action in ("shift_report", "shift_open", "search", "activity", "login"):
        with pytest.raises(UserError):
            app.action(action, {})
    with pytest.raises(UserError):
        app.action("unlock", {"pin": "111111"})
    app.action("unlock", {"pin": "654321"})
    todo = app.state()["shift"]["jobs"][0]["todos"][0]
    assert todo["due"] and todo["text"] == "SENSITIVE_TODO"
    report = json.dumps(app.action("shift_report", {}))
    assert all(
        word not in report for word in ("TESTCODE", "SENSITIVE_TODO", "90000001", "654321", "D101")
    )
    app.action("shift_done", dict(id=j["id"], todo_id=todo["id"]))
    app.action("shift_done", dict(id=j["id"], todo_id=todo["id"]))
    assert app.state()["shift"]["jobs"][0]["todos"][0]["done"]
    app.action("logout", {})
    assert not app.state()["shift"]["jobs"] and not app.state()["pin_set"]


def test_unrecognized_transfer_does_not_publish_even_early_values(app):
    def read(p, *, on_vitals, **kwargs):
        b = app.adapter.fetch_patient_bundle(replace(p, bed="other"))
        on_vitals(b)
        return b

    app.adapter.fetch_shift = read
    queue(app, 1)
    assert finished(app)[0]["status"] == "blocked"


def test_login_loss_blocks_remaining_queue_without_new_calls(app):
    seen = []

    def expired(p, **kwargs):
        seen.append(p.bed)
        raise LoginError("expired")

    app.adapter.fetch_shift = expired
    queue(app, 1, 2, 3)
    assert all(j["status"] == "blocked" for j in finished(app))
    assert seen == ["01"]
    assert app.action("shift_report", {})["report"]["jobs"]["login_lost"] == 1


def test_long_load_cancelled_before_urgent_without_concurrent_emr(app):
    started = threading.Event()
    base = app.adapter.fetch_patient_bundle

    def load(p):
        started.set()
        assert app._cancel.wait(2)
        bundle = base(p)
        bundle.coverage["cancelled"] = True
        return bundle

    app.adapter.fetch_patient_bundle = load
    app.adapter.fetch_shift = lambda p, **_: base(p)
    app.action("select", dict(epoch=app.epoch, patient_id="patient-1"))
    app.action("load", dict(epoch=app.epoch, months=24))
    assert started.wait(2)
    queue(app, 2, urgent=True)
    assert finished(app)[0]["urgent"]
    assert app.current_patient.bed == "01" and app.current_bundle.coverage["cancelled"]
    assert app.shift.counts["reads"] == 1


def test_untrusted_history_year_rejected(app):
    app.action("select", dict(epoch=app.epoch, patient_id="patient-1"))
    with pytest.raises(UserError):
        app.action("load", dict(epoch=app.epoch, months=12, history_year=2018))


def test_preference_save_never_persists_clinical_inputs_or_pin(app):
    app.action(
        "shift_preferences", dict(ward="D101", doctor_id="DM123", role="resident", cache=False)
    )
    stored = app.settings_path.read_text()
    assert "D101" in stored and "DM123" in stored
    assert "654321" not in stored and "90000001" not in stored
    assert AppSettings.load(app.settings_path).default_role == "resident"


def test_overnight_temperature_has_a_bounded_window_and_report_status_is_literal(app):
    records = [
        SourceRecord(
            "vital_signs",
            "TPR",
            "Date\tT (°C)\n2026/12/20 23:50\t39.9\n2026/12/21 22:00\t38.4\n2026/12/22 08:30\t39.0",
        ),
        SourceRecord("report", "Culture", "No growth to date", status="preliminary"),
    ]
    b = PatientBundle(
        app.patients["patient-1"],
        records,
        fetched_at=datetime(2026, 12, 22, 9, tzinfo=EMR_TIMEZONE),
    )
    result = summary(b)
    assert "38.4" in result["notes"][0] and "初報" in result["reports"][0]
    assert "陰性" not in result["reports"][0]
    b.records = [SourceRecord("report_index", "Culture", "Blood culture")]
    assert "內文" in summary(b)["reports"][0]


def test_session_debug_events_persist_across_rosters_until_logout(app):
    from wardlens.emr.field import ContextError

    def fail(*args, **kwargs):
        raise ContextError("case_multiple")

    app.adapter.fetch_shift = fail
    queue(app, 1)
    job = finished(app)[0]
    assert job["status"] == "blocked" and job["summary"]["reason"] == "case_multiple"
    app.action("search", {"ward": "D101"})
    wait_for(lambda: not app.busy)
    data = app.action("shift_report", {})["report"]
    assert any(e["event"] == "case_multiple" for e in data["trace"]["events"])
    assert data["trace"]["events"][-1]["stage"] == "ward"
    assert all(word not in str(data) for word in ("D101", "TESTCODE", "90000001", "654321"))
    app.action("logout", {})
    assert app.action("shift_report", {})["report"]["trace"]["events"] == []


def test_trace_only_accepts_known_stages_codes_and_bounded_integer_counts():
    from wardlens.emr.field import FieldTrace

    trace = FieldTrace()
    trace.add("ward", "PRIVATE")
    trace.add("PRIVATE", "ok")
    for _ in range(170):
        trace.add(
            "load", "begin", rows=30000, read="PRIVATE", notes="PRIVATE", private=123, missing=-1
        )
    snapshot = trace.snapshot()
    assert snapshot["earlier_events_dropped"] == 10
    assert snapshot["events"] == [{"stage": "load", "event": "begin", "rows": 9999}] * 160


def test_informational_report_scope_is_not_itself_missing_data(app):
    patient = next(iter(app.patients.values()))
    data = PatientBundle(
        patient,
        records=[
            SourceRecord("vital_signs", "TPR", "Date\tTime\tHR bpm\n2026-12-21\t12:00\t90"),
            SourceRecord(
                "lab_chemistry", "chemistry", "Date\tTime\tNa (mmol/L)\n2026-12-21\t12:00\t136"
            ),
        ],
    )
    data.warnings = [
        "回溯報告已讀取 1 頁索引、3／3 份可讀明細。",
        "近期卡只讀報告索引首頁，仍有其他頁面可查。",
    ]
    card = summary(data)
    assert not card["warnings"] and len(card["notices"]) == 2
    data.coverage["failed_sources"] = ["medication"]
    assert "用藥" in summary(data)["warnings"][0]
    data.coverage = {"report_failed": 1}
    assert "報告明細" in summary(data)["warnings"][0]


def test_transport_fault_does_not_claim_an_encounter_changed(app):
    import requests

    def fail(*args, **kwargs):
        raise requests.Timeout("PRIVATE")

    app.adapter.fetch_shift = fail
    queue(app, 1)
    blocked = finished(app)[0]
    assert blocked["summary"]["reason"] == "timeout"
    assert "PRIVATE" not in str(app.action("shift_report", {}))
