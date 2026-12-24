from __future__ import annotations

import re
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


class MissingRosterTable(InterfaceChangedError):
    """A form-only response can be retried with the explicit search form."""


class PatientListParser:
    _histno_keys = ("histno", "hisid", "phistnum", "adistno", "chartno", "mrn")
    _chart_headers = ("病歷號", "病歷號碼", "病歷編號", "病歷", "histno", "chartno", "mrn")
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
        header_width = len(header_row.find_all(["td", "th"], recursive=False)) if header_row else 0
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
            if header_width and len(cells) == header_width + 1:
                lead = row.find(["td", "th"], recursive=False)
                if (
                    not cells[0]
                    and lead
                    and lead.find("input", type=re.compile(r"^(?:checkbox|radio)$", re.I))
                ):
                    cells = cells[1:]
            histno, case_no = self._ids_from_row(row, cells, header_map)
            if not histno:
                warnings.append("有一列無法辨識病歷號，已略過。")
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
                warnings.append("病房與床號內的病房不一致，已略過。")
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

        next_url = self._next_url(soup, page_url)
        declared_total = self._declared_total(soup)
        fingerprint_seed = (
            "|".join(patient.local_key for patient in patients) + f"|{next_url or ''}"
        )
        fingerprint = sha256(fingerprint_seed.encode("utf-8")).hexdigest()
        return ParsedPatientPage(patients, next_url, declared_total, fingerprint, warnings)

    @staticmethod
    def _normalize_header(value: str) -> str:
        return re.sub(r"[\s　:：._-]", "", value).replace("／", "/").lower()

    @staticmethod
    def _roster_text(value: str) -> str:
        # Ward tables append DRG/LOS and financial fields inside the bed cell.
        parts = re.split(
            r"[\[【]|(?:\bDRG\b|住院天數|差額)\s*[:：]?", value, maxsplit=1, flags=re.I
        )
        return parts[0].strip()

    @classmethod
    def _headers(cls, rows: list[Tag]) -> tuple[Tag | None, dict[str, int]]:
        for row in rows[:6]:
            cells = row.find_all(["td", "th"], recursive=False)
            labels = [cls._normalize_header(c.get_text(" ", strip=True)) for c in cells]
            if not set(labels).intersection(
                cls._chart_headers + cls._name_headers + ("床號", "病床號", "病房床號")
            ):
                continue
            if any(labels.count(key) > 1 for key in cls._chart_headers):
                raise InterfaceChangedError("清單有多個病歷號欄位，無法核對。")
            return row, {label: i for i, label in enumerate(labels)}
        return None, {}

    def _find_patient_table(self, soup: BeautifulSoup) -> Tag | None:
        candidates = []
        for table in soup.find_all("table"):
            rows = [r for r in table.find_all("tr") if r.find_parent("table") is table]
            _, headers = self._headers(rows)
            identified = bool(set(headers).intersection(self._chart_headers))
            explicit = table.get("id", "").lower() == "patlist"
            if explicit and (headers or not table.find("table")):
                return table
            if identified or (
                headers and table.find("a", href=re.compile(r"[?&](?:histno|hisid)=", re.I))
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
    ) -> tuple[str, str]:
        # A number from an arbitrary cell may be a phone, date or admission.
        # Require a labelled column or a link carrying an explicit patient key.
        charts: set[str] = set()
        cases: set[str] = set()
        for key in self._chart_headers:
            chart_cell = self._exact(cells, header_map, (key,))
            if chart_cell:
                charts.add(self._roster_text(chart_cell))
        case_cell = self._exact(
            cells, header_map, ("住院序號", "住院號", "住院號碼", "住院編號", "caseno", "adicase")
        )
        if case_cell and case_cell not in {"-", "--", "—", "未提供"}:
            cases.add(case_cell)
        for anchor in row.find_all("a", href=True):
            if anchor.find_parent("tr") is not row:
                continue
            for key, value in parse_qsl(urlparse(anchor["href"]).query):
                if key.lower() in self._histno_keys:
                    charts.add(value)
                elif key.lower() in ("caseno", "adicase", "case"):
                    cases.add(value)
        if len(charts) != 1 or len(cases) > 1:
            return "", ""
        histno = charts.pop()
        case_no = cases.pop() if cases else ""
        if not re.fullmatch(r"\d{5,12}", histno):
            return "", ""
        if case_no and not re.fullmatch(r"[A-Za-z0-9-]{4,24}", case_no):
            return "", ""
        return histno, case_no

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
