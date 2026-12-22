"""Local, bounded excerpts. Preserve source records for independent verification."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from wardlens.models import EMR_TIMEZONE, PatientBundle, SourceRecord
from wardlens.security.deidentify import clean_clinical_headers

_MED_TYPES = {"medication", "medications"}
_STOPPED = {
    "已取消",
    "取消",
    "停用",
    "停藥",
    "已停藥",
    "已停止",
    "已停用",
    "已作廢",
    "作廢",
    "cancelled",
    "canceled",
    "discontinued",
    "stopped",
    "revoked",
}
_ACTIVE = {"使用中", "有效", "執行中", "active", "ongoing"}
_FIELDS = {
    "drug": (
        "學名",
        "藥品學名",
        "generic name",
        "藥品名稱",
        "藥物名稱",
        "藥名",
        "drug",
        "drug name",
        "medication",
        "商品名",
    ),
    "dose": ("劑量", "每次劑量", "dose", "dosage"),
    "unit": ("單位", "劑量單位", "unit"),
    "route": ("途徑", "給藥途徑", "route"),
    "frequency": ("頻次", "頻率", "給藥頻率", "frequency", "freq"),
    "start": (
        "開始日",
        "開始日期",
        "開始時間",
        "開始日時",
        "開始日時間",
        "起始日",
        "起始時間",
        "start",
        "start date",
        "start time",
    ),
    "end": ("結束日", "結束時間", "迄日", "結束日期", "end date", "end time"),
    "status": ("狀態", "醫囑狀態", "用藥狀態", "status", "order status"),
    "reason": ("適應症", "適應證", "用途", "用藥目的", "indication"),
    "note": ("備註", "注意事項", "特殊指示", "註記", "note", "notes", "remarks", "instructions"),
    "rate": ("流速", "速率", "滴速", "輸注速率", "rate", "infusion rate"),
    "first": ("首劑時間", "首次給藥時間", "first administration"),
}
# Match an entire product description only. Neither a vehicle for another drug
# nor an explicit rate, bolus, flush, indication or other instruction is routine.
_SALINE = re.compile(
    r"(?:0\.9\s*%\s*)?(?:normal saline|n/?s|sodium chloride 0\.9\s*%|"
    r"nacl 0\.9\s*%|0\.9\s*% *(?:nacl|sodium chloride)|生理食鹽水)"
    r"(?: +\d+(?:\.\d+)? *(?:ml|cc))?",
    re.I,
)
_EXPLICIT_CANCEL = re.compile(r"^(?:\[已取消\]|【已取消】|\[cancel(?:l)?ed\])\s*\S", re.I)


def _short(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…（節錄）"


def _columns(cells: list[str]) -> dict[str, int]:
    labels = [c.casefold().strip(" :：") for c in cells]
    result = {}
    for field, choices in _FIELDS.items():
        for label in choices:
            if label in labels:
                # With two status fields there is no unambiguous cancellation.
                if labels.count(label) == 1:
                    result[field] = labels.index(label)
                break
    if (
        "drug" not in result
        or len(result) < 2
        and not any(label in _FIELDS["status"] for label in labels)
    ):
        return {}
    if sum(label in _FIELDS["status"] for label in labels) > 1:
        result.pop("status", None)
    return result


@dataclass(frozen=True)
class _Line:
    raw: str
    display: str = ""
    cancelled: bool = False
    saline: bool = False


def _plain_saline(values: dict[str, str], extra: bool) -> bool:
    return bool(
        not extra
        and _SALINE.fullmatch(values["drug"])
        and values.get("status", "").casefold() in (_ACTIVE | {""})
        and re.fullmatch(r"(?:\d+(?:\.\d+)? *(?:ml|cc)?)?", values.get("dose", ""), re.I)
        and values.get("unit", "").casefold() in {"", "ml", "cc"}
        and values.get("route", "").casefold() in {"", "iv"}
        and not any(values.get(k) for k in ("frequency", "reason", "note", "rate", "first"))
    )


def _medication_lines(content: str):
    """Parse exact tabular order fields. In free text preserve uncertain wording."""
    columns = {}
    width = 0
    for raw in content.splitlines():
        if not raw.strip():
            yield _Line(raw)
            continue
        cells = [c.strip() for c in raw.split("\t")]
        header = _columns(cells)
        if header:
            columns, width = header, len(cells)
            yield _Line(raw)
            continue
        values = {k: cells[i] for k, i in columns.items()} if len(cells) == width else {}
        if not values.get("drug"):
            if not columns and _EXPLICIT_CANCEL.match(raw.strip()):
                yield _Line(raw, cancelled=True)
            else:
                yield _Line(
                    raw, "待核 · " + _short(raw), saline=bool(_SALINE.fullmatch(raw.strip()))
                )
            continue
        status = values.get("status", "").casefold()
        if status in _STOPPED:
            yield _Line(raw, cancelled=True)
            continue
        tags = []
        if status not in _ACTIVE:
            tags.append("待核" + (" · " + values["status"] if status else ""))
        if values.get("reason"):
            tags.append(values["reason"])
        tags.append(
            " ".join(
                values[k] for k in ("drug", "dose", "unit", "route", "frequency") if values.get(k)
            )
        )
        for field, caption in (
            ("start", "醫囑起"),
            ("first", "首次給藥欄"),
            ("end", "迄"),
            ("rate", "速率"),
            ("note", "備註"),
        ):
            if values.get(field):
                tags.append(f"{caption} {values[field]}")
        extra = any(c for i, c in enumerate(cells) if i not in columns.values())
        if extra:
            tags.append("另有欄位請核原文")
        yield _Line(raw, _short(" · ".join(tags), 260), saline=_plain_saline(values, extra))


def filtered_bundle(bundle: PatientBundle, *, collapse_saline: bool = False) -> PatientBundle:
    """For an editable AI draft only. Keep the original clinical and audit records intact."""
    records = []
    for record in bundle.records:
        if record.source_type not in _MED_TYPES:
            records.append(record)
            continue
        rows = list(_medication_lines(record.content))
        cancelled = sum(row.cancelled for row in rows)
        hidden = sum(row.saline for row in rows) if collapse_saline else 0
        if not (cancelled or hidden):
            records.append(record)
            continue
        visible = [r.raw for r in rows if not r.cancelled and not (collapse_saline and r.saline)]
        visible.append(
            f"本段為醫囑節錄，略去已取消或停止 {cancelled} 筆、單獨生理食鹽水 {hidden} 筆。實際給藥另核。"
        )
        records.append(
            replace(record, content="\n".join(visible), content_sha256="", observed_at=None)
        )
    return replace(bundle, records=records)


_REPORT_TYPES = (
    ("培養", re.compile(r"\bculture(?:s)?\b|培養|microbiology", re.I)),
    (
        "CXR",
        re.compile(
            r"\bCXR\b|chest[ (]+(?:p[. ]?a\b|a[. ]?p\b|x[- ]?ray|radiograph)|胸部[ＸX光]|胸片", re.I
        ),
    ),
    (
        "尿液常規",
        re.compile(
            r"urine routine|urine analysis|urinalysis|\bU/?A\b|尿液常規|尿常規|尿液一般", re.I
        ),
    ),
)
_STAGES = {"final": "終報", "pending": "待報", "preliminary": "初報"}
_REPORT_DATE = re.compile(r"報告日期|報告時間|report.*(?:date|time)", re.I)
_REPORT_NAME = re.compile(
    r"^(?:(?:檢驗|檢查|報告)(?:名稱|項目)|項目|(?:report|test)(?: name| title)?|title)$", re.I
)
# These are textual clues, not assertions of presence, indication or current status.
_DEVICE = re.compile(
    r"(?<![a-z0-9])(?:PICC|CVC|PIV|IV|ENDO|endoscopy|critical|ETT|NGT|Foley|restraints?)(?![a-z0-9])"
    r"|central (?:venous )?(?:line|catheter)|靜脈(?:導管|留置針)|氣管內管|插管|內視鏡|約束|導尿管|鼻胃管",
    re.I,
)


def _kind(title: str) -> str:
    return next((label for label, pattern in _REPORT_TYPES if pattern.search(title)), "其他")


def _report_index(record: SourceRecord):
    """Only carry title/date for tabular indexes. Never transfer index status to individual items."""
    date_col = status_col = None
    name_col = 0
    for raw in clean_clinical_headers(record.content)[0].splitlines():
        if not raw.strip() or raw.startswith("[No readable report rows"):
            continue
        cells = [c.strip() for c in raw.split("\t")]
        if len(cells) > 1 and any(_REPORT_DATE.search(c) for c in cells):
            date_col = next(i for i, c in enumerate(cells) if _REPORT_DATE.search(c))
            name_col = next((i for i, c in enumerate(cells) if _REPORT_NAME.fullmatch(c)), 0)
            status_col = next(
                (
                    i
                    for i, c in enumerate(cells)
                    if c.casefold() in {"報告狀態", "報告階段", "report status"}
                ),
                None,
            )
            continue
        if len(cells) <= name_col:
            continue
        title = cells[name_col].removeprefix("[DATE UNKNOWN] ").strip()
        if not title or not re.search(r"[a-z\u4e00-\u9fff]", title, re.I):
            continue
        when = ""
        if (
            date_col is not None
            and date_col < len(cells)
            and re.fullmatch(
                r"\d{2,4}[-/]\d{1,2}[-/]\d{1,2}(?: \d{1,2}:\d\d(?::\d\d)?)?", cells[date_col]
            )
        ):
            when = " · 報告 " + cells[date_col]
        stage = ""
        if status_col is not None and status_col < len(cells):
            value = cells[status_col].casefold()
            if value in _STAGES or value in _STAGES.values():
                stage = f" · 索引標記{_STAGES.get(value, value)}"
        yield _kind(title), f"索引 · {_short(title, 110)}{when}{stage} · 內文另核"


def _report_excerpt(record: SourceRecord) -> tuple[str, str]:
    title = _short(clean_clinical_headers(record.title)[0], 80) or "報告"
    stage = _STAGES.get(record.status, "階段未核實")
    if record.observed_at:
        stamp = record.observed_at.astimezone(EMR_TIMEZONE)
        when = stamp.strftime(
            "%Y/%m/%d" if record.observed_precision == "day" else "%Y/%m/%d %H:%M"
        )
    else:
        when = "時間未確認"
    body = clean_clinical_headers(record.content)[0]
    excerpt = _short(body, 180) or "內文未取得"
    return _kind(title), f"{title} · {stage} · 報告 {when} · {excerpt}"


def _reports(bundle: PatientBundle) -> list[str]:
    # Give each common report type a spot even when other reports dominate the index.
    buckets = {key: [] for key, _ in _REPORT_TYPES}
    buckets["其他"] = []
    for record in sorted(
        bundle.records_of("report"),
        key=lambda r: r.observed_at.isoformat() if r.observed_at else "",
        reverse=True,
    ):
        kind, line = _report_excerpt(record)
        buckets[kind].append(line)
    # DURIN is a cumulative table, not a signed narrative or a report stage.
    if not buckets["尿液常規"] and any(
        record.status not in {"empty_unverified", "failed"}
        and record.content.strip()
        and (
            record.source_type == "lab_durin"
            or (record.source_type.startswith("lab_") and _kind(record.title) == "尿液常規")
        )
        for record in bundle.records
    ):
        buckets["尿液常規"].append("尿液常規 · 已讀累積檢驗頁，數值請查檢驗趨勢與原文。")
    for index in bundle.records_of("report_index"):
        for kind, line in _report_index(index):
            if len(buckets[kind]) < 9 and line not in buckets[kind]:
                buckets[kind].append(line)
    return [entries[i] for i in range(9) for entries in buckets.values() if i < len(entries)]


def _procedures(bundle: PatientBundle):
    for source, label in (
        ("treatment", "治療處置"),
        ("progress_note", "病程"),
        ("admission_note", "入院"),
    ):
        for record in bundle.records_of(source):
            for line in clean_clinical_headers(record.content)[0].splitlines():
                match = _DEVICE.search(line)
                if not match:
                    continue
                if (
                    source != "treatment"
                    and match.group().upper() == "IV"
                    and not re.search(r"\bIV\s+(?:line|catheter|access|site)\b", line, re.I)
                    and not _DEVICE.search(line, match.end())
                ):
                    continue
                if len(line) > 240:
                    yield f"{label}提及 {match.group()}，上下文請查原文"
                else:
                    yield f"{label}摘錄 · {_short(line, 240)}"


def clinical_brief(bundle: PatientBundle, *, collapse_saline: bool = True) -> dict:
    """Human-review cards. Use limited excerpts, never send these strings to an LLM."""
    medications, saline, warnings = [], [], []
    cancelled = 0
    for record in bundle.records_of(*_MED_TYPES):
        for line in _medication_lines(clean_clinical_headers(record.content)[0]):
            if line.cancelled:
                cancelled += 1
            elif line.display:
                group = saline if collapse_saline and line.saline else medications
                group.append(line.display)
    reports = _reports(bundle)
    procedures = list(dict.fromkeys(_procedures(bundle)))
    if len(medications) > 30 or len(saline) > 10:
        warnings.append("用藥清單僅節錄，另有醫囑請核對原文。")
    if len(reports) > 8:
        warnings.append("報告節錄最多 8 項，其餘請查報告索引與原文。")
    if procedures:
        warnings.append("處置摘錄可能包含計畫、否定或已移除項目，請核對目前狀態。")
    if len(procedures) > 8:
        warnings.append("處置摘錄最多 8 項，其餘請查原文。")
    return {
        "medications": medications[:30],
        "saline": saline[:10],
        "cancelled": cancelled,
        "reports": reports[:8],
        "procedures": procedures[:8],
        "warnings": warnings,
    }
