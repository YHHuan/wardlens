"""Bed labels from read-only rosters. No patient or encounter ID normalization."""

import re

from wardlens.models import PatientSummary

# Restrict width folding to ASCII display forms. Do not fold superscripts,
# circled numbers or other characters that might encode different beds.
_WIDTH = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_WIDTH.update(str.maketrans("‐‑‒–—−", "------"))
_PAIR = re.compile(r"([A-Z0-9]+)\s*(?:[-/]|病房|\s)\s*([A-Z0-9]+)")


def _label(value: str) -> str:
    value = value.translate(_WIDTH).strip()
    value = re.sub(r"[\u200b\ufeff]", "", value)
    value = re.sub(r"[a-z]", lambda m: m[0].upper(), value)
    if re.fullmatch(r"-+|未提供", value):
        return ""
    return value


def parse_location(ward: str, bed: str) -> tuple[str, str] | None:
    """Parse explicit components only. Leave undelimited codes intact."""
    ward, bed = _label(ward), _label(bed)
    ward = re.sub(r"^病房(?:號)?\s*:\s*", "", ward)
    ward = re.sub(r"^([A-Z0-9]+)\s*病房$", r"\1", ward)
    if not bed and _PAIR.fullmatch(ward):
        ward, bed = "", ward
    bed = re.sub(r"^(?:病床號?|床號|BED)\s*:\s*", "", bed)
    bed = re.sub(r"^(?:\(N\)|NEW\s+)\s*", "", bed)
    bed = re.sub(r"\s*\((?:N|新入院|住院中)\)$", "", bed)
    bed = re.sub(r"(?<=[A-Z0-9])\s*床$", "", bed)
    bed = re.sub(r"^([A-Z0-9]+)\s*病房\s*(?:床號\s*:?\s*)?([A-Z0-9]+)$", r"\1-\2", bed)
    pair = _PAIR.fullmatch(bed)
    if pair:
        if ward and ward != pair[1]:
            return None
        return pair.groups()
    return ward, bed


def bed_key(value: str) -> str:
    """For corroboration and collision detection only. Retain alphabetic suffixes."""
    if re.fullmatch(r"[0-9]{1,4}", value):
        return value.lstrip("0") or "0"
    return value


def chart_bed_format(selected: PatientSummary, chart: PatientSummary) -> str:
    """A formatting candidate always needs an independent current ward roster."""
    if not (selected.ward and selected.bed and chart.bed) or (
        chart.ward and chart.ward != selected.ward
    ):
        return ""
    if selected.bed == chart.bed:
        return ""
    if bed_key(selected.bed) == bed_key(chart.bed):
        return "bed_padding"
    # Only resolve a compact chart label against an independently selected
    # alphanumeric ward. Never infer a ward boundary from a run of digits.
    if (
        not chart.ward
        and re.fullmatch(r"[A-Z][A-Z0-9]*", selected.ward)
        and chart.bed.startswith(selected.ward)
        and re.fullmatch(r"[0-9]{1,4}", selected.bed)
        and bed_key(chart.bed[len(selected.ward) :]) == bed_key(selected.bed)
    ):
        return "bed_compact"
    return ""


def unstructured_chart_bed(chart: PatientSummary) -> bool:
    """A free-text bed without ward or stay is not a structured location.

    Never guess a bed or an admission from digits embedded in this text.
    Structured ward/bed rows, compact codes and labeled stay rows retain
    the existing location comparison.
    """
    return bool(not chart.ward and not chart.case_no and re.search(r"[^A-Z0-9]", chart.bed))
