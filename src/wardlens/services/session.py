"""Single-user clinical session shared by the local browser's authenticated APIs.

The browser is a view, not the authority for consent, stale previews or jobs.
Clinical state is never serialized to settings or diagnostics.
"""
from __future__ import annotations

import base64
import copy
import io
import re
import secrets
import threading
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from wardlens import __version__
from wardlens.config import DEEP_PROFILES, DEFAULT_PROFILES, AppSettings, DeveloperConfigError
from wardlens.emr.base import EMRError
from wardlens.emr.demo import DemoEMRAdapter
from wardlens.emr.field import HINTS, ContextError, FieldTrace, reason_for
from wardlens.emr.vgh import VGHReadOnlyAdapter
from wardlens.llm.oauth import OpenRouterOAuth
from wardlens.llm.openrouter import OpenRouterError
from wardlens.llm.prompts import EMERGENCY_MODES, PromptBuilder, PromptEnvelope
from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary
from wardlens.security import personal
from wardlens.security.deidentify import DataLeakRisk, clean_clinical_headers
from wardlens.security.outbound import ApprovedPreview, PreviewBlocked, can_review
from wardlens.security.secrets import CredentialSecretStore, SecretStoreError
from wardlens.services import continuity
from wardlens.services.ai import AIWorkflowService, PreparedRequest
from wardlens.services.clinical_brief import clinical_brief, filtered_bundle
from wardlens.services.shift import ShiftQueue

_UNVERIFIED = {"transfer","identity","case_changed","name_changed","case_closed","case_multiple",
               "case_missing","case_format","ambiguous","no_match"}


class UserError(ValueError):
    """Only fixed, deliberately user-facing messages cross the HTTP boundary."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _text(body: dict, key: str, maximum: int = 600_000, *, default: str = "") -> str:
    value = body.get(key, default)
    if not isinstance(value, str) or len(value) > maximum:
        raise UserError("輸入格式或長度不符，請縮小資料後重試。")
    return value


def _boolean(body: dict, key: str) -> bool:
    value = body.get(key)
    if not isinstance(value, bool):
        raise UserError("設定欄位必須是勾選／未勾選。")
    return value


def _integer(body: dict, key: str) -> int:
    value = body.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise UserError("資料版本格式不符，請重新載入介面。")
    return value


def _empty_answer() -> dict:
    return {"text": "", "status": "idle", "model": "", "error": ""}


def _empty_drafts() -> dict:
    return {name: {"data": "", "question": "", "workflow": name,
                   "emergency_mode": "brief", "event_only": False,
                   "profile": "emergency_fast" if name == "emergency" else "fast", "revision": 0,
                   "privacy": {"automatic": False, "replacement_count": 0, "residual_count": 0}}
            for name in ("rounding", "emergency")}


class ClinicalSession:
    def __init__(self, *, settings: AppSettings | None = None, settings_path: Path | None = None,
                 ai: AIWorkflowService | None = None, secret_store=None, adapter_factory=None,
                 presenter=None, oauth=None) -> None:
        self.settings = settings or AppSettings.load(settings_path)
        self.settings_path = settings_path
        self.ai = ai or AIWorkflowService(builder=PromptBuilder(self.settings.custom_prompts))
        self.secret_store = secret_store or CredentialSecretStore()
        self.oauth = oauth or OpenRouterOAuth()
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._ai_cancel = threading.Event()
        self._trend_rows: dict[str, dict] = {}
        self._adapter_factory = adapter_factory or (
            lambda demo: DemoEMRAdapter() if demo else VGHReadOnlyAdapter(
                self.settings, cancel_event=self._cancel, progress=self._fetch_progress))
        self.adapter = self._adapter_factory(self.settings.demo_mode)
        self._presenter = presenter
        self._closed = False
        self.shift = ShiftQueue(self)
        self._pin = ""
        self._locked = False
        self._attempts = 0
        self._activity = time.monotonic()
        self._zdr_catalog = set()
        self._probe = {}
        self._annotations = {}
        self._batch_status = {}
        self._sheets = {}
        self._last_rounds_snapshot = None
        self._extra_in_draft = False
        self._turns = {"rounding": [],"emergency": []}
        self._extra = []
        self._last_extra = ""
        self._saved_annotations = {}
        self._field_events = {}
        self.trace = FieldTrace()
        self._key = ""
        self._temporary_key = False
        self.epoch = 0
        self.patients: dict[str, PatientSummary] = {}
        self.bundles: dict[str, PatientBundle] = {}
        self.selected_id = ""
        self.overview = None
        self._location_unverified = False
        self.drafts = _empty_drafts()
        self.answers = {name: _empty_answer() for name in self.drafts}
        self.previews: dict[str, dict] = {}
        self.blocked: dict[str, dict] = {}
        self.job = None
        self.busy = False
        self.status = "尚未登入"
        self.list_status = "尚未載入病人清單"
        self._private_zip = None
        self._personal = personal.read_sealed()
        try:
            if self._personal is None:
                self._key = self.secret_store.get("openrouter_api_key") or ""
        except SecretStoreError:
            pass

    @property
    def current_patient(self) -> PatientSummary | None:
        return self.patients.get(self.selected_id)

    @property
    def current_bundle(self) -> PatientBundle | None:
        patient = self.current_patient
        return self.bundles.get(patient.local_key) if patient else None

    def _patient_view(self, key: str, patient: PatientSummary) -> dict:
        entry=self._annotations.get(key,{})
        return {"id": key, "name": patient.name,"pinned":entry.get("pinned",False),"has_note":bool(entry.get("note")), "location": patient.display_location,
                "encounter_only": patient.encounter_only,
                "ward":patient.ward,"bed":patient.bed,"case_no":patient.case_no,
                "histno": patient.histno, "age": patient.age, "sex": patient.sex,
                "batch": self._batch_status.get(key,""),
                "sheet": key in self._sheets and self._sheets[key][0] is self.bundles.get(patient.local_key),
                "loaded": patient.local_key in self.bundles}

    def _age(self, prepared: PreparedRequest | None = None) -> int | None:
        stamp = prepared.source_fetched_at if prepared else (
            self.current_bundle.fetched_at if self.current_bundle else None)
        if stamp is None:
            return None
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return max(0, int((datetime.now(UTC) - stamp.astimezone(UTC)).total_seconds() / 60))

    def state(self) -> dict:
        with self._lock:
            if self._closed:
                raise UserError("WardLens 已結束，請重新開啟程式。", 409)
            if self._is_locked():
                return {"locked":True,"epoch":self.epoch}
            return copy.deepcopy({
                "shift":self.shift.state(),"pin_set":bool(self._pin),
                "version": __version__, "epoch": self.epoch, "logged_in": self.adapter.logged_in,
                "demo": self.settings.demo_mode, "status": self.status, "busy": self.busy,
                "patients": [self._patient_view(k, p) for k, p in self.patients.items()],
                "can_print_answer": bool(self.current_bundle and self._last_rounds_snapshot is self.current_bundle),
                "turns": self._turns, "extra_ready":bool(self._last_extra),
                "note": self._annotations.get(self.selected_id,{}).get("note",""),
                "list_status": self.list_status, "selected_id": self.selected_id,
                "selected": self._patient_view(self.selected_id, self.current_patient) if self.current_patient else None,
                "location_unverified": self._location_unverified,
                "overview": self.overview, "drafts": self.drafts, "answers": self.answers,
                "job": self.job, "profiles": [asdict(self.settings.profile(k)) for k in DEFAULT_PROFILES],
                "builtins":sorted({p.model for p in DEFAULT_PROFILES.values()}),
                "settings": {k: getattr(self.settings, k) for k in (
                    "external_ai_enabled", "privacy_acknowledged", "require_zdr", "developer_mode", "lab_lookback_months", "shift_cache", "default_role", "default_doctor", "default_ward")},
                "private_ready": self._private_zip is not None,
                "personal_package": self._personal is not None,
                "has_api_key": bool(self._key), "temporary_key":self._temporary_key, "snapshot_age_minutes": self._age(),
            })

    def _save(self) -> None:
        self.settings.save(self.settings_path)

    def _invalidate(self, workspace: str | None = None) -> None:
        for name in ([workspace] if workspace else self.drafts):
            self.previews.pop(name, None)
            self.blocked.pop(name, None)

    def _clear(self, *, patients: bool = False) -> None:
        self._reset_conversation()
        self.epoch += 1
        self._location_unverified = False
        self.drafts = _empty_drafts()
        self.answers = {name: _empty_answer() for name in self.drafts}
        self._invalidate()
        self.overview = None
        self._trend_rows.clear()
        if patients:
            self._private_zip = None
            self._annotations.clear()
            self._sheets.clear()
            self._batch_status.clear()
            self.shift.reset()
            self.patients.clear()
            self.bundles.clear()
            self.selected_id = ""
            self.list_status = "尚未載入病人清單"
        self.job = None

    def _view(self, bundle: PatientBundle) -> dict:
        self._trend_rows.clear()
        if self._presenter:
            return self._presenter(bundle)
        from wardlens.services.rounding import build_rounding_view

        view = build_rounding_view(bundle, include_content=False)
        brief=clinical_brief(bundle)
        view["clinical"]=brief
        view["ef_quotes"]=continuity.ef_quotes(bundle)
        view["medications"]=brief["medications"]
        view["warnings"].extend(brief["warnings"])
        for group in ("vitals", "trends"):
            compact = []
            for row in view[group]:
                key = f"trend-{len(self._trend_rows) + 1}"
                self._trend_rows[key] = dict(row, id=key)
                compact.append(dict(row, id=key, deferred=True, all_values=[],
                                    unknown_count=len(row["unknown_values"]),
                                    unknown_values=row["unknown_values"][:5]))
            view[group] = compact
        return view

    def _fetch_progress(self, message: str) -> None:
        with self._lock:
            if not self._closed and self.busy and self.job and self.job["kind"] == "load":
                self.status = getattr(self,"_batch_prefix","")+message

    def _redact_inputs(self, data: str, question: str, bundle: PatientBundle | None = None) -> dict:
        bundle = bundle or self.current_bundle
        anchor = (bundle.fetched_at if bundle else datetime.now(UTC)).astimezone(EMR_TIMEZONE)
        results = [self.ai.guard.deidentifier.deidentify(text, patient=self.current_patient,
                                                       anchor_time=anchor) for text in (data, question)]
        return {"data": results[0].text, "question": results[1].text, "date_anchor": anchor.date().isoformat(),
                "privacy": {"automatic": True,
                            "replacement_count": sum(len(r.replacements) for r in results),
                            "residual_count": sum(len(r.residual_risks) for r in results)}}

    def _reset_conversation(self):
        self._last_rounds_snapshot=None
        self._extra_in_draft=False
        self._turns={"rounding": [],"emergency": []}
        self._extra=[]
        self._last_extra=""

    def _fill(self, bundle: PatientBundle) -> None:
        self._reset_conversation()
        self.overview = self._view(bundle)
        self._location_unverified = False
        header_removals = sum(len(clean_clinical_headers(text)[1]) for record in bundle.records
                              for text in (record.title, record.content))
        for name, draft in self.drafts.items():
            context = self.ai.builder.editor_context(filtered_bundle(bundle,collapse_saline=name=="rounding"))
            question = draft["question"]
            if draft.get("date_anchor"):
                previous = datetime.fromisoformat(draft["date_anchor"]).date()
                shift = (previous - bundle.fetched_at.astimezone(EMR_TIMEZONE).date()).days
                if shift:
                    def rebase(match, shift=shift):
                        day = int(match[1]) + shift
                        return f"D{day:+d}" if day else "D0"
                    question = re.sub(r"(?<![\w])D([+-]\d+|0)(?![\w])", rebase, question)
            draft.update(self._redact_inputs(context, question, bundle))
            draft["privacy"]["replacement_count"] += header_removals
            draft["revision"] += 1
            self.answers[name] = _empty_answer()
        self._invalidate()

    def _require_epoch(self, body: dict) -> None:
        if _integer(body, "epoch") != self.epoch:
            raise UserError("病人或資料已變更，請使用目前畫面重新操作。", 409)

    def _workspace(self, body: dict, *, exact_revision: bool = True) -> str:
        self._require_epoch(body)
        name = body.get("workspace")
        if name not in self.drafts:
            raise UserError("未知工作區。")
        if exact_revision and _integer(body, "revision") != self.drafts[name]["revision"]:
            raise UserError("輸入已變更，請重新檢查送出資料。", 409)
        return name

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(exc, (UserError, EMRError, OpenRouterError, SecretStoreError, DeveloperConfigError, DataLeakRisk)):
            return str(exc)
        return "操作未完成（WL-WEB-OP）；請重試或使用桌面備援。"

    def _retire_snapshot(self, key, reason):
        # Preserve clinician edits, but retire evidence and approvals dependent on this stay.
        self._sheets.pop(key, None)
        self._batch_status.pop(key, None)
        if person := self.patients.get(key):
            self.bundles.pop(person.local_key, None)
        for task in self.shift.jobs.values():
            if task.patient_id == key and task.status in {"complete", "partial"}:
                task.bundle = None
                task.status = "blocked"
                task.summary = {"reason": reason, "warnings": [HINTS[reason]]}
        if key == self.selected_id:
            self._reset_conversation()
            self._location_unverified = True
            self._invalidate()
            self.overview = None
            self._trend_rows.clear()
            self.answers = {name: _empty_answer() for name in self.drafts}

    def _job(self, kind: str, work, apply=None, *, workspace: str | None = None) -> dict:
        if self.busy or (self.shift.working and kind!="generate"):
            raise UserError("工作進行中，請完成或停止後再操作。", 409)
        job_id = secrets.token_urlsafe(16)
        epoch = self.epoch
        self.job = {"id": job_id, "kind": kind, "status": "running", "result": None, "error": ""}
        self.busy = True
        cancellation = self._ai_cancel if kind=="generate" else self._cancel
        cancellation.clear()
        self.status = "正在處理…"

        def worker() -> None:
            try:
                with self._lock:
                    if self._closed or self.epoch != epoch:
                        return
                    if cancellation.is_set():
                        self.job["status"] = "cancelled"
                        if workspace:
                            self.answers[workspace]["status"] = "cancelled"
                        return
                result = work()
                with self._lock:
                    if self._closed or self.epoch != epoch:
                        return
                    if apply:
                        result = apply(result)
                    self.job.update(status="cancelled" if cancellation.is_set() else "complete", result=result)
                    self.status = "已停止" if cancellation.is_set() else "完成"
            except Exception as exc:
                with self._lock:
                    if not self._closed and self.epoch == epoch:
                        message = ("資料載入已停止；未完成的來源不能視為沒有資料。" if kind == "load"
                                   else "生成已停止；以上內容不完整。") if cancellation.is_set() else self._safe_error(exc)
                        if kind in {"load","search"}:
                            failure=reason_for(exc)
                            self.trace.add(kind, failure)
                            if kind=="search":
                                self.list_status="查詢中斷 ["+failure+"] "+HINTS[failure]
                            elif failure in _UNVERIFIED:
                                self._retire_snapshot(self.selected_id, failure)
                                self.epoch += 1
                                message = f"[{failure}] {HINTS[failure]}"
                            elif failure in {"timeout","network","structure","identity"}:
                                message=f"[{failure}] {HINTS[failure]}"
                        if kind in {"load","search","personal_build"}:
                            code=kind+"_failure"
                            self._field_events[code]=self._field_events.get(code,0)+1
                        self.job.update(status="cancelled" if cancellation.is_set() else "failed", error=message)
                        self.status = message
                        if workspace:
                            self.answers[workspace].update(status="cancelled" if cancellation.is_set() else "incomplete", error=message)
            finally:
                with self._lock:
                    self.busy = False
                    if kind == "load":
                        self._batch_prefix=""
                        for k,status in self._batch_status.items():
                            if status=="讀取中":
                                self._batch_status[k]="未完成"
                        self.shift.start_pending()
                    if self._closed:
                        try:
                            self.adapter.logout()
                        except Exception:
                            pass

        threading.Thread(target=worker, daemon=True, name="wardlens-local-job").start()
        return {"started": True, "job_id": job_id}

    def action(self, name: str, body: dict) -> dict:
        with self._lock:
            if self._closed:
                raise UserError("WardLens 已結束。", 409)
            if not isinstance(body, dict):
                raise UserError("請使用 JSON object。")
            if name == "close":
                self.close()
                return {}
            if name == "unlock":
                pin = _text(body,"pin",12)
                if not self._pin or not secrets.compare_digest(pin.encode(), self._pin.encode()):
                    self._attempts += 1
                    if self._attempts >= 5:
                        self.close()
                        raise UserError("已清除本班，請重新開啟程式。",403)
                    raise UserError("本班 PIN 不符，連續五次錯誤會清除本班。",403)
                self._attempts=0
                self._locked=False
                self._activity=time.monotonic()
                return {}
            if self._is_locked():
                raise UserError("本班已鎖定。",403)
            self._activity=time.monotonic()
            if name=="activity":
                return {}
            if name=="lock":
                self.lock_screen()
                return {}
            if self.shift.working and name in {"batch","supplement","login","logout","search","load","shift_preferences","shift_purge","oauth","key_save","connection","models","browser_probe","browser_prepare"}:
                raise UserError("請先完成或取消本班讀取，再更換名單或載入完整資料。",409)
            if name == "cancel":
                if self.busy and self.job and self.job["kind"] in {"generate", "load"}:
                    if self.job["kind"] == "generate":
                        self._ai_cancel.set()
                        self.ai.client.cancel()
                    else:
                        self._cancel.set()
                    self.status = "正在停止；已送出的請求結束後不再繼續…"
                return {}
            read_during_generation = name in {"source_detail", "source_search", "trend_detail"} and self.job and self.job["kind"] == "generate"
            shift_operation = (name in {"shift_enqueue","shift_cancel","shift_todo","shift_done","shift_report"}
                               and self.job and self.job["kind"] in {"load","generate"})
            if self.busy and not read_during_generation and not shift_operation:
                raise UserError("工作進行中，請等待完成或先停止目前工作。", 409)
            handler = getattr(self, "_action_" + name, None)
            if handler is None or not re.fullmatch(r"[a-z_]{1,40}", name):
                raise UserError("未知操作。")
            return handler(body)

    def _action_login(self, body: dict) -> dict:
        demo = _boolean(body, "demo")
        username, password = _text(body, "username", 300), _text(body, "password", 1000)
        pin = _text(body,"pin",12)
        if (pin or not demo) and not re.fullmatch(r"[0-9]{6,12}",pin):
            raise UserError("請設定 6 至 12 位數字作為本班 PIN，僅保留在記憶體。")
        if self._temporary_key and (self.adapter.logged_in or self.shift.operator):
            self._key=""
            self._temporary_key=False
        self.adapter.logout()
        self._clear(patients=True)
        self._probe.clear()
        self._field_events.clear()
        self.trace.clear()
        self._saved_annotations.clear()
        self._pin = pin
        self._attempts = 0
        self.shift.operator = username.strip() if not demo else ""
        self.shift.cache = None
        if self.settings.shift_cache and not demo:
            from wardlens.services.shift_cache import ShiftCache
            self.shift.cache=ShiftCache(enabled=True)
        self.settings.demo_mode = demo
        self._save()
        self.adapter = self._adapter_factory(demo)
        if isinstance(self.adapter,VGHReadOnlyAdapter):
            self.adapter.trace = self.trace
        adapter = self.adapter
        return self._job("login", lambda: adapter.login(username, password), lambda _: {})

    def _action_logout(self, body: dict) -> dict:
        self.adapter.logout()
        self._clear(patients=True)
        self.shift.operator = self._pin = ""
        self.shift.cache = None
        self._probe.clear()
        self._field_events.clear()
        self.trace.clear()
        self._saved_annotations.clear()
        if self._temporary_key:
            self._key=""
            self._temporary_key=False
        self.status = "已登出並清除記憶體資料"
        return {}

    def _action_search(self, body: dict) -> dict:
        if not self.adapter.logged_in:
            raise UserError("請先登入；Demo 可直接登入。")
        doctor, ward = _text(body, "doctor_id", 200), _text(body, "ward", 200)
        histnos = [s for s in re.split(r"[\s,，;；]+", _text(body, "histnos", 3000)) if s]
        mine = body.get("mine") is True
        doctor, ward = doctor.strip(), ward.strip()
        if body.get("lookup_selected") is True:
            self._require_epoch(body)
            selected = self.current_patient
            if (
                mine or doctor or ward or histnos or not selected
                or not self._location_unverified
                or not re.fullmatch(r"[0-9]{5,12}", selected.histno)
            ):
                raise UserError("目前無法使用此病歷號單查，請重新選取病人。", 409)
            # Start a fresh roster query. Never auto-select, load, or carry
            # forward the previous bed, bundle, or encounter after a conflict.
            histnos = [selected.histno]
        if mine and (doctor or ward or histnos):
            raise UserError("「我的病人」不接受其他查詢條件。")
        mode = (
            "mine"
            if mine
            else "chart"
            if histnos
            else "doctor"
            if doctor
            else "ward"
            if ward
            else "demo"
        )
        if not self.settings.demo_mode and not (mine or doctor or ward or histnos):
            raise UserError("請輸入醫師燈號、病房或指定病歷號。")
        for key, entry in self._annotations.items():
            person = self.patients[key]
            if person.case_no and person.histno and person.ward and person.bed:
                self._saved_annotations[self._annotation_key(person)] = entry
        self._clear(patients=True)

        def apply(result):
            self._probe[mode] = {"count": len(result.patients), "complete": bool(result.complete)}
            role = body.get("role")
            if role in ("resident", "attending") and doctor and not histnos:
                self._probe[role] = {
                    "count": len(result.patients),
                    "complete": bool(result.complete),
                }
            self.patients = {f"patient-{i}": p for i, p in enumerate(result.patients, 1)}
            for k, person in self.patients.items():
                ident = self._annotation_key(person)
                if ident in self._saved_annotations:
                    self._annotations[k] = self._saved_annotations[ident]
            count = f"{len(result.patients)} 人｜" if result.patients or result.complete else ""
            self.list_status = count + ("清單完整" if result.complete else "清單不完整")
            if body.get("lookup_selected") is True and result.patients:
                self.list_status += "｜已改用病歷號單查，請對照原系統確認身分、床位和本次住院後再選取。"
            if result.warnings:
                distinct = list(dict.fromkeys(w.rstrip("。；") for w in result.warnings))
                self.list_status += "｜" + "；".join(distinct[:3]) + "。"
            return {}

        self._probe.pop(mode, None)
        self.trace.add(mode, "begin")

        def search():
            if mine and not self.settings.demo_mode:
                return self.adapter.search_my_patients()
            kwargs = {"doctor_id": doctor, "ward": ward, "histnos": histnos or None}
            if doctor and isinstance(self.adapter, VGHReadOnlyAdapter):
                kwargs["exact_doctor"] = True
            return self.adapter.search_patients(**kwargs)
        return self._job("search",search,apply)

    @staticmethod
    def _annotation_key(person):
        return person.histno,person.case_no,person.ward,person.bed

    def _action_annotate(self,body):
        self._require_epoch(body)
        key = _text(body,"patient_id",100)
        if not key or key != self.selected_id or key not in self.patients:
            raise UserError("請重新選取病人。",409)
        entry = self._annotations.setdefault(key,{})
        if "pinned" in body:
            entry["pinned"]=_boolean(body,"pinned")
        if "note" in body:
            entry["note"]=_text(body,"note",12000).strip()
        return {}

    def _action_select(self, body: dict) -> dict:
        self._require_epoch(body)
        key = _text(body, "patient_id", 100)
        if key not in self.patients:
            raise UserError("請從目前清單選取病人。")
        self._clear()
        self.selected_id = key
        if self.current_bundle:
            self._fill(self.current_bundle)
        return {}

    def _read_chart(self, patient, year=None):
        read = getattr(self.adapter, "fetch_rounds", self.adapter.fetch_patient_bundle)
        return read(patient, history_year=year) if year else read(patient)

    def _selection(self, body):
        self._require_epoch(body)
        ids = body.get("patient_ids")
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(k, str) or k not in self.patients for k in ids)
            or len({self.patients[k].histno for k in ids}) != len(ids)
        ):
            raise UserError("請勾選清單中的病人，避免重複病歷。")
        return ids

    def _action_batch(self, body):
        ids = self._selection(body)
        if not self.adapter.logged_in:
            raise UserError("請先登入。")
        months = _integer(body, "months")
        if months not in {1, 3, 6, 12, 24}:
            raise UserError("請選取回溯期間。")
        targets = []
        for k in ids:
            person = self.patients[k]
            old = self.bundles.get(person.local_key)
            if not old or old.coverage.get("shift") or old.coverage.get("cancelled"):
                targets.append((k, person))
        if not targets:
            raise UserError("所選資料已在本機。要更新請從個人頁重新載入。")
        epoch = self.epoch
        self._batch_prefix = ""

        def work():
            done = 0
            for index, (key, p) in enumerate(targets, 1):
                with self._lock:
                    if self._closed or epoch != self.epoch or self._cancel.is_set():
                        break
                    self._batch_status[key] = "讀取中"
                    self._batch_prefix = f"依序讀取 {index} / {len(targets)} · "
                    self.status = self._batch_prefix
                try:
                    if hasattr(self.adapter, "fetch_rounds"):
                        bundle = self.adapter.fetch_rounds(p, months=months)
                    else:
                        bundle = self._read_chart(p)
                    got = bundle.patient
                    if (
                        got.histno != p.histno
                        or not got.case_no
                        or (p.case_no and got.case_no != p.case_no)
                        or (p.name and got.name and p.name != got.name)
                    ):
                        raise ContextError("identity")
                    with self._lock:
                        if self._closed or epoch != self.epoch:
                            break
                        if self._cancel.is_set() or bundle.coverage.get("cancelled"):
                            self._batch_status[key] = "已停止"
                            break
                        self._sheets.pop(key, None)
                        self.patients[key] = got
                        self.bundles[got.local_key] = bundle
                        self._batch_status[key] = "已讀取" if bundle.records else "未取得明細"
                        if (
                            bundle.coverage.get("report_details_complete") is False
                            or bundle.coverage.get("lab_categories_complete") is False
                        ):
                            self._batch_status[key] = "部分讀取"
                        for task in self.shift.jobs.values():
                            if task.patient_id == key and not task.patient.case_no:
                                task.patient = got
                        if key == self.selected_id:
                            self._fill(bundle)
                        done += 1
                except (EMRError, TimeoutError) as exc:
                    with self._lock:
                        if self._closed or epoch != self.epoch:
                            break
                        reason = reason_for(exc)
                        if reason in _UNVERIFIED:
                            self._retire_snapshot(key, reason)
                        self._batch_status[key] = "停止 · " + reason
                        self.trace.add("load", reason)
                    if reason in {"login", "network", "timeout", "limit", "cancelled"}:
                        break
            return {
                "text": f"已讀取 {done} / {len(targets)} 人，已在本機的資料未重抓。請逐人核對缺漏。"
            }

        return self._job("load", work)

    def _action_supplement(self, body):
        self._require_epoch(body)
        base = self.current_bundle
        if not base or not base.patient.case_no or not self.adapter.logged_in:
            raise UserError("請先載入已核對住院序號的病人。")
        topic = _text(body, "topic", 24)
        months = _integer(body, "months")
        year = body.get("history_year")
        if topic not in {
            "ct",
            "echo",
            "opd",
            "medication",
            "admission",
            "progress",
            "reports",
            "labs",
            "annual",
        } or months not in (1, 3, 6, 12, 24, 36, 60):
            raise UserError("請選擇補抓項目與期間。")
        if topic == "labs" and months > 24:
            raise UserError("超過兩年的檢驗，請從院內提供的年度逐年補抓。")
        if topic == "annual":
            if type(year) is not int or year not in base.coverage.get("available_lab_years", []):
                raise UserError("請選取本次院內頁面提供的檢驗年度。")
        elif year is not None:
            raise UserError("年度設定不符。")

        def work():
            if isinstance(self.adapter, DemoEMRAdapter):
                return continuity.demo_history(base.patient, topic)
            return self.adapter.fetch_rounds(
                base.patient,
                topic=topic,
                months=months,
                history_year=year,
                existing=tuple(base.records),
            )

        def apply(extra):
            if self._cancel.is_set() or extra.coverage.get("cancelled"):
                return {}
            try:
                merged, added = continuity.merge_records(base, extra)
            except ValueError as exc:
                raise ContextError("identity") from exc
            self.patients[self.selected_id] = merged.patient
            self.bundles[merged.patient.local_key] = merged
            self.overview = self._view(merged)
            self._invalidate()
            self.epoch += 1
            self._sheets.pop(self.selected_id, None)
            self._extra_in_draft = False
            self._extra.extend(added)
            self._last_extra = continuity.history_excerpt(self._extra)
            self.trace.add("load", "ok", read=len(added), warnings=len(extra.warnings), has_case=1)
            message = f"新增 {len(added)} 份來源（含索引）。原有資料與時間保留。"
            if self._last_extra:
                message += "可按「帶入補抓資料」或「接著問」。"
            if extra.warnings or not added:
                message += "部分來源可能缺漏，請核對原文。"
            return {"text": message}

        return self._job("load", work, apply)

    def _action_followup(self, body):
        name = self._workspace(body)
        mode = body.get("mode")
        turns = self._turns[name]
        draft = self.drafts[name]
        if mode == "reset":
            turns.clear()
            data = (
                self.ai.builder.editor_context(
                    filtered_bundle(self.current_bundle, collapse_saline=name == "rounding")
                )
                if self.current_bundle
                else ""
            )
        elif mode == "next" and turns:
            data = continuity.followup_text(turns, self._last_extra if name == "rounding" else "")
        elif mode == "extra" and self._last_extra and name == "rounding":
            data = self._last_extra
        else:
            raise UserError("目前沒有可接續的問答或補充明細。")
        if name == "rounding":
            self._extra_in_draft = bool(self._last_extra)
        draft.update(self._redact_inputs(data, draft["question"] if mode == "extra" else ""))
        if name == "emergency":
            # Continuing explicitly uses the visible prior-turn excerpts.
            draft["event_only"] = False
            if mode == "reset":
                draft["emergency_mode"] = "brief"
        if name == "rounding" and mode != "reset":
            draft["workflow"] = "qa"
        draft["revision"] += 1
        self.answers[name] = _empty_answer()
        self._invalidate(name)
        return {}

    def _action_sheet_save(self, body):
        self._require_epoch(body)
        if (
            not self.current_bundle
            or self._last_rounds_snapshot is not self.current_bundle
            or not self.current_patient.case_no
            or self.answers["rounding"]["status"] != "complete"
            or body.get("patient_id") != self.selected_id
            or body.get("confirm") is not True
        ):
            raise UserError("請先完成並核對此病人的查房回答。")
        text=_text(body,"text",2400).strip()
        if not text:
            raise UserError("查房摘要不可空白。")
        self._sheets[self.selected_id]=(self.current_bundle,text)
        return {}


    def _action_load(self, body: dict) -> dict:
        self._require_epoch(body)
        if not self.current_patient or not self.adapter.logged_in:
            raise UserError("請先登入並選取病人。")
        months = _integer(body, "months")
        if months not in {1, 3, 6, 12, 24}:
            raise UserError("回溯月份請選 1、3、6、12 或 24。")
        year = body.get("history_year")
        if year is not None and (type(year) is not int or not self.current_bundle or
                year not in self.current_bundle.coverage.get("available_lab_years", [])):
            raise UserError("請選取本次院內頁面提供的年度。")
        self.settings.lab_lookback_months = months
        self._save()
        patient = self.current_patient

        self.trace.add("load","begin",has_case=int(bool(patient.case_no)))
        def apply(bundle):
            self.trace.add("load","cancelled" if bundle.coverage.get("cancelled") else "ok",read=len(bundle.records),warnings=len(bundle.warnings),has_case=int(bool(bundle.patient.case_no)))
            if not bundle.records and bundle.coverage.get("cancelled"):
                return {"partial": True}
            if bundle.patient.histno != patient.histno or (patient.case_no and bundle.patient.case_no != patient.case_no):
                raise UserError("本次住院已變更，請重新查詢。")
            for task in self.shift.jobs.values():
                if task.patient_id==self.selected_id and not task.patient.case_no:
                    task.patient=bundle.patient
            self._sheets.pop(self.selected_id,None)
            self._batch_status.pop(self.selected_id,None)
            self.patients[self.selected_id]=bundle.patient
            self.bundles[bundle.patient.local_key] = bundle
            self._fill(bundle)
            # Reused source IDs refer to a new snapshot even for the same patient.
            self.epoch += 1
            return {"partial": bool(bundle.coverage.get("cancelled"))}

        return self._job("load", lambda: self._read_chart(patient,year), apply)

    def _action_draft(self, body: dict) -> dict:
        name = self._workspace(body, exact_revision=False)
        revision = _integer(body, "revision")
        old = self.drafts[name]
        candidate = {"data": _text(body, "data"), "question": _text(body, "question", 20000),
                     "workflow": _text(body, "workflow", 30), "profile": _text(body, "profile", 60),
                     "revision": revision}
        candidate["emergency_mode"] = _text(body, "emergency_mode", 12, default="brief")
        candidate["event_only"] = _boolean(body, "event_only") if "event_only" in body else False
        if candidate["emergency_mode"] not in EMERGENCY_MODES or (
            name != "emergency" and (candidate["event_only"] or candidate["emergency_mode"] != "brief")
        ):
            raise UserError("急症格式或資料範圍不符。")
        if candidate["profile"] not in DEFAULT_PROFILES or candidate["workflow"] not in (
            {"emergency"} if name == "emergency" else {"rounding", "admission", "qa"}):
            raise UserError("模型路由或工作類型不符。")
        previous = {key: old[key] for key in candidate}
        if revision < old["revision"] or (revision == old["revision"] and candidate != previous):
            raise UserError("較新的輸入已儲存，請重新確認目前畫面。", 409)
        if candidate != previous:
            candidate["privacy"] = {"automatic": False, "replacement_count": 0, "residual_count": 0}
            candidate["date_anchor"] = old.get("date_anchor", "")
            self.drafts[name] = candidate
            self._invalidate(name)
            self.answers[name] = _empty_answer()
        return {"revision": revision}

    def _action_deidentify(self, body: dict) -> dict:
        name = self._workspace(body)
        draft = self.drafts[name]
        draft.update(self._redact_inputs(draft["data"], draft["question"]))
        draft["revision"] += 1
        self._invalidate(name)
        self.answers[name] = _empty_answer()
        return {"revision": draft["revision"], "privacy": draft["privacy"]}

    def _action_source_detail(self, body: dict) -> dict:
        self._require_epoch(body)
        source_id = _text(body, "source_id", 40)
        if self.current_bundle:
            from wardlens.services.rounding import source_view

            for key, record in self.current_bundle.source_map():
                if key == source_id:
                    return {"source": source_view(key, record)}
        raise UserError("目前病人沒有這份來源，請重新選取。", 404)

    def _action_trend_detail(self, body: dict) -> dict:
        self._require_epoch(body)
        row = self._trend_rows.get(_text(body, "trend_id", 40))
        if row is None:
            raise UserError("目前資料沒有這個檢驗趨勢，請重新選取。", 404)
        return {"trend": row}

    def _action_source_search(self, body: dict) -> dict:
        self._require_epoch(body)
        query = _text(body, "query", 200).strip().casefold()
        if len(query) < 2:
            raise UserError("請輸入至少 2 個字的搜尋詞。")
        matches = []
        if self.current_bundle:
            for key, record in self.current_bundle.source_map():
                cleaned, _ = clean_clinical_headers(record.content)
                title, _ = clean_clinical_headers(record.title)
                position = cleaned.casefold().find(query)
                if position >= 0 or query in title.casefold():
                    start = max(0, position - 50)
                    matches.append({"id": key, "snippet": cleaned[start:start + 220]})
        return {"matches": matches, "total": len(matches)}

    def _prepare(self, name: str, envelope: PromptEnvelope) -> dict:
        draft = self.drafts[name]
        stamp = self.current_bundle.fetched_at if self.current_bundle and not draft["event_only"] else None
        self._invalidate(name)
        try:
            prepared = self.ai.prepare_reviewed(envelope.canonical(), workflow=draft["workflow"],
                                                patient=self.current_patient, source_fetched_at=stamp)
        except PreviewBlocked as exc:
            parsed = PromptEnvelope.parse(exc.result.text)
            result = exc.result
            review_id = secrets.token_urlsafe(24)
            self.blocked[name] = {"epoch": self.epoch, "revision": draft["revision"], "result":result, "id":review_id}
            reviewable = can_review(result.residual_risks)
            candidates = [{"before":result.text[max(0,r.start-22):r.start],
                           "value":result.text[r.start:r.end],"after":result.text[r.end:r.end+22]}
                          for r in result.residual_risks] if reviewable else []
            return {"blocked": True, "system": parsed.system, "user": parsed.user,
                    "review_id":review_id,"candidates":candidates,
                    "risks": sorted({r.kind for r in exc.result.residual_risks}), "error": str(exc),
                    "deidentification": {"checked": True, "replacement_count": len(exc.result.replacements),
                                         "residual_count": len(exc.result.residual_risks)}}
        return self._store_preview(name, prepared)

    def _store_preview(self, name, prepared):
        draft = self.drafts[name]
        profile = self.settings.profile(draft["profile"])
        preview_id = secrets.token_urlsafe(24)
        self.previews[name] = {"id": preview_id, "prepared": prepared, "epoch": self.epoch,
                               "revision": draft["revision"], "profile": profile}
        parsed = prepared.envelope()
        return {"blocked": False, "preview_id": preview_id, "sha256": prepared.preview.sha256,
                "clinical": self.ai.builder.clinical_preview(parsed), "system": parsed.system,
                "user": parsed.user, "model": profile.model, "snapshot_age_minutes": self._age(prepared),
                "slow": name == "emergency" and profile.key in DEEP_PROFILES,
                "require_zdr": self.settings.require_zdr, "reviewed":len(prepared.preview.reviewed),
                "deidentification": {"checked": True, "replacement_count": prepared.preview.replacement_count,
                                     "residual_count": 0}}

    def _action_prepare(self, body: dict) -> dict:
        if self._location_unverified:
            raise UserError("床位尚未核對，請先重新查詢並確認本次住院。", 409)
        name = self._workspace(body)
        draft = self.drafts[name]
        try:
            envelope = self.ai.builder.build(draft["workflow"], bundle=self.current_bundle,
                context_text="" if draft["event_only"] else draft["data"], question=draft["question"],
                emergency_text=draft["question"], emergency_mode=draft["emergency_mode"])
        except ValueError as exc:
            raise UserError("請先填寫問題或目前病況。") from exc
        return self._prepare(name, envelope)

    def _action_repair(self, body: dict) -> dict:
        name = self._workspace(body)
        expected = self.blocked.get(name)
        if not expected or expected["epoch"] != self.epoch or expected["revision"] != self.drafts[name]["revision"]:
            raise UserError("修正草稿已失效，請重新建立預覽。", 409)
        return self._prepare(name, PromptEnvelope(_text(body, "system", 100000), _text(body, "user", 700000)))

    def _action_review_values(self, body: dict) -> dict:
        name = self._workspace(body)
        saved = self.blocked.get(name)
        if (not saved or saved["epoch"] != self.epoch or saved["revision"] != self.drafts[name]["revision"]
            or saved["id"] != _text(body, "review_id", 100)):
            raise UserError("這份檢查已失效，請重新預覽。",409)
        result = saved["result"]
        envelope = PromptEnvelope.parse(result.text)
        if (_text(body,"system",100000) != envelope.system or _text(body,"user",700000) != envelope.user):
            raise UserError("已編輯內容，請按重新檢查。",409)
        risks = result.residual_risks
        if body.get("mask") is True:
            masked = self.ai.guard.deidentifier.mask_findings(result.text, risks)
            return self._prepare(name,PromptEnvelope.parse(masked))
        checks = body.get("checks")
        if (not can_review(risks) or not isinstance(checks,list) or len(checks)!=len(risks)
            or any(value is not True for value in checks)):
            raise UserError("請逐一核對數值。識別欄位必須先遮罩。",403)
        preview = ApprovedPreview(result.text,result.output_sha256,len(result.replacements),risks)
        self.ai.guard.verify(preview,envelope.canonical(),self.current_patient)
        self._invalidate(name)
        return self._store_preview(name,PreparedRequest(preview,self.drafts[name]["workflow"],
            self.current_bundle.fetched_at if self.current_bundle and not self.drafts[name]["event_only"] else None))

    def _checked_preview(self, body: dict) -> tuple[str, dict]:
        name = self._workspace(body)
        saved = self.previews.get(name)
        if not saved or not secrets.compare_digest(saved["id"], _text(body, "preview_id", 100)):
            raise UserError("請重新檢查送出資料；預覽已失效或已使用。", 409)
        prepared = saved["prepared"]
        if not secrets.compare_digest(prepared.preview.sha256, _text(body, "sha256", 100)):
            raise UserError("預覽內容不符，請重新檢查。", 409)
        if saved["epoch"] != self.epoch or saved["revision"] != self.drafts[name]["revision"]:
            raise UserError("病人或輸入已變更，請重新預覽。", 409)
        if body.get("confirm") is not True:
            raise UserError("請先閱讀去識別預覽，再確認本次操作。", 403)
        self.ai.guard.verify(prepared.preview, prepared.envelope().canonical(), self.current_patient)
        return name, saved

    def _action_generate(self, body: dict) -> dict:
        name, saved = self._checked_preview(body)
        if not self.settings.external_ai_enabled or not self.settings.privacy_acknowledged:
            raise UserError("請先在設定啟用外部 AI 並確認院內資料使用權限。", 403)
        if not self._key:
            raise UserError("請先連接 OpenRouter 或貼上 API key。")
        prepared, profile = saved["prepared"], saved["profile"]
        if profile != self.settings.profile(self.drafts[name]["profile"]):
            raise UserError("模型設定已改變，請重新預覽。", 409)
        age = self._age(prepared)
        if age is not None and age >= 15 and body.get("confirm_stale") is not True:
            raise UserError("資料超過 15 分鐘，請重新載入或明確確認使用舊快照。", 403)
        if name == "emergency" and profile.key in DEEP_PROFILES and body.get("confirm_slow") is not True:
            raise UserError("急症慢速複核須確認已先處置／叫支援。", 403)
        require_zdr = self.settings.require_zdr
        if not require_zdr and body.get("confirm_zdr_off") is not True:
            raise UserError("ZDR 已關閉，請明確確認本次外部傳送。", 403)
        self.previews.pop(name)  # One explicit send can never create two billed requests.
        self.answers[name] = {"text": "", "status": "running", "model": profile.model, "error": ""}
        key = self._key
        epoch = self.epoch

        def work():
            if self._closed or self._ai_cancel.is_set():
                return {}
            stream = self.ai.stream(key, prepared, profile, require_zdr=require_zdr, cancel_event=self._ai_cancel)
            try:
                for event in stream:
                    with self._lock:
                        if self._closed or self._ai_cancel.is_set() or self.epoch != epoch:
                            break
                        if event.delta:
                            self.answers[name]["text"] += event.delta
            finally:
                stream.close()
            with self._lock:
                if not self._closed and self.epoch == epoch:
                    self.answers[name]["status"] = "cancelled" if self._ai_cancel.is_set() else "complete"
                    if self.answers[name]["status"]=="complete" and self.answers[name]["text"].strip():
                        continuity.remember(self._turns[name],prepared,self.answers[name]["text"])
                        if name=="rounding":
                            self._last_rounds_snapshot=self.current_bundle
                        if name=="rounding" and self._extra_in_draft:
                            self._extra_in_draft=False
                            self._last_extra=""
                            self._extra=[]
            return {}

        return self._job("generate", work, workspace=name)

    def _action_copy_prompt(self, body: dict) -> dict:
        _, saved = self._checked_preview(body)
        self.ai.record_copy(saved["prepared"])
        return {"text": saved["prepared"].preview.text}

    def _action_settings(self, body: dict) -> dict:
        keys = ("external_ai_enabled", "privacy_acknowledged", "require_zdr", "developer_mode")
        values = {k: _boolean(body, k) for k in keys}
        for key, value in values.items():
            setattr(self.settings, key, value)
        self._save()
        self._invalidate()
        return {}

    def _action_personal_get(self, body: dict) -> dict:
        if not self._personal:
            raise UserError("未找到有效的個人金鑰，請重新製作個人版。")
        return {"sealed": self._personal}

    def _action_personal_build(self, body: dict) -> dict:
        sealed = _text(body, "sealed", 768)
        if body.get("confirm") is not True:
            raise UserError("請確認製作個人版。")
        try:
            personal.validate(sealed)
        except ValueError:
            raise UserError("需要有效的加密金鑰。") from None
        if self.shift.working:
            raise UserError("請等選床讀取完成，再建立個人版。")
        self._private_zip = None

        def build():
            try:
                data = personal.private_zip(sealed)
            except FileNotFoundError:
                raise UserError("ZIP-01 缺少官方清單或程式檔。請將新版 Portable ZIP 全部解壓至新資料夾。") from None
            except (ValueError, TypeError):
                raise UserError("ZIP-02 原始檔案或清單已變更，請重新解壓官方 Portable ZIP。") from None
            except Exception:
                raise UserError("ZIP-03 無法讀取封裝檔，請確認完整解壓及資料夾讀取權限。") from None
            try:
                filename = personal.save_private(data)
                result = f"已建立 {filename}，位置在 WardLens.exe 旁。也可以按下方按鈕另存到下載資料夾。"
            except OSError:
                result = "已完成打包。程式資料夾無法寫入，請按下方按鈕下載。"
            return data, result

        def apply(result):
            self._private_zip, message = result
            return {"text":message}

        return self._job("personal_build", build, apply)

    def _action_personal_download(self, body: dict) -> dict:
        if not self._private_zip or body.get("confirm") is not True:
            raise UserError("請重新製作個人版 ZIP。")
        return {"archive": self._private_zip}

    def _save_key(self, key: str, temporary: bool=False) -> dict:
        temporary = temporary or self._personal is not None
        value = key.strip()
        self.ai.client.verify_key(value)
        with self._lock:
            if self._closed:
                return {}
            if not temporary:
                self.secret_store.set("openrouter_api_key", value)
            self._temporary_key=temporary
            self._key = value
        if temporary:
            return {"text":"OpenRouter 已連接，僅保留於本班記憶體。"}
        return {"text": "OpenRouter 已連接；key 已存入 Windows Credential Manager。"}

    def _action_key_save(self, body: dict) -> dict:
        key = _text(body, "key", 5000).strip()
        if not key.startswith("sk-or-") or len(key) < 30:
            raise UserError("這段內容不像 OpenRouter API key。")
        return self._job("key_save", lambda: self._save_key(key,body.get("temporary") is True))

    def _action_key_delete(self, body: dict) -> dict:
        if not self._temporary_key and self._personal is None:
            self.secret_store.delete("openrouter_api_key")
        self._temporary_key = False
        self._key = ""
        self._invalidate()
        return {}

    def _action_oauth(self, body: dict) -> dict:
        return self._job("oauth", lambda: self._save_key(self.oauth.connect(),body.get("temporary") is True))

    def _action_connection(self, body: dict) -> dict:
        if not self._key:
            raise UserError("請先連接 OpenRouter。")
        return self._job("connection", lambda: {"text": self.ai.client.check_connection(
            self._key, [self.settings.profile(k) for k in DEFAULT_PROFILES], require_zdr=self.settings.require_zdr)})

    def _developer(self) -> None:
        if not self.settings.developer_mode:
            raise UserError("請先啟用開發者模式。", 403)

    def _action_developer_get(self, body: dict) -> dict:
        self._developer()
        return {"config": self.settings.developer_payload(),
                "profiles": [asdict(self.settings.profile(k)) for k in DEFAULT_PROFILES],
                "prompts": {k: self.ai.builder.system_prompt(k) for k in ("rounding", "admission", "qa", "emergency")}}

    def _action_developer_save(self, body: dict) -> dict:
        self._developer()
        candidate = copy.deepcopy(self.settings)
        try:
            candidate.apply_developer_payload(body.get("config"))
        except DeveloperConfigError as exc:
            raise UserError(str(exc)) from exc
        candidate.save(self.settings_path)
        self.settings.custom_profiles = candidate.custom_profiles
        self.settings.custom_models = candidate.custom_models
        self.settings.custom_prompts = candidate.custom_prompts
        self.ai.builder = PromptBuilder(self.settings.custom_prompts)
        self._invalidate()
        return {}

    def _action_models(self, body: dict) -> dict:
        zdr = _boolean(body, "zdr")
        if not zdr:
            self._developer()

        def apply(names):
            if zdr:
                self._zdr_catalog = set(names)
            return {"zdr":zdr,"models":[{"id":name,"name":name} for name in names]}

        return self._job("models", lambda:self.ai.client.available_models(zdr_only=zdr),apply)

    def _action_pick_model(self,body):
        key=_text(body,"profile",50)
        model=_text(body,"model",180)
        if key not in DEFAULT_PROFILES or model not in self._zdr_catalog | {p.model for p in DEFAULT_PROFILES.values()}:
            raise UserError("請先更新 ZDR 目錄並從選單挑選。")
        candidate=copy.deepcopy(self.settings)
        profile=candidate.profile(key)
        try:
            candidate.set_profile_override(key,model=model,reasoning_effort=profile.reasoning_effort,max_tokens=profile.max_tokens)
        except DeveloperConfigError as exc:
            raise UserError(str(exc)) from exc
        candidate.save(self.settings_path)
        self.settings.custom_profiles=candidate.custom_profiles
        self.settings.custom_models=candidate.custom_models
        self._invalidate()
        return {}

    def _action_browser_probe(self, body: dict) -> dict:
        from wardlens.browser_probe import run_browser_probe

        return self._job("browser_probe", run_browser_probe)

    def _action_browser_prepare(self, body: dict) -> dict:
        from wardlens.browser_probe import prepare_driver

        return self._job("browser_prepare", lambda: {"text": "Microsoft 驅動已準備：" + prepare_driver()})

    def _action_export(self, body: dict) -> dict:
        if body.get("confirm") is not True or not self.patients:
            raise UserError("請確認將可識別清單匯出到院方允許的位置。", 403)
        kind = body.get("kind")
        patients = list(self.patients.values())
        if kind in {"docx","txt","ai_docx","ai_txt"}:
            from wardlens.services.export import export_patient_list_docx, rounds_text

            keys=self._selection(body) if "patient_ids" in body else list(self.patients)
            ai=kind.startswith("ai_")
            labels=body.get("labels",{})
            if not isinstance(labels,dict) or any(k not in keys or not isinstance(v,str) or len(v)>24 or not v.isprintable() for k,v in labels.items()):
                raise UserError("列印床號格式不符。")
            patients=[self.patients[k] for k in keys]
            extras={}
            for key,p in zip(keys,patients,strict=True):
                saved=self._sheets.get(key)
                tasks=[t["text"] for job in self.shift.jobs.values()
                       if job.patient_id==key and job.patient.case_no==p.case_no and p.case_no
                       for t in job.todos if not t["done"]]
                extras[p.local_key]={"label":labels.get(key,""),"tasks":tasks,
                    "note":self._annotations.get(key,{}).get("note",""),
                    "ai":saved[1] if ai and saved and saved[0] is self.bundles.get(p.local_key) else ""}
            kind=kind.removeprefix("ai_")
            if kind=="txt":
                text=rounds_text(patients,self.bundles,extras,ai)
                return {"filename":"WardLens_rounds.txt","mime":"text/plain",
                        "data_base64":base64.b64encode(text.encode("utf-8-sig")).decode("ascii")}

            stream = io.BytesIO()
            export_patient_list_docx(patients, self.bundles, stream, extras=extras,ai=ai)
            data = stream.getvalue()
            mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif kind == "csv":
            import csv

            stream = io.StringIO(newline="")
            writer = csv.writer(stream)
            writer.writerow(["Ward", "Bed", "Name", "HistNo", "Age", "Sex", "CaseNo"])
            for p in patients:
                # Prevent spreadsheet formula execution in an explicit local export.
                writer.writerow(["'" + x if x.startswith(("=", "+", "-", "@", "\t", "\r")) else x
                                 for x in (*p.export_location, p.name, p.histno, p.age, p.sex, p.case_no)])
            data = stream.getvalue().encode("utf-8-sig")
            mime = "text/csv;charset=utf-8"
        else:
            raise UserError("匯出格式不支援。")
        return {"filename": f"WardLens_patient_list.{kind}", "mime": mime,
                "data_base64": base64.b64encode(data).decode("ascii")}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.shift.operator = self._pin = ""
            self.shift.cache = None
            self._probe.clear()
            self._field_events.clear()
            self.trace.clear()
            self._saved_annotations.clear()
            self._cancel.set()
            self._ai_cancel.set()
            self._key = ""
            self._clear(patients=True)
            self.status = "已結束"
            try:
                self.ai.client.cancel()
            except Exception:
                pass
            try:
                self.adapter.logout()
            except Exception:
                pass

    def _is_locked(self):
        if self._pin and time.monotonic() - self._activity >= 120:
            self.lock_screen()
        return self._locked

    def lock_screen(self):
        with self._lock:
            if self._pin:
                self._locked = True
                self._invalidate()

    def _action_shift_preferences(self, body):
        ward, doctor, role = (_text(body, k, 30).strip() for k in ("ward", "doctor_id", "role"))
        if role not in ("resident", "attending") or not all(
            re.fullmatch(r"[A-Za-z0-9_-]{0,20}", v) for v in (ward, doctor)
        ):
            raise UserError("請確認病房與燈號格式。")
        from wardlens.services.shift_cache import ShiftCache

        enabled = _boolean(body, "cache")
        cache = ShiftCache(enabled=enabled)
        if enabled and not cache.available:
            raise UserError("此電腦無法啟用 Windows 個人加密暫存。")
        if not enabled and self.settings.shift_cache:
            self._action_shift_purge({})
        self.settings.shift_cache = enabled
        self.settings.default_ward = ward
        self.settings.default_doctor = doctor
        self.settings.default_role = role
        self._save()
        self.shift.cache = cache if enabled and not self.settings.demo_mode else None
        return {}

    def _action_shift_purge(self, body):
        from wardlens.services.shift_cache import ShiftCache

        if not ShiftCache().purge():
            raise UserError("未能清除暫存，請確認 Windows 權限。")
        for job in self.shift.jobs.values():
            if job.history:
                job.summary = {}
                job.status = "cancelled"
        return {}

    def _action_shift_enqueue(self, body):
        self._require_epoch(body)
        return self.shift.enqueue(
            body.get("patient_ids"),
            _boolean(body, "urgent"),
            body.get("refresh") is True,
            body.get("history") is True,
        )

    def _shift_item(self, body):
        job = self.shift.jobs.get(_text(body, "id", 60))
        if not job or self.patients.get(job.patient_id) != job.patient:
            raise UserError("本班名單已更新，請重新選床。", 409)
        return job

    def _action_shift_cancel(self, body):
        job = self._shift_item(body)
        if job.status in {"queued", "running"}:
            job.status = "cancelled"
            if job is self.shift.active:
                self._cancel.set()
        return {}

    def _action_shift_open(self, body):
        job = self._shift_item(body)
        if job.status not in {"complete", "partial"} or not job.bundle:
            raise UserError("請先取得本次住院資料。")
        self._clear()
        self.selected_id = job.patient_id
        self.bundles[job.bundle.patient.local_key] = job.bundle
        self._fill(job.bundle)
        return {}

    def _action_shift_todo(self, body):
        job = self._shift_item(body)
        minutes = _integer(body, "minutes")
        text = _text(body, "text", 150).strip()
        if not text or not 0 <= minutes <= 1440 or len(job.todos) >= 30:
            raise UserError("每張卡最多 30 件，請輸入待辦與 0 至 1440 分鐘。")
        due = datetime.now(EMR_TIMEZONE) + timedelta(minutes=minutes)
        job.todos.append(
            {
                "id": secrets.token_urlsafe(10),
                "text": text,
                "due": due.isoformat() if minutes else "",
                "done": False,
            }
        )
        return {}

    def _action_shift_done(self, body):
        for item in self._shift_item(body).todos:
            if item["id"] == body.get("todo_id"):
                item["done"] = True
                return {}
        raise UserError("待辦已失效。")

    def _action_shift_report(self, body):
        # Closed schema: only counts and flags, never EMR strings, free text or timestamps.
        patients = list(self.patients.values())
        return {
            "report": {
                "version": __version__,
                "demo": self.settings.demo_mode,
                "searches": dict(self._probe),
                "trace": self.trace.snapshot(),
                "events":dict(self._field_events),
                "adapter":{k:v for k,v in dict(getattr(self.adapter,"field_counts",{})).items()
                    if re.fullmatch(r"(?:(?:doctor|ward|chart|mine)_(?:queries|no_table|unparsed_rows|rows|no_rows)|context_(?:no_table|unparsed_rows|mismatch|confirmed)|report_(?:no_link|bad_link|unknown_date|out_of_window|candidates|failed|loaded)|weight_read|treatment_(?:read|no_detail))",k)
                    and type(v) is int and 0<=v<=10000000},
                "roster_size": len(patients),
                "ward_and_bed": sum(bool(p.ward and p.bed) for p in patients),
                "has_encounter": sum(bool(p.case_no) for p in patients),
                "single_load": {
                    "year_options": len(self.current_bundle.coverage.get("available_lab_years", []))
                    if self.current_bundle
                    else 0,
                    "year_selected": bool(
                        self.current_bundle and self.current_bundle.coverage.get("selected_year")
                    ),
                    "two_years": bool(
                        self.current_bundle and self.current_bundle.lookback_months == 24
                    ),
                },
                "jobs": dict(self.shift.counts),
                "cache_available": bool(self.shift.cache and self.shift.cache.available),
                "sources": {
                    kind: sum(
                        bool(j.bundle and j.bundle.records_of(kind))
                        for j in self.shift.jobs.values()
                    )
                    for kind in (
                        "vital_signs",
                        "medication",
                        "admission_note",
                        "report_index",
                        "report",
                        "lab_cbc",
                        "lab_chemistry",
                        "lab_dchm",
                        "lab_durin",
                        "treatment",
                        "weight",
                    )
                },
            }
        }
