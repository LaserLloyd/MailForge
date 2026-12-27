"""What the Send confirm shows is what goes out, and an unknown outcome is never "not sent"."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import SecretStr

from mailforge.config import Settings
from mailforge.db.store import open_store, register_sites
from mailforge.ui import presend
from mailforge.ui.pages import compose, detail

from fakes import smtp_sink

ME = "sales@example.test"


@pytest.fixture
def store(tmp_path):
    register_sites(["main"])
    with open_store(tmp_path / "s.db") as s:
        yield s


@pytest.fixture
def sink(monkeypatch):
    monkeypatch.setattr("mailforge.secrets.get_smtp_secret", lambda _u: SecretStr("test-only"))
    monkeypatch.setattr("mailforge.mail.outbox._append_copy", lambda *a, **k: None)
    with smtp_sink.SmtpSink() as s:
        yield s


class _DropsAfterData(smtp_sink._Handler):
    """Takes the whole message, then the connection dies before the answer."""

    def _w(self, line):
        if line == "250 ok queued":
            self.connection.close()
            raise ConnectionAbortedError
        super()._w(line)


@pytest.fixture
def dropping_sink(monkeypatch, sink):
    monkeypatch.setattr(sink._srv, "RequestHandlerClass", _DropsAfterData)
    monkeypatch.setattr(sink._srv, "handle_error", lambda *a: None)
    return sink


def _settings(port: int) -> Settings:
    return Settings(
        imap_accounts=[{"name": "sales", "site_id": "main", "host": "imap.example",
                        "username": ME}],
        smtp={"host": "127.0.0.1", "port": port, "username": ME, "starttls": False},
    )


def _send(store, s, to, body="hello", overridden=(), draft_id=None):
    did, _ = compose.save_for_send(store, s, draft_id, ME, to, "Subject", body)
    compose.send_manual(store, s, did, ME, to, "Subject", body, None, {}, list(overridden),
                        presend.body_digest(body))
    return did


def _reply(store) -> int:
    acc = store.upsert_account("sales", "imap", "imap.example", 993, ME, "main")
    mid = store.insert_message(
        account_id=acc, folder="INBOX", uid=1, message_id="<q@example.test>", thread_id="t",
        from_addr="bob@example.test", from_name="Bob", to_addrs=ME, cc_addrs="", subject="Q",
        received_at="2026-12-01T00:00:00+00:00", raw_html=None, sanitized_text="Question?",
        has_attachments=0, link_count=0,
    )
    return store.create_draft(mid, "t", "bob@example.test", "Re: Q", "Answer.", "PENDING")


@pytest.mark.parametrize("field, shown", [
    ("eve@evil.test <friend@example.test>", ("friend@example.test",)),
    ("one@example.test; two@example.test", ("one@example.test", "two@example.test")),
    ("Bob <bob@example.test>, amy@example.test", ("bob@example.test", "amy@example.test")),
])
def test_mail_goes_to_exactly_the_addresses_the_confirm_lists(store, sink, field, shown):
    info = presend.make_confirm_info(store, recipients=field, subject="Subject", body="hello")
    assert info.recipients == shown
    _send(store, _settings(sink.port), field)
    assert tuple(sink.messages[0]["rcpt_to"]) == shown
    assert store.list_sent_messages()[0]["to_addrs"] == ", ".join(shown)


@pytest.mark.parametrize("field", ["a@b.test(c@d.test)", "a@b.test c@d.test", "nobody", ""])
def test_a_recipient_mail_programs_read_differently_is_blocked(store, sink, field):
    s = _settings(sink.port)
    checks = compose.evaluate_compose(store, s, None, ME, field, "Subject", "hello").checks
    assert "recipient_valid" in {c.id for c in presend.hard_failures(checks)}
    with pytest.raises(PermissionError):
        _send(store, s, field)
    assert sink.messages == []


def test_a_dropped_connection_after_the_text_is_unknown_and_warns_before_a_resend(
    store, dropping_sink
):
    s = _settings(dropping_sink.port)
    did, _ = compose.save_for_send(store, s, None, ME, "bob@example.test", "Subject", "hello")

    async def transmit():
        return compose.send_manual(store, s, did, ME, "bob@example.test", "Subject", "hello",
                                   None, {}, [])

    res = asyncio.run(presend.run_send(transmit))
    assert len(dropping_sink.messages) == 1  # the server has it
    assert not res.sent and res.unknown and "may or may not" in res.error
    assert store.list_sent_messages()[0]["outcome"] == "UNKNOWN"

    checks = compose.evaluate_compose(store, s, did, ME, "bob@example.test", "Subject", "hello").checks
    warned = [c for c in presend.warnings(checks) if c.id == "earlier_attempt"]
    assert warned and warned[0].overridable
    with pytest.raises(RuntimeError, match="may have gone out"):  # the send path's own guard
        _send(store, s, "bob@example.test", draft_id=did)
    assert len(dropping_sink.messages) == 1


def test_a_refused_message_is_a_known_failure(store, sink, monkeypatch):
    class Refuses(smtp_sink._Handler):
        def _w(self, line):
            super()._w("554 no" if line == "250 ok queued" else line)

    monkeypatch.setattr(sink._srv, "RequestHandlerClass", Refuses)
    with pytest.raises(Exception, match="554"):
        _send(store, _settings(sink.port), "bob@example.test")
    assert store.list_sent_messages()[0]["outcome"] == "FAILED"


def test_a_recipient_the_server_refused_is_reported(store, sink, monkeypatch):
    class RefusesOne(smtp_sink._Handler):
        def handle(self):
            real = self.rfile.readline

            def readline(*a):
                line = real(*a)
                if line.upper().startswith(b"RCPT") and b"gone@" in line:
                    self._w("550 no such user")
                    return real(*a)
                return line

            self.rfile = type("R", (), {"readline": staticmethod(readline), "closed": True,
                                        "close": lambda *_a: None})()
            super().handle()

    monkeypatch.setattr(sink._srv, "RequestHandlerClass", RefusesOne)
    _send(store, _settings(sink.port), "gone@example.test, bob@example.test")
    assert sink.messages[0]["rcpt_to"] == ["bob@example.test"]
    warning = presend.append_warning(store, store.list_sent_messages()[0]["id"])
    assert "not to everyone" in warning and "gone@example.test" in warning


def test_a_crash_mid_send_warns_when_the_saved_draft_is_opened_again(store, sink):
    s = _settings(sink.port)
    did, _ = compose.save_for_send(store, s, None, ME, "bob@example.test", "Subject", "hello")
    store.begin_send_record(ME, "bob@example.test", "Subject", "hello", draft_id=did)  # then: crash
    checks = compose.evaluate_compose(store, s, did, ME, "bob@example.test", "Subject", "hello").checks
    warned = [c for c in presend.warnings(checks) if c.id == "earlier_attempt"]
    assert warned
    with pytest.raises(RuntimeError):
        _send(store, s, "bob@example.test", draft_id=did)
    assert sink.messages == []
    _send(store, s, "bob@example.test", overridden=warned, draft_id=did)  # the owner ticked it
    assert len(sink.messages) == 1


def test_a_reply_with_an_unknown_outcome_warns_too(store, dropping_sink):
    s, did = _settings(dropping_sink.port), _reply(store)
    draft = store.get_draft(did)
    with pytest.raises(presend.SendUnknown) as e:
        detail.approve_and_transmit(store, s, draft, "Answer.", "bob@example.test", {}, [])
    assert detail.restore_after_failed_send(store, did, "Answer.", {}, e.value)
    with pytest.raises(RuntimeError, match="may have gone out"):
        detail.approve_and_transmit(store, s, draft, "Answer.", "bob@example.test", {}, [])
    assert len(dropping_sink.messages) == 1


def test_a_reply_is_not_sent_when_its_approval_cannot_be_logged(store, sink, monkeypatch):
    s, did = _settings(sink.port), _reply(store)

    def full(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("mailforge.audit.log.AuditLog.record", full)
    with pytest.raises(OSError):
        detail.approve_and_transmit(store, s, store.get_draft(did), "Answer.",
                                    "bob@example.test", {}, [])
    assert sink.messages == []
