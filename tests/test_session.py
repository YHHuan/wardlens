import base64
import io
import json
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

from wardlens.config import AppSettings
from wardlens.llm.openrouter import OpenRouterError, StreamEvent
from wardlens.models import EMR_TIMEZONE, PatientBundle, SourceRecord
from wardlens.security.secrets import MemorySecretStore
from wardlens.services.ai import AIWorkflowService
from wardlens.services.session import ClinicalSession, UserError


class Client:
    def __init__(self):
        self.calls = []
        self.wait = None
        self.failure = False

    def cancel(self):
        if self.wait:
            self.wait.set()

    def stream(self, key, envelope, profile, **kwargs):
        self.calls.append((key, envelope, profile, kwargs))
        yield StreamEvent(delta="## 今日重點\n中文輸出")
        if self.wait:
            self.wait.wait(3)
        if self.failure:
            raise OpenRouterError("合成串流中斷")
        yield StreamEvent(delta="\n完成")


@pytest.fixture
def session(tmp_path):
    store = MemorySecretStore()
    store.set("openrouter_api_key", "synthetic-private-key-never-returned")
    client = Client()
    value = ClinicalSession(settings=AppSettings(external_ai_enabled=True, privacy_acknowledged=True),
        settings_path=tmp_path / "settings.json", secret_store=store,
        ai=AIWorkflowService(client=client), presenter=lambda bundle: {"sources": [], "warnings": bundle.warnings})
    yield value
    value.close()


def finish(session):
    deadline = time.monotonic() + 3
    while session.busy and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not session.busy
    assert session.job["status"] == "complete", session.job


def choose_demo(session):
    session.action("login", {"demo": True, "username": "", "password": ""})
    finish(session)
    session.action("search", {"doctor_id": "", "ward": "", "histnos": ""})
    finish(session)
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-1"})


def test_loaded_inputs_are_automatically_redacted_and_manual_scan_invalidates_preview(session):
    choose_demo(session)
    record = SourceRecord("report", "Synthetic report", "Patient Name: Private Person\nMRN: 81234567\n"
                          "Test Name\tResult\tUnit\nPorphobilinogen\t1.2\tmg/L")
    bundle = PatientBundle(session.current_patient, records=[record],
                           fetched_at=datetime(2026, 10, 30, 12, tzinfo=EMR_TIMEZONE))
    session.bundles[session.current_patient.local_key] = bundle
    session._fill(bundle)
    for item in session.drafts.values():
        assert item["privacy"]["automatic"]
        assert "Private Person" not in item["data"] and "81234567" not in item["data"]
        assert "Porphobilinogen" in item["data"]
    prepared = preview(session, data="Private Person CRP 2 mg/L", question="Patient Name: New Person\nTrend?")
    assert not session.drafts["rounding"]["privacy"]["automatic"]
    session.action("deidentify", prepared)
    assert session.drafts["rounding"]["privacy"]["automatic"]
    assert "New Person" not in session.drafts["rounding"]["question"]
    assert not session.previews and not session.ai.client.calls
    with pytest.raises(UserError, match="輸入已變更"):
        session.action("generate", prepared)


def test_source_detail_and_fulltext_search_are_local_and_bound_to_current_epoch(session):
    choose_demo(session)
    record = SourceRecord("report", "Synthetic report", "Patient Name: Private Person\nMRN: 81234567\n"
                          "Test Name\tResult\tUnit\nPorphobilinogen\t1.2\tmg/L")
    session.bundles[session.current_patient.local_key] = PatientBundle(session.current_patient, [record])
    body = {"epoch": session.epoch, "source_id": "SRC-001"}
    detail = session.action("source_detail", body)["source"]
    assert detail["content"] == record.content
    assert "Private Person" not in json.dumps(detail["sections"])
    search = session.action("source_search", {"epoch": session.epoch, "query": "porphobilinogen"})
    assert search["total"] == 1 and search["matches"][0]["id"] == "SRC-001"
    assert "Private Person" not in search["matches"][0]["snippet"]
    assert session.action("source_search", {"epoch": session.epoch, "query": "81234567"})["total"] == 0
    with pytest.raises(UserError):
        session.action("source_detail", dict(body, source_id="SRC-999"))
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-2"})
    with pytest.raises(UserError, match="病人或資料"):
        session.action("source_detail", body)
    assert not session.ai.client.calls


def test_cancel_load_preserves_partial_bundle_and_does_not_claim_success(session):
    choose_demo(session)
    started = threading.Event()

    def fetch(patient):
        session._fetch_progress("已讀取 1 份報告")
        started.set()
        assert session._cancel.wait(3)
        return PatientBundle(patient, [SourceRecord("report", "Synthetic report", "Synthetic content")],
                             coverage={"cancelled": True, "report_loaded": 1, "report_details_complete": False})

    session.adapter.fetch_patient_bundle = fetch
    session.action("load", {"epoch": session.epoch, "months": 12})
    assert started.wait(1)
    assert session.state()["status"] == "已讀取 1 份報告"
    session.action("cancel", {})
    deadline = time.monotonic() + 3
    while session.busy and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not session.busy and session.job["status"] == "cancelled"
    assert session.job["result"]["partial"] and session.current_bundle.coverage["cancelled"]
    assert "Synthetic content" in session.drafts["rounding"]["data"]
    assert not session.ai.client.calls


def test_redacted_draft_and_new_question_share_snapshot_date_anchor(session):
    choose_demo(session)
    bundle = PatientBundle(session.current_patient,
        [SourceRecord("report", "Synthetic report", "Collection date: 2026-10-30\nSynthetic result")],
        fetched_at=datetime(2026, 10, 30, 23, tzinfo=EMR_TIMEZONE))
    session.bundles[session.current_patient.local_key] = bundle
    session._fill(bundle)
    auto_data = session.drafts["rounding"]["data"]
    result = session.action("prepare", draft(session, data=auto_data, question="Compare on 2026-10-30"))
    assert "Compare on D0" in result["user"]
    assert "Collection date: D0" in result["user"]


def test_refresh_across_midnight_rebases_existing_question_dates_to_new_snapshot(session):
    choose_demo(session)
    bundle = PatientBundle(session.current_patient,
        [SourceRecord("report", "Synthetic report", "Fever began on 2026-10-30")],
        fetched_at=datetime(2026, 10, 30, 23, tzinfo=EMR_TIMEZONE))
    session.bundles[session.current_patient.local_key] = bundle
    draft(session, question="Fever began on 2026-10-30. Check D-1 too.")
    session._fill(bundle)
    assert session.drafts["rounding"]["question"] == "Fever began on D0. Check D-1 too."
    bundle.fetched_at += timedelta(days=1)
    session._fill(bundle)
    assert session.drafts["rounding"]["question"] == "Fever began on D-1. Check D-2 too."
    assert "Fever began on D-1" in session.drafts["rounding"]["data"]


def test_large_trends_are_compact_in_state_and_complete_on_explicit_detail(session):
    choose_demo(session)
    session._presenter = None
    rows = ["Date\tHR (bpm)\tRR (/min)\tSpO2 (%)"]
    start = datetime(2026, 1, 1, tzinfo=EMR_TIMEZONE)
    rows.extend(f"{(start + timedelta(hours=i)).isoformat()}\t80\t16\t98" for i in range(5000))
    bundle = PatientBundle(session.current_patient, [SourceRecord("vital_signs", "Synthetic year", "\n".join(rows))])
    session.bundles[session.current_patient.local_key] = bundle
    session.overview = session._view(bundle)
    compact = session.state()["overview"]
    assert len(json.dumps(compact)) < 25_000
    assert all(row["point_count"] == 5000 and row["deferred"] and not row["all_values"] for row in compact["vitals"])
    key = compact["vitals"][0]["id"]
    full = session.action("trend_detail", {"epoch": session.epoch, "trend_id": key})["trend"]
    assert len(full["all_values"]) == 5000 and full["all_values"][0]["value"] == "80"
    old_epoch = session.epoch
    session.action("load", {"epoch": session.epoch, "months": 12})
    finish(session)
    assert session.epoch > old_epoch
    with pytest.raises(UserError, match="病人或資料"):
        session.action("trend_detail", {"epoch": old_epoch, "trend_id": key})


def test_readonly_report_access_remains_available_while_ai_generates(session):
    choose_demo(session)
    session.action("load", {"epoch": session.epoch, "months": 12})
    finish(session)
    prepared = preview(session)
    session.ai.client.wait = threading.Event()
    session.action("generate", prepared)
    result = session.action("source_detail", {"epoch": session.epoch, "source_id": "SRC-001"})
    assert result["source"]["type"] == "admission_note"
    session.action("cancel", {})


def draft(session, workspace="rounding", **updates):
    current = dict(session.drafts[workspace])
    current.update(data="Synthetic CRP 4 mg/dL", question="趨勢?", revision=current["revision"] + 1)
    current.update(updates)
    session.action("draft", dict(current, epoch=session.epoch, workspace=workspace))
    return {"epoch": session.epoch, "workspace": workspace, "revision": current["revision"]}


def preview(session, workspace="rounding", **updates):
    body = draft(session, workspace, **updates)
    result = session.action("prepare", body)
    assert not result["blocked"]
    return dict(body, preview_id=result["preview_id"], sha256=result["sha256"], confirm=True)


def test_demo_load_preserves_questions_and_patient_change_clears_both_workspaces(session):
    choose_demo(session)
    draft(session, question="keep-question")
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    state = session.state()
    assert len(state["patients"]) == 18 and state["overview"] is not None
    assert state["drafts"]["rounding"]["question"] == "keep-question"
    assert "資料截止" in state["drafts"]["emergency"]["data"]
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-2"})
    assert all(not d["data"] and not d["question"] for d in session.drafts.values())
    assert not session.previews and not session.overview


def test_selected_patient_identifiers_are_redacted_without_a_loaded_bundle(session):
    choose_demo(session)
    patient = session.current_patient
    result = session.action("prepare", draft(session, data=f"{patient.name} {patient.histno} CRP 4 mg/dL"))
    assert patient.name not in result["user"] and patient.histno not in result["user"]


def test_old_revision_and_old_patient_preview_cannot_send(session):
    choose_demo(session)
    prepared = preview(session)
    draft(session, question="updated")
    with pytest.raises(UserError, match="輸入已變更"):
        session.action("generate", prepared)
    prepared = preview(session)
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-2"})
    with pytest.raises(UserError, match="病人或資料"):
        session.action("generate", prepared)
    assert not session.ai.client.calls


def test_generation_requires_consent_and_consumes_preview_once(session):
    prepared = preview(session)
    with pytest.raises(UserError, match="先閱讀"):
        session.action("generate", dict(prepared, confirm=False))
    with pytest.raises(UserError, match="預覽內容不符"):
        session.action("generate", dict(prepared, sha256="different"))
    session.action("generate", prepared)
    finish(session)
    assert session.answers["rounding"]["status"] == "complete"
    assert "中文" in session.answers["rounding"]["text"]
    with pytest.raises(UserError, match="已使用"):
        session.action("generate", prepared)
    assert len(session.ai.client.calls) == 1


def test_server_enforces_privacy_stale_and_slow_confirmations(session):
    choose_demo(session)
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    session.current_bundle.fetched_at = datetime.now(UTC) - timedelta(hours=1)
    prepared = preview(session, "emergency", profile="deep", question="Synthetic change")
    with pytest.raises(UserError, match="15 分鐘"):
        session.action("generate", prepared)
    with pytest.raises(UserError, match="慢速"):
        session.action("generate", dict(prepared, confirm_stale=True))
    session.settings.require_zdr = False
    with pytest.raises(UserError, match="ZDR"):
        session.action("generate", dict(prepared, confirm_stale=True, confirm_slow=True))
    session.settings.external_ai_enabled = False
    with pytest.raises(UserError, match="啟用外部"):
        session.action("generate", dict(prepared, confirm_stale=True, confirm_slow=True, confirm_zdr_off=True))
    assert not session.ai.client.calls


def test_busy_and_cancellation_preserve_incomplete_status(session):
    choose_demo(session)
    prepared = preview(session)
    session.ai.client.wait = threading.Event()
    session.action("generate", prepared)
    with pytest.raises(UserError, match="工作進行中"):
        session.action("select", {"epoch": session.epoch, "patient_id": "patient-2"})
    session.action("cancel", {})
    deadline = time.monotonic() + 3
    while session.busy and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not session.busy
    assert session.answers["rounding"]["status"] == "cancelled"
    assert session.job["status"] == "cancelled"


@pytest.mark.parametrize("close", [False, True])
def test_queued_generation_never_starts_after_cancel_or_close(session, monkeypatch, close):
    prepared = preview(session)
    pending = []
    monkeypatch.setattr(threading.Thread, "start", lambda thread: pending.append(thread))
    session.action("generate", prepared)
    if close:
        session.close()
    else:
        session.action("cancel", {})
    pending[0].run()
    assert not session.ai.client.calls
    if not close:
        assert session.answers["rounding"]["status"] == "cancelled"


def test_failure_is_not_completion_and_get_state_never_starts_a_new_request(session):
    prepared = preview(session)
    session.ai.client.failure = True
    session.action("generate", prepared)
    deadline = time.monotonic() + 3
    while session.busy and time.monotonic() < deadline:
        time.sleep(0.005)
    for _ in range(5):
        assert session.state()["answers"]["rounding"]["status"] == "incomplete"
    assert len(session.ai.client.calls) == 1


def test_repair_is_rechecked_and_cannot_follow_a_patient_change(session):
    choose_demo(session)
    body = draft(session, data="Synthetic code 87654321")
    blocked = session.action("prepare", body)
    assert blocked["blocked"] and "possible_long_identifier" in blocked["risks"]
    repaired = session.action("repair", dict(body, system=blocked["system"], user="Synthetic CRP 4 mg/dL"))
    assert not repaired["blocked"]
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-2"})
    with pytest.raises(UserError):
        session.action("repair", dict(body, system=blocked["system"], user="Synthetic CRP 4 mg/dL"))


def test_credentials_never_in_state_or_settings_and_exports_are_explicit(session, tmp_path):
    choose_demo(session)
    state = json.dumps(session.state())
    assert "synthetic-private-key" not in state
    assert "synthetic-private-key" not in (tmp_path / "settings.json").read_text()
    with pytest.raises(UserError):
        session.action("export", {"kind": "docx"})
    result = session.action("export", {"kind": "docx", "confirm": True})
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(result["data_base64"]))) as archive:
        assert "word/document.xml" in archive.namelist()
    assert {p.name for p in tmp_path.iterdir()} == {"settings.json"}


def test_developer_save_invalidates_preview_without_resetting_key(session):
    prepared = preview(session)
    session.settings.developer_mode = True
    config = session.settings.developer_payload()
    config["custom_prompts"] = {"rounding": "Use a concise clinical summary. " * 5}
    session.action("developer_save", {"config": config})
    with pytest.raises(UserError, match="預覽已失效"):
        session.action("generate", prepared)
    assert session.state()["has_api_key"]


@pytest.mark.parametrize("change_prompt", [False, True])
def test_developer_save_preserves_legacy_model_when_only_prompt_is_edited(session, change_prompt):
    session.settings.developer_mode = True
    session.settings.custom_models = {"fast": "openai/legacy-model"}
    config = session.action("developer_get", {})["config"]
    if change_prompt:
        config["custom_prompts"] = {"rounding": "Use concise clinical language. " * 5}
    session.action("developer_save", {"config": config})
    assert session.settings.profile("fast").model == "openai/legacy-model"


def test_close_removes_patient_and_draft_references(session):
    choose_demo(session)
    preview(session)
    session.close()
    assert not session.patients and not session.bundles and not session.previews
    assert all(not d["data"] for d in session.drafts.values())
    with pytest.raises(UserError):
        session.state()


def test_close_clears_clinical_state_even_when_adapter_cleanup_fails(session, monkeypatch):
    choose_demo(session)
    preview(session)
    def fail():
        raise RuntimeError("synthetic-sensitive-error")
    monkeypatch.setattr(session.adapter, "logout", fail)
    session.close()
    assert not session.patients and not session.previews and not session._key


@pytest.mark.parametrize("workspace", ["emergency", "rounding"])
def test_numeric_review_bound_to_each_finding_and_original_draft(session, workspace):
    choose_demo(session)
    body = draft(session, workspace, data="Synthetic count 87654321 and 77654321")
    blocked = session.action("prepare", body)
    assert len(blocked["candidates"]) == 2
    review = dict(
        body,
        system=blocked["system"],
        user=blocked["user"],
        review_id=blocked["review_id"],
        checks=[True, True],
    )
    for changes in (
        {"checks": [True]},
        {"checks": [True, 1]},
        {"checks": [True, False]},
        {"user": "different"},
        {"system": ""},
        {"review_id": "expired"},
    ):
        with pytest.raises(UserError):
            session.action("review_values", {**review, **changes})
    approved = session.action("review_values", review)
    assert approved["reviewed"] == 2 and not approved["blocked"]
    with pytest.raises(UserError):
        session.action("review_values", review)
    copy = dict(body, preview_id=approved["preview_id"], sha256=approved["sha256"])
    with pytest.raises(UserError):
        session.action("copy_prompt", copy)
    assert "87654321" in session.action("copy_prompt", dict(copy, confirm=True))["text"]
    draft(session, workspace, data="Changed")
    with pytest.raises(UserError):
        session.action("copy_prompt", dict(copy, confirm=True))
    assert not session.ai.client.calls


def test_review_or_mask_and_no_override_for_identifiers(session):
    from wardlens.security.deidentify import Finding
    from wardlens.security.outbound import can_review

    assert not can_review(
        (Finding("possible_long_identifier", "", 1, 8), Finding("phone", "", 9, 19))
    )
    choose_demo(session)
    body = draft(session, data="Synthetic count 87654321")
    blocked = session.action("prepare", body)
    masked = session.action(
        "review_values",
        dict(
            body,
            system=blocked["system"],
            user=blocked["user"],
            review_id=blocked["review_id"],
            mask=True,
        ),
    )
    assert not masked["blocked"] and not masked["reviewed"] and "87654321" not in masked["user"]


def test_annotation_scope_and_clear(session):
    choose_demo(session)
    entry = dict(
        epoch=session.epoch, patient_id="patient-1", pinned=True, note="Synthetic private note"
    )
    session.action("annotate", entry)
    assert session.state()["selected"]["pinned"] and session.state()["note"] == entry["note"]
    assert entry["note"] not in str(session.action("prepare", draft(session)))
    session.action("select", dict(epoch=session.epoch, patient_id="patient-2"))
    assert not session.state()["note"] and not session.state()["selected"]["pinned"]
    with pytest.raises(UserError):
        session.action("annotate", entry)
    session.action("select", dict(epoch=session.epoch, patient_id="patient-1"))
    assert session.state()["note"] == entry["note"]
    session.action("logout", {})
    assert entry["note"] not in str(session.state()) and not session._saved_annotations


def test_private_package_download_on_readonly_install_during_login(session, monkeypatch):
    from wardlens.security import personal

    choose_demo(session)
    sealed = "WLKEY1." + base64.b64encode(b"x" * 90).decode()

    def deny_write(data):
        raise PermissionError

    monkeypatch.setattr(personal, "private_zip", lambda text: b"zip" if text == sealed else None)
    monkeypatch.setattr(personal, "save_private", deny_write)
    session.action("personal_build", {"sealed": sealed, "confirm": True})
    finish(session)
    assert "下載" in str(session.job) and session.state()["private_ready"]
    assert sealed not in str(session.state())
    with pytest.raises(UserError):
        session.action("personal_download", {})
    assert session.action("personal_download", {"confirm": True})["archive"] == b"zip"
    session.action("logout", {})
    with pytest.raises(UserError):
        session.action("personal_download", {"confirm": True})


def test_profile_picker_uses_only_catalog_or_builtins(session):
    body = {"model": "openai/gpt-synthetic", "profile": "fast"}
    with pytest.raises(UserError):
        session.action("pick_model", body)
    session.ai.client.available_models = lambda zdr_only: [body["model"]] if zdr_only else []
    session.action("models", {"zdr": True})
    finish(session)
    session.action("pick_model", body)
    assert session.settings.profile("fast").model == body["model"]
    assert session.settings.require_zdr


def test_location_conflict_shortcut_is_bound_to_current_selection_and_only_searches(session, monkeypatch):
    from wardlens.emr.field import ContextError

    choose_demo(session)
    original = session.current_patient
    query = {"lookup_selected": True, "epoch": session.epoch}
    with pytest.raises(UserError):
        session.action("search", query)

    def fail(*args, **kwargs):
        raise ContextError("transfer")

    old = PatientBundle(original, fetched_at=datetime.now(UTC))
    session.bundles[original.local_key] = old
    session._fill(old)
    session.drafts["rounding"]["question"] = "keep my question"
    monkeypatch.setattr(session.adapter, "fetch_patient_bundle", fail)
    session.action("load", {"epoch": session.epoch, "months": 3})
    deadline = time.monotonic() + 3
    while session.busy and time.monotonic() < deadline:
        time.sleep(0.005)
    assert session.state()["location_unverified"]
    assert session.current_bundle is None and session.overview is None
    assert session.drafts["rounding"]["question"] == "keep my question"
    with pytest.raises(UserError, match="床位"):
        session.action("prepare", {"workspace": "rounding", "epoch": session.epoch})
    with pytest.raises(UserError):
        session.action("search", query)
    query["epoch"] = session.epoch
    for overrides in ({"epoch": session.epoch - 1}, {"histnos": "90000008"}, {"ward": "TEST"}):
        with pytest.raises(UserError):
            session.action("search", {**query, **overrides})
    session.action("search", query)
    finish(session)
    assert [p.histno for p in session.patients.values()] == [original.histno]
    assert session.current_patient is None and not session.bundles
    assert "請對照原系統" in session.list_status
    with pytest.raises(UserError):
        session.action("search", query)


def test_encounter_only_view_and_exports_do_not_assert_roster_bed(session, monkeypatch):
    from dataclasses import replace

    choose_demo(session)
    original = session.current_patient
    verified = replace(original, case_no=original.case_no or "TESTCASE", encounter_only=True)
    bundle = PatientBundle(verified, fetched_at=datetime.now(UTC))
    monkeypatch.setattr(session.adapter, "fetch_patient_bundle", lambda patient: bundle)
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    state = session.state()
    assert not state["location_unverified"] and state["selected"]["encounter_only"]
    assert state["selected"]["location"] == "床位未核對"
    assert state["patients"][0]["location"] == "床位未核對"
    for kind in ("csv", "docx"):
        result = session.action("export", {"confirm": True, "kind": kind})
        content = base64.b64decode(result["data_base64"])
        if kind == "docx":
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                content = archive.read("word/document.xml")
        assert "床位未核對" in content.decode("utf-8-sig")
        assert original.location not in content.decode("utf-8-sig")
    session.action("select", {"epoch": session.epoch, "patient_id": "patient-1"})
    assert session.state()["selected"]["encounter_only"]


def test_sequential_batch_skips_existing_continues_after_identity_failure(session):
    from dataclasses import replace

    choose_demo(session)
    old = session.adapter.fetch_patient_bundle
    order = []

    def read(p):
        order.append(p.histno)
        if p is session.patients["patient-2"]:
            return PatientBundle(replace(p, case_no="WRONG"))
        return old(p)

    session.adapter.fetch_patient_bundle = read
    ids = list(session.patients)[:6]
    body = {"epoch": session.epoch, "patient_ids": ids, "months": 1}
    session.action("batch", body)
    finish(session)
    assert order == [session.patients[k].histno for k in ids]
    assert len(session.bundles) == 5
    assert session.current_bundle and session.state()["patients"][1]["batch"].endswith("identity")
    session.action("batch", {**body, "epoch": session.epoch})
    finish(session)
    assert len(order) == 7 and not session.ai.client.calls
    session.action("logout", {})
    assert not session.bundles and not session._batch_status


def test_batch_stop_keeps_previous_reads(session):
    choose_demo(session)
    event = threading.Event()
    old = session.adapter.fetch_patient_bundle
    calls = []

    def read(p):
        calls.append(p.histno)
        if len(calls) == 2:
            event.set()
            assert session._cancel.wait(2)
        return old(p)

    session.adapter.fetch_patient_bundle = read
    session.action(
        "batch", {"epoch": session.epoch, "patient_ids": list(session.patients), "months": 3}
    )
    assert event.wait(2)
    session.action("cancel", {})
    for _ in range(100):
        if not session.busy:
            break
        time.sleep(0.01)
    assert session.job["status"] == "cancelled" and len(calls) == 2 and len(session.bundles) == 1


def test_follow_up_context_reuses_reviewed_turns_and_only_added_sources(session):
    choose_demo(session)
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    original = session.current_bundle
    session.action(
        "generate", preview(session, data="ORIGINAL-SNAPSHOT", question="First question?")
    )
    finish(session)
    assert len(session.state()["turns"]["rounding"]) == 1
    assert not session.state()["turns"]["emergency"]
    for _ in range(2):
        session.action("supplement", {"epoch": session.epoch, "topic": "echo", "months": 60})
        finish(session)
    assert session.current_bundle.fetched_at == original.fetched_at
    assert len(session.current_bundle.records) == len(original.records) + 2
    assert len(session.ai.client.calls) == 1
    assert session.state()["extra_ready"]
    session.action(
        "followup",
        {
            "epoch": session.epoch,
            "workspace": "rounding",
            "revision": session.drafts["rounding"]["revision"],
            "mode": "next",
        },
    )
    context = session.drafts["rounding"]["data"]
    assert all(x in context for x in ("First question", "中文輸出", "LVEF 52%"))
    assert all(
        x not in context
        for x in ("ORIGINAL-SNAPSHOT", "ceftriaxone", session.current_patient.histno)
    )
    session.action("generate", preview(session, data=context, question="Second question?"))
    finish(session)
    assert len(session.state()["turns"]["rounding"]) == 2
    assert not session.state()["extra_ready"]
    session.action("select", {"patient_id": "patient-2", "epoch": session.epoch})
    assert "First question" not in str(session.state())
    assert not session.state()["turns"]["rounding"]


@pytest.mark.parametrize("failure", [True, False])
def test_invalid_or_cancelled_turn_not_reused(session, failure):
    choose_demo(session)
    session.ai.client.failure = failure
    if not failure:
        session.ai.client.wait = threading.Event()
    session.action("generate", preview(session))
    if not failure:
        session.action("cancel", {})
    for _ in range(100):
        if not session.busy:
            break
        time.sleep(0.01)
    assert not session.busy and not session.state()["turns"]["rounding"]


def test_sheet_label_and_ai_review_are_local_and_snapshot_bound(session):
    choose_demo(session)
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    key = session.selected_id
    session.action("annotate", {"epoch": session.epoch, "patient_id": key, "note": "Round note"})

    def export(kind):
        payload = {
            "epoch": session.epoch,
            "kind": kind,
            "patient_ids": [key],
            "labels": {key: "Z-01"},
            "confirm": True,
        }
        return base64.b64decode(session.action("export", payload)["data_base64"]).decode(
            "utf-8-sig"
        )

    assert "未選入 AI" in export("ai_txt")
    session.action("generate", preview(session))
    finish(session)
    session.action(
        "sheet_save",
        {"epoch": session.epoch, "patient_id": key, "confirm": True, "text": "中文輸出"},
    )
    plain = export("txt")
    assert "中文輸出" in export("ai_txt") and "中文輸出" not in plain
    assert (
        "Round note" in plain
        and "Z-01（手填）" in plain
        and "ceftriaxone" in plain
        and "WBC" in plain
    )
    assert session.current_patient.location != "Z-01" and "測試乙" not in plain
    session.action("load", {"epoch": session.epoch, "months": 1})
    finish(session)
    assert "中文輸出" not in export("ai_txt")


def test_event_only_redacts_current_patient_excludes_history_and_invalidates_review(session):
    choose_demo(session)
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    previous = "Previous private context"
    question = "測試甲 突然喘，還沒有給藥"
    token = preview(session, "emergency", data=previous, question=question,
                    event_only=True, emergency_mode="call")
    prepared = session.previews["emergency"]["prepared"]
    user = prepared.envelope().user
    assert "只給 call script" in user and "還沒有給藥" in user
    assert "測試甲" not in user and previous not in user and "資料截止" not in user
    assert prepared.source_fetched_at is None
    assert session.drafts["emergency"]["data"] == previous
    session.action("load", {"epoch": session.epoch, "months": 3})
    finish(session)
    assert session.drafts["emergency"]["event_only"] is True
    assert session.drafts["emergency"]["emergency_mode"] == "call"
    token = preview(session, "emergency", data=previous, question=question)
    draft(session, "emergency", data=previous, question=question, emergency_mode="orders")
    with pytest.raises(UserError):
        session.action("generate", token)
    assert not session.ai.client.calls


def test_emergency_scope_is_validated_and_available_without_chart(session):
    with pytest.raises(UserError):
        draft(session, emergency_mode="call")
    with pytest.raises(UserError):
        draft(session, "emergency", emergency_mode="unknown")
    token = preview(session, "emergency", question="突然喘", emergency_mode="full", event_only=True)
    session.action("generate", token)
    finish(session)
    assert "完整模式" in session.ai.client.calls[-1][1].user
