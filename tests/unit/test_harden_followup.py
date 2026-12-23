"""Second look at the hardening: no draft goes out twice, a key test a wrong key cannot pass, no
model reads mail that nobody switched on, and only form mail is private after a real ingest."""

from __future__ import annotations

import asyncio
import json
import smtplib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from _agentkit import _registry_and_limits, agent, inbound, ok, refused  # noqa: F401
from _agentkit import settings as agent_settings
from _fake_imap import FakeServer
from test_adversarial_prompts import SPANISH, _put, kit, _settings as model_settings
from test_credentials import ring, settings, store as key_store  # noqa: F401
from test_harden_actions_send import ME, _reply, _send, _settings as send_settings, sink, store  # noqa: F401

from mailforge import credentials as C
from mailforge import translate
from mailforge.agent.graph import AgentGraph
from mailforge.config import AiSettings, IMAPAccount, PrivateRule, Settings, TranslationSettings
from mailforge.db.store import open_store
from mailforge.llm.bridge import LMStudioBridge, resolve_llm_api_key
from mailforge.mail import imap_listener, smtp_sender
from mailforge.mail.imap_listener import IMAPListener
from mailforge.ui import presend
from mailforge.ui.pages import detail

KEY, WRONG = "k-invented-right", "k-invented-wrong"


# ------------------------------------------------------------------ the send path
def _hour_ago(store):
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    store.conn.execute("UPDATE drafts SET updated_at=?", (old,))
    store.conn.commit()


def test_a_reply_delivered_just_before_a_crash_is_never_offered_again(store, sink):
    s, did = send_settings(sink.port), _reply(store)
    detail.approve_and_transmit(store, s, store.get_draft(did), "Answer.", "bob@example.test", {}, [])
    assert store.get_draft(did)["state"] == "APPROVED"  # the process dies before it is marked sent
    _hour_ago(store)
    assert store.release_interrupted_sends() == []
    row = store.get_draft(did)
    assert row["state"] == "SENT" and row["sent_at"]
    # and whatever puts it back, the send path itself says no
    store.update_draft_state(did, "PENDING", expect_states=None)
    with pytest.raises(RuntimeError, match="already sent"):
        detail.approve_and_transmit(store, s, store.get_draft(did), "Answer.", "bob@example.test", {}, [])
    assert len(sink.messages) == 1


@pytest.mark.parametrize("char", ["​", "‮", "­", "﻿"])
def test_an_address_with_an_unseen_character_is_not_sent_to(store, sink, char):
    field = f"bob@exam{char}ple.test"
    with pytest.raises(PermissionError):
        presend.wire_recipients(field)
    with pytest.raises(PermissionError):
        _send(store, send_settings(sink.port), field)
    assert sink.messages == []


@pytest.mark.parametrize("error, unknown", [
    (smtplib.SMTPServerDisconnected("gone"), True), (TimeoutError(), True),
    (smtplib.SMTPResponseException(500, "Line too long."), True),
])
def test_whatever_ends_the_data_step_without_an_answer_is_unknown(monkeypatch, error, unknown):
    server = smtplib.SMTP()
    monkeypatch.setattr(server, "putcmd", lambda *a: None)
    replies = iter([(354, b"go")])

    def getreply():
        got = next(replies, None)
        if got is None:
            raise error
        return got

    monkeypatch.setattr(server, "getreply", getreply)
    monkeypatch.setattr(server, "send", lambda *a: None)
    with pytest.raises(type(error)) as e:
        server.data(b"text")
    assert smtp_sender.outcome_unknown(e.value) is unknown


@pytest.mark.parametrize("code, unknown", [(554, False), (421, False), (-1, True)])
def test_only_a_real_no_from_the_server_counts_as_not_sent(code, unknown):
    assert smtp_sender.outcome_unknown(smtplib.SMTPDataError(code, b"x")) is unknown


def test_the_confirm_ticks_other_threads_only_when_it_compared_them():
    def rows(compared):
        report = SimpleNamespace(flags={"crossthread": {"compared": compared}}, reasons=[])
        return {c.id for c in presend._guard_checks(report)}

    assert "other_threads" not in rows(False) and "other_threads" in rows(True)


def test_a_send_cut_off_by_a_stop_is_never_reported_or_recorded_as_sent(store):
    persisted = []

    async def stopping():
        return None  # what the UI's thread helper answers while the app stops

    res = asyncio.run(presend.run_send(stopping, persist=persisted.append, on_failed=persisted.append, store=store))
    assert not res.sent and res.unknown and persisted == []


def test_a_new_reply_to_the_same_mail_still_warns_about_the_cut_off_one(store):
    did = _reply(store)
    store.conn.execute(
        "INSERT INTO sent_messages(draft_id,site_id,origin,from_addr,to_addrs,outcome,created_at) "
        "VALUES(?,'main','ui_draft',?,'bob@example.test','UNKNOWN','2026-12-01T00:00:00+00:00')", (did, ME))
    store.update_draft_state(did, "REJECTED", expect_states=None)
    mid = store.get_draft(did)["message_id"]
    again = store.create_draft(mid, "t", "bob@example.test", "Re: Q", "Second.", "PENDING")
    other = store.create_manual_draft(ME, "bob@example.test", "s", "text")
    assert store.send_outcome_unknown(again) and not store.send_outcome_unknown(other)
    store.conn.execute(
        "INSERT INTO sent_messages(draft_id,site_id,origin,from_addr,to_addrs,outcome,created_at) "
        "VALUES(?,'main','ui_draft',?,'bob@example.test','SENT','2026-12-02T00:00:00+00:00')", (again, ME))
    third = store.create_draft(mid, "t", "bob@example.test", "Re: Q", "Third.", "PENDING")
    assert not store.send_outcome_unknown(third)  # answered since: no warning for ever


def test_a_saved_draft_that_was_delivered_leaves_the_saved_drafts(store, sink):
    did = _send(store, send_settings(sink.port), "bob@example.test")
    assert store.get_draft(did)["state"] == "DRAFT"  # the crash came before it was marked
    _hour_ago(store)
    assert store.release_interrupted_sends() == [] and store.get_draft(did)["state"] == "SENT"


def test_an_encoded_word_is_not_an_address():
    assert presend.wire_recipients("bob@example.test") == "bob@example.test"
    with pytest.raises(PermissionError):
        presend.wire_recipients("=?utf-8?q?eve?=@example.test")


# ------------------------------------------------------------------ keys
class _Provider:
    """A hosted service or a local server. ``open_list``: /models answers for any key."""

    def __init__(self, monkeypatch, *, open_list=False, reply=None):
        self.open_list, self.reply, self.seen = open_list, reply, []
        monkeypatch.setattr(httpx, "request", self.request)

    def request(self, method, url, headers=None, json=None, **_kw):
        good = KEY in " ".join((headers or {}).values())
        self.seen.append((method, json))
        if method == "GET":
            return httpx.Response(200 if good or self.open_list else 401, json={"data": []})
        if self.reply is not None:
            return self.reply(good)
        return httpx.Response(200 if good else 401, json={"choices": [{}]} if good else {})


def _hosted():
    return AiSettings(backend="hosted", hosted={"base_url": "https://api.provider.example/v1", "model": "m"})


@pytest.mark.parametrize("reply", [
    None, lambda good: httpx.Response(200, json={"choices": [{}]} if good else {"base_resp": {"status_code": 1004}})])
def test_a_wrong_hosted_key_cannot_pass_even_when_the_model_list_is_open(
        key_store, settings, ring, monkeypatch, reply):
    settings.ai, net = _hosted(), _Provider(monkeypatch, open_list=True, reply=reply)
    with pytest.raises(C.KeyProblem, match="refused") as e:
        C.replace(key_store, settings, "model:hosted", WRONG)
    assert not ring and WRONG not in str(e.value)
    assert C.replace(key_store, settings, "model:hosted", KEY) == "Saved. It works."
    bodies = [b for m, b in net.seen if m == "POST"]
    assert bodies and all(b["messages"] == [{"role": "user", "content": "Hello"}] and b["max_tokens"] == 1
                          for b in bodies)


def test_a_list_that_checks_keys_is_proof_enough_and_nothing_is_asked_of_the_model(
        key_store, settings, ring, monkeypatch):
    settings.ai, net = _hosted(), _Provider(monkeypatch)
    C.replace(key_store, settings, "model:hosted", KEY)
    assert {m for m, _b in net.seen} == {"GET"}


def test_a_key_nobody_could_confirm_is_never_called_working(key_store, settings, ring, monkeypatch):
    settings.ai = _hosted()
    _Provider(monkeypatch, open_list=True, reply=lambda good: httpx.Response(402, json={}))
    assert C.replace(key_store, settings, "model:hosted", KEY) == "Saved, not tested."
    with pytest.raises(C.KeyProblem, match="could not be confirmed"):
        C.test_saved(key_store, settings, "model:hosted")
    row = {r.id: r for r in C.inventory(key_store, settings)}["model:hosted"]
    assert not row.last_ok and not row.last_refused


def test_the_local_servers_key_can_be_saved_tested_used_and_removed(key_store, settings, ring, monkeypatch):
    settings.ai = AiSettings(backend="local")
    _Provider(monkeypatch)

    def row():
        return {r.id: r for r in C.inventory(key_store, settings)}["model:local"]

    assert row().status == "off" and row().editable
    bridge = LMStudioBridge.from_settings(settings)
    assert not bridge.has_api_key
    with pytest.raises(C.KeyProblem, match="refused"):
        C.replace(key_store, settings, "model:local", WRONG)
    assert C.replace(key_store, settings, "model:local", KEY) == "Saved. It works."
    assert ring == {("llm", "local"): KEY} and row().status == "present"
    bridge.apply_settings(settings)  # what the Keys page does: no restart
    assert bridge._auth_headers() == {"Authorization": f"Bearer {KEY}"} and KEY not in repr(row())
    monkeypatch.setenv("MAILFORGE_LLM_API_KEY", "from-env")  # the environment still wins
    assert resolve_llm_api_key(settings.llm) == "from-env" and not row().editable
    monkeypatch.delenv("MAILFORGE_LLM_API_KEY")
    C.remove(key_store, settings, "model:local")
    assert not ring and row().status == "off"


def test_a_local_server_that_checks_no_key_never_vouches_for_one(key_store, settings, ring, monkeypatch):
    settings.ai, net = AiSettings(backend="local"), _Provider(monkeypatch, open_list=True)
    assert C.replace(key_store, settings, "model:local", WRONG) == "Saved, not tested."
    assert {m for m, _b in net.seen} == {"GET"}  # no model is loaded for a test


def test_a_saved_key_is_never_tried_on_another_service(settings, ring, monkeypatch):
    from mailforge.ai import choice

    settings.ai = _hosted()
    same, other = _hosted(), _hosted()
    same.hosted.model, other.hosted.base_url = "another", "https://api.elsewhere.example/v1"
    assert choice.wrong_key(settings, same) == ""
    assert "enter the key for api.elsewhere.example" in choice.wrong_key(settings, other)
    assert choice.wrong_key(settings, other, "typed") == ""
    monkeypatch.setenv("MAILFORGE_CLOUD_API_KEY", "old")  # would win over the typed one
    assert "MAILFORGE_CLOUD_API_KEY" in choice.wrong_key(settings, other, "typed")
    settings.ai = AiSettings(backend="local", local={"base_url": "http://one.example:1/v1"})
    moved = AiSettings(backend="local", local={"base_url": "http://two.example:1/v1"})
    assert choice.wrong_key(settings, moved) == ""  # no key, nothing to protect
    ring[("llm", "local")] = KEY
    assert "one.example" in choice.wrong_key(settings, moved)


# ------------------------------------------------------------------ what a model may read
@pytest.fixture
def model(monkeypatch):
    m = kit.ObeyingModel()
    m.install(monkeypatch)
    return m


def _ask_all(store, s, mid):
    bridge = LMStudioBridge.from_settings(s)
    if s.ai.backend == "hosted":
        bridge.configure_cloud(base_url="https://api.provider.example/v1", model="m", key="k", extra_body=None,
                               primary="api", fallback_to_local=False)
    out = asyncio.run(AgentGraph(store, s, bridge).process_message(mid))
    asyncio.run(translate.run_pass(store, bridge, s))
    return out


def test_prepared_drafts_follow_their_switch(store, model):
    s = model_settings()
    s.ai.features.auto_drafts = AiSettings().features.auto_drafts
    assert s.ai.features.auto_drafts is False
    assert _ask_all(store, s, _put(store)) is None
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
    names = [r["response_format"]["json_schema"]["name"] for r in model.requests if "response_format" in r]
    assert names == ["classification"]  # sorted, nothing written
    s.ai.features.auto_drafts = True
    assert _ask_all(store, s, _put(store, 2)) is not None


@pytest.mark.parametrize("status, switch, read", [
    ("UNSCREENED", False, False), ("UNSCREENED", True, True), ("CONTENT", False, True),
    ("POTENTIAL_ISSUE", True, False), ("SPAM", True, False)])
def test_a_hosted_model_reads_only_what_was_switched_on(store, model, status, switch, read):
    s = model_settings()
    s.ai.backend, s.ai.hosted.base_url, s.ai.hosted.model = "hosted", "https://api.provider.example/v1", "m"
    s.ai.features.auto_drafts, s.ai.features.hosted_unscreened = True, switch
    _ask_all(store, s, _put(store, text=SPANISH + "canary-mail", screening_status=status))
    assert ("canary-mail" in model.all_text()) is read


@pytest.mark.parametrize("backend, route, status, switch, read", [
    ("none", "local", "CONTENT", True, False), ("local", "local", "UNSCREENED", False, True),
    ("hosted", "api", "UNSCREENED", False, False), ("hosted", "api", "CONTENT", False, True),
    ("hosted", "api", "UNSCREENED", True, True)])
def test_model_tags_follow_the_same_rule(store, model, backend, route, status, switch, read):
    from mailforge.triage import model_tagger

    s = model_settings()
    s.tagging.model_enabled, s.tagging.model_route, s.ai.backend = True, route, backend
    s.ai.features.hosted_unscreened = switch
    mid = _put(store, text="canary-mail", screening_status=status)
    store.conn.execute("INSERT OR REPLACE INTO tag_queue(message_id,status,attempts,updated_at) "
                       "VALUES(?,'pending',0,'2026-12-01')", (mid,))
    asked = []

    async def post(messages, _schema):
        asked.append(str(messages))
        return {}

    asyncio.run(model_tagger.run_batch(store, s, post=post))
    assert ("canary-mail" in "".join(asked)) is read
    if not read:  # still waiting, should he switch it on
        assert store.conn.execute("SELECT status FROM tag_queue").fetchone()[0] == "pending"


def test_another_machine_for_heavy_work_is_treated_like_a_hosted_model(store, model):
    s = model_settings()
    s.ai.features.auto_drafts = True
    bridge = LMStudioBridge.from_settings(s)
    bridge.heavy_base_url, bridge.heavy_model = "https://heavy.example/v1", "big"
    assert bridge.heavy_leaves_machine
    asyncio.run(AgentGraph(store, s, bridge).process_message(_put(store, screening_status="UNSCREENED")))
    assert all(r["model"] != "big" for r in model.requests)
    asyncio.run(AgentGraph(store, s, bridge).process_message(_put(store, 2, screening_status="CONTENT")))
    assert any(r["model"] == "big" for r in model.requests)


def test_the_daily_limit_counts_heavy_work_on_another_machine(store, model):
    s = model_settings()
    s.ai.features.auto_drafts, s.ai.features.arrival_daily_cap = True, 1
    bridge = LMStudioBridge.from_settings(s)
    bridge.heavy_base_url, bridge.heavy_model = "https://heavy.example/v1", "big"
    for n in (1, 2):
        asyncio.run(AgentGraph(store, s, bridge).process_message(_put(store, n, screening_status="CONTENT")))
        assert store.latest_draft_for_message(n) is not None  # past the limit the model at home writes it
    assert sum(r["model"] == "big" for r in model.requests) == 1
    assert store.ai_calls_today("arrival") == 1


def test_an_outage_of_the_service_does_not_give_up_on_the_mail(store, monkeypatch):
    from mailforge.agent import graph as G
    from mailforge.ai import health

    s, mid = model_settings(), _put(store)
    bridge = SimpleNamespace(is_up=lambda: True, use_cloud=True)

    async def nothing(*_a, **_k):
        health.note_failure("hosted")
        return {}

    bridge.chat_structured = nothing
    g = AgentGraph(store, s, bridge)
    try:
        for _ in range(G.MAX_CLASSIFY_ATTEMPTS + 5):
            asyncio.run(g.process_message(mid))
        assert store.latest_draft_for_message(mid)["state"] == "DEFERRED_NO_LLM"
        monkeypatch.setattr(G, "MAX_DOWN_ATTEMPTS", 3)
        asyncio.run(g.process_message(mid))
        assert store.latest_draft_for_message(mid)["state"] == "REJECTED"  # not for ever either
    finally:
        health.reset()


@pytest.mark.parametrize("reply, counts", [
    (lambda: httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}), True),
    (lambda: httpx.Response(400, json={}), True),
    (lambda: httpx.Response(429, json={}), False), (lambda: httpx.Response(503, json={}), False)])
def test_only_the_servers_own_failure_is_an_outage(store, monkeypatch, reply, counts):
    from mailforge.ai import health
    from mailforge.llm import bridge as B

    client = httpx.AsyncClient
    monkeypatch.setattr(B.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(lambda _r: reply()), **kw))
    s, mid = model_settings(), _put(store)
    bridge = LMStudioBridge.from_settings(s)
    monkeypatch.setattr(bridge, "is_up", lambda: True)
    try:
        asyncio.run(AgentGraph(store, s, bridge).process_message(mid))
        flags = json.loads(store.latest_draft_for_message(mid)["guardrail_flags"])
        assert (flags["classify_attempts"], flags["down_attempts"]) == ((1, 0) if counts else (0, 1))
    finally:
        health.reset()


def test_a_request_kept_back_for_privacy_is_not_an_outage(monkeypatch):
    from mailforge.ai import health
    from mailforge.llm import bridge as B
    from mailforge.privacy import OutgoingBlocked

    def blocked(_payload):
        raise OutgoingBlocked()

    monkeypatch.setattr(B, "check_outgoing", blocked)
    health.reset()
    try:
        asyncio.run(LMStudioBridge.from_settings(model_settings()).chat([{"role": "user", "content": "x"}]))
        assert health.unavailable() and not health.service_failed()
    finally:
        health.reset()


def test_an_agent_cannot_have_ordinary_mail_rewritten_by_a_hosted_model(store):
    from mailforge.agent.revisions import revise_draft

    s = model_settings()
    s.ai.backend = "hosted"
    did = _reply(store)
    with pytest.raises(ValueError, match="hosted"):
        asyncio.run(revise_draft(store, s, None, did, "shorter", site_id="main", revised_by="bot"))


def test_held_mail_reaches_no_model_until_switched_on_even_with_an_old_config(store, model):
    old = TranslationSettings.model_validate({"enabled": True, "include_held": True})  # 0.11 wrote its default out
    assert old.held_mail is False
    s = model_settings(translation=old)
    mid = _put(store, text=SPANISH + "canary-held", screening_status="POTENTIAL_SPAM", screening_reason="t")
    _ask_all(store, s, mid)
    assert not model.requests
    s.translation.held_mail = True
    _ask_all(store, s, mid)
    assert "canary-held" in model.all_text()


def test_the_audit_log_keeps_no_subject_of_a_sent_mail(store, sink):
    _send(store, send_settings(sink.port), "bob@example.test")
    log = " ".join(str(r["detail_json"]) for r in store.iter_audit())
    assert "manual_compose" in log and '"Subject"' not in log and '"subject_chars": 7' in log


def test_agent_notes_have_a_daily_limit(tmp_path):
    from mailforge.agents import store as astore

    s = agent_settings()
    with open_store(tmp_path / "n.db") as st:
        inbound(st)
        key = agent(st, "bot", {"sales": ["read_list", "annotate"]})
        astore.set_agent_limit(st, "bot", "day_notes", 1)
        ok(st, s, key, "note-add", "sales", {"title": "a", "body": "one"})
        e = refused(st, s, key, "note-add", "sales", {"title": "b", "body": "two"})
        assert e.status == 429 and "day_notes" in e.message


# ------------------------------------------------------------------ private mail through the real reader
def _mail(n, frm, subject, body, extra=b""):
    return (f"From: {frm}\r\nTo: {ME}\r\nMessage-ID: <{n}@x.test>\r\nSubject: {subject}\r\n").encode() + extra \
        + b"\r\n" + body + b"\r\n"


def test_a_busy_store_never_costs_an_unreadable_mail(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(imap_listener, "data_dir", lambda: tmp_path)
    with open_store(tmp_path / "m.db") as st:
        server = FakeServer()
        server.next_uid["INBOX"] = 1
        server.add("INBOX", _mail(1, "a@x.example", "Broken", b"x"))
        listener = IMAPListener(IMAPAccount(name="a", host="h", username=ME, auth_method="password"),
                                st, lambda _m: None)
        box = server.mailbox()
        box.folder.set("INBOX")

        def crash(*_a, **_k):
            raise ValueError("parser")

        monkeypatch.setattr(listener, "_ingest_one", crash)
        real, busy = st.insert_message, [1, 1]

        def insert(**kw):
            if busy:
                busy.pop()
                raise sqlite3.OperationalError("database is locked")
            return real(**kw)

        monkeypatch.setattr(st, "insert_message", insert)
        for n in range(6):
            listener._ingest_missing(box, "INBOX", initial=n == 0)
        assert [r["subject"] for r in st.conn.execute("SELECT subject FROM messages")] == ["Broken"]


def test_a_reused_message_id_does_not_take_over_the_stored_mail(store):
    _reply(store)
    acc, first = store.conn.execute("SELECT account_id, id FROM messages").fetchone()
    # the folder was renumbered; 51 is the stored mail, 90 a later one with the same id
    row, ident = store.get_message(first), "<q@example.test>"
    mine, theirs = (row["from_addr"], row["received_at"]), ("mallory@example.test", "2026-12-20T00:00:00+00:00")
    server = {5: ident, 51: ident, 90: ident}  # 5: an old copy that was never collected
    assert store.renumber_folder(acc, "INBOX", server, {5: theirs, 51: mine, 90: theirs}) == {51}
    assert store.get_message(first)["uid"] == 51
    # one already deleted at the server claims no number there, so the later mail is collected
    store.conn.execute("INSERT INTO messages(account_id,folder,uid,message_id,thread_id,from_addr,received_at,"
                       "server_deleted_at,purged_at) VALUES(?,'INBOX',7,?,'t','x@example.test','2026-01-01',"
                       "'2026-01-02','2026-01-02')", (acc, ident))
    assert store.renumber_folder(acc, "INBOX", {51: ident, 90: ident}, {51: mine, 90: theirs}) == {51}
    # nothing tells them apart: not matched, so no delete or move can hit the wrong mail
    assert store.renumber_folder(acc, "INBOX", server) == set()
    assert store.get_message(first)["uid"] >= store.GONE_UID_BASE


def test_only_form_mail_is_private_when_ordinary_mail_comes_with_it(tmp_path, monkeypatch):
    monkeypatch.setattr(imap_listener, "data_dir", lambda: tmp_path)
    s = Settings(private_rules=[PrivateRule(name="Contact form", from_addr="form@example.test",
                                            subject="[Site] *")])
    mp = b"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n"
    with open_store(tmp_path / "m.db") as st:
        server = FakeServer()
        server.next_uid["INBOX"] = 1
        for raw in (
            _mail(1, "Ann <ann@shop.example>", "Lunch", b"See you at noon."),
            _mail(2, "news@paper.example", "News", b"<p>Hello <b>you</b></p>", b"Content-Type: text/html\r\n"),
            _mail(3, "pay@bank.example", "Invoice", b"--b\r\nContent-Type: text/plain\r\n\r\nattached\r\n--b\r\n"
                  b"Content-Type: application/pdf\r\nContent-Disposition: attachment; filename=a.pdf\r\n\r\nx\r\n--b--",
                  mp),
            _mail(4, "form@example.test", "[Site] Question", b"Email: visitor@reader.example\r\n\r\nHello"),
            _mail(5, "form@example.test", "Weekly statistics", b"12 visits"),
            _mail(6, "odd@x.example", "Odd", b"caf\xe9", b"Content-Type: text/plain; charset=undefined\r\n"),
        ):
            server.add("INBOX", raw)
        listener = IMAPListener(IMAPAccount(name="a", host="h", username=ME, auth_method="password"),
                                st, lambda _m: None, settings=s)
        box = server.mailbox()
        box.folder.set("INBOX")
        listener._ingest_missing(box, "INBOX", initial=True)
        got = {r["subject"]: bool(r["owner_private"]) for r in st.conn.execute("SELECT * FROM messages")}
    assert got == {"Lunch": False, "News": False, "Invoice": False, "[Site] Question": True,
                   "Weekly statistics": False, "Odd": False}
