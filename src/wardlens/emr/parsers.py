from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import parse_qsl, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from wardlens.emr.base import InterfaceChangedError
from wardlens.models import PatientSummary


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("\xa0", " ")).strip()


def table_to_tsv(table: Tag, max_rows: int = 10000) -> str:
    """Preserve merged date/unit headers so values remain aligned across dates."""
    lines: list[str] = []
    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
    pending: dict[int, tuple[str, int]] = {}
    for row in rows[:max_rows]:
        cells: list[str] = []
        col = 0

        def fill_pending(cells: list[str] = cells) -> None:
            nonlocal col
            while col in pending:
                value, remaining = pending.pop(col)
                cells.append(value)
                if remaining > 1:
                    pending[col] = (value, remaining - 1)
                col += 1

        for cell in row.find_all(["th", "td"], recursive=False):
            fill_pending()
            value = clean_text(cell.get_text(" ", strip=True))
            try:
                rowspan = max(1, min(int(str(cell.get("rowspan", 1))), max_rows))
                colspan = max(1, min(int(str(cell.get("colspan", 1))), 1000))
            except ValueError:
                rowspan = colspan = 1
            for _ in range(colspan):
                cells.append(value)
                if rowspan > 1:
                    pending[col] = (value, rowspan - 1)
                col += 1
        fill_pending()
        if any(cells):
            lines.append("\t".join(cells))
    if len(rows) > max_rows:
        from wardlens.services.history import TRUNCATION_MARKER

        lines.append(TRUNCATION_MARKER)
    return "\n".join(lines)


@dataclass(slots=True)
class ParsedPatientPage:
    patients: list[PatientSummary]
    next_url: str | None
    declared_total: int | None
    fingerprint: str
    warnings: list[str] = field(default_factory=list)
    row_counts: dict[str, int] = field(default_factory=dict)


class MissingRosterTable(InterfaceChangedError):
    """A form-only response can be retried with the explicit search form."""


class PatientListParser:
    _histno_keys = ("histno", "hisid", "phistnum", "adistno", "chartno", "mrn")
    _chart_headers = (
        "病歷號",
        "病歷號碼",
        "病歷編號",
        "病歷",
        "病患病歷號",
        "病人病歷號",
        "病歷號數",
        "病歷號碼mrn",
        "病歷號(mrn)",
        "histno",
        "chartno",
        "mrn",
        "病歷no",
        "病歷號no",
        "病歷號碼(histno)",
    )
    _name_headers = ("病人姓名", "患者姓名", "姓名", "patientname", "name")

    def parse(self, html: str, page_url: str) -> ParsedPatientPage:
        soup = BeautifulSoup(html, "html.parser")
        table = self._find_patient_table(soup)
        if table is None:
            raise MissingRosterTable("未辨識病人清單，請確認搜尋條件與院內查詢結果。")
        # Different result modes use td/th and different column orders. Only
        # accept a header from the same table, never concatenate nested tables.
        rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
        header_row, header_map = self._headers(rows)
        header_width = max(header_map.values(), default=-1) + 1
        counts = Counter()
        counts["header_width"] = header_width
        counts["chart_header"] = int(bool(set(header_map).intersection(self._chart_headers)))
        counts["doctor_header"] = int(
            bool(
                set(header_map).intersection(
                    {"醫師姓名", "醫師燈號", "燈號", "醫師代碼", "醫師代號"}
                )
            )
        )
        patients: list[PatientSummary] = []
        warnings: list[str] = []

        for row in rows:
            if row is header_row or row.find_parent("thead") or row.find_parent("tfoot"):
                continue
            cells = [
                clean_text(cell.get_text(" ", strip=True))
                for cell in row.find_all(["td", "th"], recursive=False)
            ]
            if not cells or not any(cells):
                continue
            if header_width and len(cells) != header_width:
                counts["width_mismatch"] += 1
            if header_width and len(cells) == header_width + 1:
                counts["extra_cell"] += 1
                lead = row.find(["td", "th"], recursive=False)
                # Some rosters prepend a selector or row number without a th.
                # For a nonempty first cell require independent corroboration.
                if not cells[0] and lead and not lead.find("table"):
                    cells = cells[1:]
                elif re.fullmatch(r"[0-9]{1,4}[.、]?", cells[0]):
                    embedded, _ = self._ids_from_row(row, [], {}, Counter())
                    shifted = self._exact(cells[1:], header_map, self._chart_headers)
                    if embedded and embedded == shifted:
                        cells = cells[1:]
            if header_width and len(cells) == header_width - 1:
                counts["missing_cell"] += 1
                if any(header_map.get(key) == 0 for key in ("選取", "選擇", "勾選", "操作")):
                    cells.insert(0, "")
                elif header_map.get("") == 0:
                    embedded, _ = self._ids_from_row(row, [], {}, Counter())
                    shifted = self._exact(["", *cells], header_map, self._chart_headers)
                    if embedded and embedded == shifted:
                        cells.insert(0, "")
            if header_width and len(cells) != header_width:
                counts["unaligned"] += 1
                continue
            histno, case_no = self._ids_from_row(row, cells, header_map, counts)
            if not histno:
                continue
            name = self._roster_text(self._exact(cells, header_map, self._name_headers))
            name = re.sub(r"^(?:[（(]N[）)]\s*|New\s+(?=[\u3400-\u9fff]))", "", name, flags=re.I)
            ward = self._exact(
                cells, header_map, ("病房", "病房號", "病房別", "護理站", "ward", "wardno", "wd")
            )
            bed = self._exact(cells, header_map, ("床號", "病床號", "病床", "bed", "bedno"))
            combined = self._exact(
                cells, header_map, ("病房床號", "病房病床號", "wardbed", "病房/床號", "病房／床號")
            )
            ward = self._roster_text(ward)
            bed = self._roster_text(bed or combined)
            if not bed and re.fullmatch(r"[A-Za-z0-9]+\s*[- /]\s*[A-Za-z0-9]+", ward):
                ward, bed = "", ward
            # Only split explicitly separated locations. A bare numeric value
            # could be a bed, ward or identifier, never infer a missing ward.
            pair = re.fullmatch(r"([A-Za-z0-9]+)\s*[- /]\s*([A-Za-z0-9]+)", bed)
            if pair and (not ward or ward == pair[1]):
                ward, bed = pair.groups()
            elif pair:
                counts["bed_conflict"] += 1
                continue
            age = self._roster_text(
                self._exact(cells, header_map, ("年齡", "age", "歲數", "年齡(歲)"))
            )
            sex = self._roster_text(self._exact(cells, header_map, ("性別", "sex", "gender")))
            combined_demo = self._roster_text(
                self._exact(
                    cells,
                    header_map,
                    ("性別/年齡", "年齡/性別", "性別年齡", "年齡性別", "age/sex", "sex/age"),
                )
            )
            if combined_demo:
                for token in re.split(r"[ /／,，]+", combined_demo):
                    if re.fullmatch(r"[男女MF]", token, re.I) and not sex:
                        sex = token
                    elif re.fullmatch(r"\d{1,3}(?:歲|Y)?", token, re.I) and not age:
                        age = token
            patients.append(
                PatientSummary(
                    histno=histno,
                    name=name,
                    ward=ward,
                    bed=bed,
                    age=age,
                    sex=sex,
                    case_no=case_no,
                )
            )

        reasons = {
            "no_key": "缺少可核對病歷號",
            "invalid_chart": "病歷號格式不符",
            "chart_conflict": "病歷號不一致",
            "case_conflict": "住院序號不一致",
            "invalid_case": "住院序號格式不符",
            "unaligned": "欄位數不符",
            "bed_conflict": "病房與床號不一致",
        }
        skipped = sum(counts[k] for k in reasons)
        if skipped:
            counts["skipped"] = skipped
            if (
                not patients
                and counts["doctor_header"]
                and not counts["chart_header"]
                and counts["no_key"] == skipped
            ):
                warnings.append(
                    f"這份表格有醫師欄位，未辨識病人清單（{skipped} 列）。請確認原系統是否還需選取醫師。"
                )
            else:
                details = "、".join(
                    f"{label} {counts[k]} 列" for k, label in reasons.items() if counts[k]
                )
                warnings.append(f"已略過 {skipped} 列（{details}）。")
        next_url = self._next_url(soup, page_url)
        declared_total = self._declared_total(soup)
        fingerprint_seed = (
            "|".join(patient.local_key for patient in patients) + f"|{next_url or ''}"
        )
        fingerprint = sha256(fingerprint_seed.encode("utf-8")).hexdigest()
        return ParsedPatientPage(
            patients, next_url, declared_total, fingerprint, warnings, dict(counts)
        )

    @staticmethod
    def _normalize_header(value: str) -> str:
        value = (
            re.sub(r"[\s　:：._-]", "", value)
            .replace("／", "/")
            .replace("（", "(")
            .replace("）", ")")
            .lower()
        )
        return value.strip("▴▾↑↓▲▼△▽↕⇅⇵*＊")

    @staticmethod
    def _roster_text(value: str) -> str:
        # Ward tables append DRG/LOS and financial fields inside the bed cell.
        parts = re.split(
            r"[\[【]|(?:\bDRG\b|住院天數|差額)\s*[:：]?", value, maxsplit=1, flags=re.I
        )
        return parts[0].strip()

    @classmethod
    def _headers(cls, rows: list[Tag]) -> tuple[Tag | None, dict[str, int]]:
        best = (None, {})
        best_score = 0
        # Flatten only explicit header groups, never propagate data between patients.
        header_rows = [r for r in rows if r.find_parent("thead")]
        if len(header_rows) > 1:
            labels = table_to_tsv(
                BeautifulSoup(
                    "<table>" + "".join(map(str, header_rows)) + "</table>", "html.parser"
                ).table,
                max_rows=8,
            ).splitlines()
            columns = [r.split("\t") for r in labels]
            if columns and all(len(row) == len(columns[0]) for row in columns):
                merged = [
                    cls._normalize_header(next((x for x in reversed(col) if x), ""))
                    for col in zip(*columns, strict=True)
                ]
                if set(merged).intersection(cls._chart_headers):
                    if sum(k in cls._chart_headers for k in merged) != 1:
                        raise InterfaceChangedError("清單有多個病歷號欄位，無法核對。")
                    return header_rows[-1], {key: i for i, key in enumerate(merged)}
        for row in (header_rows or rows)[:8]:
            cells = row.find_all(["td", "th"], recursive=False)
            labels = [cls._normalize_header(c.get_text(" ", strip=True)) for c in cells]
            chart = bool(set(labels).intersection(cls._chart_headers))
            name = bool(set(labels).intersection(cls._name_headers))
            bed = bool(
                set(labels).intersection(("床號", "病床號", "病房床號", "病房", "病房/床號"))
            )
            doctor = bool(
                set(labels).intersection({"醫師姓名", "燈號", "醫師燈號", "醫師代號", "醫師代碼"})
            )
            score = 8 * chart + 4 * name + 2 * bed + doctor
            if score > best_score:
                if sum(key in cls._chart_headers for key in labels) > 1:
                    raise InterfaceChangedError("清單有多個病歷號欄位，無法核對。")
                best_score = score
                best = row, {label: i for i, label in enumerate(labels)}
        return best

    def _find_patient_table(self, soup: BeautifulSoup) -> Tag | None:
        candidates = []
        for table in soup.find_all("table"):
            rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
            _, headers = self._headers(rows)
            identified = bool(set(headers).intersection(self._chart_headers))
            explicit = table.get("id", "").lower() == "patlist"
            if explicit and (headers or not table.find("table")):
                return table
            if table.find(
                "input",
                attrs={"name": re.compile("^(histno|drid)$", re.I)},
                type=lambda t: not t or t.lower() in {"text", "search"},
            ):
                continue
            labelled = bool(
                set(headers).intersection(
                    self._name_headers + ("床號", "病床號", "病房床號", "病房/床號")
                )
            )
            if identified or (
                labelled
                and (
                    table.find("a", href=re.compile(r"[?&](?:histno|hisid)=", re.I))
                    or table.find(
                        "input",
                        attrs={
                            "name": re.compile(r"^(?:histno|hisid|mrn)(?:\[\])?$", re.I),
                            "type": re.compile("^(?:hidden|checkbox|radio)$", re.I),
                        },
                    )
                    or table.find(attrs={"data-histno": True})
                )
            ):
                candidates.append(table)
        if len(candidates) > 1:
            raise InterfaceChangedError("頁面有多個候選清單，無法核對唯一表格。")
        return candidates[0] if candidates else None

    def _ids_from_row(
        self,
        row: Tag,
        cells: list[str],
        header_map: dict[str, int],
        counts: Counter,
    ) -> tuple[str, str]:
        # Only row-local, explicitly labelled keys. Never run scripts or
        # extract arbitrary numbers from the row, page or search controls.
        charts: set[str] = set()
        cases: set[str] = set()
        case_keys = ("caseno", "adicase", "case")
        hints = set()

        def add(key, value, origin):
            key = key.casefold()
            value = str(value).strip()
            if not value or value in {"-", "--", "—", "未提供"}:
                return
            if key in self._histno_keys:
                charts.add(value)
                hints.add(origin)
            elif key in case_keys:
                cases.add(value)

        for key in self._chart_headers:
            value = self._roster_text(self._exact(cells, header_map, (key,)))
            value = re.sub(r"^(?:病歷(?:號碼?|編號)|MRN|histno)\s*[:：#]\s*", "", value, flags=re.I)
            # Accept an explicit status next to the number, never a second number.
            value = re.sub(r"^(?:[（(]N[）)]|New)\s*", "", value, flags=re.I)
            value = re.sub(r"\s*[（(](?:N|新入院|住院中|住院)[）)]$", "", value, flags=re.I)
            if value and not re.fullmatch(r"[0-9]{5,12}", value):
                counts["mixed_cell" if re.search(r"[0-9]", value) else "text_cell"] += 1
            add("histno", value, "cell_key")
        for key in ("住院序號", "住院號", "住院號碼", "住院編號", "caseno", "adicase"):
            add("caseno", self._exact(cells, header_map, (key,)), "cell_key")
        tags = [row, *row.find_all(["td", "th", "a", "input", "button", "span", "div"])]
        for node in tags:
            if node is not row and node.find_parent("tr") is not row:
                continue
            if node.name == "input" and str(node.get("type", "")).lower() in {
                "hidden",
                "checkbox",
                "radio",
            }:
                add(
                    str(node.get("name", "")).removesuffix("[]"), node.get("value", ""), "input_key"
                )
            for key in ("histno", "chartno", "mrn", "caseno", "adicase"):
                if node.has_attr("data-" + key):
                    add(key, node["data-" + key], "data_key")
            for attr in ("href", "onclick", "data-href", "data-url"):
                raw = str(node.get(attr, ""))
                if not raw:
                    continue
                # Inspect only the query portion, including literal URLs in a JS call.
                # A malformed dynamic value must not be treated as a patient key.
                if (attr == "onclick" or raw.lower().startswith("javascript:")) and (
                    "+" in raw or chr(96) in raw
                ):
                    continue
                for query in re.findall(r"""\?([^"'#\s]+)""", raw):
                    for key, value in parse_qsl(query, keep_blank_values=False):
                        add(key, value, "link_key")
        counts.update(hints)
        if not charts:
            counts["no_key"] += 1
        elif len(charts) != 1:
            counts["chart_conflict"] += 1
        elif len(cases) > 1:
            counts["case_conflict"] += 1
        else:
            histno = charts.pop()
            case_no = cases.pop() if cases else ""
            if not re.fullmatch(r"[0-9]{5,12}", histno):
                counts["invalid_chart"] += 1
            elif case_no and not re.fullmatch(r"[A-Za-z0-9-]{4,24}", case_no):
                counts["invalid_case"] += 1
            else:
                return histno, case_no
        return "", ""

    @staticmethod
    def _exact(cells: list[str], headers: dict[str, int], keys: tuple[str, ...]) -> str:
        return next(
            (cells[headers[k]] for k in keys if k in headers and headers[k] < len(cells)), ""
        )

    @staticmethod
    def _next_url(soup: BeautifulSoup, page_url: str) -> str | None:
        candidates = list(soup.find_all("a", rel="next"))
        if not candidates:
            for anchor in soup.find_all("a", href=True):
                label = clean_text(anchor.get_text(" ", strip=True)).lower()
                if label in {"下一頁", "下頁", "next", ">", "›", "»"}:
                    candidates.append(anchor)
                    break
        if not candidates:
            return None
        href = candidates[0].get("href", "").strip()
        if not href or href.lower().startswith("javascript:"):
            return None
        return urljoin(page_url, href)

    @staticmethod
    def _declared_total(soup: BeautifulSoup) -> int | None:
        text = clean_text(soup.get_text(" ", strip=True))
        patterns = (
            r"(?:總筆數|共計|共)\s*[:：]?\s*(\d+)\s*(?:筆|人)",
            r"(?:total)\s*[:：]?\s*(\d+)",
            r"(?:第\s*\d+\s*[-~至]\s*\d+\s*筆?\s*/\s*)?(\d+)\s*筆",
        )
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                return int(match.group(1))
        return None


def same_origin_https(url: str, allowed_hosts: set[str]) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in allowed_hosts
