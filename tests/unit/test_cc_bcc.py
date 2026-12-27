"""Cc and Bcc from the confirm to the wire: Bcc only on the envelope, and never in
anything a machine can read."""

from __future__ import annotations

import json
import smtplib
import subprocess
import sys
from pathlib import Path

import pytest

from _agentkit import USERS, _registry_and_limits, settings  # noqa: F401
from fakes.smtp_sink import SmtpSink
from mailforge import privacy
from mailforge.bridge_ops import triage_ops
from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.mail import sent_append, smtp_sender
from mailforge.ui import presend
from mailforge.ui.pages import outbox as outbox_page
from mailforge.ui.pages import compose

ME = USERS["sales"][1]
TO, CC, BCC = "to@example.test", "cc@example.test", "hidden.one@example.test"


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "s.db") as s:
        yield s


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    from pydantic import SecretStr

    from mailforge import secrets

    monkeypatch.setattr(secrets, "get_smtp_secret", lambda _u: SecretStr("pw"))


@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setattr(sent_append, "append_to_sent", lambda account, raw: ("OK", "Sent", ""))
    with SmtpSink() as s:
        yield s


def _settings(port=2525) -> Settings:
    return Settings(
        imap_accounts=[{"name": "sales", "site_id": "main", "host": "imap.example", "username": ME}],
        smtp={"host": "127.0.0.1", "port": port, "username": ME, "starttls": False},
    )


def _send(store, s, to=TO, cc=CC, bcc=BCC, overridden=()):
    did, _rev = compose.save_for_send(store, s, None, ME, to, "Subject", "hello", cc=cc, bcc=bcc)
    compose.send_manual(store, s, did, ME, to, "Subject", "hello", None, {}, list(overridden),
                        presend.body_digest("hello"), cc=cc, bcc=bcc)
    return did


def test_bcc_is_on_the_envelope_and_nowhere_in_the_bytes(store, sink, monkeypatch):
    copies = []
    monkeypatch.setattr(sent_append, "append_to_sent",
                        lambda account, raw: copies.append(raw) or ("OK", "Sent", ""))
    did = _send(store, _settings(sink.port), to=f"{TO}, {TO.upper()}", cc=f"{CC}; {TO}",
                bcc=f"{BCC}, {CC}")
    message = sink.messages[0]
    assert message["rcpt_to"] == [TO, CC, BCC]
    for raw in (message["data"], copies[0]):
        assert b"hidden.one" not in raw.lower() and b"bcc:" not in raw.lower()
        assert f"Cc: {CC}".encode() in raw
    row = store.list_sent_messages()[0]
    assert (row["to_addrs"], row["cc_addrs"], row["bcc_addrs"]) == (TO, CC, BCC)
    assert store.get_draft(did)["bcc"] == f"{BCC}, {CC}"
    audit = " ".join(r["detail_json"] for r in store.iter_audit())
    assert "hidden.one" not in audit and '"bcc_count"' in audit


def test_a_send_without_cc_is_as_before(store, sink):
    _send(store, _settings(sink.port), cc="", bcc="")
    assert sink.messages[0]["rcpt_to"] == [TO] and b"Cc:" not in sink.messages[0]["data"]
    assert store.list_sent_messages()[0]["cc_addrs"] is None


def test_a_cc_that_is_not_what_was_saved_is_refused(store, sink):
    s = _settings(sink.port)
    did, _ = compose.save_for_send(store, s, None, ME, TO, "Subject", "hello", cc=CC)
    with pytest.raises(RuntimeError, match="Cc or Bcc changed"):
        compose.send_manual(store, s, did, ME, TO, "Subject", "hello", None, {}, [])
    assert sink.messages == []


@pytest.mark.parametrize("field", ["cc", "bcc"])
def test_block_list_format_and_first_contact_cover_every_field(store, sink, field):
    s = _settings(sink.port)
    s.security.recipient_block_domains = {"blocked.test"}
    for bad, check in (("x@blocked.test", "recipient_not_blocked"), ("nonsense", "recipient_valid")):
        ev = compose.evaluate_compose(store, s, None, ME, TO, "S", "hello", **{field: bad})
        assert check in {c.id for c in presend.hard_failures(ev.checks)}
    ev = compose.evaluate_compose(store, s, None, ME, TO, "S", "hello", **{field: "new@example.test"})
    first = next(c for c in ev.checks if c.id == "first_contact")
    assert "new@example.test" in first.detail
    with pytest.raises((RuntimeError, PermissionError)):
        _send(store, s, **{"cc": "", "bcc": "", field: "x@blocked.test"})
    assert sink.messages == []


def test_a_to_address_is_still_required(store, sink):
    ev = compose.evaluate_compose(store, _settings(), None, ME, "", "S", "hello", cc=CC, bcc=BCC)
    assert "recipient_valid" in {c.id for c in presend.hard_failures(ev.checks)}
    with pytest.raises(PermissionError):
        _send(store, _settings(sink.port), to="")
    assert sink.messages == []


def test_the_confirm_holds_each_field(store):
    info = presend.make_confirm_info(store, recipients=TO, cc=f"{CC}, {TO}", bcc=BCC,
                                     subject="S", body="b", author="agent:bot")
    assert (info.recipients, info.cc, info.bcc) == ((TO,), (CC,), (BCC,))
    assert info.first_time == {TO, CC, BCC} and info.needs_read_tick


@pytest.mark.parametrize("how", ["refused_some", "refused_all"])
def test_a_refused_bcc_is_not_named_to_machines(store, monkeypatch, how):
    def send(**kwargs):
        if how == "refused_all":
            raise smtplib.SMTPRecipientsRefused({kwargs["bcc"]: (550, b'unknown user "hidden", see also elsewhere@forward.test')})
        return smtp_sender.SendResult("<m@example.test>", b"", refused=(kwargs["bcc"],))

    monkeypatch.setattr(smtp_sender, "send_email", send)
    s = _settings()
    soft = [presend.Check("first_contact", "f", False, f"You haven't emailed: {BCC}")]
    try:
        _send(store, s, overridden=soft)
    except smtplib.SMTPRecipientsRefused:
        pass
    row = store.list_sent_messages()[0]
    words = {"refused_all": "The mail server refused it (SMTP 550).",
             "refused_some": "The mail server refused 1 of the recipients."}[how]
    assert row["error_text"] == words
    assert "hidden" in row["owner_error"]  # the owner's own page keeps the server's words
    assert "hidden" in outbox_page._error(row)
    seen = json.dumps([
        triage_ops._outbox({"kind": "sent"}, "main", store, s),
        triage_ops._sent({"id": row["id"]}, "main", store, s),
        triage_ops._activity({}, "main", store, s),
    ], default=str)
    assert words in seen and "a Bcc recipient" in seen
    for part in ("hidden", "forward.test", "unknown user"):
        assert part not in seen.lower()


@pytest.mark.parametrize("field", ["cc", "bcc"])
def test_a_private_person_in_cc_or_bcc_withholds_draft_and_sent_mail(store, field):
    person = "private.person@visitor.test"
    privacy.remember(store, {person}, "a rule")
    did, _ = compose.save_for_send(store, _settings(), None, ME, TO, "S", "hello", **{field: person})
    assert privacy.draft_private(store, store.get_draft(did))
    rid = store.begin_send_record(ME, TO, "S", "hello", **{field: person})
    store.finish_send_record(rid, "SENT")
    assert triage_ops._outbox({"kind": "sent"}, "main", store, _settings()) == {"sent": []}
    with pytest.raises(Exception, match="not found"):
        triage_ops._sent({"id": rid}, "main", store, _settings())


def test_the_confirm_dialog_lists_to_cc_and_bcc(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_cc_bcc.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout
