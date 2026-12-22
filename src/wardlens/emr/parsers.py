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


class PatientListParser:
    _histno_keys = ("histno", "hisid", "phistnum", "adistno")

    def parse(self, html: str, page_url: str) -> ParsedPatientPage:
        soup = BeautifulSoup(html, "html.parser")
        table = soup.find("table", id="patlist") or self._find_patient_table(soup)
        if table is None:
            raise InterfaceChangedError("找不到病人清單表格；院內頁面可能已改版。")

        headers = [clean_text(cell.get_text(" ", strip=True)) for cell in table.find_all("th")]
        header_map = {self._normalize_header(value): index for index, value in enumerate(headers)}
        body = table.find("tbody") or table
        patients: list[PatientSummary] = []
        warnings: list[str] = []

        for row in body.find_all("tr"):
            cells = [clean_text(cell.get_text(" ", strip=True)) for cell in row.find_all("td")]
            if not cells or not any(cells):
                continue
            histno, case_no = self._ids_from_row(row, cells, header_map)
            if not histno:
                warnings.append("有一列無法辨識病歷號，已略過。")
                continue
            name = self._value(cells, header_map, ("姓名", "病人姓名", "name"))
            ward = self._exact(cells, header_map, ("病房", "病房號", "護理站", "ward", "wd"))
            bed = self._exact(cells, header_map, ("床號", "病床號", "病床", "bed", "bedno"))
            combined = self._exact(
                cells, header_map, ("病房床號", "病房病床號", "wardbed", "病房/床號")
            )
            if not bed and not ward:
                bed = combined or self._legacy_bed(cells)
            # Only split explicitly separated locations. A bare numeric value
            # could be a bed, ward or identifier, never infer a missing ward.
            pair = re.fullmatch(r"([A-Za-z0-9]+)\s*[- /]\s*([A-Za-z0-9]+)", bed)
            if pair and (not ward or ward == pair[1]):
                ward, bed = pair.groups()
            age = self._value(cells, header_map, ("年齡", "age"))
            sex = self._value(cells, header_map, ("性別", "sex"))
            patients.append(
                PatientSummary(
                    histno=histno,
                    name=name,
                    ward=ward,
                    bed=bed,
                    age=age,
                    sex=sex,
                    case_no=case_no,
                    raw_columns=tuple(cells),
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
        return re.sub(r"[\s　:：._-]", "", value).lower()

    def _find_patient_table(self, soup: BeautifulSoup) -> Tag | None:
        for table in soup.find_all("table"):
            header_text = clean_text(
                " ".join(cell.get_text(" ", strip=True) for cell in table.find_all("th"))
            )
            normalized = self._normalize_header(header_text)
            if any(token in normalized for token in ("病歷", "histno", "姓名", "床號")):
                return table
        return None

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
        chart_cell = self._exact(
            cells, header_map, ("病歷號", "病歷號碼", "病歷編號", "histno", "chartno", "mrn")
        )
        if chart_cell:
            charts.add(chart_cell.strip())
        case_cell = self._exact(
            cells, header_map, ("住院序號", "住院號", "住院號碼", "住院編號", "caseno", "adicase")
        )
        if case_cell:
            cases.add(case_cell)
        for anchor in row.find_all("a", href=True):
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

    def _value(
        self,
        cells: list[str],
        header_map: dict[str, int],
        candidates: tuple[str, ...],
    ) -> str:
        normalized_candidates = {self._normalize_header(candidate) for candidate in candidates}
        for header, index in header_map.items():
            if header in normalized_candidates or any(
                candidate in header for candidate in normalized_candidates
            ):
                if index < len(cells):
                    return cells[index]
        return ""

    @staticmethod
    def _legacy_bed(cells: list[str]) -> str:
        for cell in cells[:3]:
            if re.fullmatch(r"[A-Za-z]?\d{1,4}[- ]?\d{0,3}", cell):
                return cell
        return ""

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
