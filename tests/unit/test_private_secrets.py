"""The web UI's owner-session secrets live in <data>/private/ and nowhere else.

Covers: fresh install, the one-time move from the old layout, a restart after the
move, permissions, a planted file at an old path, an unsafe folder, the launcher
flow, and that no other file in the data folder (or the log) holds a copy.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from mailforge import paths, runtime
from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.ui import app as ui_app
from mailforge.ui import pin_auth

POSIX = sys.platform != "win32"
PORT = 45871  # shared with test_ui_pin / test_healthz: the Host guard installs once per process
HOST = f"http://127.0.0.1:{PORT}"
# token_urlsafe(32) and (48): the launcher key and the cookie secret
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9_-]{43,64}")


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp_path / "home"))
    pin_auth.reset_throttle()
    yield tmp_path / "home" / "data"
    pin_auth.reset_throttle()


def _mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def _old_layout(data, *, pin: bool = True) -> dict[str, str]:
    """Write the three files the way 0.9.0.dev2 and older did (directly in the data folder)."""
    data.mkdir(parents=True, exist_ok=True)
    vals = {"ui_launcher_key": "K" * 43, "ui_storage_secret": "S" * 64, "ui_port": "54321"}
    salt = "ab" * 16
    if pin:
        vals["ui_pin"] = json.dumps({"v": 1, "alg": "pbkdf2-sha256", "iterations": 1000, "salt": salt,
                                     "hash": pin_auth._hash("482913", salt, 1000), "kind": "pin"})
    for name, v in vals.items():
        f = data / name
        f.write_text(v, encoding="utf-8")
        f.chmod(0o600)
    return vals


def test_fresh_install_creates_private_folder_and_files(_home):
    ui_app.launcher_key()
    ui_app._load_or_create_storage_secret()
    pin_auth.set_secret("482913")
    priv = _home / "private"
    assert sorted(p.name for p in priv.iterdir()) == [".layout", "ui_launcher_key", "ui_pin", "ui_storage_secret"]
    for name in paths.PRIVATE_FILES:
        assert not (_home / name).exists()
    if POSIX:
        assert _mode(priv) == 0o700
        for name in ("ui_launcher_key", "ui_pin", "ui_storage_secret"):
            assert _mode(priv / name) == 0o600


def test_private_files_moved_once(_home):
    vals = _old_layout(_home)
    d = paths.private_dir()
    for name, v in vals.items():
        assert (d / name).read_text(encoding="utf-8") == v
        assert not (_home / name).exists()
        if POSIX:
            assert _mode(d / name) == 0o600
    assert (d / paths.PRIVATE_LAYOUT_MARKER).exists()
    # the PIN and the cookie secret keep working from the new place
    assert pin_auth.pin_is_set() and pin_auth.verify("482913")
    cookie = pin_auth.make_cookie(vals["ui_storage_secret"], remember=True)
    assert pin_auth.cookie_valid(ui_app._load_or_create_storage_secret(), cookie)
    assert ui_app.launcher_key() == vals["ui_launcher_key"]


def test_old_file_wins_over_a_premade_private_copy(_home):
    """Before the move has finished, a file already in private/ was not put there by the
    move: the owner's file at the old path replaces it."""
    vals = _old_layout(_home)
    (_home / "private").mkdir(mode=0o700)
    (_home / "private" / "ui_launcher_key").write_text("X" * 43, encoding="utf-8")
    d = paths.private_dir()
    assert (d / "ui_launcher_key").read_text(encoding="utf-8") == vals["ui_launcher_key"]
    assert not (_home / "ui_launcher_key").exists()


def test_restart_after_migration_changes_nothing(_home):
    vals = _old_layout(_home)
    paths.private_dir()
    before = {n: (_home / "private" / n).read_bytes() for n in vals}
    runtime.prepare_private_state(start_ui=False)  # what a second start does
    paths.private_dir()
    after = {n: (_home / "private" / n).read_bytes() for n in vals}
    assert before == after
    assert not any((_home / n).exists() for n in vals)


def test_planted_file_at_old_path_is_removed_never_adopted(_home, caplog):
    """After the move, anyone who can write the data folder could drop a ui_pin with a PIN
    they know; it must never become the PIN (no PIN set stays no PIN set)."""
    _old_layout(_home, pin=False)
    paths.private_dir()
    assert not pin_auth.pin_is_set()
    salt = "cd" * 16
    (_home / "ui_pin").write_text(json.dumps({"v": 1, "alg": "pbkdf2-sha256", "iterations": 1000, "salt": salt,
                                              "hash": pin_auth._hash("111111", salt, 1000), "kind": "pin"}),
                                    encoding="utf-8")
    (_home / "ui_launcher_key").write_text("P" * 43, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert not pin_auth.pin_is_set()
    assert not (_home / "ui_pin").exists() and not (_home / "ui_launcher_key").exists()
    assert ui_app.launcher_key() == "K" * 43
    assert "P" * 43 not in caplog.text


@pytest.mark.skipif(not POSIX, reason="symlinks and modes")
def test_private_folder_that_is_a_link_refuses(_home, tmp_path):
    _home.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (_home / "private").symlink_to(elsewhere)
    with pytest.raises(paths.PrivateDirError):
        paths.private_dir()
    with pytest.raises(paths.PrivateDirError):
        ui_app.launcher_key()
    assert not any(elsewhere.iterdir())


@pytest.mark.skipif(not POSIX, reason="symlinks")
def test_failed_migration_refuses_to_start(_home, tmp_path):
    """An old-layout entry that cannot be moved safely (here a link) stops the start with a
    clear message; nothing is half-adopted and the message carries no secret."""
    vals = _old_layout(_home)
    (_home / "ui_pin").unlink()
    target = tmp_path / "pin-elsewhere"
    target.write_text(vals["ui_pin"], encoding="utf-8")
    (_home / "ui_pin").symlink_to(target)
    with pytest.raises(SystemExit) as ei:
        runtime.prepare_private_state(start_ui=False)
    msg = str(ei.value)
    assert "will not start" in msg and "ui_pin" in msg
    assert vals["ui_storage_secret"] not in msg and vals["ui_launcher_key"] not in msg
    assert not (_home / "private" / paths.PRIVATE_LAYOUT_MARKER).exists()
    assert not (_home / "private" / "ui_pin").exists()
    with pytest.raises(paths.PrivateDirError):
        pin_auth.pin_is_set()  # fail closed: never "no PIN" because the file was not found


def test_planted_port_file_cannot_redirect_the_launcher(_home, monkeypatch):
    """The port file says where `mailforge open` (and other launchers) send the launcher
    key. A port written at the old path after the move is removed and never used."""
    monkeypatch.delenv("MAILFORGE_UI_PORT", raising=False)
    _old_layout(_home)
    assert ui_app.persistent_port() == 54321
    (_home / "ui_port").write_text("40404", encoding="utf-8")
    assert ui_app.persistent_port() == 54321
    assert not (_home / "ui_port").exists()


def test_old_helper_refuses_private_names():
    for name in paths.PRIVATE_FILES:
        with pytest.raises(ValueError):
            paths.runtime_file(name)
    assert paths.runtime_file("RESET_LOGIN").name == "RESET_LOGIN"


def test_session_store_goes_to_private(_home, monkeypatch):
    monkeypatch.delenv("NICEGUI_STORAGE_PATH", raising=False)
    runtime.prepare_private_state(start_ui=True)
    assert os.environ["NICEGUI_STORAGE_PATH"] == str(_home / "private" / "nicegui")
    from nicegui.storage import Storage

    old = Storage.path
    try:
        ui_app._pin_session_store()
        assert Storage.path == (_home / "private" / "nicegui").resolve()
    finally:
        Storage.path = old


def test_launcher_rotation_stays_in_private(_home, monkeypatch):
    _old_layout(_home)
    flag: dict = {}
    seen: list = []
    handlers: dict = {}

    class _UI:
        navigate = SimpleNamespace(to=seen.append)

        @staticmethod
        def page(path):
            return lambda f: handlers.setdefault(path, f)

    monkeypatch.setattr(ui_app, "nicegui_app", SimpleNamespace(storage=SimpleNamespace(user=flag)))
    monkeypatch.setattr(ui_app, "ui", _UI)
    monkeypatch.setattr(ui_app, "_LAUNCHER_KEY", ui_app.launcher_key())
    monkeypatch.setattr(ui_app, "_PREV_LAUNCHER_KEY", None)
    monkeypatch.setattr(ui_app, "_PAGES_REGISTERED", False)
    ui_app._register_pages(None, None, None)
    first = ui_app._LAUNCHER_KEY
    assert first == "K" * 43
    handlers["/launch"](k=first)
    assert flag.get("authenticated") is True and seen == ["/"]
    rotated = (_home / "private" / "ui_launcher_key").read_text(encoding="utf-8")
    assert rotated != first and rotated == ui_app._LAUNCHER_KEY
    if POSIX:
        assert _mode(_home / "private" / "ui_launcher_key") == 0o600
    # nothing written beside the data folder: no key file, no temp file
    assert sorted(p.name for p in _home.iterdir()) == ["private"]
    assert sorted(p.name for p in (_home / "private").iterdir()) == [
        ".layout", "ui_launcher_key", "ui_pin", "ui_port", "ui_storage_secret"]
    monkeypatch.setattr(ui_app, "_PAGES_REGISTERED", False)


def test_pin_signin_works_after_the_move_and_no_copy_leaks(_home, tmp_path, caplog):
    """The migrated PIN signs in over HTTP; afterwards no file in the data folder outside
    private/ (the mail store included) and no log line holds a secret or anything token-shaped."""
    _old_layout(_home)
    caplog.set_level(logging.DEBUG)
    with open_store(_home / "agent.db") as store:
        try:
            ui_app.build_app(store, Settings(imap_accounts=[]), None, port=PORT)
        except RuntimeError:
            ui_app._STORAGE_SECRET = ui_app._load_or_create_storage_secret()
            ui_app._STORE = store
            ui_app._LAUNCHER_KEY = ui_app.launcher_key()
            ui_app._register_signin()
        c = TestClient(ui_app.nicegui_app, base_url=HOST, follow_redirects=False)
        assert c.post("/signin", data={"secret": "000000"}).status_code != 303
        ok = c.post("/signin", data={"secret": "482913"})
        assert ok.status_code == 303 and "mf_auth" in ok.headers["set-cookie"]
        ui_app.rotate_launcher_key()
    secrets = [(_home / "private" / n).read_text(encoding="utf-8").strip()
               for n in ("ui_launcher_key", "ui_pin", "ui_storage_secret")]
    secrets += ["K" * 43, "S" * 64]
    for p in _home.rglob("*"):
        if not p.is_file() or (_home / "private") in p.parents:
            continue
        blob = p.read_bytes()
        for s in secrets:
            assert s.encode() not in blob, f"a secret is copied in {p.name}"
    assert not TOKEN_SHAPE.search(caplog.text)
    for s in secrets:
        assert s not in caplog.text
