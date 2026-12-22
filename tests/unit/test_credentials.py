"""Settings > Keys and ``mailforge keys``: by name and status, never a value."""

from __future__ import annotations

import logging

import pytest

from mailforge import credentials as C
from mailforge import secrets as S
from mailforge.config import AiSettings, Settings
from mailforge.db.store import open_store

SECRET = "correct-horse-battery"  # scrub-check: allow (invented)


@pytest.fixture
def ring(monkeypatch):
    held: dict = {}
    monkeypatch.setattr(S, "credential_state", lambda k, a: "present" if (k, a) in held else "missing")
    monkeypatch.setattr(S, "set_secret", lambda k, a, v: held.__setitem__((k, a), v))
    monkeypatch.setattr(S, "delete_secret", lambda k, a: held.pop((k, a), None))

    def get(k, a, **_kw):
        from pydantic import SecretStr

        return SecretStr(held[(k, a)]) if (k, a) in held else None

    monkeypatch.setattr(S, "get_secret", get)
    for name in ("MAILFORGE_LLM_API_KEY", "STUDIOFORGE_API_KEY", "MAILFORGE_CLOUD_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return held


@pytest.fixture
def settings():
    s = Settings(imap_accounts=[{"name": "work", "site_id": "main", "host": "imap.example",
                                 "username": "me@example.test"}],
                 smtp={"host": "smtp.example", "port": 587, "username": "me@example.test"})
    s.ai = AiSettings(backend="none")
    return s


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "k.db") as st:
        yield st


def _by_id(store, settings):
    return {r.id: r for r in C.inventory(store, settings)}


def test_every_needed_key_is_listed_with_its_status(store, settings, ring):
    rows = _by_id(store, settings)
    assert rows["imap:work"].status == rows["smtp:me@example.test"].status == "missing"
    assert "model:hosted" not in rows  # neither used nor saved
    settings.ai = AiSettings(backend="hosted")
    assert _by_id(store, settings)["model:hosted"].status == "missing"


def test_replace_tries_first_and_a_refused_value_changes_nothing(store, settings, ring, monkeypatch, caplog):
    ring[("imap", "work")] = "old"

    def login(_h, _p, _u, secret, _a="password"):
        from mailforge.accounts import AccountError

        if secret != SECRET:
            raise AccountError("IMAP login failed: the server refused the address or password")

    monkeypatch.setattr("mailforge.accounts.test_imap_login", login)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(C.KeyProblem, match="Not saved.*refused"):
        C.replace(store, settings, "imap:work", "wrong-value")
    assert ring[("imap", "work")] == "old"
    assert C.replace(store, settings, "imap:work", SECRET) == "Saved. It works."
    row = _by_id(store, settings)["imap:work"]
    assert row.status == "present" and row.last_ok
    everything = caplog.text + repr(row) + "".join(str(tuple(r)) for r in store.iter_audit())
    everything += "".join(str(tuple(r)) for r in store.conn.execute("SELECT * FROM triage_meta"))
    assert SECRET not in everything and "wrong-value" not in everything


@pytest.mark.parametrize("said,refused", [
    ("IMAP login failed: [Errno 111] Connection refused", False),
    ("Outgoing mail login failed: 5.7.8 Username and Password not accepted", True),
    ("IMAP login failed: the server refused the address or password", True),
])
def test_a_server_that_is_down_does_not_mark_the_password_refused(store, settings, ring, monkeypatch, said, refused):
    from mailforge.accounts import AccountError

    ring[("imap", "work")] = "x"

    def fail(*_a):
        raise AccountError(said)

    monkeypatch.setattr("mailforge.accounts.test_imap_login", fail)
    with pytest.raises(C.KeyProblem):
        C.test_saved(store, settings, "imap:work")
    assert (_by_id(store, settings)["imap:work"].status == "refused") is refused


def test_an_oauth_token_for_sending_can_be_saved_untested(store, settings, ring):
    settings.imap_accounts[0].auth_method = "xoauth2"
    assert C.replace(store, settings, "smtp:me@example.test", "token") == "Saved, not tested."
    assert ring[("smtp", "me@example.test")] == "token"


def test_a_model_key_with_a_pasted_quote_is_refused_without_repeating_it(store, settings, ring):
    settings.ai = AiSettings(backend="hosted")
    with pytest.raises(C.KeyProblem) as e:
        C.replace(store, settings, "model:hosted", "sk-abc\u201d")
    assert "abc" not in str(e.value) and not ring


def test_a_later_refusal_shows_until_it_works_again(store, settings, ring):
    ring[("imap", "work")] = "x"
    store.set_triage_meta("key:imap:work:ok", "2026-12-01T00:00:00+00:00")
    store.set_triage_meta("key:imap:work:refused", "2026-12-02T00:00:00+00:00")
    assert _by_id(store, settings)["imap:work"].status == "refused"
    C.note(store, "imap:work", True)
    assert _by_id(store, settings)["imap:work"].status == "present"


def test_remove_forgets_the_value_and_keeps_the_mailbox(store, settings, ring):
    ring[("imap", "work")] = "x"
    C.remove(store, settings, "imap:work")
    assert ("imap", "work") not in ring and settings.imap_accounts
    assert _by_id(store, settings)["imap:work"].status == "missing"


def test_a_key_from_the_environment_is_shown_by_variable_name_and_not_editable(store, settings, ring, monkeypatch):
    settings.ai = AiSettings(backend="hosted")
    monkeypatch.setenv("MAILFORGE_CLOUD_API_KEY", SECRET)
    row = _by_id(store, settings)["model:hosted"]
    assert row.status == "present" and not row.editable and "MAILFORGE_CLOUD_API_KEY" in row.where
    assert SECRET not in repr(row)
    with pytest.raises(C.KeyProblem, match="environment"):
        C.replace(store, settings, "model:hosted", "x", test=False)


def test_unknown_ids_are_refused(store, settings, ring):
    for bad in ("imap:nope", "smtp:x@y.example", "model:other", "agent:a", "", "work"):
        with pytest.raises(C.KeyProblem):
            C.replace(store, settings, bad, "v", test=False)


def test_agent_keys_are_listed_without_hash_or_key(store, settings, ring):
    from mailforge.agents import store as astore
    from mailforge.agents.keys import issue_key

    astore.add_agent(store, "reader", "Reader")
    key, _kid = issue_key(store, "reader")
    row = _by_id(store, settings)["agent:reader"]
    assert row.status == "present" and not row.editable and key not in repr(row)


def test_a_hanging_store_answers_locked_quickly_and_is_asked_once(monkeypatch):
    import threading
    import time

    release, calls = threading.Event(), []

    def hang(_s, _a):
        calls.append(1)
        release.wait(20)

    monkeypatch.setattr(S, "QUICK_WAIT_S", 0.2)
    monkeypatch.setattr(S, "_quick_locked_at", float("-inf"))
    monkeypatch.setattr(S, "_ensure_backend", lambda: None)
    monkeypatch.setattr(S.keyring, "get_password", hang)
    t = time.monotonic()
    got = [S.credential_state("imap", f"hang-{i}") for i in range(8)]
    release.set()
    assert got == ["locked"] * 8 and len(calls) == 1 and time.monotonic() - t < 2
