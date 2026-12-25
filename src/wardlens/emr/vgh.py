from __future__ import annotations

import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

from wardlens.config import AppSettings
from wardlens.emr.base import (
    EMRCancelled,
    EMRError,
    IncompleteFetchError,
    InterfaceChangedError,
    LoginError,
    RequestBudgetExceeded,
)
from wardlens.emr.field import SOURCES, ContextError, FieldTrace, IdentityMismatch, reason_for
from wardlens.emr.locations import bed_key, chart_bed_format, unstructured_chart_bed
from wardlens.emr.parsers import (
    MissingRosterTable,
    PatientListParser,
    clean_text,
    same_origin_https,
    table_to_tsv,
)
from wardlens.emr.report_links import (
    canonical_url,
    lab_categories,
    pagination_urls,
    report_content,
    report_detail_url,
    same_report_identity,
    same_result_scope,
)
from wardlens.models import (
    EMR_TIMEZONE,
    PatientBundle,
    PatientListResult,
    PatientSummary,
    SourceRecord,
)
from wardlens.services.history import (
    TRUNCATION_MARKER,
    bounded_source,
    months_before,
    normalize_result_date,
    source_dates,
)


@dataclass(slots=True)
class _FetchedPage:
    text: str
    url: str


class _ShiftYield(EMRCancelled):
    """Stop at a GET boundary so an urgent job can re-establish its own context."""


class _RateLimiter:
    """Pace every EMR request and enforce a rolling one-minute ceiling."""

    def __init__(self, delay_seconds: float, max_per_minute: int, cancel_event=None) -> None:
        self.max_per_minute = max(1, min(max_per_minute, 120))
        self.delay_seconds = max(0.2, delay_seconds, 60.0 / self.max_per_minute)
        self._last_request = 0.0
        self._recent: deque[float] = deque()
        self._lock = threading.Lock()
        self._cancel_event = cancel_event

    def wait(self) -> None:
        with self._lock:
            while True:
                now = time.monotonic()
                while self._recent and now - self._recent[0] >= 60:
                    self._recent.popleft()
                target = self.delay_seconds + random.uniform(0, min(0.2, self.delay_seconds / 4))
                spacing_wait = max(0.0, target - (now - self._last_request))
                window_wait = 0.0
                if len(self._recent) >= self.max_per_minute:
                    window_wait = max(0.0, 60.01 - (now - self._recent[0]))
                wait_for = max(spacing_wait, window_wait)
                if wait_for <= 0:
                    self._last_request = now
                    self._recent.append(now)
                    return
                if self._cancel_event is not None:
                    if self._cancel_event.wait(wait_for):
                        raise EMRCancelled("已停止載入；已取得的資料將保留。")
                else:
                    time.sleep(wait_for)


class _RequestBudget:
    def __init__(self, maximum: int) -> None:
        self.maximum = maximum
        self.used = 0

    def consume(self) -> None:
        if self.used >= self.maximum:
            raise RequestBudgetExceeded(f"單一病人的請求已達安全上限 {self.maximum} 次。")
        self.used += 1


class VGHReadOnlyAdapter:
    """Read-only adapter independently implemented from observed public endpoints.

    The adapter performs no EMR writes and deliberately processes clinical details
    for one selected patient at a time.
    """

    login_page = "https://eip.vghtpe.gov.tw/login.php"
    qemr = "https://web9.vghtpe.gov.tw/emr/qemr/qemr.cfm"
    allowed_hosts = {"eip.vghtpe.gov.tw", "web9.vghtpe.gov.tw"}
    max_bundle_requests = 1000
    max_result_pages = 200
    max_lab_categories = 200

    def __init__(
        self,
        settings: AppSettings | None = None,
        session: requests.Session | None = None,
        *,
        cancel_event=None,
        progress: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings or AppSettings()
        self.session = session or requests.Session()
        self._configure_session(self.session)
        self._logged_in = False
        self._cancel_event = cancel_event
        self._progress = progress
        self._limiter = _RateLimiter(
            self.settings.request_delay_seconds,
            self.settings.max_requests_per_minute,
            cancel_event,
        )
        self._parser = PatientListParser()
        self._doctor_fields = None
        self.trace = FieldTrace()
        # Fixed names and counters only. No response content, identifiers or URL.
        self.field_counts = dict.fromkeys(
            [
                f"{mode}_{stat}"
                for mode in ("doctor", "ward", "chart", "mine")
                for stat in ("queries", "no_table", "unparsed_rows", "rows", "no_rows")
            ]
            + [
                "context_no_table",
                "context_unparsed_rows",
                "context_mismatch",
                "context_confirmed",
                "report_no_link",
                "report_bad_link",
                "report_unknown_date",
                "report_out_of_window",
                "report_candidates",
                "report_failed",
                "report_loaded",
                "weight_read",
                "treatment_read",
                "treatment_no_detail",
            ],
            0,
        )

        self._lab_categories: dict[str, str] = {}
        self._lab_navigation: dict[str, tuple[list[str], int, str]] = {}
        self._lab_navigation_rejected = 0
        self._lab_years: set[int] = set()
        self._active_budget: _RequestBudget | None = None
        self._result_histno = ""
        self._shift_read = False
        self._should_yield: Callable[[], bool] | None = None

    def _check_cancelled(self) -> None:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise EMRCancelled("已停止載入；已取得的資料將保留。")

        if self._should_yield and self._should_yield():
            raise _ShiftYield()

    def _notify(self, message: str) -> None:
        if self._progress:
            self._progress(message)

    @property
    def logged_in(self) -> bool:
        return self._logged_in

    def login(self, username: str, password: str) -> None:
        username = username.strip()
        if not username or not password:
            raise LoginError("請輸入入口網帳號與密碼。")
        try:
            self._limiter.wait()
            initial = self.session.get(self.login_page, timeout=(10, 30), allow_redirects=True)
            initial.raise_for_status()
            initial_text = self._decode(initial)
            self._validate_login_response(initial, initial_text)
            soup = BeautifulSoup(initial_text, "html.parser")
            csrf = ""
            meta = soup.find("meta", attrs={"name": "csrf-token"})
            if meta:
                csrf = str(meta.get("content", ""))
            if not csrf:
                token_input = soup.find("input", attrs={"name": re.compile("csrf|token", re.I)})
                if token_input:
                    csrf = str(token_input.get("value", ""))

            headers = {
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": self.login_page,
            }
            if csrf:
                headers["X-CSRF-TOKEN"] = csrf
            self._limiter.wait()
            response = self.session.post(
                urljoin(self.login_page, "/login_action.php"),
                data={
                    "login_name": username,
                    "password": password,
                    "loginCheck": "1",
                    "fromAjax": "1",
                },
                headers=headers,
                timeout=(10, 30),
                allow_redirects=True,
            )
            response.raise_for_status()
            response_text = self._decode(response)
            self._validate_login_response(response, response_text)
            try:
                result = response.json()
            except ValueError as exc:
                raise LoginError("入口網登入回應格式已改變。") from exc
            if int(result.get("error", -1)) != 0:
                raise LoginError("登入失敗；請檢查帳密、VPN／院內網路或帳號狀態。")
            redirect = str(result.get("url", "")).strip()
            if redirect:
                dashboard = self._raw_get(urljoin(self.login_page, redirect), use_limiter=True)
                handoff = self._extract_safe_handoff(dashboard.text, dashboard.url)
                if handoff:
                    self._raw_get(handoff, use_limiter=True)
            probe = self._raw_get(
                f"{self.qemr}?action=findPatient&srnId=DRWEBAPP&", use_limiter=True
            )
            if self._looks_like_login(probe.text, probe.url):
                raise LoginError("登入後仍被導回登入頁，可能需要院內 SSO 更新。")
            landing = BeautifulSoup(probe.text, "html.parser")
            self._observe_lookup_form(landing, probe.url)
            if landing.find(id="patlist") is None:
                raise LoginError("登入後的病人清單 probe 缺少預期結構，已拒絕建立 session。")
            self._logged_in = True
        except LoginError:
            self.logout()
            raise
        except requests.RequestException as exc:
            self.logout()
            raise LoginError("無法連線至入口網；請確認在院內網路或 VPN。") from exc
        finally:
            password = ""  # Do not retain a credential reference beyond this call.

    def logout(self) -> None:
        self._logged_in = False
        self._doctor_fields = None
        self.field_counts = dict.fromkeys(self.field_counts, 0)
        try:
            self.session.cookies.clear()
            self.session.close()
        finally:
            self.session = requests.Session()
            self._configure_session(self.session)

    def search_patients(
        self,
        *,
        doctor_id: str = "",
        ward: str = "",
        histnos: list[str] | None = None,
        exact_doctor: bool = False,
    ) -> PatientListResult:
        self._require_login()
        if histnos:
            requested = list(
                dict.fromkeys(value for item in histnos if (value := re.sub(r"\D", "", item)))
            )
            limited = requested[: self.settings.max_patients]
            all_patients: list[PatientSummary] = []
            warnings: list[str] = []
            pages_fetched = 0
            for histno in limited:
                result = self._search_query(histno=histno)
                pages_fetched += result.pages_fetched
                exact = [patient for patient in result.patients if patient.histno == histno]
                if len(exact) == 1 and result.complete:
                    all_patients.append(exact[0])
                elif exact:
                    warnings.append("同一病歷號有多次住院或清單未完整，無法確認本次住院，已略過。")
                else:
                    warnings.append("有一個指定病歷號未取得精確相符結果。")
                warnings.extend(result.warnings)
            unique = self._deduplicate(all_patients)
            complete = len(limited) == len(requested) and len(unique) == len(requested)
            return PatientListResult(
                patients=unique,
                complete=complete,
                pages_fetched=pages_fetched,
                declared_total=len(requested),
                warnings=warnings,
            )
        code = doctor_id.strip()
        # Keep legacy desktop behavior. The web form can submit the exact clinician code.
        match = re.fullmatch(r"(?:DOC)?([0-9]{4})[A-Z]?", code, re.I)
        if exact_doctor and code:
            if not re.fullmatch(r"[A-Za-z0-9]{2,20}", code):
                raise EMRError("燈號只接受英文字母及數字。")
            return self._search_query(doctor_id=code.upper(), ward=ward.strip())
        return self._search_query(doctor_id=match[1] if match else code, ward=ward.strip())

    def search_my_patients(self):
        """Same read-only roster as the authenticated landing page, explicitly selected."""
        self._require_login()
        return self._search_query(mine=True)

    def _observe_lookup_form(self, soup, page_url):
        """Use only explicit, same-endpoint GET forms. Never replay page values."""
        controls = soup.find_all(["input", "select", "textarea"], attrs={"name": True})

        def fields(key):
            return [
                n
                for n in controls
                if str(n["name"]).casefold() == key
                and str(n.get("type", "")).lower() not in {"hidden", "checkbox", "radio", "submit"}
                and not n.has_attr("disabled")
            ]

        doctor = fields("drid")
        chart = fields("histno")
        if not doctor and not chart:
            return
        form = doctor[0].find_parent("form") if len(doctor) == 1 else None
        chart_form = chart[0].find_parent("form") if len(chart) == 1 else None
        same = form is not None and form is chart_form
        separate = form is not None and chart_form is not None and not same
        different_rows = int(
            len(doctor) == len(chart) == 1
            and doctor[0].find_parent("tr") is not None
            and chart[0].find_parent("tr") is not None
            and doctor[0].find_parent("tr") is not chart[0].find_parent("tr")
        )
        self.trace.add(
            "doctor",
            "form_layout",
            forms=len(soup.find_all("form")),
            doctor_controls=len(doctor),
            chart_controls=len(chart),
            same_form=int(same),
            separate_forms=int(separate),
            different_rows=different_rows,
        )
        if not doctor:
            return
        self._doctor_fields = None
        if not separate or str(form.get("method", "get")).lower() != "get":
            return
        target = urljoin(page_url, form.get("action") or page_url)
        if target.split("?", 1)[0] != self.qemr or "#" in target:
            return
        names = {
            str(n.get("name", "")).casefold()
            for n in form.find_all(["input", "select", "textarea", "button"])
            if not n.has_attr("disabled")
        }
        # Only reproduce a form dedicated to clinician lookup with known
        # controls. No alternate endpoints, field guesses, or hidden values.
        if not names <= {"", "action", "drid", "wd"}:
            return
        query = parse_qsl(urlparse(target).query, keep_blank_values=True)
        if any(k.lower() != "action" for k, _ in query):
            return
        actions = [v for k, v in query] + [
            str(n.get("value", ""))
            for n in form.find_all("input", attrs={"name": re.compile("^action$", re.I)})
        ]
        if not actions or any(x.casefold() != "findpatient" for x in actions):
            return
        self._doctor_fields = names

    def _roster_url(self, *, doctor_id: str = "", ward: str = "", histno: str = "") -> str:
        params = {
            "action": "findPatient",
            "wd": ward or "0",
            "histno": histno,
            "pidno": "",
            "namec": "",
            "drid": doctor_id,
            "er": "0",
            "bilqrta": "0",
            "bilqrtdt": "",
            "bildurdt": "0",
            "other": "0",
            "nametype": "",
        }
        if doctor_id and not ward and not histno and self._doctor_fields:
            params = {k: v for k, v in params.items() if k == "action" or k in self._doctor_fields}
            self.trace.add("doctor", "separate_form")
        return f"{self.qemr}?{urlencode(params)}"

    def _search_query(
        self, *, doctor_id: str = "", ward: str = "", histno: str = "", mine: bool = False
    ) -> PatientListResult:
        mode = "mine" if mine else "chart" if histno else "doctor" if doctor_id else "ward"
        if doctor_id:
            kind = (
                "digits"
                if doctor_id.isdigit()
                else "prefix"
                if doctor_id.upper().startswith("DOC")
                else "suffix"
                if re.fullmatch("[0-9]+[A-Za-z]", doctor_id)
                else "other_format"
            )
            self.trace.add(mode, kind)
        self.field_counts[f"{mode}_queries"] += 1
        current_url: str | None = (
            f"{self.qemr}?action=findPatient&srnId=DRWEBAPP&"
            if mine
            else self._roster_url(doctor_id=doctor_id, ward=ward, histno=histno)
        )
        patients: list[PatientSummary] = []
        warnings: list[str] = []
        seen_urls: set[str] = set()
        seen_fingerprints: set[str] = set()
        declared_total: int | None = None
        pages = 0
        complete = True

        while current_url and pages < self.settings.max_patient_pages:
            if current_url in seen_urls:
                warnings.append("偵測到重複分頁 URL，已停止以避免無限迴圈。")
                complete = False
                break
            seen_urls.add(current_url)
            page = self._get(current_url)
            if pages == 0 and mode in {"mine", "doctor"}:
                self._observe_lookup_form(BeautifulSoup(page.text, "html.parser"), page.url)
            try:
                parsed = self._parser.parse(page.text, page.url)
            except InterfaceChangedError as exc:
                self.field_counts[f"{mode}_no_table"] += 1
                shape = self._roster_shape(page.text)
                event = (
                    "multiple_tables"
                    if not isinstance(exc, MissingRosterTable)
                    else "form_only"
                    if shape["has_filter"]
                    else "no_table"
                )
                self.trace.add(mode, event, **shape)
                raise
            if parsed.row_counts and (mode in {"doctor", "mine"} or parsed.warnings):
                self.trace.add(mode, "row_layout", **parsed.row_counts)
            skipped = parsed.row_counts.get("skipped", len(parsed.warnings))
            if not parsed.patients or parsed.warnings:
                self.trace.add(
                    mode,
                    "unparsed" if parsed.warnings else "empty_rows",
                    rows=len(parsed.patients),
                    skipped=skipped,
                    **self._roster_shape(page.text),
                )
            self.field_counts[f"{mode}_unparsed_rows"] += skipped
            pages += 1
            if parsed.fingerprint in seen_fingerprints:
                warnings.append("偵測到重複頁面內容，清單可能未完整。")
                complete = False
                break
            seen_fingerprints.add(parsed.fingerprint)
            patients.extend(parsed.patients)
            warnings.extend(parsed.warnings)
            if parsed.warnings:
                complete = False
            if parsed.declared_total is not None:
                declared_total = max(declared_total or 0, parsed.declared_total)
            if len(patients) >= self.settings.max_patients:
                patients = patients[: self.settings.max_patients]
                warnings.append(f"已達安全上限 {self.settings.max_patients} 人，停止抓取。")
                complete = False
                break
            current_url = parsed.next_url
            if current_url and not same_origin_https(current_url, self.allowed_hosts):
                raise InterfaceChangedError("分頁連結離開允許的院內網域，已中止。")
        if current_url and pages >= self.settings.max_patient_pages:
            warnings.append(f"已達分頁上限 {self.settings.max_patient_pages} 頁。")
            complete = False

        placements: dict[str, set[tuple[str, str]]] = {}
        for item in patients:
            placements.setdefault(item.local_key, set()).add((item.ward, item.bed))
        conflicts = {key for key, values in placements.items() if len(values) > 1}
        if conflicts:
            complete = False
            warnings.append("同次住院有不同床位，已略過，請更新清單。")
        patients = self._deduplicate([item for item in patients if item.local_key not in conflicts])
        if declared_total is not None and len(patients) != declared_total:
            complete = False
            warnings.append(
                f"頁面宣告 {declared_total} 人，但只取得 {len(patients)} 人；請勿視為完整清單。"
            )
        self.field_counts[f"{mode}_rows"] += len(patients)
        if not patients:
            complete = False
            self.field_counts[f"{mode}_no_rows"] += 1
            if warnings or declared_total:
                warnings.append("請改用病房或病歷號核對，並下載診斷檔。")
            elif doctor_id:
                warnings.append(
                    "燈號查詢未讀到病人。請比對院內原系統的輸入格式，或另選「我的病人」。"
                )
        self.trace.add(
            mode,
            "ok" if complete else "partial" if patients else "no_results",
            rows=len(patients),
            pages=pages,
            declared=declared_total,
            with_case=sum(bool(p.case_no) for p in patients),
            with_bed=sum(bool(p.ward and p.bed) for p in patients),
        )
        return PatientListResult(patients, complete, pages, declared_total, warnings)

    @staticmethod
    def _roster_shape(text):
        # Only count structural features, never capture cell, attribute or header text.
        soup = BeautifulSoup(text, "html.parser")
        labels = [
            PatientListParser._normalize_header(c.get_text(strip=True))
            for c in soup.find_all(["td", "th"])
        ]
        return dict(
            tables=len(soup.find_all("table")),
            data_rows=len(soup.find_all("tr")),
            header_count=len(soup.find_all("th")),
            has_table=int(soup.find(id="patlist") is not None),
            has_filter=int(soup.find(attrs={"name": re.compile("^drid$", re.I)}) is not None),
            has_chart=int(any(k in labels for k in PatientListParser._chart_headers)),
            has_case=int(any(k in labels for k in ("住院序號", "住院號", "caseno"))),
            has_bed=int(any(k in labels for k in ("床號", "病床號", "病房床號"))),
        )

    def fetch_patient_bundle(
        self, patient: PatientSummary, *, history_year: int | None = None
    ) -> PatientBundle:
        if history_year is not None and (
            type(history_year) is not int
            or not 1900 <= history_year < datetime.now(EMR_TIMEZONE).year
        ):
            raise IncompleteFetchError("無效的歷史年度，請選擇院內提供的選項。")
        return self._read_bundle(patient, history_year=history_year)

    def fetch_rounds(self, patient, *, history_year=None, topic="", months=None, existing=()):
        """Chart-based full reads. Bed-dependent actions use fetch_shift instead."""
        if history_year is not None and (
            type(history_year) is not int
            or not 1900 <= history_year < datetime.now(EMR_TIMEZONE).year
        ):
            raise IncompleteFetchError("無效的歷史年度。")
        return self._read_bundle(
            patient,
            history_year=history_year,
            by_chart=True,
            topic=topic,
            months_override=months,
            existing=existing,
        )

    def fetch_shift(
        self,
        patient: PatientSummary,
        *,
        urgent: bool = False,
        on_vitals: Callable[[PatientBundle], None] | None = None,
        should_yield: Callable[[], bool] | None = None,
    ) -> PatientBundle:
        """One bounded, clinician-selected snapshot on the serialized EMR connection."""
        return self._read_bundle(
            patient, shift=True, urgent=urgent, on_vitals=on_vitals, should_yield=should_yield
        )

    def _read_bundle(
        self,
        patient: PatientSummary,
        *,
        shift: bool = False,
        by_chart: bool = False,
        topic: str = "",
        months_override: int | None = None,
        existing: tuple = (),
        history_year: int | None = None,
        urgent: bool = False,
        on_vitals: Callable[[PatientBundle], None] | None = None,
        should_yield: Callable[[], bool] | None = None,
    ) -> PatientBundle:
        self._require_login()
        months = 1 if shift else max(1, min(int(self.settings.lab_lookback_months), 24))
        bundle = PatientBundle(patient=patient, lookback_months=months_override or months)
        bundle.coverage["cancelled"] = False
        if history_year is not None:
            bundle.lookback_months = None
            bundle.coverage["selected_year"] = history_year
            bundle.warnings.append(
                f"年度 {history_year} 僅適用檢驗／報告；病歷、用藥與生命徵象仍屬目前住院。"
            )
        # Existing categories are seeds. Other codes must occur in returned menus.
        self._lab_categories = {"DCHEM": "生化", "DCBC": "CBC"}
        self._lab_navigation = {}
        self._lab_years.clear()
        self._lab_navigation_rejected = 0
        self._lab_attempted: set[str] = set()
        budget = _RequestBudget(
            maximum=min(self.max_bundle_requests, 12 if urgent else 21)
            if shift
            else self.max_bundle_requests
        )
        self._shift_read = shift
        self._active_budget = budget
        self._result_histno = patient.histno
        failed_types: set[str] = set()
        try:
            self._check_cancelled()
            if shift:
                patient = self._verify_context(patient, budget, shift=True)
                bundle.coverage.update(
                    shift=True,
                    urgent=urgent,
                    yielded=False,
                    lab_categories_complete=False,
                    report_discovery_complete=False,
                    report_details_complete=False,
                )
                self._should_yield = should_yield if not urgent else None
            elif by_chart:
                patient = self._verify_context(patient, budget, shift=False, by_chart=True)
            else:
                patient = self._enter_patient_context(patient, budget) or patient
            case_no = patient.case_no
            bundle.patient = patient
            if patient.encounter_only:
                bundle.warnings.append(
                    "已依病歷號與住院序號載入。床位未核對，請以院內最新清單為準。"
                )
            if history_year is not None and history_year not in self._lab_years:
                # Revalidate the actual period selector in this patient's context.
                # Do not include the menu probe's recent observations in the annual results.
                budget.consume()
                menu_url = self._url(
                    "findResd", resdtype="DCBC", histno=patient.histno, resdtmonth="1"
                )
                page = self._get(menu_url)
                if not same_result_scope(menu_url, page.url, patient.histno):
                    raise InterfaceChangedError("無法確認年度選單的病人範圍。")
                menu = BeautifulSoup(page.text, "html.parser")
                self._assert_identity(menu, page.url, patient, longitudinal=True)
                self._observe_lab_categories(menu, page.url, patient)
                if history_year not in self._lab_years:
                    raise IncompleteFetchError("本病人的檢驗選單未提供指定年度，未查詢該年份。")
            specs = [
                ("profile", "基本資料", self._url("findPba", histno=patient.histno), None, None),
                (
                    "admission_note",
                    "最新入院病歷",
                    self._url("findAdm", histno=patient.histno),
                    "admnote",
                    None,
                ),
                (
                    "progress_note",
                    "近期 Progress Notes",
                    self._url("findPrg", histno=patient.histno, caseno=case_no),
                    None,
                    None,
                ),
                ("medication", "目前用藥", self._url("findUd", histno=patient.histno), None, None),
            ]
            if case_no:
                specs.append(
                    (
                        "vital_signs",
                        "生命徵象（本次住院 TPR）",
                        self._url("findTpr", caseno=case_no),
                        None,
                        "tprlist",
                    )
                )
                specs.extend(
                    [
                        (
                            "weight",
                            "本次住院體重",
                            self._url(
                                "findVts", histno=patient.histno, caseno=case_no, pbvtype="HWS"
                            ),
                            None,
                            None,
                        ),
                        (
                            "treatment",
                            "本次住院治療處置",
                            self._url("findTrt", histno=patient.histno),
                            None,
                            None,
                        ),
                    ]
                )
            else:
                bundle.warnings.append(
                    "未取得住院序號，未載入生命徵象 TPR；不能以病歷內舊數值代替目前生命徵象。"
                )
            if not case_no:
                # Unbound physician notes, medications and TPR may describe a prior stay.
                specs = [spec for spec in specs if spec[0] == "profile"]
                bundle.warnings.append("住院序號無法唯一核對，未載入入院病歷、病程與用藥。")
            if shift:
                labs = [
                    (
                        kind,
                        title,
                        self._url("findResd", resdtype=code, histno=patient.histno, resdtmonth="1"),
                        None,
                        "resdtable",
                    )
                    for kind, title, code in (
                        ("lab_cbc", "血球（近一個月）", "DCBC"),
                        ("lab_chemistry", "SMAC（近一個月）", "DCHEM"),
                        ("lab_dchm", "一般生化（近一個月）", "DCHM"),
                        ("lab_durin", "尿液常規（近一個月）", "DURIN"),
                    )
                ]
                wanted = ["vital_signs", "lab_cbc", "lab_chemistry", "lab_dchm", "medication"]
                if not urgent:
                    wanted.extend(
                        ["weight", "admission_note", "progress_note", "treatment", "lab_durin"]
                    )
                by_kind = {spec[0]: spec for spec in specs + labs}
                specs = [by_kind[kind] for kind in wanted]
                bundle.warnings.append(
                    "急查限 TPR、血球、生化與用藥，未查報告。"
                    if urgent
                    else "近期卡限血球、生化首頁及近三日重點報告，非完整病史。"
                )
            if topic:
                specs = []
            for source_type, title, url, preferred_link_title, expected_id in specs:
                # Some wards expose SMAC and chemistry as distinct categories.
                # Only use additional routes actually in this chart's menus.
                if (
                    source_type in {"lab_dchm", "lab_durin"}
                    and source_type[4:].upper() not in self._lab_categories
                ):
                    self.trace.add(source_type, "no_menu")
                    continue
                self._check_cancelled()
                try:
                    record = self._fetch_record(
                        budget,
                        source_type=source_type,
                        title=title,
                        url=url,
                        preferred_link_title=preferred_link_title,
                        expected_id=expected_id,
                        patient=patient,
                    )
                    self.trace.add(
                        source_type,
                        "ok"
                        if record and record.status != "empty_unverified"
                        else "unverified_empty",
                    )
                    if not record:
                        failed_types.add(source_type)
                        bundle.warnings.append(f"{title}：未取得可核對內容。")
                    if record:
                        self._add_checked_record(bundle, record)
                        if source_type in {"weight", "treatment"}:
                            self.field_counts[f"{source_type}_read"] += 1
                        if source_type == "vital_signs":
                            bundle.warnings.extend(self._vital_warnings(record.content))
                    if shift and source_type == "vital_signs" and on_vitals and record:
                        on_vitals(
                            replace(
                                bundle,
                                records=list(bundle.records),
                                coverage=dict(bundle.coverage, provisional=True),
                                warnings=[*bundle.warnings, "先顯示 TPR，其他來源仍在載入。"],
                            )
                        )
                    self._notify(f"已讀取 {len(bundle.records)} 項來源。")
                except (LoginError, EMRCancelled, RequestBudgetExceeded):
                    raise
                except (
                    EMRError,
                    requests.RequestException,
                    AttributeError,
                    KeyError,
                    ValueError,
                ) as exc:
                    failed_types.add(source_type)
                    self.trace.add(source_type, reason_for(exc))
                    bundle.warnings.append(f"{title}：{self._safe_error(exc)}")
            if by_chart and (not topic or topic in ("opd", "admission", "medication", "progress")):
                from wardlens.emr.supplement import read_notes

                read_notes(self, bundle, budget, topic or "opd", existing, initial=not topic)
            if topic:
                if topic in ("reports", "ct", "echo", "annual"):
                    self._fetch_report_history(bundle, budget, topic=topic, existing=existing)
                if topic in ("labs", "annual"):
                    self._fetch_lab_history(bundle, budget)
            elif shift:
                if not urgent:
                    self._fetch_report_history(bundle, budget, recent=True)
            else:
                self._fetch_lab_history(bundle, budget)
                self._fetch_report_history(bundle, budget)
                # Report menus can expose further categories absent on cumulative pages.
                self._fetch_lab_history(bundle, budget)
        except _ShiftYield:
            bundle.coverage["yielded"] = True
            bundle.warnings.append("急查先行，本次只取得部分資料。")
        except EMRCancelled:
            bundle.coverage.update(
                cancelled=True,
                lab_categories_complete=False,
                report_discovery_complete=False,
                report_details_complete=False,
            )
            bundle.warnings.append(
                "已取消載入；保留已取得資料，尚未完成的檢驗／報告不可視為沒有資料。"
            )
        except RequestBudgetExceeded as exc:
            self.trace.add(
                "urgent" if urgent else "card" if shift else "load", "limit", requests=budget.used
            )
            bundle.coverage.update(
                lab_categories_complete=False,
                report_discovery_complete=False,
                report_details_complete=False,
            )
            bundle.warnings.append(
                f"{self._safe_error(exc)} 已保留部分資料；檢驗／報告範圍尚未完整。"
            )
        finally:
            self._shift_read = False
            self._should_yield = None
            self._active_budget = None
            self._result_histno = ""
        bundle.coverage["available_lab_years"] = sorted(self._lab_years, reverse=True)
        if "report_index_pages" in bundle.coverage:
            c = bundle.coverage
            self.trace.add(
                "report",
                "partial" if c.get("report_failed") or c.get("report_skipped") else "ok",
                pages=c["report_index_pages"],
                read=c.get("report_loaded"),
                skipped=c.get("report_skipped"),
                failures=c.get("report_failed"),
                candidates=c.get("report_candidates"),
            )
        if shift:
            bundle.coverage.update(failed_sources=sorted(failed_types), requests=budget.used)
        if (
            not topic
            and not bundle.records
            and not (bundle.coverage.get("cancelled") or bundle.coverage.get("yielded"))
        ):
            raise ContextError("empty")
        if "vital_signs" in failed_types:
            bundle.warnings.append("生命徵象 TPR 未載入；須由床邊／護理系統補充，目前數值未知。")
        bundle.warnings = list(dict.fromkeys(bundle.warnings))
        return bundle

    @staticmethod
    def _add_checked_record(bundle: PatientBundle, record: SourceRecord) -> None:
        bundle.add_record(record)
        if TRUNCATION_MARKER in record.content:
            bundle.warnings.append(f"{record.title}：超過來源容量，已標記截短；不可視為完整趨勢。")
        if record.status == "empty_unverified":
            bundle.warnings.append(f"{record.title}：結構存在但沒有可讀資料列；請回原始 EMR 核對。")

    def _observe_lab_categories(
        self, soup: BeautifulSoup, page_url: str, patient: PatientSummary
    ) -> None:
        for control in soup.find_all("select"):
            if str(control.get("name", control.get("id", ""))).lower() == "resdtmonth":
                for option in control.find_all("option", value=True):
                    value = str(option["value"]).strip()
                    if (
                        re.fullmatch(r"(?:19|20)\d{2}", value)
                        and not option.has_attr("disabled")
                        and int(value) < datetime.now(EMR_TIMEZONE).year
                    ):
                        self._lab_years.add(int(value))
        found, rejected = lab_categories(soup, page_url, patient.histno)
        self._lab_navigation_rejected += rejected
        for code, label in found.items():
            self._lab_categories.setdefault(code, label)

    def _fetch_lab_history(self, bundle: PatientBundle, budget: _RequestBudget) -> None:
        attempted = self._lab_attempted
        coverage = bundle.coverage
        coverage.setdefault("lab_categories_loaded", 0)
        coverage.setdefault("lab_categories_complete", True)
        while pending := [code for code in self._lab_categories if code not in attempted]:
            self._check_cancelled()
            coverage["lab_categories_discovered"] = len(self._lab_categories)
            if len(attempted) >= self.max_lab_categories:
                coverage["lab_categories_complete"] = False
                bundle.warnings.append(
                    f"檢驗類別已達安全上限 {self.max_lab_categories} 類，仍有類別未讀取。"
                )
                break
            code = pending[0]
            attempted.add(code)
            source_type = {"DCHEM": "lab_chemistry", "DCBC": "lab_cbc"}.get(
                code, f"lab_{code.lower()}"
            )
            year = coverage.get("selected_year")
            period = f"{year} 年" if year else f"近 {bundle.lookback_months} 個月"
            title = f"{self._lab_categories[code]}趨勢（{period}）"
            queue = deque(
                [
                    self._url(
                        "findResd",
                        resdtype=code,
                        histno=bundle.patient.histno,
                        resdtmonth=str(year or bundle.lookback_months),
                    )
                ]
            )
            seen_urls: set[str] = set()
            seen_content: set[str] = set()
            category_loaded = False
            while queue:
                self._check_cancelled()
                url = queue.popleft()
                key = canonical_url(url)
                if key in seen_urls:
                    continue
                if len(seen_urls) >= self.max_result_pages:
                    coverage["lab_categories_complete"] = False
                    bundle.warnings.append(
                        f"有檢驗類別達分頁安全上限 {self.max_result_pages} 頁，趨勢未完整。"
                    )
                    break
                seen_urls.add(key)
                try:
                    record = self._fetch_record(
                        budget,
                        source_type=source_type,
                        title=title,
                        url=url,
                        preferred_link_title=None,
                        expected_id="resdtable",
                        patient=bundle.patient,
                    )
                    links, rejected, fingerprint = self._lab_navigation.pop(url, ([], 0, ""))
                    if fingerprint and fingerprint in seen_content:
                        coverage["lab_categories_complete"] = False
                        bundle.warnings.append(
                            "有檢驗分頁重複回傳相同內容，已停止該分支；不能視為完整趨勢。"
                        )
                        continue
                    seen_content.add(fingerprint)
                    if record:
                        if year:
                            # A portal may silently fall back to a default interval.
                            dates = source_dates(record.content)
                            if not dates or any(day.year != year for day in dates):
                                raise InterfaceChangedError("檢驗未能核對指定年度，已略過該頁。")
                        self._add_checked_record(bundle, record)
                        if record.status != "empty_unverified":
                            category_loaded = True
                        if (
                            record.status == "empty_unverified"
                            or TRUNCATION_MARKER in record.content
                        ):
                            coverage["lab_categories_complete"] = False
                    if rejected:
                        coverage["lab_categories_complete"] = False
                        bundle.warnings.append(
                            f"有 {rejected} 個檢驗分頁連結無法確認唯讀及同一範圍，已略過。"
                        )
                    queue.extend(link for link in links if canonical_url(link) not in seen_urls)
                    self._notify(
                        f"已讀取 {coverage['lab_categories_loaded']} 類檢驗；目前類別已讀 {len(seen_urls)} 頁。"
                    )
                except (LoginError, EMRCancelled, RequestBudgetExceeded):
                    raise
                except (
                    EMRError,
                    requests.RequestException,
                    ValueError,
                    AttributeError,
                    KeyError,
                ) as exc:
                    coverage["lab_categories_complete"] = False
                    self.trace.add(
                        source_type if source_type in SOURCES else "lab_other", reason_for(exc)
                    )
                    bundle.warnings.append(f"檢驗類別：{self._safe_error(exc)}")
            if category_loaded:
                coverage["lab_categories_loaded"] += 1
            self._notify(
                f"已讀取 {coverage['lab_categories_loaded']}／{len(self._lab_categories)} 類檢驗。"
            )
        coverage["lab_categories_discovered"] = len(self._lab_categories)
        if self._lab_navigation_rejected:
            coverage["lab_categories_complete"] = False
            bundle.warnings.append(
                f"有 {self._lab_navigation_rejected} 個檢驗類別連結無法安全辨識，已略過；不能保證涵蓋所有檢驗。"
            )
            self._lab_navigation_rejected = 0

    @staticmethod
    def _vital_warnings(content: str) -> list[str]:
        labels = {
            "T": r"\b(?:T|temperature)\b|體溫",
            "BP": r"\b(?:BP|SBP|DBP|blood pressure)\b|血壓",
            "HR": r"\b(?:HR|P|pulse|heart rate)\b|脈搏|心跳|心率",
            "RR": r"\b(?:RR|R|respiratory rate)\b|呼吸",
            "SpO₂": r"\bSpO[2₂]\b|血氧|oxygen saturation",
        }
        missing = [
            name for name, pattern in labels.items() if not re.search(pattern, content, re.I)
        ]
        warnings = [
            "TPR 是本次住院來源的擷取快照，不保證整段住院完整；各筆以表中量測時間為準，不代表即時生命徵象。氧氣裝置／流量與缺漏欄位須核對床邊。"
        ]
        if missing:
            warnings.append("TPR 未辨識到以下欄位標籤（不代表正常）：" + "、".join(missing))
        if not VGHReadOnlyAdapter._first_date(content):
            warnings.append("TPR 未辨識到日期；無法確立量測新舊，請核對原表時間。")
        return warnings

    def _fetch_report_history(
        self,
        bundle: PatientBundle,
        budget: _RequestBudget,
        *,
        recent: bool = False,
        topic="",
        existing=(),
    ) -> None:
        """Exhaust returned annual index pages, then every safe report detail."""
        end = bundle.fetched_at.astimezone(EMR_TIMEZONE).date()
        start = (
            end - timedelta(days=2) if recent else months_before(end, bundle.lookback_months or 12)
        )
        selected_year = bundle.coverage.get("selected_year")
        if selected_year:
            start, end = date(selected_year, 1, 1), date(selected_year, 12, 31)
        from wardlens.emr.supplement import matches_report

        known = {
            r.source_record_id
            for r in existing
            if r.source_type == "report" and r.status == "final"
        }
        candidates: dict[str, tuple[datetime | None, str, str]] = {}
        seen_rows: set[str] = set()
        unknown_dates = 0
        coverage = bundle.coverage
        coverage.update(
            report_index_pages=0,
            report_candidates=0,
            report_loaded=0,
            report_failed=0,
            report_skipped=0,
            report_no_link=0,
            report_bad_link=0,
            report_unknown_date=0,
            report_out_of_window=0,
            report_discovery_complete=False,
            report_details_complete=False,
        )
        discovery_complete = True
        for year in range(end.year, start.year - 1, -1):
            queue = deque(
                [self._url("findRes", histno=bundle.patient.histno, tmonth=str(year), tdept="ALL")]
            )
            seen_urls: set[str] = set()
            fingerprints: set[str] = set()
            while queue:
                self._check_cancelled()
                url = queue.popleft()
                key = canonical_url(url)
                if key in seen_urls:
                    continue
                if len(seen_urls) >= self.max_result_pages:
                    discovery_complete = False
                    bundle.warnings.append(
                        f"年度報告索引達安全上限 {self.max_result_pages} 頁，尚有頁面未讀取。"
                    )
                    break
                seen_urls.add(key)
                try:
                    budget.consume()
                    page = self._get(url)
                    if not same_result_scope(url, page.url, bundle.patient.histno):
                        raise InterfaceChangedError("報告索引回應離開已核對的病人／年度範圍。")
                    soup = BeautifulSoup(page.text, "html.parser")
                    self._assert_identity(soup, page.url, bundle.patient, longitudinal=True)
                    self._observe_lab_categories(soup, page.url, bundle.patient)
                    table = soup.find(id="reslist")
                    if table is None:
                        raise InterfaceChangedError("年度報告索引缺少 #reslist。")
                    coverage["report_index_pages"] += 1
                    fingerprint = sha256(str(table).encode()).hexdigest()
                    if fingerprint in fingerprints:
                        discovery_complete = False
                        bundle.warnings.append(
                            "報告索引分頁重複回傳相同內容，已停止該分支；索引可能未完整。"
                        )
                        continue
                    fingerprints.add(fingerprint)
                    header_row = table.find("tr")
                    header_cells = (
                        header_row.find_all(["th", "td"], recursive=False) if header_row else []
                    )
                    headers = [clean_text(cell.get_text(" ", strip=True)) for cell in header_cells]
                    is_header = any(
                        re.search(r"報告日期|報告時間|report.*(?:date|time)", label, re.I)
                        for label in headers
                    )
                    if not is_header:
                        headers = [
                            clean_text(cell.get_text(" ", strip=True))
                            for cell in table.find_all("th")
                        ]
                    date_column = next(
                        (
                            i
                            for i, header in enumerate(headers)
                            if re.search(r"報告日期|報告時間|report.*(?:date|time)", header, re.I)
                        ),
                        4,
                    )
                    name_column = next(
                        (
                            i
                            for i, label in enumerate(headers)
                            if label in {"項目名稱", "檢查名稱", "檢驗項目", "項目", "報告名稱"}
                        ),
                        0,
                    )
                    private_columns = {
                        i
                        for i, label in enumerate(headers)
                        if re.search(
                            r"申請序號|報告醫師|醫師燈號|技師|病歷號|開單人員|REQ(?:NO)?\b",
                            label,
                            re.I,
                        )
                    }
                    lines = (
                        [
                            "\t".join(
                                value for i, value in enumerate(headers) if i not in private_columns
                            )
                        ]
                        if headers
                        else []
                    )
                    parsed_rows = 0
                    for row in table.find_all("tr"):
                        if is_header and row is header_row:
                            continue
                        cells = [
                            clean_text(cell.get_text(" ", strip=True))
                            for cell in row.find_all(["th", "td"], recursive=False)
                        ]
                        if not cells or (
                            row.find_parent("table") is not table and table.name == "table"
                        ):
                            continue
                        anchors = row.find_all("a", href=True)
                        if (
                            anchors
                            and len(cells) == 1
                            and all(
                                re.search(
                                    r"[?&](?:page|pageno|pagenum|pagenumber|pageindex|offset|startrow)=",
                                    str(anchor["href"]),
                                    re.I,
                                )
                                for anchor in anchors
                            )
                        ):
                            continue
                        parsed_rows += 1
                        when = None
                        precision = ""
                        if len(cells) > date_column:
                            raw_date = re.sub(
                                r"^(\d{2,4})年(\d{1,2})月(\d{1,2})日",
                                r"\1/\2/\3",
                                cells[date_column],
                            )
                            cells[date_column] = normalize_result_date(raw_date)
                            dates = source_dates(cells[date_column])
                            if dates:
                                day = dates[0]
                                if not start <= day <= end:
                                    coverage["report_out_of_window"] += 1
                                    continue
                                when = datetime(day.year, day.month, day.day, tzinfo=EMR_TIMEZONE)
                                precision = "day"
                                clock = re.search(
                                    r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])",
                                    cells[date_column],
                                )
                                if clock:
                                    when = when.replace(
                                        hour=int(clock[1]),
                                        minute=int(clock[2]),
                                        second=int(clock[3] or 0),
                                    )
                                    precision = "second" if clock[3] is not None else "minute"
                        if topic in {"ct", "echo"} and not matches_report(
                            topic,
                            " ".join(
                                value for i, value in enumerate(cells) if i not in private_columns
                            ),
                        ):
                            continue
                        filtered = "\t".join(
                            value for i, value in enumerate(cells) if i not in private_columns
                        )
                        lines.append(("[DATE UNKNOWN] " if when is None else "") + filtered)
                        row_key = sha256(
                            (
                                "\t".join(cells)
                                + "|"
                                + "|".join(str(anchor["href"]) for anchor in anchors)
                            ).encode()
                        ).hexdigest()
                        if row_key in seen_rows:
                            continue
                        seen_rows.add(row_key)
                        if when is None:
                            unknown_dates += 1
                        if not anchors:
                            coverage["report_no_link"] += 1
                            coverage["report_skipped"] += 1
                            continue
                        valid = False
                        rejected = False
                        for anchor in anchors:
                            detail_url = report_detail_url(
                                str(anchor["href"]), page.url, bundle.patient.histno
                            )
                            if detail_url is None:
                                rejected = True
                                continue
                            title = (
                                cells[name_column] if len(cells) > name_column else ""
                            ) or clean_text(anchor.get_text(" ", strip=True))
                            # Annual detail links may point to another stay of the
                            # same patient. Only an exact chart-bound link from
                            # this index may establish that historical encounter.
                            try:
                                self._report_patient(detail_url, bundle.patient)
                                params = parse_qs(urlparse(detail_url).query)
                                if "frpdt" in params and when:
                                    linked_date = source_dates(
                                        normalize_result_date(params["frpdt"][0])
                                    )
                                    if linked_date and linked_date != [when.date()]:
                                        raise InterfaceChangedError("報告日期與索引不符。")
                            except InterfaceChangedError:
                                rejected = True
                                continue
                            valid = True
                            if (
                                sha256(canonical_url(detail_url).encode()).hexdigest()[:20]
                                not in known
                            ):
                                candidates.setdefault(detail_url, (when, title, precision))
                        if not valid or rejected:
                            coverage["report_skipped"] += 1
                        if rejected:
                            coverage["report_bad_link"] += 1
                            bundle.warnings.append(
                                "有報告明細連結不符合已知唯讀路徑或同一病人範圍，已略過。"
                            )
                    index_text = "\n".join(lines)
                    record = SourceRecord(
                        source_type="report_index",
                        title=f"{year} 年報告索引（回溯範圍內，第 {len(seen_urls)} 頁）",
                        content=bounded_source(
                            index_text or "[No readable report rows; verify in EMR.]", 200000
                        ),
                        source_url=page.url,
                        source_record_id=sha256(canonical_url(page.url).encode()).hexdigest()[:20],
                        status="index_only" if parsed_rows else "empty_unverified",
                    )
                    if not topic or len(lines) > int(bool(headers)):
                        self._add_checked_record(bundle, record)
                    if not parsed_rows or TRUNCATION_MARKER in record.content:
                        discovery_complete = False
                    links, rejected = pagination_urls(soup, page.url, bundle.patient.histno)
                    if rejected:
                        discovery_complete = False
                        bundle.warnings.append(
                            f"有 {rejected} 個報告分頁連結無法確認唯讀及同一範圍，已略過；索引尚未完整。"
                        )
                    if recent and links:
                        discovery_complete = False
                        bundle.warnings.append("近期卡只讀報告索引首頁，仍有其他頁面可查。")
                    else:
                        queue.extend(link for link in links if canonical_url(link) not in seen_urls)
                    coverage["report_candidates"] = len(candidates)
                    self._notify(
                        f"已讀取 {coverage['report_index_pages']} 頁報告索引，找到 {len(candidates)} 份可讀明細。"
                    )
                except (LoginError, EMRCancelled, RequestBudgetExceeded):
                    raise
                except (
                    EMRError,
                    requests.RequestException,
                    ValueError,
                    AttributeError,
                    KeyError,
                ) as exc:
                    discovery_complete = False
                    self.trace.add("report_index", reason_for(exc))
                    bundle.warnings.append(f"歷史報告索引：{self._safe_error(exc)}")
        coverage["report_discovery_complete"] = discovery_complete
        coverage["report_unknown_date"] = unknown_dates
        for key in (
            "report_no_link",
            "report_bad_link",
            "report_unknown_date",
            "report_out_of_window",
            "report_candidates",
        ):
            self.field_counts[key] += coverage[key]
        if (recent or selected_year) and unknown_dates:
            discovery_complete = False
            coverage["report_discovery_complete"] = False
            bundle.warnings.append(f"有 {unknown_dates} 列報告日期不明，未讀取這些明細。")
        elif unknown_dates:
            bundle.warnings.append(
                f"{unknown_dates} 列報告日期未辨識；仍嘗試讀取明細並保留日期未知，不假定屬於回溯範圍或當日。"
            )
        if coverage["report_skipped"]:
            bundle.warnings.append(
                f"{coverage['report_skipped']} 列索引有明細連結無法安全讀取；索引不是報告全文。"
            )
        oldest = datetime.min.replace(tzinfo=EMR_TIMEZONE)
        ordered = sorted(candidates.items(), key=lambda item: item[1][0] or oldest, reverse=True)
        if recent or selected_year:
            ordered = [item for item in ordered if item[1][0] is not None]
        if recent:
            # Preserve reverse chronological order within each group.
            def priority(item):
                title = item[1][1]
                if re.search(r"培養|culture|microbio", title, re.I):
                    return 0
                if re.search(r"\bCXR\b|chest|胸部|尿液常規|urine routine|urinalysis", title, re.I):
                    return 1
                return 2

            ordered.sort(key=priority)
            ordered = ordered[:3]
            if len(ordered) < len(candidates):
                bundle.warnings.append(
                    "近期卡只讀近三日最多三份明細，優先培養；其餘請展開完整報告。"
                )
        truncated = False
        for url, (when, title, precision) in ordered:
            self._check_cancelled()
            try:
                budget.consume()
                page = self._get(url)
                # A redirect must not silently switch patient or result endpoint.
                if not same_report_identity(url, page.url, bundle.patient.histno):
                    raise InterfaceChangedError("報告回應離開已核對的唯讀明細範圍。")
                soup = BeautifulSoup(page.text, "html.parser")
                target = self._report_patient(url, bundle.patient)
                # Respect both the report's encounter and the chart. Older
                # reports are never relabelled as this stay's observations.
                self._assert_identity(soup, page.url, target, longitudinal=target is bundle.patient)
                detail = report_content(soup)
                if detail is None:
                    raise InterfaceChangedError(
                        "明細缺少 RSCONTENT／pre 或可辨識的檢驗結果表格，不能把選擇頁視為報告全文。"
                    )
                # Pin the already-validated whole report as the outer container;
                # otherwise a nested resdtable could hide other tables/narrative.
                report_soup = BeautifulSoup("<div id='RSCONTENT'></div>", "html.parser")
                report_soup.div.append(BeautifulSoup(str(detail), "html.parser"))
                content = self._extract_clinical_text(report_soup)
                if not content:
                    raise InterfaceChangedError("明細沒有可讀報告文字。")
                record = SourceRecord(
                    source_type="report",
                    title=title,
                    content=content,
                    source_url=page.url,
                    source_record_id=sha256(canonical_url(page.url).encode()).hexdigest()[:20],
                    observed_at=when,
                    observed_precision=precision,
                    status=self._report_stage(content),
                )
                self._add_checked_record(bundle, record)
                coverage["report_loaded"] += 1
                self.field_counts["report_loaded"] += 1
                truncated |= TRUNCATION_MARKER in content
            except (LoginError, EMRCancelled, RequestBudgetExceeded):
                raise
            except (
                EMRError,
                requests.RequestException,
                ValueError,
                AttributeError,
                KeyError,
            ) as exc:
                coverage["report_failed"] += 1
                self.trace.add("report", reason_for(exc))
                self.field_counts["report_failed"] += 1
                bundle.warnings.append(f"報告明細：{self._safe_error(exc)}")
            self._notify(
                f"已讀取 {coverage['report_loaded']}／{len(ordered)} 份報告；{coverage['report_failed']} 份待核對。"
            )
        coverage["report_details_complete"] = (
            not truncated
            and not coverage["report_failed"]
            and not coverage["report_skipped"]
            and coverage["report_loaded"] == len(candidates)
        )
        bundle.warnings.append(
            f"回溯報告已讀取 {coverage['report_index_pages']} 頁索引、{coverage['report_loaded']}／{len(candidates)} 份可讀明細；"
            f"失敗 {coverage['report_failed']} 份、無法追蹤 {coverage['report_skipped']} 列。"
            "只涵蓋目前頁面可發現的項目；未載入／未列出不等於沒有報告，final／pending 需核對原文。"
        )

    @staticmethod
    def _report_patient(url: str, patient: PatientSummary) -> PatientSummary:
        params = {k.lower(): v for k, v in parse_qsl(urlparse(url).query, keep_blank_values=True)}
        cases = {params[k] for k in ("caseno", "case", "adicase", "case_no") if k in params}
        if "histno" in params and params["histno"] != patient.histno:
            raise InterfaceChangedError("報告連結病歷號不符。")
        if not cases:
            return patient
        if len(cases) != 1:
            raise InterfaceChangedError("報告連結住院序號衝突。")
        case = cases.pop()
        if case != patient.case_no and params.get("histno") != patient.histno:
            raise InterfaceChangedError("跨次報告缺少病歷號。")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,24}", case):
            raise InterfaceChangedError("報告連結住院序號無法核對。")
        return replace(patient, case_no=case)

    @staticmethod
    def _report_stage(content: str) -> str:
        """Use explicit report-stage fields only; never infer results or ordering."""
        stages = {
            "preliminary": "preliminary",
            "prelim": "preliminary",
            "初報": "preliminary",
            "初步報告": "preliminary",
            "暫報": "preliminary",
            "final": "final",
            "終報": "final",
            "最終報告": "final",
            "正式報告": "final",
            "pending": "pending",
            "待報": "pending",
            "待報告": "pending",
        }
        values = set()
        for line in content.splitlines():
            match = re.fullmatch(
                r"(?:report[ ]+status|報告狀態|報告階段)[ :：\t]+([^\t:：]+)",
                line.strip(),
                re.I,
            )
            if match:
                values.add(stages.get(match[1].strip().lower(), "status_unverified"))
        return next(iter(values)) if len(values) == 1 else "status_unverified"

    def _fetch_record(
        self,
        budget: _RequestBudget,
        *,
        source_type: str,
        title: str,
        url: str,
        preferred_link_title: str | None,
        expected_id: str | None,
        patient: PatientSummary,
    ) -> SourceRecord | None:
        self._check_cancelled()
        budget.consume()
        page = self._get(url)
        soup = BeautifulSoup(page.text, "html.parser")
        if expected_id and soup.find(id=expected_id) is None:
            raise InterfaceChangedError(
                f"頁面缺少預期結構 #{expected_id}，已視為可疑內容而非空資料。"
            )
        if source_type.startswith("lab_"):
            if not same_result_scope(url, page.url, patient.histno):
                raise InterfaceChangedError("檢驗回應離開已核對的病人／類別範圍。")
            links, rejected = pagination_urls(soup, page.url, patient.histno)
            self._lab_navigation[url] = (
                links,
                rejected,
                sha256(str(soup.find(id="resdtable")).encode()).hexdigest(),
            )
        # Mixed-stay menus can list historical encounters, but the page itself
        # must not switch patients before emitting navigation or detail links.
        self._assert_identity(soup, page.url, patient, longitudinal=True)
        self._observe_lab_categories(soup, page.url, patient)
        if source_type == "profile" and soup.find("table") is None:
            raise InterfaceChangedError("基本資料頁缺少預期表格。")
        final_page = page
        if source_type == "treatment":
            final_page = self._treatment_detail(soup, page, patient, budget)
            soup = BeautifulSoup(final_page.text, "html.parser")
        if preferred_link_title or source_type in {"progress_note", "medication"}:
            anchor = self._clinical_detail_anchor(soup, patient, source_type)
            if anchor is None or not anchor.get("href"):
                raise InterfaceChangedError("找不到目前 encounter 的明細連結。")
            detail_url = urljoin(page.url, str(anchor["href"]))
            if not same_origin_https(detail_url, self.allowed_hosts):
                raise InterfaceChangedError("病歷明細連結離開允許的院內網域。")
            budget.consume()
            final_page = self._get(detail_url)
            soup = BeautifulSoup(final_page.text, "html.parser")
            if source_type == "admission_note" and soup.find("pre") is None:
                raise InterfaceChangedError("Admission note 明細缺少預期內容。")
            if source_type == "medication" and soup.find(id="udorder") is None:
                raise InterfaceChangedError("用藥明細缺少預期結構 #udorder。")
            if source_type == "progress_note" and soup.find("table") is None:
                raise InterfaceChangedError("Progress note 明細缺少預期表格。")

        self._assert_identity(
            soup,
            final_page.url,
            patient,
            need_case=source_type
            in {
                "vital_signs",
                "progress_note",
                "medication",
                "admission_note",
                "weight",
                "treatment",
            },
            longitudinal=source_type.startswith("lab_"),
        )
        if source_type in {"weight", "treatment"}:
            if source_type == "weight" and canonical_url(page.url) != canonical_url(url):
                raise InterfaceChangedError("體重頁面離開本次住院範圍。")
            pattern = (
                r"體重|身高體重|\b(?:BW|Weight|Wt)\b"
                if source_type == "weight"
                else r"處置|醫囑|治療|項目名稱|\b(?:PICC|IV|CVC|ENDO|CRITICAL)\b|約束"
            )
            texts = []
            for table in soup.find_all("table"):
                body = table_to_tsv(table)
                if not table.find("table") and "\n" in body and re.search(pattern, body, re.I):
                    texts.append(body)
            if not texts:
                raise InterfaceChangedError("缺少可辨識的本次住院明細表格，請核對原文。")
            content = bounded_source("\n".join(texts), 200000)
        else:
            content = self._extract_clinical_text(soup)
        status = "available"
        if expected_id:
            structure = soup.find(id=expected_id)
            data_rows = [
                row
                for row in structure.find_all("tr")
                if any(clean_text(cell.get_text(" ", strip=True)) for cell in row.find_all("td"))
            ]
            if not data_rows:
                status = "empty_unverified"
        if not content:
            if expected_id:
                content = (
                    "[Structured source was present but returned no readable rows; verify in EMR.]"
                )
                status = "empty_unverified"
            else:
                raise InterfaceChangedError("頁面存在但找不到可讀內容。")
        # Profile dates commonly describe birth, not when this source was recorded.
        observed_at = (
            None
            if source_type in {"profile", "report_index", "vital_signs", "weight", "treatment"}
            or source_type.startswith("lab_")
            else self._first_date(content)
        )
        record_id = sha256(final_page.url.encode("utf-8")).hexdigest()[:20]
        return SourceRecord(
            source_type=source_type,
            title=title,
            content=content,
            source_url=final_page.url,
            source_record_id=record_id,
            observed_at=observed_at,
            status=status,
        )

    def _treatment_detail(
        self,
        soup: BeautifulSoup,
        page: _FetchedPage,
        patient: PatientSummary,
        budget: _RequestBudget,
    ) -> _FetchedPage:
        """The known findTrt entry page lists visits. Never treat it as clinical content."""
        if not patient.case_no or canonical_url(page.url) != canonical_url(
            self._url("findTrt", histno=patient.histno)
        ):
            raise InterfaceChangedError("無法核對治療處置清單範圍。")
        links = set()
        for anchor in soup.find_all("a", href=True):
            target = urljoin(page.url, str(anchor["href"]))
            if target.split("?", 1)[0] != self.qemr or "#" in target:
                continue
            params = parse_qsl(urlparse(target).query, keep_blank_values=True)
            q = dict(params)
            if len(params) != 5 or set(q) != {"action", "histno", "caseno", "admdt", "psect"}:
                continue
            if (
                q["action"] != "findTrt"
                or q["histno"] != patient.histno
                or q["caseno"] != patient.case_no
            ):
                continue
            if re.fullmatch(r"[0-9]{6,8}", q["admdt"]) and re.fullmatch(
                r"[A-Za-z0-9_]{1,32}", q["psect"]
            ):
                links.add(canonical_url(target))
        if len(links) != 1:
            self.field_counts["treatment_no_detail"] += 1
            raise InterfaceChangedError("未取得唯一可核對的本次住院處置連結，請查原系統。")
        target = links.pop()
        budget.consume()
        detail = self._get(target)
        if canonical_url(detail.url) != target:
            raise InterfaceChangedError("處置明細回應離開本次住院範圍。")
        return detail

    def _enter_patient_context(
        self, patient: PatientSummary, budget: _RequestBudget
    ) -> PatientSummary:
        return self._verify_context(patient, budget, shift=False)

    def validate_shift(self, patient: PatientSummary) -> PatientSummary:
        """Revalidate a selected encounter before trusting a cached snapshot."""
        self._require_login()
        self._shift_read = True
        budget = _RequestBudget(maximum=6)
        self._active_budget = budget
        try:
            return self._verify_context(patient, budget, shift=True)
        finally:
            self._active_budget = None
            self._shift_read = False

    def _check_context_fields(
        self, selected: PatientSummary, other: PatientSummary, *, ward_page: bool = False
    ) -> str:
        """Return a possible display difference, never authorize it alone."""
        if selected.case_no and other.case_no and selected.case_no != other.case_no:
            raise ContextError("case_changed")
        if selected.name and other.name and selected.name != other.name:
            raise ContextError("name_changed")
        ward_diff = bool(selected.ward and other.ward and selected.ward != other.ward)
        bed_diff = bool(selected.bed and other.bed and selected.bed != other.bed)
        if not (ward_diff or bed_diff):
            return ""
        kind = chart_bed_format(selected, other)
        self.trace.add(
            "context",
            kind or "location_conflict",
            ward_page=int(ward_page),
            ward_diff=int(ward_diff),
            bed_diff=int(bed_diff),
            has_ward=int(bool(other.ward)),
            has_bed=int(bool(other.bed)),
            has_case=int(bool(other.case_no)),
            selected_numeric=int(selected.bed.isdigit()),
            returned_numeric=int(other.bed.isdigit()),
            decorated=int(bool(re.search(r"[^A-Z0-9]", other.bed))),
        )
        if not kind:
            raise ContextError("transfer")
        return kind

    def _recheck_ward(
        self, selected: PatientSummary, chart: PatientSummary, budget: _RequestBudget
    ) -> PatientSummary:
        """Read one fresh ward page, before entering the selected chart.

        Use raw parsed rows to detect duplicate charts and double-booked beds
        before any list deduplication. Never reuse the user's previous results.
        """
        self.trace.add(
            "context",
            "ward_recheck",
            has_ward=int(bool(chart.ward)),
            has_bed=int(bool(chart.bed)),
            has_case=int(bool(chart.case_no)),
        )
        if (
            not selected.histno
            or not selected.bed
            or not re.fullmatch(r"[A-Za-z0-9]{1,12}", selected.ward)
            or selected.ward == "0"
        ):
            raise ContextError("location_missing")
        budget.consume()
        target = self._roster_url(ward=selected.ward)
        page = self._get(target)
        if page.url != target:
            raise ContextError("ward_scope")
        try:
            roster = self._parser.parse(page.text, page.url)
        except InterfaceChangedError as exc:
            raise ContextError("ward_incomplete") from exc
        rows = roster.patients
        matches = [p for p in rows if p.histno == selected.histno]
        occupants = [
            p for p in rows if p.ward == selected.ward and bed_key(p.bed) == bed_key(selected.bed)
        ]
        self.trace.add(
            "context",
            "ward_result",
            rows=len(rows),
            matches=len(matches),
            occupants=len(occupants),
            skipped=roster.row_counts.get("skipped", 0),
            declared=roster.declared_total,
        )
        if (
            roster.warnings
            or roster.next_url
            or (roster.declared_total is not None and roster.declared_total != len(rows))
            or any(not p.bed or not p.ward for p in rows)
        ):
            raise ContextError("ward_incomplete")
        if not matches:
            raise ContextError("ward_absent")
        if len(matches) != 1 or len(occupants) > 1:
            raise ContextError("ward_ambiguous")
        current = matches[0]
        self._check_context_fields(selected, current, ward_page=True)
        # Recheck the chart against the live ward even if the original selection
        # did not contain an encounter. Resolve compact labels only in the chart.
        self._check_context_fields(current, chart, ward_page=True)
        if len(occupants) != 1 or any(p.ward != selected.ward for p in rows):
            raise ContextError("ward_scope")
        if not current.case_no:
            raise ContextError("ward_no_case")
        self.trace.add("context", "ward_confirmed")
        return current

    def _verify_context(
        self,
        patient: PatientSummary,
        budget: _RequestBudget,
        *,
        shift: bool,
        by_chart: bool = False,
    ) -> PatientSummary:
        if shift and not (patient.bed and patient.ward):
            raise ContextError("location_missing")
        budget.consume()
        # Use the same minimal context request as the validated lab reader.
        # A form-only response may require the complete chart-search form.
        # Retry only missing structure, never a mismatch or an ambiguous row.
        search = self._get(self._url("findPatient", wd="0", histno=patient.histno))
        try:
            roster = self._parser.parse(search.text, search.url)
        except MissingRosterTable:
            self.field_counts["context_no_table"] += 1
            self.trace.add("context", "fallback", **self._roster_shape(search.text))
            budget.consume()
            search = self._get(self._roster_url(histno=patient.histno))
            try:
                roster = self._parser.parse(search.text, search.url)
            except InterfaceChangedError as exc:
                self.field_counts["context_no_table"] += 1
                self.trace.add("context", "no_table", **self._roster_shape(search.text))
                raise ContextError("no_table") from exc
        self.field_counts["context_unparsed_rows"] += roster.row_counts.get(
            "skipped", len(roster.warnings)
        )
        if roster.warnings:
            self.trace.add("context", "row_layout", **roster.row_counts)
        matches = [p for p in roster.patients if p.histno == patient.histno]
        if (
            len(matches) != 1
            or roster.warnings
            or roster.next_url
            or roster.declared_total is not None
            and roster.declared_total != len(roster.patients)
        ):
            self.field_counts["context_mismatch"] += 1
            reason = (
                "incomplete_roster"
                if roster.warnings
                or roster.next_url
                or (
                    roster.declared_total is not None
                    and roster.declared_total != len(roster.patients)
                )
                else "ambiguous"
                if matches
                else "no_match"
            )
            self.trace.add(
                "context",
                reason,
                matches=len(matches),
                rows=len(roster.patients),
                skipped=roster.row_counts.get("skipped", len(roster.warnings)),
                declared=roster.declared_total,
            )
            raise ContextError(reason)
        current = matches[0]
        # A single-person read is keyed by exact chart and encounter. A
        # chart search can return a descriptive bed cell without either
        # ward or encounter. It cannot prove a transfer or a bed assignment.
        unstructured = unstructured_chart_bed(current)
        encounter_only = unstructured and not shift
        if by_chart:
            # A location discrepancy must never override an identity discrepancy.
            encounter_only = (
                not (
                    patient.bed
                    and patient.ward
                    and (patient.ward, patient.bed) == (current.ward, current.bed)
                )
                or unstructured
            )
            if encounter_only:
                current = replace(current, ward="", bed="")
        if unstructured:
            self.trace.add("context", "bed_unstructured")
            current = replace(current, bed="")
        try:
            formatting = self._check_context_fields(patient, current)
            if not encounter_only and (
                formatting
                or (patient.ward and not current.ward)
                or (patient.bed and not current.bed)
            ):
                current = self._recheck_ward(patient, current, budget)
        except ContextError as exc:
            self.field_counts["context_mismatch"] += 1
            self.trace.add("context", exc.reason)
            raise
        budget.consume()
        context = self._get(self._url("findEmr", histno=patient.histno))
        soup = BeautifulSoup(context.text, "html.parser")
        if not clean_text(soup.get_text(" ", strip=True)):
            raise ContextError("context_empty")
        # Check the chart before probing any secondary selector, then check the
        # resolved encounter as well, even when the original row lacked a case.
        patient = replace(patient, case_no=current.case_no or patient.case_no)
        self._assert_identity(soup, context.url, patient)
        case_no = current.case_no
        selector_reason = "case_missing"
        if not case_no:
            case_no, selector_reason = self._resolve_case_no(patient, budget)
        if patient.case_no and patient.case_no != case_no:
            self.field_counts["context_mismatch"] += 1
            raise ContextError("case_changed" if case_no else selector_reason)
        if not case_no and (by_chart or shift or encounter_only):
            self.field_counts["context_mismatch"] += 1
            raise ContextError(selector_reason)
        if case_no and not patient.case_no:
            patient = replace(patient, case_no=case_no)
            self._assert_identity(soup, context.url, patient)
        patient = replace(patient, encounter_only=encounter_only)
        if encounter_only:
            self.trace.add("context", "encounter_only", has_case=1)
        self._observe_lab_categories(soup, context.url, patient)
        self.field_counts["context_confirmed"] += 1
        self.trace.add("context", "ok", has_case=int(bool(patient.case_no)))
        return patient

    def _resolve_case_no(self, patient: PatientSummary, budget: _RequestBudget) -> tuple[str, str]:
        budget.consume()
        page = self._get(self._url("findPbv", histno=patient.histno))
        soup = BeautifulSoup(page.text, "html.parser")
        self._assert_identity(soup, page.url, patient)
        options = soup.find_all("option", value=True)
        active, unknown, closed = set(), set(), set()
        invalid = 0
        unparsed_selects = set()
        encounter_selects = set()
        for option in options:
            raw = str(option["value"]).strip()
            params = parse_qsl(urlparse(raw).query or raw.lstrip("?&"), keep_blank_values=True)
            if any(
                k.lower() in {"histno", "hisid", "phistnum", "adistno", "mrn", "chartno"}
                and value != patient.histno
                for k, value in params
            ):
                self.trace.add("selector", "identity")
                raise ContextError("identity")
            values = {value for k, value in params if k.lower() in {"caseno", "case", "adicase"}}
            # Some selects put the encounter directly in the value. Only
            # recognize this in an explicitly named encounter selector.
            parent = option.find_parent("select")
            if (
                not values
                and parent
                and str(parent.get("name", "")).lower() in {"caseno", "adicase"}
                and raw not in {"", "0", "-1"}
            ):
                values.add(raw)
            if not values:
                if raw not in {"", "0", "-1"}:
                    unparsed_selects.add(id(parent))
                continue
            encounter_selects.add(id(parent))
            label = option.get_text(" ", strip=True)
            if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9-]{4,24}", next(iter(values))):
                invalid += 1
                continue
            value = values.pop()
            discharged = bool(
                re.search(
                    r"已出院|已結案|(?:^|\s)結案(?:$|\s)|(?<!not )\bdischarged\b", label, re.I
                )
            )
            current = bool(
                re.search(
                    r"住院中|尚未出院|未出院|本次住院|目前住院|\bcurrent admission\b", label, re.I
                )
            )
            if (discharged and current) or re.search(
                r"非住院中|非本次住院|not (?:the )?current admission", label, re.I
            ):
                invalid += 1
            elif discharged:
                closed.add(value)
            elif current:
                active.add(value)
            else:
                unknown.add(value)
        invalid += len(unparsed_selects & encounter_selects)
        candidates = active | unknown
        reason = "case_missing"
        resolved = ""
        if invalid or closed & candidates:
            reason = "case_format"
        elif len(active) == 1 and not (unknown - active):
            resolved = next(iter(active))
            reason = "selected_current"
        elif len(candidates) == 1 and not closed:
            resolved = next(iter(candidates))
            reason = "selected_unique"
        elif candidates:
            reason = "case_multiple"
        elif closed:
            reason = "case_closed"
        elif options:
            reason = "case_format"
        self.trace.add(
            "selector",
            reason,
            options=len(options),
            open=len(active),
            closed=len(closed),
            unknown=len(unknown),
            invalid=invalid,
            candidates=len(candidates),
        )
        return resolved, reason

    def _get(self, url: str) -> _FetchedPage:
        self._check_cancelled()
        try:
            return self._raw_get(url, use_limiter=True)
        except requests.Timeout:
            # One idempotent retry, paced and accounted for like any other read.
            self._check_cancelled()
            if self._active_budget is not None:
                self._active_budget.consume()
            return self._raw_get(url, use_limiter=True)

    def _raw_get(self, url: str, *, use_limiter: bool) -> _FetchedPage:
        self._check_cancelled()
        if not same_origin_https(url, self.allowed_hosts):
            raise EMRError("已封鎖非院內允許網域的請求。")
        original_url = url
        query = {key.lower(): values for key, values in parse_qs(urlparse(url).query).items()}
        histno = self._result_histno or query.get("histno", [""])[0]
        detail_request = report_detail_url(url, url, histno) is not None
        result_request = query.get("action", [""])[0].lower() in {"findres", "findresd"}
        note_request = getattr(self, "_note_request", False)
        protected = detail_request or result_request or note_request
        try:
            for hop in range(6):
                self._check_cancelled()
                if use_limiter:
                    self._limiter.wait()
                self._check_cancelled()
                response = self.session.get(
                    url,
                    timeout=(4, 8) if self._shift_read else (10, 45),
                    allow_redirects=not protected,
                )
                if note_request and response.status_code in {404,405}:
                    raise InterfaceChangedError("本頁未提供病歷明細。")
                response.raise_for_status()
                if not protected or response.status_code not in {301, 302, 303, 307, 308}:
                    break
                target = urljoin(url, response.headers.get("Location", ""))
                if self._looks_like_login("", target):
                    self._discard_session()
                    raise LoginError("院內登入 session 已逾時，請重新登入。")
                allowed = not note_request and (
                    same_report_identity(original_url, target, histno)
                    if detail_request
                    else same_result_scope(original_url, target, histno)
                )
                if not allowed:
                    raise InterfaceChangedError(
                        "檢驗／報告重新導向離開已核對的唯讀病人範圍，已停止。"
                    )
                if hop == 5 or target == url:
                    raise InterfaceChangedError("檢驗／報告重新導向重複或超過安全上限，已停止。")
                if self._active_budget is not None:
                    self._active_budget.consume()
                url = target
        except requests.Timeout:
            # A timeout is not evidence of a logout. Callers can preserve other sources.
            raise
        except requests.RequestException as exc:
            if self._logged_in:
                self._discard_session()
                raise LoginError("院內連線中斷；舊 session 已丟棄，請重新登入後再試。") from exc
            raise
        if not same_origin_https(response.url, self.allowed_hosts):
            self._discard_session()
            raise LoginError("院內請求被導向非允許網域；已停止並丟棄 session。")
        if note_request and canonical_url(original_url) != canonical_url(response.url):
            raise InterfaceChangedError("病歷回應範圍不符。")
        if (
            protected
            and not note_request
            and not (
                same_report_identity(original_url, response.url, histno)
                if detail_request
                else same_result_scope(original_url, response.url, histno)
            )
        ):
            raise InterfaceChangedError("檢驗／報告回應離開已核對的唯讀病人範圍。")
        text = self._decode(response)
        if self._looks_like_login(text, response.url) and self._logged_in:
            self._discard_session()
            raise LoginError("院內登入 session 已逾時，請重新登入。")
        if self._looks_like_block_or_error(text, response.url):
            self._discard_session()
            raise LoginError("院內系統回傳異常存取／錯誤頁；已停止請求並丟棄 session。")
        return _FetchedPage(text=text, url=response.url)

    @staticmethod
    def _configure_session(session: requests.Session) -> None:
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36 WardLens/0.1"
                )
            }
        )

    def _validate_login_response(self, response: requests.Response, text: str) -> None:
        if not same_origin_https(response.url, self.allowed_hosts):
            raise LoginError("入口網回應被導向非允許網域，已停止登入。")
        if self._looks_like_block_or_error(text, response.url):
            raise LoginError("入口網回傳異常存取／錯誤頁，已停止登入。")

    def _discard_session(self) -> None:
        self._logged_in = False
        try:
            self.session.close()
        finally:
            self.session = requests.Session()
            self._configure_session(self.session)

    @staticmethod
    def _decode(response: requests.Response) -> str:
        encodings = []
        if response.encoding and response.encoding.lower() not in {"iso-8859-1", "ascii"}:
            encodings.append(response.encoding)
        encodings.extend(["utf-8", "cp950", "big5"])
        best = ""
        best_score: tuple[int, int] | None = None
        for encoding in dict.fromkeys(encodings):
            try:
                decoded = response.content.decode(encoding, errors="replace")
            except LookupError:
                continue
            score = (decoded.count("�"), decoded.count("Ã") + decoded.count("¤"))
            if best_score is None or score < best_score:
                best, best_score = decoded, score
        return best or response.text

    def _extract_safe_handoff(self, html: str, base_url: str) -> str | None:
        soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.find_all("a", href=True):
            candidate = urljoin(base_url, str(anchor["href"]))
            if same_origin_https(candidate, self.allowed_hosts):
                return candidate
        for match in re.finditer(r"https://(?:eip|web9)\.vghtpe\.gov\.tw/[^\"'<>\s]+", html):
            candidate = match.group(0)
            if same_origin_https(candidate, self.allowed_hosts):
                return candidate
        script_patterns = (
            r"(?:window\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
            r"window\.open\(\s*['\"]([^'\"]+)['\"]",
        )
        for pattern in script_patterns:
            for match in re.finditer(pattern, html, re.I):
                candidate = urljoin(base_url, match.group(1))
                if same_origin_https(candidate, self.allowed_hosts):
                    return candidate
        stripped = html.strip().strip("'\"; \r\n")
        if stripped.startswith("/"):
            candidate = urljoin(base_url, stripped)
            if same_origin_https(candidate, self.allowed_hosts):
                return candidate
        return None

    @staticmethod
    def _looks_like_login(text: str, url: str) -> bool:
        path = urlparse(url).path.lower()
        lowered = text.lower()
        visible = clean_text(BeautifulSoup(text, "html.parser").get_text(" ", strip=True)).lower()
        markers = (
            "請重新登入",
            "登入逾時",
            "登入已逾時",
            "session expired",
            "please log in again",
        )
        return (
            "login.php" in path
            or ('id="login_name"' in lowered and 'id="password"' in lowered)
            or any(marker in visible for marker in markers)
        )

    @staticmethod
    def _looks_like_block_or_error(text: str, url: str) -> bool:
        path = urlparse(url).path.lower()
        lowered = clean_text(BeautifulSoup(text, "html.parser").get_text(" ", strip=True)).lower()
        if path.endswith("/error.jsp"):
            return True
        strong_markers = (
            "大量異常存取",
            "異常存取行為",
            "access denied",
            "request rejected",
            "temporarily blocked due to unusual activity",
        )
        return any(marker in lowered for marker in strong_markers)

    @staticmethod
    def _matches_link(url: str, patient: PatientSummary, *, need_case: bool) -> bool:
        found_case = False
        for key, value in parse_qsl(urlparse(url).query, keep_blank_values=True):
            key = key.lower()
            if key in {"histno", "hisid", "phistnum", "adistno", "chartno", "mrn"}:
                if value != patient.histno:
                    return False
            elif key in {"caseno", "case", "adicase", "case_no"}:
                if not patient.case_no or value != patient.case_no:
                    return False
                found_case = True
        return found_case or not need_case

    @classmethod
    def _assert_identity(
        cls,
        soup: BeautifulSoup,
        url: str,
        patient: PatientSummary,
        *,
        need_case: bool = False,
        longitudinal: bool = False,
    ) -> None:
        # Check explicit header identifiers before minimization. Never infer patient
        # identity from unlabeled digits buried in notes or result values.
        if not cls._matches_link(url, patient, need_case=need_case):
            raise IdentityMismatch("回應的病歷號或住院序號不符，已略過。")
        visible = soup.get_text(" ", strip=True)
        charts = re.findall(
            r"(?:病歷(?:號碼?|編號)|\bMRN|\bhistno|\bchart\s*no\.?)\s*[:：#]?\s*(\d{5,12})(?!\d)",
            visible,
            re.I,
        )
        if any(chart != patient.histno for chart in charts):
            raise IdentityMismatch("頁面病歷號與選取病人不符，已略過。")
        if patient.name:
            names = re.findall(
                r"(?:病人姓名|患者姓名|\bpatient\s+name)\s*[:：]\s*([^\s|,;，；]+)", visible, re.I
            )
            if any(name != patient.name and not re.search(r"[○＊*]", name) for name in names):
                raise IdentityMismatch("頁面病人姓名與選取病人不符，已略過。")
        if patient.case_no and not longitudinal:
            cases = re.findall(
                r"(?:住院序號|住院編號|住院號碼?|\bcase\s*no\.?)\s*[:：#]?\s*([a-z0-9-]{4,24})(?![a-z0-9-])",
                visible,
                re.I,
            )
            if any(case != patient.case_no for case in cases):
                raise IdentityMismatch("頁面住院序號不符，已略過。")

    @classmethod
    def _clinical_detail_anchor(
        cls, soup: BeautifulSoup, patient: PatientSummary, source_type: str
    ) -> Tag | None:
        if not patient.case_no:
            return None
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"])
            if href.startswith("#") or not cls._matches_link(href, patient, need_case=True):
                continue
            if re.search(r"(?:delete|save|submit|update|insert|logout|write|remove)", href, re.I):
                continue
            parsed = urlparse(href)
            target = (
                parsed.path
                + " "
                + " ".join(
                    value for key, value in parse_qsl(parsed.query) if key.lower() == "action"
                )
            )
            if source_type == "admission_note":
                if anchor.get("title") == "admnote":
                    return anchor
            elif source_type == "progress_note" and re.search(r"prg|progress", target, re.I):
                return anchor
            elif source_type == "medication" and re.search(r"ud|order|drug", target, re.I):
                return anchor
        return None

    @staticmethod
    def _extract_clinical_text(soup: BeautifulSoup) -> str:
        for unwanted in soup.find_all(["script", "style", "nav"]):
            unwanted.decompose()
        preferred = soup.find(
            id=re.compile(r"RSCONTENT|resdtable|reslist|udorder|tprlist", re.I)
        ) or soup.find("pre")
        container = preferred if preferred is not None else soup
        if container.get("id", "").lower() == "resdtable":
            # Known cumulative-result layout: first data cell is result date.
            # Normalize compact / YY dates here before residual identifier scans,
            # not by interpreting every long number in clinical text as a date.
            for row in container.find_all("tr"):
                cells = row.find_all("td", recursive=False)
                targets = cells[:1] if cells else row.find_all("th", recursive=False)
                for cell in targets:
                    original = clean_text(cell.get_text(" ", strip=True))
                    normalized = normalize_result_date(original)
                    if normalized != original:
                        cell.clear()
                        cell.append(normalized)
        if container.name == "table":
            content = table_to_tsv(container)
        else:
            # Preserve narrative and every top-level table, not just the first
            # header table on a report page. Child tables are handled by parents.
            for table in list(container.find_all("table")):
                if table.find_parent("table") is None:
                    table.replace_with("\n" + table_to_tsv(table) + "\n")
            content = container.get_text("\n", strip=False)
        # Do not collapse TSV separators: they bind dates, results and units.
        lines = [line.strip(" \r\n") for line in content.splitlines() if line.strip()]
        return bounded_source("\n".join(lines), 200000)

    @staticmethod
    def _first_date(text: str) -> datetime | None:
        pattern = r"(?<!\d)(\d{2,4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)"
        for match in re.finditer(pattern, text):
            year, month, day = (int(part) for part in match.groups())
            if year == 0:
                continue
            if len(match.group(1)) < 4:
                year += 1911
            try:
                # Never send a naive historical date through OS localtime/mktime:
                # Windows raises OSError(22) for negative Unix timestamps.
                return datetime(year, month, day, tzinfo=EMR_TIMEZONE)
            except ValueError:
                continue
        return None

    def _url(self, action: str, **params: str) -> str:
        values = {"action": action, **{key: value for key, value in params.items() if value}}
        return f"{self.qemr}?{urlencode(values)}"

    def _require_login(self) -> None:
        if not self._logged_in:
            raise LoginError("尚未登入院內系統。")

    @staticmethod
    def _deduplicate(patients: list[PatientSummary]) -> list[PatientSummary]:
        unique: dict[tuple[str, str], PatientSummary] = {}
        for patient in patients:
            unique.setdefault((patient.histno, patient.case_no), patient)
        return list(unique.values())

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(
            exc, (InterfaceChangedError, RequestBudgetExceeded, LoginError, IncompleteFetchError)
        ):
            return str(exc)
        if isinstance(exc, requests.RequestException):
            return "網路請求失敗或逾時。"
        return "解析失敗；院內介面可能已變更。"
