import base64
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from wardlens.config import AppSettings
from wardlens.security import personal
from wardlens.security.secrets import MemorySecretStore
from wardlens.services.session import ClinicalSession, UserError

SEALED = "WLKEY1." + base64.b64encode(bytes(range(100))).decode("ascii")


def test_private_package_only_includes_pristine_release_members(tmp_path):
    src = tmp_path / "WardLens"
    (src / "runtime").mkdir(parents=True)
    (src / "WardLens.exe").write_bytes(b"launcher")
    (src / "runtime/pythonw.exe").write_bytes(b"python")
    output = tmp_path / "public.zip"
    command = [
        sys.executable,
        str(Path(__file__).parents[1] / "scripts/create_portable_zip.py"),
        str(src),
        str(output),
    ]
    subprocess.run(command, check=True)
    with zipfile.ZipFile(output) as z:
        assert "WardLens/PERSONAL.wlkey" not in z.namelist()
        z.extractall(tmp_path)
    (src / "private.csv").write_text("not included")
    (src / "runtime/unexpected").write_text("not included")
    package = src / personal.make_personal(SEALED, src)
    with zipfile.ZipFile(package) as z:
        assert set(z.namelist()) == {
            "WardLens/" + name
            for name in (personal.INVENTORY, personal.SEALED, "WardLens.exe", "runtime/pythonw.exe")
        }
        z.extractall(tmp_path / "other")
    assert personal.read_sealed(tmp_path / "other/WardLens") == SEALED
    (src / "WardLens.exe").write_bytes(b"changed")
    with pytest.raises(ValueError):
        personal.make_personal(SEALED, src)
    assert list(src.glob("*.zip")) == [package]
    (src / personal.SEALED).write_text("invalid")
    assert personal.read_sealed(src) == ""
    assert subprocess.run(command).returncode != 0


def test_private_package_never_reuses_or_replaces_workstation_credential(tmp_path, monkeypatch):
    monkeypatch.setattr(personal, "read_sealed", lambda: SEALED)
    store = MemorySecretStore()
    store.set("openrouter_api_key", "previous-machine-key")
    app = ClinicalSession(
        settings=AppSettings(), settings_path=tmp_path / "prefs", secret_store=store
    )
    seen = []
    monkeypatch.setattr(app.ai.client, "verify_key", seen.append)
    try:
        assert app.state()["personal_package"] and not app.state()["has_api_key"]
        assert SEALED not in str(app.state())
        assert app.action("personal_get", {}) == {"sealed": SEALED}
        with pytest.raises(UserError):
            app.action("personal_build", dict(confirm=True, sealed="not sealed"))
        fake = "sk-or-" + "a" * 64
        app.action("key_save", {"key": fake, "temporary": False})
        until = time.monotonic() + 3
        while app.busy:
            assert time.monotonic() < until
            time.sleep(0.01)
        assert app.state()["temporary_key"] and seen == [fake]
        assert fake not in str(app.state())
        app.action("logout", {})
        assert not app.state()["has_api_key"]
        app.action("key_delete", {})
        assert store.get("openrouter_api_key") == "previous-machine-key"
    finally:
        app.close()
