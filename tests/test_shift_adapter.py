"""No live EMR access. Exercise serialized snapshots against in-memory HTML."""

from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from bs4 import BeautifulSoup

from wardlens.emr.base import IncompleteFetchError, InterfaceChangedError, LoginError
from wardlens.emr.parsers import PatientListParser
from wardlens.emr.vgh import VGHReadOnlyAdapter
from wardlens.models import EMR_TIMEZONE, PatientSummary

PATIENT = PatientSummary("90000123", "測試甲", "A12", "08", case_no="CASE0001")


def roster(*patients):
    cells = "".join(
        f"<tr><td>{p.ward}</td><td>{p.bed}</td><td>{p.name}</td>"
        f'<td><a href="?histno={p.histno}">{p.histno}</a></td><td>{p.case_no}</td></tr>'
        for p in patients
    )
    return (
        f'共 {len(patients)} 人<table id="patlist"><thead><tr><th>病房</th><th>病床號</th>'
        f"<th>姓名</th><th>病歷號</th><th>住院序號</th></tr></thead><tbody>{cells}</tbody></table>"
    )


class FakeHospital(requests.Session):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.patients = [PATIENT]
        self.options = ["CASE0001"]
        self.timeout_action = ""
        self.context_header = "病歷號：90000123"
        self.vitals_header = ""
        self.rejected_action = ""
        self.timeout_count = 0
        self.years = ["2021"]
        self.ignore_period = False

    def get(self, url, **kwargs):
        query = parse_qs(urlparse(url).query)
        action = query["action"][0]
        self.calls.append((action, query))
        if action == self.timeout_action:
            self.timeout_count += 1
            raise requests.Timeout("timeout")
        response = requests.Response()
        response.url = url
        response.status_code = 200
        response.encoding = "utf-8"
        if action == self.rejected_action:
            html = "系統偵測大量異常存取"
        elif action == "findPatient":
            html = roster(*self.patients)
        elif action == "findEmr":
            html = self.context_header
        elif action == "findVts":
            html = "<table><tr><th>日期</th><th>體重 kg</th></tr><tr><td>2026/12/01</td><td>65</td></tr></table>"
        elif action == "findTrt":
            if "caseno" in query:
                html = "<table><tr><th>治療處置</th></tr><tr><td>PICC</td></tr></table>"
            else:
                html = '<a href="?action=findTrt&histno=90000123&caseno=CASE0001&admdt=20261201&psect=TEST">Synthetic</a>'
        elif action == "findPba":
            html = "<table><tr><td>synthetic profile</td></tr></table>"
        elif action == "findPbv":
            html = "".join(f'<option value="?caseno={c}">{c}</option>' for c in self.options)
        elif action == "findTpr":
            html = (
                self.vitals_header
                + '<table id="tprlist"><tr><td>2026/12/01 38.2 °C</td></tr></table>'
            )
        elif action == "findResd":
            period = query["resdtmonth"][0]
            year = period if len(period) == 4 and not self.ignore_period else "2026"
            options = "".join(f'<option value="{y}">{y}</option>' for y in self.years)
            html = f'<select name="resdtmonth">{options}</select><table id="resdtable"><tr><td>{year}/12/01</td><td>13</td></tr></table>'
        elif action in {"findUd", "findAdm", "findPrg"}:
            html = f'<a title="admnote" href="?action={action}Detail&caseno=CASE0001">details</a>'
        elif action.endswith("Detail"):
            html = (
                '<pre>synthetic note</pre><table id="udorder"><tr><td>synthetic</td></tr></table>'
            )
        elif action == "findRes" and "tmonth" in query:
            day = datetime.now(EMR_TIMEZONE).date()
            rows = "".join(
                f'<tr><td><a href="?action=findRes&report={idx}">{title}</a></td><td>{day}</td></tr>'
                for idx, title in enumerate(["a", "b", "c", "d", "Blood culture"])
            )
            html = f'<table id="reslist"><tr><th>項目</th><th>報告日期</th></tr>{rows}</table>'
        else:
            assert action == "findRes" and "report" in query
            html = "<pre>No growth to date</pre>"
        response._content = html.encode()
        return response


@pytest.fixture
def adapter():
    client = VGHReadOnlyAdapter(session=FakeHospital())
    client._logged_in = True
    client._limiter.wait = lambda: None
    return client


def test_ward_bed_and_encounter_from_separate_or_combined_columns():
    html = (
        roster(PATIENT)
        .replace("<th>病房</th><th>病床號</th>", "<th>病房床號</th>")
        .replace("<td>A12</td><td>08</td>", "<td>A12-08</td>")
    )
    p = PatientListParser().parse(html, "https://web9.vghtpe.gov.tw/list").patients[0]
    assert (p.ward, p.bed, p.case_no) == ("A12", "08", PATIENT.case_no)


def test_doctor_and_ward_use_single_existing_roster_query(adapter):
    result = adapter.search_patients(doctor_id="TEST", ward="A12")
    assert result.complete and result.patients[0].location == "A12-08"
    assert adapter.session.calls[0][1]["drid"] == ["TEST"]
    assert adapter.session.calls[0][1]["wd"] == ["A12"]


def test_ambiguous_histno_returns_no_first_match(adapter):
    adapter.session.patients = [replace(PATIENT, case_no="OLD123"), PATIENT]
    result = adapter.search_patients(histnos=[PATIENT.histno])
    assert not result.complete and not result.patients and result.warnings
    with pytest.raises(IncompleteFetchError):
        adapter.fetch_shift(PATIENT)


@pytest.mark.parametrize(
    "changed",
    [
        dict(case_no="NEW123"),
        dict(ward="B12"),
        dict(bed="09"),
        dict(histno="1900001230"),
        dict(name="測試乙"),
    ],
)
def test_transfer_readmission_or_chart_substring_rejected_before_clinical_reads(adapter, changed):
    adapter.session.patients = [replace(PATIENT, **changed)]
    with pytest.raises(IncompleteFetchError):
        adapter.validate_shift(PATIENT)
    assert [row[0] for row in adapter.session.calls] == ["findPatient"]


def test_missing_case_is_resolved_only_when_unique(adapter):
    missing = replace(PATIENT, case_no="")
    adapter.session.patients = [missing]
    adapter.session.options = ["OLD123", PATIENT.case_no]
    with pytest.raises(IncompleteFetchError):
        adapter.fetch_shift(missing)
    assert "findTpr" not in [row[0] for row in adapter.session.calls]
    adapter.session.options = [PATIENT.case_no]
    assert adapter.validate_shift(missing) == PATIENT


@pytest.mark.parametrize(
    "action,kind",
    [("findPrg", "progress_note"), ("findUd", "medication"), ("findAdm", "admission_note")],
)
def test_unrelated_or_substring_case_link_never_used(adapter, action, kind):
    soup = BeautifulSoup(
        "".join(
            f'<a title="admnote" href="?action={action}&caseno={value}">details</a>'
            for value in ("OLD123", "CASE00010", "CASE0001&histno=90000124")
        ),
        "html.parser",
    )
    assert adapter._clinical_detail_anchor(soup, PATIENT, kind) is None


def test_recent_vitals_first_and_limited_culture_priority(adapter):
    partial = []
    snapshot = adapter.fetch_shift(PATIENT, on_vitals=partial.append)
    assert [item[0] for item in adapter.session.calls][:3] == ["findPatient", "findEmr", "findTpr"]
    assert [r.source_type for r in partial[0].records] == ["vital_signs"]
    assert partial[0].coverage["provisional"] and "provisional" not in snapshot.coverage
    assert len(snapshot.records_of("report")) == 3
    assert snapshot.records_of("report")[0].title == "Blood culture"
    assert not snapshot.coverage["report_details_complete"]
    assert snapshot.coverage["requests"] <= 21
    assert snapshot.records_of("admission_note", "progress_note", "medication")
    assert [q["resdtmonth"] for action, q in adapter.session.calls if action == "findResd"] == [
        ["1"],
        ["1"],
    ]


def test_timeout_retry_preserves_partial_records_and_session(adapter):
    adapter.session.timeout_action = "findResd"
    snapshot = adapter.fetch_shift(PATIENT, urgent=True)
    assert adapter.session.timeout_count == 4 and adapter.logged_in
    assert snapshot.coverage["failed_sources"] == ["lab_cbc", "lab_chemistry"]
    assert snapshot.records_of("vital_signs") and snapshot.records_of("medication")
    assert "findRes" not in [row[0] for row in adapter.session.calls]
    assert snapshot.coverage["requests"] <= 12


def test_block_response_drops_session_without_retry(adapter):
    session = adapter.session
    session.rejected_action = "findTpr"
    with pytest.raises(LoginError):
        adapter.fetch_shift(PATIENT)
    assert not adapter.logged_in
    assert [a for a, _ in session.calls].count("findTpr") == 1


def test_yield_to_urgent_between_sources_and_reset_callback(adapter):
    partial = []
    stopped = adapter.fetch_shift(
        PATIENT, on_vitals=partial.append, should_yield=lambda: bool(partial)
    )
    assert stopped.coverage["yielded"] and stopped.records_of("vital_signs")
    assert adapter.session.calls[-1][0] == "findTpr"
    urgent = adapter.fetch_shift(PATIENT, urgent=True)
    assert urgent.records_of("medication") and not urgent.coverage["yielded"]


def test_wrong_header_discards_vitals(adapter):
    adapter.session.vitals_header = "病歷號：1900001230"
    result = adapter.fetch_shift(PATIENT, urgent=True)
    assert not result.records_of("vital_signs")
    assert result.coverage["failed_sources"] == ["vital_signs"]


def test_full_load_can_request_two_years(adapter):
    adapter.settings.lab_lookback_months = 24
    result = adapter.fetch_patient_bundle(PATIENT)
    assert result.lookback_months == 24
    assert all(q["resdtmonth"] == ["24"] for a, q in adapter.session.calls if a == "findResd")
    years = {q["tmonth"][0] for a, q in adapter.session.calls if a == "findRes" and "tmonth" in q}
    year = datetime.now(EMR_TIMEZONE).year
    assert years == {str(year - i) for i in range(3)}


def test_observed_year_revalidated_and_isolated(adapter):
    assert adapter.fetch_shift(PATIENT, urgent=True).coverage["available_lab_years"] == [2021]
    adapter.session.calls.clear()
    annual = adapter.fetch_patient_bundle(PATIENT, history_year=2021)
    assert annual.lookback_months is None
    assert annual.coverage["selected_year"] == 2021
    assert all(
        "2021-12-01" in record.content for record in annual.records_of("lab_cbc", "lab_chemistry")
    )
    assert len(annual.records_of("lab_cbc", "lab_chemistry")) == 2
    assert [query["tmonth"] for action, query in adapter.session.calls if action == "findRes"] == [
        ["2021"]
    ]
    adapter.session.calls.clear()
    adapter.session.years = []
    with pytest.raises(IncompleteFetchError):
        adapter.fetch_patient_bundle(PATIENT, history_year=2021)
    assert not any("2021" in str(query) for _, query in adapter.session.calls)


def test_server_falls_back_to_unrelated_year(adapter):
    adapter.session.ignore_period = True
    annual = adapter.fetch_patient_bundle(PATIENT, history_year=2021)
    assert not annual.records_of("lab_cbc", "lab_chemistry")
    assert not annual.coverage["lab_categories_complete"]
    assert any("未能核對指定年度" in warning for warning in annual.warnings)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Report status: Preliminary\nNo growth to date", "preliminary"),
        ("報告狀態\t終報\nNo growth", "final"),
        ("報告階段：待報", "pending"),
        ("No growth to date", "status_unverified"),
        ("No growth, final status not available.", "status_unverified"),
        ("Report status: Preliminary\nReport status: Final", "status_unverified"),
        ("Report status: Not final", "status_unverified"),
    ],
)
def test_culture_stage_needs_an_explicit_unambiguous_header(text, expected):
    assert VGHReadOnlyAdapter._report_stage(text) == expected


def test_missing_case_resolution_rechecks_context_header(adapter):
    missing = replace(PATIENT, case_no="")
    adapter.session.patients = [missing]
    adapter.session.context_header += " 住院序號：OTHER999"
    with pytest.raises(InterfaceChangedError):
        adapter.fetch_shift(missing)
    assert "findTpr" not in [row[0] for row in adapter.session.calls]


def test_staff_name_never_used_as_patient_name():
    html = roster(PATIENT).replace("<th>姓名</th>", "<th>主治醫師姓名</th>")
    p = PatientListParser().parse(html, "https://web9.vghtpe.gov.tw/list").patients[0]
    assert p.name == ""


def test_shift_observed_extra_lab_panels_weight_and_treatment(adapter):
    adapter.session.context_header += """<select name=resdtype>
        <option value=DCHM>一般生化</option><option value=DURIN>尿液</option></select>"""
    snapshot = adapter.fetch_shift(PATIENT)
    assert snapshot.records_of("lab_dchm") and snapshot.records_of("lab_durin")
    assert "PICC" in snapshot.records_of("treatment")[0].content
    assert "65" in snapshot.records_of("weight")[0].content
    assert adapter.field_counts["weight_read"] == adapter.field_counts["treatment_read"] == 1
    assert not snapshot.records_of("weight")[0].observed_at
    query = next(q for a, q in adapter.session.calls if a == "findVts")
    assert query["pbvtype"] == ["HWS"] and query["caseno"] == [PATIENT.case_no]
    assert snapshot.coverage["requests"] <= 21


@pytest.mark.parametrize("code", ["DOC0123B", "0123B", "0123"])
def test_exact_web_clinician_codes_are_not_all_the_same_query(adapter, code):
    adapter.search_patients(doctor_id=code.lower(), exact_doctor=True)
    assert len(adapter.session.calls) == 1
    assert adapter.session.calls[0][1]["drid"] == [code]
    assert code not in str(adapter.trace.snapshot())
    adapter.search_my_patients()
    assert adapter.session.calls[-1][1] == {"action": ["findPatient"], "srnId": ["DRWEBAPP"]}
    assert adapter.field_counts["mine_rows"] == 1


def test_unparsed_roster_shape_drops_text_headers_and_urls(adapter, monkeypatch):
    from wardlens.emr.vgh import _FetchedPage

    page = '<form><input name="drid" value="SECRET_CODE"><table><tr><th>SECRET_NAME</th></tr></table></form>'
    monkeypatch.setattr(adapter, "_get", lambda url: _FetchedPage(page, url))
    with pytest.raises(InterfaceChangedError):
        adapter.search_patients(doctor_id="AA1234")
    trace = adapter.trace.snapshot()
    assert "SECRET" not in str(trace) and "AA1234" not in str(trace)
    assert trace["events"][-1]["event"] == "form_only"
    assert trace["events"][-1]["header_count"] == 1


def set_selector(adapter, monkeypatch, html):
    from wardlens.emr.vgh import _FetchedPage

    adapter.session.patients = [replace(PATIENT, case_no="")]
    original = adapter._get

    def get(url):
        if parse_qs(urlparse(url).query)["action"] == ["findPbv"]:
            return _FetchedPage(html, url)
        return original(url)

    monkeypatch.setattr(adapter, "_get", get)
    return adapter.session.patients[0]


@pytest.mark.parametrize(
    "current",
    [
        '<option value="?caseno=CASE0001">住院中</option>',
        '<select name="caseno"><option value="CASE0001">目前住院</option></select>',
    ],
)
def test_distinguish_explicit_current_stay_and_closed_history(adapter, monkeypatch, current):
    html = '<option selected value="?caseno=OLD0002">已出院</option>' + current
    patient = set_selector(adapter, monkeypatch, html)
    assert adapter.validate_shift(patient) == PATIENT
    event = adapter.trace.snapshot()["events"][-2]
    assert event["event"] == "selected_current" and event["closed"] == 1 and event["open"] == 1
    assert "OLD0002" not in str(event)


@pytest.mark.parametrize(
    ("html", "code"),
    [
        ('<option value="?caseno=OLD0002">已出院</option>', "case_closed"),
        (
            '<option value="?caseno=OLD0002">已出院</option><option selected value="?caseno=CASE0001">1</option>',
            "case_multiple",
        ),
        (
            '<option selected value="?caseno=CASE0001">住院中</option><option value="?caseno=CASE0002">住院中</option>',
            "case_multiple",
        ),
        (
            '<option value="?caseno=CASE0001">住院中</option><option value="?caseno=CASE0002">2</option>',
            "case_multiple",
        ),
        ('<option value="?caseno=CASE0001&histno=90000124">住院中</option>', "identity"),
        ('<option value="CASE0001">住院中</option>', "case_format"),
        ('<option value="?caseno=CASE0001&caseno=CASE0002">住院中</option>', "case_format"),
        ("<p>nothing</p>", "case_missing"),
    ],
)
def test_never_guess_ambiguous_encounter_even_if_first_or_selected(
    adapter, monkeypatch, html, code
):
    from wardlens.emr.field import ContextError

    patient = set_selector(adapter, monkeypatch, html)
    with pytest.raises(ContextError) as error:
        adapter.fetch_shift(patient)
    assert error.value.reason == code
    assert not any(action == "findTpr" for action, _ in adapter.session.calls)
    assert "CASE000" not in str(adapter.trace.snapshot())


def test_roster_placeholder_case_and_new_badge():
    html = roster(replace(PATIENT, case_no="—", name="New 測試甲"))
    assert PatientListParser().parse(html, "https://example.invalid").patients == [
        replace(PATIENT, case_no="")
    ]
