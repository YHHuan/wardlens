"""Only follow date-labelled, chart-bound, read-only links from clinical indexes."""

import re
from datetime import datetime
from hashlib import sha256
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from wardlens.emr.base import InterfaceChangedError
from wardlens.emr.parsers import same_origin_https, table_to_tsv
from wardlens.emr.report_links import _query, canonical_url
from wardlens.models import EMR_TIMEZONE, SourceRecord
from wardlens.security.deidentify import clean_clinical_headers
from wardlens.services.history import (
    bounded_source,
    months_before,
    normalize_result_date,
    source_dates,
)

KINDS = {
    "opd": ("findOpd", "門診紀錄", r"opd"),
    "admission": ("findAdm", "歷次入院紀錄", r"adm|admission"),
    "progress": ("findPrg", "本次住院病程", r"prg|progress"),
    "medication": ("findUd", "歷次用藥紀錄", r"ud|order|drug"),
}


def matches_report(topic, line):
    pattern = (
        r"電腦斷層|電腦層析|(?<![a-z])(?:hrct|ldct|ct|cta|ccta)(?![a-z])|computed tomography"
        if topic == "ct"
        else r"心臟超音波|心超|心臟超聲|超音波心動|(?<![a-z])(?:tte|tee|lvef|echo(?:cardiogra\w*)?)(?![a-z])"
    )
    return bool(re.search(pattern, line, re.I))


def _link(adapter, page, patient, topic, anchor):
    url = urljoin(page, str(anchor["href"]))
    u = urlparse(url)
    if not same_origin_https(url, adapter.allowed_hosts) or u.netloc != urlparse(page).netloc:
        return
    if not re.fullmatch(r"/emr/(?:[a-z0-9_-]+/)*[a-z0-9_-]+\.cfm", u.path, re.I):
        return
    q = _query(url)
    if not q or q.get("histno") != patient.histno or u.fragment or u.params:
        return
    allowed = {
        "action",
        "histno",
        "case",
        "case_no",
        "caseno",
        "adicase",
        "seq",
        "date",
        "opddt",
        "opddate",
        "admdt",
        "dateid",
        "id",
        "docid",
        "psect",
        "dept",
        "sect",
        "section",
        "drid",
        "time",
        "recno",
        "opdseq",
        "orderseq",
        "prgdt",
        "prgseq",
        "noteid",
        "uddt",
        "orddt",
        "chartdate",
        "tdate",
        "opdno",
        "opdtime",
        "sdate",
        "edate",
        "startdate",
        "enddate",
        "fdate",
        "pdate",
        "vdate",
        "visitdate",
        "visittime",
        "ipddt",
        "disdt",
    }
    if set(q) - allowed or any(not re.fullmatch(r"[a-zA-Z0-9_./: -]{0,80}", v) for v in q.values()):
        return
    action = q.get("action", u.path.split("/")[-1][:-4])
    if not re.fullmatch(
        r"(?:find|show|view|get|read|qry)?(?:"
        + KINDS[topic][2]
        + r")(?:note|detail|record|view|order|data|dtl|rpt|n|list|show)*\d*",
        action,
        re.I,
    ):
        return
    if re.search(
        "delete|save|submit|update|insert|logout|write|remove|redirect|callback|https?:",
        url.split("://", 1)[1],
        re.I,
    ):
        return
    target = adapter._report_patient(url, patient)
    if not adapter._matches_link(url, target, need_case=topic != "opd"):
        return
    if topic == "progress" and target.case_no != patient.case_no:
        return
    if topic == "admission" and anchor.get("title") != "admnote":
        return
    row = anchor.find_parent("tr") or anchor
    text = anchor.get_text(" ", strip=True) + " " + row.get_text(" ", strip=True)
    raw = re.search(r"(?<!\d)(?:\d{2,4}[-./]\d{1,2}[-./]\d{1,2}|\d{7,8})(?!\d)", text)
    days = source_dates(normalize_result_date(raw[0])) if raw else []
    if len(days) == 1:
        return days[0], url, target


def _note_page(adapter, budget, url):
    adapter._check_cancelled()
    budget.consume()
    adapter._note_request = True
    try:
        page = adapter._get(url)
    finally:
        adapter._note_request = False
    if canonical_url(page.url) != canonical_url(url):
        raise InterfaceChangedError("紀錄連結範圍變更。")
    return BeautifulSoup(page.text, "html.parser")


def read_notes(adapter, bundle, budget, topic, existing, *, initial):
    action, label, _ = KINDS[topic]
    patient = bundle.patient
    extra = {"caseno": patient.case_no} if topic == "progress" else {}
    url = adapter._url(action, histno=patient.histno, **extra)
    end = bundle.fetched_at.astimezone(EMR_TIMEZONE).date()
    start = months_before(end, bundle.lookback_months or 12)
    known = {r.source_record_id for r in existing}
    limit = 2 if initial else 12
    count = 0
    try:
        soup = _note_page(adapter, budget, url)
        adapter._assert_identity(soup, url, patient, longitudinal=True)
        root = soup.find(id="list") if topic == "opd" else soup
        links = {}
        for anchor in root.find_all("a", href=True) if root else ():
            link = _link(adapter, url, patient, topic, anchor)
            if not link:
                continue
            day, detail, target = link
            key = sha256(canonical_url(detail).encode()).hexdigest()[:20]
            if day <= end and (initial or day >= start) and key not in known:
                links[key] = (day, detail, target)
        for key, (day, detail, target) in sorted(
            links.items(), key=lambda x: x[1][0], reverse=True
        )[:limit]:
            html = _note_page(adapter, budget, detail)
            adapter._assert_identity(
                html, detail, target, need_case=topic != "opd", longitudinal=topic == "opd"
            )
            node = (
                html.find(id="udorder")
                if topic == "medication"
                else html.find("pre") or html.find("table")
            )
            if not node:
                continue
            text = table_to_tsv(node) if node.name == "table" else node.get_text("\n", strip=True)
            text = clean_clinical_headers(text)[0].strip()
            if not text:
                continue
            when = datetime(day.year, day.month, day.day, tzinfo=EMR_TIMEZONE)
            title = f"{day} {label}（歷史，非現況）"
            adapter._add_checked_record(
                bundle,
                SourceRecord(
                    "history_" + topic,
                    title,
                    bounded_source(text, 4200 if initial else 24000),
                    source_record_id=key,
                    observed_at=when,
                    observed_precision="day",
                    status="historical",
                ),
            )
            count += 1
    except (InterfaceChangedError, requests.Timeout, ValueError):
        bundle.warnings.append(label + "部分頁面無法核對，已停止此來源。")
    bundle.coverage["history_" + topic] = count
    if not count:
        bundle.warnings.append(label + "未取得新的可核對明細，不代表沒有紀錄。")
    elif not initial:
        bundle.warnings.append(label + "只讀索引可核對日期與病歷的連結，每次最多 12 份。")
    adapter.trace.add("history_" + topic, "ok" if count else "partial", read=count)
