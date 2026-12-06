"""S10: first-run wizard, atomic mailbox add, local probe, core without the LLM extra."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import keyring
import keyring.backend
import pytest

from mailforge import accounts
from mailforge import secrets as secrets_mod
from mailforge.accounts import AccountError
from mailforge.ai import choice as ch
from mailforge.ai import probe
from mailforge.config import IMAPAccount, Settings
from mailforge.mail import providers_table as pt
from mailforge.ui.pages import setup

HERE = Path(__file__).resolve().parent


class _Memory(keyring.backend.KeyringBackend):
    priority = 1

    def __init__(self):
        self.d: dict = {}

    def get_password(self, service, username):
        return self.d.get((service, username))

    def set_password(self, service, username, password):
        self.d[(service, username)] = password

    def delete_password(self, service, username):
        self.d.pop((service, username), None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A scratch home AND a scratch keyring: nothing here can reach the real ones."""
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp_path))
    cfg = tmp_path / "config" / "config.toml"
    cfg.parent.mkdir(parents=True)
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    previous = keyring.get_keyring()
    mem = _Memory()
    keyring.set_keyring(mem)
    monkeypatch.setattr(secrets_mod, "_fallback_configured", True, raising=False)
    yield tmp_path, cfg, mem
    keyring.set_keyring(previous)


def _site(settings):
    return next(iter(settings.sites))


def _args(settings, **over):
    base = dict(name="alex", username="alex@example.test", site_id=_site(settings), imap_host="imap.example.test",
                imap_secret="pw-one", smtp_host="smtp.example.test")
    base.update(over)
    return base


def _rows(settings):
    from mailforge.db.store import open_store

    with open_store(settings.resolved_db_path()) as st:
        return [r["name"] for r in st.conn.execute("SELECT name FROM accounts").fetchall()]


# ------------------------------------------------------------------ the wizard shows without a mailbox
def test_setup_shown_without_mailbox(home):
    assert setup.needs_setup(Settings()) is True
    s = Settings()
    s.imap_accounts.append(IMAPAccount(name="a", site_id=_site(s), host="h", port=993, username="a@example.test"))
    assert setup.needs_setup(s) is False
    assert setup.STEPS == ("mailbox", "ai", "pin", "done")
    # the home and inbox routes hand a first run to the wizard
    src = (HERE.parents[1] / "src" / "mailforge" / "ui" / "app.py").read_text(encoding="utf-8")
    assert src.count("setup_page.needs_setup(settings)") >= 3 and '"/setup"' in src


# ------------------------------------------------------------------ one function, three stores, all or nothing
def test_add_mailbox_atomic_rollback(home, monkeypatch):
    tmp, cfg, mem = home
    s = Settings()
    s.save()
    before = cfg.read_bytes()

    # 1. the keyring fails on the second secret: nothing remains anywhere
    real_set = secrets_mod.set_smtp_secret

    def boom(*a, **k):
        raise RuntimeError("keyring locked")

    monkeypatch.setattr(secrets_mod, "set_smtp_secret", boom)
    with pytest.raises(AccountError, match="keyring locked"):
        accounts.add_account(s, **_args(s))
    assert mem.d == {} and cfg.read_bytes() == before and s.imap_accounts == [] and s.smtp is None
    monkeypatch.setattr(secrets_mod, "set_smtp_secret", real_set)

    # 2. the database row fails: keyring and config are put back
    import mailforge.accounts as acc

    monkeypatch.setattr(acc, "_write_account_row", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(AccountError, match="disk full"):
        accounts.add_account(s, **_args(s))
    assert mem.d == {} and cfg.read_bytes() == before and s.imap_accounts == [] and s.smtp is None
    monkeypatch.undo()

    # 3. the config write fails last: the row and both secrets are taken back
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp))
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))

    def no_config(self, *a, **k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(Settings, "save_added_account", no_config)
    with pytest.raises(AccountError, match="read-only"):
        accounts.add_account(s, **_args(s))
    assert mem.d == {} and cfg.read_bytes() == before and s.imap_accounts == [] and s.smtp is None
    assert _rows(s) == []
    monkeypatch.undo()

    # and the same call, undisturbed, writes all three
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp))
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    acct = accounts.add_account(s, **_args(s))
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert [a["name"] for a in data["imap_accounts"]] == ["alex"] and data["smtp"]["host"] == "smtp.example.test"
    assert mem.d[("mailforge.imap.alex", "alex")] == "pw-one" or any(v == "pw-one" for v in mem.d.values())
    assert len([k for k in mem.d]) == 2 and _rows(s) == ["alex"] and acct.name == "alex"


def test_a_failed_add_keeps_an_existing_mailboxs_credentials(home, monkeypatch):
    tmp, cfg, mem = home
    s = Settings()
    accounts.add_account(s, **_args(s))
    snapshot = dict(mem.d)
    config = cfg.read_bytes()
    monkeypatch.setattr(Settings, "save_added_account",
                        lambda self, *a, **k: (_ for _ in ()).throw(OSError("nope")))
    with pytest.raises(AccountError):
        accounts.add_account(s, **_args(s, name="second", username="second@example.test", imap_secret="pw-two"))
    assert mem.d == snapshot and cfg.read_bytes() == config and [a.name for a in s.imap_accounts] == ["alex"]
    assert _rows(s) == ["alex"]


# ------------------------------------------------------------------ the credential check does not save or send
def test_wrong_password_is_refused_before_anything_is_saved(home):
    from fakes.imap_fake import FakeImap, make_self_signed
    from fakes.smtp_sink import SmtpSink
    import os

    tmp, cfg, mem = home
    cert, key = make_self_signed(tmp / "tls")
    old = os.environ.get("SSL_CERT_FILE")
    os.environ["SSL_CERT_FILE"] = str(cert)
    try:
        with FakeImap({"alex@example.test": "right"}, certfile=cert, keyfile=key) as imap, SmtpSink() as sink:
            with pytest.raises(AccountError, match="IMAP login failed"):
                accounts.check_credentials("127.0.0.1", imap.port, "alex@example.test", "wrong",
                                           smtp_host="127.0.0.1", smtp_port=sink.port, smtp_starttls=False)
            accounts.check_credentials("127.0.0.1", imap.port, "alex@example.test", "right",
                                       smtp_host="127.0.0.1", smtp_port=sink.port, smtp_starttls=False)
            assert sink.messages == []  # EHLO and AUTH only: no mail
    finally:
        if old is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = old
    assert mem.d == {} and not cfg.exists()


# ------------------------------------------------------------------ the local probe wants a real model list
def test_local_probe_needs_model_list():
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body, code = {
                "/models": (json.dumps({"object": "list", "data": [{"id": "m-1"}, {"id": "m-2"}]}), 200),
                "/wiki/v1/models": ("<html>a wiki server</html>", 200),
                "/empty/v1/models": (json.dumps({"data": []}), 200),
                "/err/v1/models": ("{}", 500),
            }.get(self.path, ("", 404))
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body.encode())

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert probe.model_ids({"data": [{"id": "x"}, {"nope": 1}]}) == ["x"]
        assert probe.model_ids("html") == [] and probe.model_ids({"data": "x"}) == []
        assert probe.probe_local([base + "/wiki/v1", base + "/empty/v1", base + "/err/v1", base + "/gone/v1"]) is None
        found = probe.probe_local([base + "/wiki/v1", base])
        assert found is not None and found.model == "m-1" and found.models == ("m-1", "m-2")
        assert found.base_url == base
    finally:
        srv.shutdown()
    # the default candidates are exactly the three local ports
    assert [u.rsplit(":", 1)[1].split("/")[0] for u in probe.DEFAULT_CANDIDATES] == ["1234", "11434", "8080"]


# ------------------------------------------------------------------ safe defaults and the PIN step
def test_wizard_defaults_safe(home, monkeypatch):
    s = Settings()
    d = setup.safe_defaults(s)
    assert d["require_human_approval"] is True and d["autosend_allowed"] is False
    setup.choose_no_ai(s)
    assert setup.safe_defaults(s)["ai_level"] == "none"
    assert json.loads(json.dumps(tomllib.loads(home[1].read_text(encoding="utf-8"))))["ai"]["backend"] == "none"
    # no agent has a key after a wizard run
    from mailforge.db.store import open_store

    with open_store(s.resolved_db_path()) as st:
        assert st.conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 0
    # the PIN step exists, and skipping it is refused when the UI is not loopback-only
    assert "pin" in setup.STEPS
    monkeypatch.setenv("MAILFORGE_UI_HOST", "0.0.0.0")
    assert setup.pin_skip_refused() is True
    monkeypatch.setenv("MAILFORGE_UI_HOST", "127.0.0.1")
    assert setup.pin_skip_refused() is False
    assert setup.pin_skip_refused("::1") is False and setup.pin_skip_refused("192.168.1.5") is True  # scrub-check: allow (public provider domain, test input)
    assert setup.pin_skip_refused("localhost") is False


def test_the_wizards_ai_step_is_the_settings_picker():
    from mailforge.ui.pages.settings import ai as pane

    src = (HERE.parents[1] / "src" / "mailforge" / "ui" / "pages" / "setup.py").read_text(encoding="utf-8")
    assert "ai_pane.picker(" in src and "ch.candidate(" in src
    assert [v for v, _l, _h in pane.LEVEL_OPTIONS] == list(ch.LEVELS)


def test_providers_table():
    ids = [p.id for p in pt.PROVIDERS]
    assert ids[:4] == ["gmail", "icloud", "fastmail", "yahoo"] and "imap" in ids and "outlook" in ids
    out = pt.get("outlook")
    assert out.supported is False and "not support" in out.unsupported_note and not out.imap_host
    for p in pt.PROVIDERS:
        if p.supported and p.id != "imap":
            assert p.imap_host and p.smtp_host and p.password_hint
    assert pt.guess("someone@GMAIL.com").id == "gmail" and pt.guess("x@hotmail.com").id == "outlook"  # scrub-check: allow (public provider domain, test input)
    assert pt.guess("x@unknown.example") is None
    assert setup.label_for("Alex.Smith@gmail.com", set()) == "alex.smith"  # scrub-check: allow (public provider domain, test input)
    assert setup.label_for("alex@gmail.com", {"alex"}) == "alex-2"  # scrub-check: allow (public provider domain, test input)


# ------------------------------------------------------------------ core without the LLM extra
def test_core_imports_without_llm_extra():
    """With the ``lmstudio`` SDK missing, the package, the UI and the wizard still import and the
    bridge degrades instead of failing (the ``llm`` extra is optional)."""
    code = (
        "import sys\n"
        "sys.modules['lmstudio'] = None\n"      # an import of it raises ImportError
        "import mailforge.cli, mailforge.runtime, mailforge.accounts\n"
        "import mailforge.ui.app, mailforge.ui.pages.setup, mailforge.ai.probe\n"
        "from mailforge.llm import bridge\n"
        "assert bridge.lms is None and bridge._HAVE_LMS is False\n"
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.strip().endswith("ok"), out.stderr[-1500:]
    py = tomllib.loads((HERE.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert "lmstudio" not in " ".join(py["project"]["dependencies"]) and "llm" in py["project"]["optional-dependencies"]


def test_no_openclaw_wording_in_the_interface():
    root = HERE.parents[1] / "src" / "mailforge"
    hits = []
    for base in (root / "ui", root / "service"):
        for f in base.rglob("*"):
            if f.suffix in (".py", ".js", ".html", ".css") and "openclaw" in f.read_text(encoding="utf-8").lower():
                hits.append(f.name)
    assert hits == []


def test_the_wizard_page_renders_and_outlook_shows_the_plain_line(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "sim"),
         str(HERE / "_sim_s10.py")],
        capture_output=True, text=True, timeout=300, cwd=str(HERE),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout


# ------------------------------------------------------------------ tester additions
def test_a_failure_after_the_account_row_is_written_leaves_no_row(home, monkeypatch):
    """The row is upserted and then the old mailbox's grants are dropped: if the second
    step fails the row must be taken back with the keyring and the config."""
    tmp, cfg, mem = home
    s = Settings()
    s.save()
    before = cfg.read_bytes()
    import mailforge.agents.store as agent_store

    def boom(*a, **k):
        raise RuntimeError("grants table locked")

    monkeypatch.setattr(agent_store, "drop_mailbox_grants", boom)
    with pytest.raises(AccountError, match="grants table locked"):
        accounts.add_account(s, **_args(s))
    assert mem.d == {} and cfg.read_bytes() == before and s.imap_accounts == []
    assert _rows(s) == []


def test_the_first_mailbox_never_starts_with_a_model_the_person_did_not_choose(home):
    """An abandoned wizard must leave No AI in force: without an [ai] table the older
    [llm] defaults point at a local server."""
    from mailforge.ai.registry import effective_ai

    tmp, cfg, mem = home
    s = Settings()
    assert effective_ai(s).backend == "local"  # the unwritten default is NOT No AI
    assert setup.add_first_mailbox(s, **_args(s)).name == "alex"
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["ai"]["backend"] == "none" and [a["name"] for a in data["imap_accounts"]] == ["alex"]
    assert effective_ai(Settings()).backend == "none"  # as the next start will read it
    # a level the person already chose is left alone
    s2 = Settings()
    cand = ch.candidate(s2, ch.Choice(level="local", local_url="http://localhost:1234/v1", local_model="m"))
    ch.apply(s2, cand)
    setup.add_first_mailbox(s2, **_args(s2, name="b", username="b@example.test"))
    assert s2.ai.backend == "local"


def test_no_model_server_found_means_blank_local_fields():
    assert setup.local_prefill(None) == ("", "")
    f = probe.Found("http://localhost:11434/v1", "m1", ("m1", "m2"))
    assert setup.local_prefill(f) == ("http://localhost:11434/v1", "m1")


def test_listeners_are_started_for_a_mailbox_that_has_none(monkeypatch):
    from mailforge import runtime

    started = []
    monkeypatch.setattr(runtime, "_live_add_listener", lambda a: started.append(a.name) or True)
    s = Settings()
    s.imap_accounts.append(IMAPAccount(name="a", site_id=_site(s), host="h", port=993, username="a@example.test"))
    runtime.ensure_listeners(s)
    assert started == ["a"]
    monkeypatch.setattr(runtime, "_live_add_listener", None)
    runtime.ensure_listeners(s)  # no service here: nothing happens, nothing raises


def test_cli_setup_wizard_adds_through_add_account_and_keeps_other_mailboxes(home, monkeypatch):
    from typer.testing import CliRunner

    from mailforge import cli

    tmp, cfg, mem = home
    s = Settings()
    accounts.add_account(s, **_args(s))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "pw-two")
    # label, imap host, port, username, site, auth, smtp host, smtp port, same secret
    answers = "second\nimap.two.test\n993\nsecond@example.test\n\n\nsmtp.two.test\n587\ny\n"
    out = CliRunner().invoke(cli.app, ["setup-wizard"], input=answers)
    assert out.exit_code == 0, out.output
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert [a["name"] for a in data["imap_accounts"]] == ["alex", "second"]
    assert len(mem.d) == 4 and _rows(Settings()) == ["alex", "second"]
