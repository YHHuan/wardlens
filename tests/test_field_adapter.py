"""Fabricated examples of alternate VGH roster, lab and detail layouts."""

from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
from bs4 import BeautifulSoup

from wardlens.emr.base import IncompleteFetchError, InterfaceChangedError
from wardlens.emr.parsers import PatientListParser
from wardlens.emr.vgh import VGHReadOnlyAdapter, _FetchedPage, _RequestBudget
from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary

PATIENT = PatientSummary("90000011", "測試甲", "X22", "03", "38", "F", "SYNTH001")
TABLE = """<div id=patlist><table><tr><td>病房床號</td><td>姓名</td><td>病歷號碼</td><td>年齡/性別</td><td>住院序號</td></tr>
<tr><td><input type=checkbox></td><td>X22-03 [DRG 住院天數 差額]</td><td>(N) 測試甲</td>
<td><a href="?histno=90000011">90000011</a></td><td>38/F</td><td>SYNTH001</td></tr></table></div>"""


@pytest.mark.parametrize("code", ["DOC0123B", "0123B", "0123", "doc0123b"])
def test_doctor_light_and_extra_selection_cell(monkeypatch, code):
    a = VGHReadOnlyAdapter()
    a._logged_in = True
    calls = []

    def get(url):
        calls.append(parse_qs(urlparse(url).query))
        return _FetchedPage(TABLE, url)

    monkeypatch.setattr(a, "_get", get)
    result = a.search_patients(doctor_id=code)
    assert len(calls) == 1 and calls[0]["wd"] == ["0"] and calls[0]["drid"] == ["0123"]
    assert result.complete and result.patients == [PATIENT]
    assert a.field_counts["doctor_rows"] == 1
    assert "0123" not in str(a.field_counts)


def test_identity_conflicts_and_structure_failures_counted(monkeypatch):
    a = VGHReadOnlyAdapter()
    a._logged_in = True
    monkeypatch.setattr(
        a,
        "_get",
        lambda url: _FetchedPage(TABLE.replace("histno=90000011", "histno=90000012"), url),
    )
    result = a.search_patients(doctor_id="0123")
    assert not result.complete and not result.patients
    assert a.field_counts["doctor_unparsed_rows"] == a.field_counts["doctor_no_rows"] == 1
    monkeypatch.setattr(a, "_get", lambda url: _FetchedPage("<form></form>", url))
    with pytest.raises(InterfaceChangedError):
        a.search_patients(doctor_id="0123")
    assert a.field_counts["doctor_no_table"] == 1
    with pytest.raises(InterfaceChangedError):
        PatientListParser().parse(TABLE + TABLE, "https://example.invalid")


def test_minimal_recheck_can_recover_missing_table_but_not_changed_identity(monkeypatch):
    a = VGHReadOnlyAdapter()
    a._logged_in = True
    calls = []

    def get(url):
        q = parse_qs(urlparse(url).query, keep_blank_values=True)
        calls.append(q)
        if q["action"] == ["findEmr"]:
            return _FetchedPage("病歷號：90000011", url)
        return _FetchedPage(TABLE if "pidno" in q else "<form/>", url)

    monkeypatch.setattr(a, "_get", get)
    assert a.validate_shift(PATIENT) == PATIENT
    assert set(calls[0]) == {"action", "wd", "histno"} and "drid" in calls[1]
    assert a.field_counts["context_no_table"] == a.field_counts["context_confirmed"] == 1
    monkeypatch.setattr(a, "_get", lambda url: _FetchedPage(TABLE.replace("X22-03", "X22-10"), url))
    with pytest.raises(IncompleteFetchError):
        a.validate_shift(PATIENT)
    assert a.field_counts["context_mismatch"] == 1


def test_annual_detail_uses_index_case_and_name_but_keeps_current_encounter(monkeypatch):
    a = VGHReadOnlyAdapter()
    b = PatientBundle(PATIENT, fetched_at=datetime(2026, 10, 16, tzinfo=EMR_TIMEZONE))
    index = """<table id=reslist><tr><th>申請序號</th><th>項目名稱</th><th>報告日期</th><th>報告醫師(燈號)</th></tr>
    <tr><td>REQ_SECRET</td><td><a href="?action=findRes&histno=90000011&caseno=OLDER456&entry=-&frpdt=2026-10-15&ordseq=1&partno=1&rcpdt=-&reqno=FAKE&tmonth=2026">CXR</a></td><td>115年10月15日</td><td>STAFF_SECRET</td></tr>
    <tr><td>1</td><td>Other</td><td>2026/10/01</td></tr>
    <tr><td>2</td><td>Other</td><td>unknown</td></tr>
    <tr><td>3</td><td><a href="?action=findRes&histno=90000012&caseno=OLD">wrong</a></td><td>2026/10/15</td></tr></table>"""

    def get(url):
        if "reqno=" in url:
            return _FetchedPage("<pre>住院序號：OLDER456 synthetic report</pre>", url)
        return _FetchedPage(index, url)

    monkeypatch.setattr(a, "_get", get)
    a._fetch_report_history(b, _RequestBudget(8), recent=True)
    assert b.patient == PATIENT and b.records_of("report")[0].title == "CXR"
    assert "SECRET" not in b.records_of("report_index")[0].content
    for key in [
        "report_no_link",
        "report_bad_link",
        "report_unknown_date",
        "report_out_of_window",
        "report_candidates",
        "report_loaded",
    ]:
        assert b.coverage[key] == 1 and a.field_counts[key] == 1
    with pytest.raises(InterfaceChangedError):
        a._report_patient("?action=findRes&caseno=OTHER", PATIENT)


def test_treatment_bound_to_current_case_and_exact_detail(monkeypatch):
    a = VGHReadOnlyAdapter()
    url = a._url("findTrt", histno=PATIENT.histno)
    links = """<a href="?action=findTrt&caseno=SYNTH001&histno=90000011&admdt=20261015&psect=A">Current</a>"""
    page = _FetchedPage(links, url)

    def fail(_):
        pytest.fail("unverified detail fetched")

    monkeypatch.setattr(a, "_get", fail)
    for invalid in [
        links.replace("SYNTH001", "OLDER001"),
        links.replace("90000011", "90000012"),
        links.replace("psect=A", "psect=A&mode=update"),
        links + links.replace("psect=A", "psect=B"),
    ]:
        with pytest.raises(InterfaceChangedError):
            a._treatment_detail(
                BeautifulSoup(invalid, "html.parser"), page, PATIENT, _RequestBudget(1)
            )
    assert a.field_counts["treatment_no_detail"] == 4
