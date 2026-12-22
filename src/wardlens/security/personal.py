"""Build a private portable copy from the release inventory and a sealed browser envelope."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[3]
INVENTORY = "PORTABLE-FILES.json"
SEALED = "PERSONAL.wlkey"


def validate(text: str) -> str:
    if not re.fullmatch(r"WLKEY1\.[A-Za-z0-9+/]{98,744}={0,2}", text):
        raise ValueError("Invalid key envelope")
    blob = base64.b64decode(text[7:], validate=True)
    if not 74 <= len(blob) <= 556 or base64.b64encode(blob).decode("ascii") != text[7:]:
        raise ValueError("Invalid envelope length")
    return text


def read_sealed(root: Path = ROOT) -> str | None:
    path = root / SEALED
    if not path.exists():
        return None
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 768:
            return validate(path.read_text(encoding="ascii"))
    except (ValueError, OSError):
        pass
    return ""  # Damaged personal packages must not select an unrelated OS credential.


def private_zip(sealed: str, root: Path = ROOT) -> bytes:
    """Never walk a user's working directory. Only package files matching the build inventory."""
    validate(sealed)
    raw = (root / INVENTORY).read_bytes()
    hashes = json.loads(raw)
    if not isinstance(hashes, dict) or not {"WardLens.exe", "runtime/pythonw.exe"} <= hashes.keys():
        raise ValueError("Missing inventory")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for name, digest in hashes.items():
            relative = PurePosixPath(name)
            if (
                relative.is_absolute()
                or relative.as_posix() != name
                or ".." in relative.parts
                or "\\" in name
                or ":" in name
                or name.lower().endswith((".wlkey", ".zip", "msedgedriver.exe"))
                or name == INVENTORY
            ):
                raise ValueError("Unexpected release path")
            path = root / name
            if (
                not path.resolve(strict=True).is_relative_to(root.resolve())
                or path.is_symlink()
            ):
                raise ValueError("Invalid location")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Modified package")
            archive.writestr("WardLens/" + name, data)
        archive.writestr("WardLens/" + INVENTORY, raw)
        archive.writestr("WardLens/" + SEALED, sealed.encode("ascii"))
    return output.getvalue()


def save_private(data: bytes, root: Path = ROOT) -> str:
    basename = f"WardLens-Private-{secrets.token_hex(4)}.zip"
    dest = root / basename
    output = dest.open("xb")
    try:
        with output:
            output.write(data)
    except OSError:
        dest.unlink(missing_ok=True)
        raise
    return basename


def make_personal(sealed: str, root: Path = ROOT) -> str:
    return save_private(private_zip(sealed, root), root)
