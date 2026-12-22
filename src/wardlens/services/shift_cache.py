"""Opt-in, same-workstation history. Never a substitute for current observations.

Only the authenticated session may supply an operator and a rechecked encounter.
DPAPI protects the file for an individual Windows profile, not a shared account.
No secret, identifier, clinical narrative, report, or free-form label is serialized.
"""

from __future__ import annotations

import ctypes
import hmac
import json
import os
import re
import tempfile
import threading
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from wardlens.models import EMR_TIMEZONE, PatientBundle, PatientSummary, utc_now
from wardlens.services.rounding import build_rounding_view

_MAX_BYTES = 256 * 1024
_MAX_ENTRIES = 64
_LIFETIME = timedelta(hours=24)
_LOCK = threading.RLock()
_CELLS = {"10^3/uL", "10^3/µL", "10^3/μL", "10³/µL", "10³/μL", "10^9/L", "10⁹/L", "K/uL"}
_UNITS = {
    "WBC": _CELLS,
    "Hb": {"g/dL", "g/L"},
    "PLT": _CELLS,
    "ANC": _CELLS | {"/µL", "/uL"},
    "Na": {"mmol/L", "mEq/L"},
    "K": {"mmol/L", "mEq/L"},
    "Cr": {"mg/dL", "µmol/L", "μmol/L", "umol/L"},
    "CRP": {"mg/dL", "mg/L"},
    "T": {"°C", "℃", "C", "°F", "℉", "F"},
    "HR": {"bpm", "/min", "次/分", "次/min"},
    "BP": {"mmHg"},
    "SBP": {"mmHg"},
    "DBP": {"mmHg"},
    "RR": {"/min", "bpm", "次/分", "次/min"},
    "體重": {"kg"},
    "SpO₂": {"%"},
}
_VITALS = {"T", "BP", "SBP", "DBP", "HR", "RR", "SpO₂", "體重"}


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, *, encrypt: bool) -> bytes:
    """Current user's CryptProtectData / CryptUnprotectData; no prompts or machine scope."""
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    call = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    call.argtypes = [
        ctypes.POINTER(_Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_Blob),
    ]
    call.restype = ctypes.c_int
    array = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, target = _Blob(len(data), array), _Blob()
    try:
        if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
            raise OSError("Windows protection unavailable")
        if not 0 < target.size <= _MAX_BYTES:
            raise ValueError("Invalid protected snapshot size")
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.memset(array, 0, len(data))
        if target.data:
            ctypes.memset(target.data, 0, target.size)
            free(target.data)


def _location() -> Path | None:
    if os.name != "nt" or not os.getenv("LOCALAPPDATA"):
        return None
    root = Path(os.environ["LOCALAPPDATA"])
    if not root.is_absolute() or root.drive.startswith("\\\\"):
        return None
    try:
        folder = (root / "WardLens").resolve()
        drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
        drive_type.argtypes = [ctypes.c_wchar_p]
        drive_type.restype = ctypes.c_uint
        if folder.drive.startswith("\\\\") or drive_type(folder.anchor) != 3:  # DRIVE_FIXED
            return None
        return folder / "shift-history-v1.bin"
    except (OSError, RuntimeError):
        return None


def _encode(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def _scope(operator: str, patient: PatientSummary) -> bytes | None:
    parts = [operator, patient.histno, patient.case_no, patient.ward, patient.bed]
    if not all(isinstance(s, str) and s.strip() for s in parts):
        return None
    return _encode(["WardLens:shift:v1", *parts])


def _tag(scope: bytes, record: dict) -> str:
    # This inner scope check is itself protected by DPAPI. Its purpose is to
    # reject a different operator, transfer or admission, even in the same profile.
    return hmac.digest(scope, _encode(record), "sha256").hex()


def _values(view: dict) -> list[dict]:
    rows = [r for r in view["trends"] if r["label"] not in _VITALS]
    rows.extend(r for r in view["vitals"] if r["label"] in _VITALS)
    counts = Counter(row["label"] for row in rows)
    result = []
    for row in rows:
        label, unit, basis = row["label"], row["unit"], row["time_basis"]
        if (
            counts[label] != 1
            or unit not in _UNITS.get(label, ())
            or basis not in {"observation", "collection", "report"}
            or not row["chronology_complete"]
            or row["method"]
            or row["specimen"]
        ):
            continue
        point = row["latest_known"]
        if not point:
            continue
        # Never persist the original cell (which may include a note or identifier).
        # Keep only a plain decimal value, preserving significant trailing zeroes.
        value = point["value"].strip()
        # Permit a unit printed in the numeric cell only when it matches
        # the parsed, allowlisted unit. No notes, flags or patient text pass.
        for suffix in (
            {"kg", "公斤", "Kg", "KG"} if unit == "kg" else {"%", "％"} if unit == "%" else {unit}
        ):
            if value.endswith(suffix):
                value = value.removesuffix(suffix).strip()
                break
        if label == "BP":
            if not re.fullmatch(r"[0-9]{1,3}/[0-9]{1,3}", value):
                continue
        elif (
            not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4})?", value)
            or float(value) != point["numeric"]
        ):
            continue
        stamp = datetime.fromisoformat(point["timestamp"]).astimezone(EMR_TIMEZONE)
        precision = point["time_precision"]
        if precision not in {"day", "minute", "second"}:
            continue
        when = (
            stamp.date().isoformat()
            if precision == "day"
            else stamp.isoformat(timespec=precision + "s")
        )
        result.append(
            {"label": label, "value": value, "unit": unit, "time": when, "time_basis": basis}
        )
    return result


def _usable(stamp: datetime) -> bool:
    return stamp.tzinfo is not None and timedelta() <= utc_now() - stamp < _LIFETIME


class ShiftCache:
    """One bounded file. Reading never extends its lifetime; errors are cache misses."""

    def __init__(self, enabled: bool = False):
        self.save_status = ""
        self._path = _location()
        self.available = enabled is True and self._path is not None
        if self.available:
            try:
                probe = _dpapi(b"WardLens", encrypt=True)
                self.available = _dpapi(probe, encrypt=False) == b"WardLens"
            except (OSError, ValueError):
                self.available = False

    def purge(self) -> bool:
        """Delete this Windows profile's cache, also usable after disabling it."""
        with _LOCK:
            try:
                if self._path is not None:
                    self._path.unlink(missing_ok=True)
                return True
            except OSError:
                return False

    def _write(self, entries: list[dict]) -> None:
        if not entries:
            if not self.purge():
                raise OSError("Cache deletion failed")
            return
        payload = _dpapi(_encode(entries[-_MAX_ENTRIES:]), encrypt=True)
        folder = self._path.parent
        folder.mkdir(parents=True, exist_ok=True)
        # No plaintext temporary file, including on interrupted writes.
        tmp = tempfile.NamedTemporaryFile(dir=folder, delete=False)
        try:
            with tmp:
                tmp.write(payload)
            os.replace(tmp.name, self._path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def _read(self) -> list[dict]:
        try:
            with self._path.open("rb") as f:
                blob = f.read(_MAX_BYTES + 1)
        except FileNotFoundError:
            return []
        if not 0 < len(blob) <= _MAX_BYTES:
            raise ValueError("Invalid cache size")
        entries = json.loads(_dpapi(blob, encrypt=False))
        if not isinstance(entries, list) or len(entries) > _MAX_ENTRIES:
            raise ValueError("Invalid cache format")
        live = [e for e in entries if _usable(datetime.fromisoformat(e["record"]["fetched_at"]))]
        if len(live) != len(entries):
            self._write(live)
        return live

    def save(self, operator: str, bundle: PatientBundle) -> bool:
        """Save only unambiguous numeric observations from a revalidated encounter."""
        self.save_status = "cache_unavailable"
        if not self.available:
            return False
        self.save_status = "cache_scope"
        if not _usable(bundle.fetched_at):
            return False
        scope = _scope(operator, bundle.patient)
        if not scope or bundle.coverage.get("cancelled"):
            return False
        try:
            self.save_status = "cache_io_error"
            # Derive directly from this encounter. Never reuse a view belonging
            # to another selection or infer a CBC from a narrative report.
            records = [
                r
                for r in bundle.records
                if r.source_type in {"vital_signs", "weight"} or r.source_type.startswith("lab_")
            ]
            values = _values(
                build_rounding_view(replace(bundle, records=records), include_content=False)
            )
            if not values:
                self.save_status = "cache_no_values"
                return False
            record = {
                "fetched_at": bundle.fetched_at.astimezone(EMR_TIMEZONE).isoformat(),
                "values": values,
            }
            with _LOCK:
                others = [
                    e
                    for e in self._read()
                    if not hmac.compare_digest(e["tag"], _tag(scope, e["record"]))
                ]
                self._write([*others, {"tag": _tag(scope, record), "record": record}])
            self.save_status = "cache_saved"
            return True
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return False

    def load(self, operator: str, patient: PatientSummary) -> dict | None:
        """Return explicitly historical values only, never a reusable EMR response."""
        scope = _scope(operator, patient)
        if not self.available or not scope:
            return None
        try:
            with _LOCK:
                for entry in self._read():
                    record = entry["record"]
                    if hmac.compare_digest(entry["tag"], _tag(scope, record)):
                        stamp = datetime.fromisoformat(record["fetched_at"])
                        return {
                            "fetched_at": stamp.isoformat(),
                            "expires_at": (stamp + _LIFETIME).isoformat(),
                            "historical": True,
                            "values": record["values"],
                        }
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return None
        return None
