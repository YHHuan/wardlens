"""Synthetic roster layouts. Only explicit, row-local identifiers may resolve."""

from urllib.parse import parse_qs, urlparse

import pytest
from bs4 import BeautifulSoup

from wardlens.emr.parsers import PatientListParser
from wardlens.emr.vgh import VGHReadOnlyAdapter, _FetchedPage


def roster(rows, headers="<th>病房床號</th><th>姓名</th>"):
    return f'<table id="patlist"><thead><tr>{headers}</tr></thead><tbody>{rows}</tbody></table>'


def parse(html):
    return PatientListParser().parse(html, "https://example.invalid/")


@pytest.mark.parametrize(
    "tag,source",
    [
        ('<input name="histno" value="00045678" type="hidden">', "input_key"),
        ('<input name="histno[]" type="checkbox" value="00045678">', "input_key"),
        ('<span data-histno="00045678"></span>', "data_key"),
        (
            """<button onclick="go('qemr.cfm?action=findEmr&amp;histno=00045678')"></button>""",
            "link_key",
        ),
        ('<a href="?action=findEmr&amp;histno=00045678"></a>', "link_key"),
    ],
)
def test_aligned_row_local_sources_preserve_leading_zero(tag, source):
    result = parse(roster(f"<tr><td>A12-02</td><td>測試甲{tag}</td></tr>"))
    assert result.patients[0].histno == "00045678"
    assert result.patients[0].location == "A12-02"
    assert result.row_counts[source] == 1 and not result.warnings


def test_multirow_sort_headers_and_blank_lead():
    result = parse("""<table id=patlist><thead><tr><th rowspan=2>病房床號</th>
    <th colspan=2>基本資料</th></tr><tr><th>姓名</th><th>病歷號 ▲</th></tr></thead>
    <tr><td></td><td>B22-09</td><td>測試甲</td><td>病歷號：90000123</td></tr></table>""")
    assert [(p.histno, p.name, p.location) for p in result.patients] == [
        ("90000123", "測試甲", "B22-09")
    ]


def test_headerless_input_not_taken_from_form_or_neighbor():
    rows = "<tr><td>B22-09</td><td>測試乙 90000123</td></tr>"
    html = '<input name="histno" type="hidden" value="90000123">' + roster(rows * 11)
    result = parse(html)
    assert not result.patients
    assert result.row_counts["no_key"] == 11 and len(result.warnings) == 1
    assert "11 列" in result.warnings[0] and "90000123" not in str(result.row_counts)


def test_mixed_rows_must_not_resolve_conflicting_chart_or_encounter():
    html = roster(
        """<tr data-histno="90000124"><td>A12-02</td><td>測試甲</td><td>90000123</td></tr>
      <tr data-caseno="OLD0001"><td>A12-03</td><td>測試乙<a href="?caseno=CASE0001"></a></td><td>90000125</td></tr>
      <tr><td>A12-04</td><td>測試丙</td><td>90000126</td></tr>""",
        "<th>病房床號</th><th>姓名</th><th>病歷號</th>",
    )
    result = parse(html)
    assert [p.histno for p in result.patients] == ["90000126"]
    assert result.row_counts["chart_conflict"] == result.row_counts["case_conflict"] == 1
    assert len(result.warnings) == 1 and "2 列" in result.warnings[0]


def test_doctor_choices_are_not_patients(monkeypatch):
    adapter = VGHReadOnlyAdapter()
    adapter._logged_in = True
    html = roster(
        "<tr><td>12345678</td><td>測試醫師</td></tr>" * 11, "<th>燈號</th><th>醫師姓名</th>"
    )
    monkeypatch.setattr(adapter, "_get", lambda url: _FetchedPage(html, url))
    result = adapter.search_patients(doctor_id="DOC0123B", exact_doctor=True)
    assert not result.complete and not result.patients
    assert len(result.warnings) <= 2 and "醫師" in result.warnings[0]
    assert adapter.field_counts["doctor_unparsed_rows"] == 11
    trace = adapter.trace.snapshot()
    assert any(x.get("no_key") == 11 and x.get("doctor_header") == 1 for x in trace["events"])
    assert all(w not in str(trace) for w in ("12345678", "測試", "0123B", "https"))


@pytest.mark.parametrize("separate", [True, False])
def test_two_rows_do_not_necessarily_mean_two_forms(separate):
    adapter = VGHReadOnlyAdapter()
    mid = (
        '</table></form><form action="qemr.cfm"><input type=hidden name=action value=findPatient><table>'
        if separate
        else ""
    )
    html = f"""<form><table><tr><td><input name=histno value=SECRET></td></tr>{mid}
     <tr><td><input name=drid></td></tr></table></form>"""
    adapter._observe_lookup_form(BeautifulSoup(html, "html.parser"), adapter.qemr)
    trace = adapter.trace.snapshot()["events"][0]
    assert trace["different_rows"] == 1 and trace["separate_forms"] == int(separate)
    assert "SECRET" not in str(trace)
    q = parse_qs(urlparse(adapter._roster_url(doctor_id="0123B")).query, keep_blank_values=True)
    assert q["drid"] == ["0123B"] and ("histno" in q) == (not separate)
    assert parse_qs(urlparse(adapter._roster_url(histno="90000123")).query)["histno"] == [
        "90000123"
    ]


@pytest.mark.parametrize(
    "attrs",
    ["method=post action=qemr.cfm", "action=https://example.invalid/qemr.cfm", "action=other.cfm"],
)
def test_alternate_form_must_not_change_request_target(attrs):
    adapter = VGHReadOnlyAdapter()
    html = f"<form><input name=histno></form><form {attrs}><input name=drid><input name=action value=findPatient type=hidden></form>"
    adapter._observe_lookup_form(BeautifulSoup(html, "html.parser"), adapter.qemr)
    assert adapter._doctor_fields is None
    assert adapter._roster_url(doctor_id="0123B").startswith(adapter.qemr + "?")


@pytest.mark.parametrize("first", ["<td><img></td>", "<td>1</td>", ""])
def test_six_header_roster_with_status_and_control(first):
    html = roster(
        "".join(
            f"<tr>{first}<td>A12-{i:02}</td><td>(N) 測試甲</td>"
            f'<td><a href="?histno=000100{i:02}">000100{i:02}</a> (住院中)</td>'
            "<td>F</td><td>55</td><td></td></tr>"
            for i in range(1, 12)
        ),
        "<th>床號</th><th>姓名</th><th>病歷號</th><th>性別</th><th>年齡</th><th>其他</th>",
    )
    if first == "<td>1</td>":
        html = html.replace(" (住院中)", "")
    result = parse(html)
    assert not result.warnings and len(result.patients) == 11
    assert result.patients[-1].histno == "00010011"
    assert result.patients[0].location == "A12-01"
    assert result.row_counts["header_width"] == 6


def test_wrong_width_and_mixed_cell_are_not_guessed():
    html = roster(
        "<tr><td>1</td><td>A12-01</td><td>測試甲</td><td>90000120</td></tr>"
        "<tr><td>A12-02</td><td>測試乙</td><td>90000121 (90000122)</td></tr>",
        "<th>床號</th><th>姓名</th><th>病歷號</th>",
    )
    result = parse(html)
    assert not result.patients
    assert result.row_counts["extra_cell"] == result.row_counts["mixed_cell"] == 1
    assert result.row_counts["unaligned"] == result.row_counts["invalid_chart"] == 1
