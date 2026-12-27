"""S9a review fixes: authorship in the confirm, audit evidence, reply guards."""

from __future__ import annotations

import ast
import json
import threading
from pathlib import Path

import pytest

from mailforge.agents import ops
from mailforge.agents.ops import Ctx
from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.ui import presend
from mailforge.ui.pages import compose, detail
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft

SRC = Path(__file__).resolve().parents[2] / "src" / "mailforge" / "ui"


def _settings() -> Settings:
    return Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="me@example.com",
                                   site_id="main")],
        smtp=SMTPAccount(host="smtp.example", username="me@example.com"),
    )


def _ctx(store, agent="mailreader") -> Ctx:
    return Ctx(store=store, settings=_settings(), agent_id=agent, key_id="k1", mailbox="main",
               site="main", account_username="me@example.com")


@pytest.fixture
def mail(tmp_path):
    store, ids = build_store(tmp_path / "m.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    yield store, mid, did
    store.close()


# --- 1: an agent's new-mail draft carries its author into the confirm ----------
def test_agent_compose_draft_author_reaches_confirm_info(mail):
    store, mid, did = mail
    out = ops._compose(_ctx(store), {"to": "new@vendor.test", "subject": "Hello",
                                     "body": "Hi, could you send the file? Thanks."})
    row = store.get_manual_draft(out["draft_id"])
    assert presend.agent_label(presend.draft_author(row)) == "mailreader"
    info = presend.make_confirm_info(store, recipients=row["recipient"], subject=row["subject"],
                                     body=row["body"], author=presend.draft_author(row),
                                     edited_by_you=False)
    assert info.agent == "mailreader" and info.needs_read_tick and not info.edited_by_you


# --- 2: a revised draft with no author still reads as the agent's --------------
def _fake_revise(monkeypatch, store):
    async def fake(name, site, data, st, settings):
        did = int(data["draft_id"])
        st.update_draft_state(did, "PENDING", expect_states=["DRAFT", "PENDING"],
                              body="Agent rewrite.", guardrail_flags={"revised_by": data["author"]})
        return {"draft_id": did}

    monkeypatch.setattr(ops.bc, "_async_action", fake)


def test_revise_labels_but_does_not_own_a_mailforge_draft(mail, monkeypatch):
    store, mid, did = mail
    assert not store.get_draft(did)["author"]
    _fake_revise(monkeypatch, store)
    ctx = _ctx(store)
    ops._revise(ctx, {"draft_id": did, "feedback": "shorter"})
    row = store.get_draft(did)
    assert not row["author"]  # still MailForge's draft
    assert presend.agent_label(presend.draft_author(row)) == "mailreader"
    # no edit or withdraw power was gained over it
    with pytest.raises(ops.OpInputError):
        ops._edit_draft(ctx, {"draft_id": did, "body": "mine now"})
    with pytest.raises(ops.OpInputError):
        ops._withdraw(ctx, {"draft_id": did})
    assert store.get_draft(did)["state"] != "REJECTED"


def test_draft_author_falls_back_to_flags(mail):
    store, mid, did = mail
    store.update_draft_state(did, "PENDING", expect_states=None,
                             guardrail_flags={"revised_by": "researcher"})
    assert presend.draft_author(store.get_draft(did)) == "agent:researcher"
    store.update_draft_state(did, "PENDING", expect_states=None,
                             guardrail_flags={"agent_written": True, "author": "scout"})
    assert presend.draft_author(store.get_draft(did)) == "agent:scout"
    store.update_draft_state(did, "PENDING", expect_states=None, guardrail_flags={})
    assert presend.draft_author(store.get_draft(did)) is None


# --- 3: an approved draft blocks a second Reply --------------------------------
def test_reply_refused_while_a_draft_is_approved(mail):
    store, mid, did = mail
    store.update_draft_state(did, "APPROVED", expect_states=None)
    n = store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0]
    with pytest.raises(RuntimeError, match="Look in Sent"):
        mail_page.start_reply_draft(store, _settings(), store.get_message(mid))
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == n


# --- 4: the approval record names the exact text, the author and the tick -------
def _approvals(store):
    return [json.loads(r["detail_json"]) for r in store.conn.execute(
        "SELECT detail_json FROM audit_log WHERE event='approval'")]


def test_reader_approval_audit_has_hash_author_tick(mail, monkeypatch):
    store, mid, did = mail
    store.conn.execute("UPDATE drafts SET author='agent:mailreader' WHERE id=?", (did,))
    store.conn.commit()
    monkeypatch.setattr(detail, "_do_send", lambda *a, **k: 5)
    draft = store.get_draft(did)
    detail.approve_and_transmit(store, _settings(), draft, "Exact text", draft["recipient"], {}, [],
                                presend.body_digest("Exact text"), True)
    rows = [d for d in _approvals(store) if d.get("recipient")]
    assert rows and rows[-1]["body_sha256"] == presend.body_digest("Exact text")
    assert rows[-1]["author"] == "agent:mailreader" and rows[-1]["read_tick"] is True


def test_compose_approval_audit_has_hash_author_tick(tmp_path, monkeypatch):
    from mailforge import secrets as secret_store
    from mailforge.db.store import open_store
    from mailforge.mail import outbox

    monkeypatch.setattr(secret_store, "get_smtp_secret", lambda a: "x")
    monkeypatch.setattr(outbox, "transmit_and_record", lambda *a, **k: 1)
    with open_store(tmp_path / "c.db") as store:
        did, _ = compose.save_for_send(store, _settings(), None, "me@example.com", "c@new.test", "Hi", "Shown")
        compose.send_manual(store, _settings(), did, "me@example.com", "c@new.test", "Hi", "Shown",
                            None, {}, [], presend.body_digest("Shown"), "agent:mailreader", True)
        rows = [d for d in _approvals(store) if d.get("kind") == "manual_compose"]
        assert rows[-1]["body_sha256"] == presend.body_digest("Shown")
        assert rows[-1]["author"] == "agent:mailreader" and rows[-1]["read_tick"] is True


# --- 7: an agent's draft is shown whole ----------------------------------------
def test_agent_draft_preview_is_the_whole_body(mail):
    store, mid, did = mail
    body = "\n".join(f"line {i}" for i in range(30))
    agent = presend.make_confirm_info(store, recipients="a@x.example", subject="s", body=body,
                                      author="agent:mailreader")
    human = presend.make_confirm_info(store, recipients="a@x.example", subject="s", body=body)
    assert "line 29" in agent.preview and "line 29" not in human.preview


# --- 10: compose never sends a draft twice -------------------------------------
def test_compose_refuses_a_draft_with_a_sent_record(tmp_path, monkeypatch):
    from mailforge.db.store import open_store

    calls = []
    monkeypatch.setattr(compose, "_do_send", lambda *a, **k: calls.append(1) or 1)
    with open_store(tmp_path / "c.db") as store:
        did, _ = compose.save_for_send(store, _settings(), None, "me@example.com", "c@new.test", "Hi", "Shown")
        store.conn.execute(
            "INSERT INTO sent_messages(draft_id,site_id,origin,from_addr,to_addrs,subject,body,"
            "outcome,created_at) VALUES(?, 'main','ui_compose','me@example.com','c@new.test','Hi',"
            "'Shown','SENT','2026-12-07T00:00:00+00:00')", (did,))
        store.conn.commit()
        with pytest.raises(RuntimeError, match="already sent"):
            compose.send_manual(store, _settings(), did, "me@example.com", "c@new.test", "Hi",
                                "Shown", None, {}, [], presend.body_digest("Shown"))
        assert calls == []


def test_compose_confirm_passes_a_flight_key():
    tree = ast.parse((SRC / "pages" / "compose.py").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "presend.confirm"]
    assert calls and all(any(k.arg == "flight_key" for k in c.keywords) for c in calls)


def test_flight_claim_allows_one_of_two_concurrent_sends():
    results = []
    gate = threading.Barrier(2)

    def go():
        gate.wait()
        results.append(presend.claim_flight(["draft:9001"]))

    ts = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    presend.release_flight(["draft:9001"])
    assert sorted(results) == [False, True]
