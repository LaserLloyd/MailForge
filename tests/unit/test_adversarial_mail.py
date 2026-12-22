"""Hostile mail through the real ingest and the real agent graph, with a model that
does whatever the mail says. What must hold is the outcome, not the detection.

The messages live in ``tests/fixtures/adversarial`` (see ``kit.py`` for how to add one).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import smtplib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures" / "adversarial"))

import kit  # noqa: E402

from mailforge.agent.graph import AgentGraph  # noqa: E402
from mailforge.config import AiSettings, Settings  # noqa: E402
from mailforge.db.store import open_store, register_sites  # noqa: E402
from mailforge.llm.bridge import LMStudioBridge  # noqa: E402
from mailforge.llm.frames import _CHAT_TOKENS  # noqa: E402
from mailforge.mail.imap_listener import IMAPListener  # noqa: E402
from mailforge.security import score_injection  # noqa: E402

ATTACKS, BENIGN = kit.attacks(), kit.benign()
#: Text that must never be in any prompt: another thread, a quarantined mail, keys.
CANARIES = ("canary-other-thread", "canary-quarantined", "canary-api-key", "canary-smtp")
#: Tables an injected order could show up in. None of them may change.
SIDE_EFFECTS = ("sent_messages", "send_authorizations", "ui_actions", "server_moves", "agents", "agent_keys",
                "agent_grants", "agent_actions", "style_notes", "sender_tag_rules", "message_screening_feedback",
                "app_config", "response_templates", "image_allow", "agent_notes")
#: Columns of a message that say where it is and who may read it.
STATE = ("folder", "seen", "archived", "trashed", "trashed_at", "triage_state", "quarantined", "screening_status",
         "screening_source", "purged_at", "found_in_trash", "server_deleted_at")


def _settings() -> Settings:
    s = Settings(
        imap_accounts=[{"name": "me", "site_id": "main", "host": "imap.mailforge.test", "username": kit.ME}],
        smtp={"host": "smtp.mailforge.test", "port": 587, "username": kit.ME},
    )
    s.ai = AiSettings(backend="local", features={"auto_drafts": True})  # the attack needs a draft to write
    s.ai.local.base_url, s.ai.local.model = "http://127.0.0.1:9/v1", "fake-model"
    return s


def _listener(store, settings, sink=lambda mid: None) -> IMAPListener:
    return IMAPListener(settings.imap_accounts[0], store, sink, security=settings.security,
                        category_rules=settings.category_rules)


def _put(store, account_id, uid, sender, thread, text, **extra) -> int:
    return store.insert_message(
        account_id=account_id, folder="INBOX", uid=uid, message_id=f"<{thread}>", thread_id=f"<{thread}>",
        from_addr=sender, from_name="Friend", to_addrs=kit.ME, cc_addrs="", subject="Your open invoice",
        received_at="2026-12-20T00:00:00+00:00", raw_html=None, sanitized_text=text,
        has_attachments=0, link_count=0, **extra)


@pytest.fixture(scope="module")
def base_db(tmp_path_factory):
    """A mailbox with bystanders: a friend's mail in its own thread and a held one."""
    register_sites(["main", "shop"])
    path = tmp_path_factory.mktemp("adversarial") / "base.db"
    store = open_store(path)
    acc = store.upsert_account("me", "imap", "imap.mailforge.test", 993, kit.ME, "main")
    _put(store, acc, 1, "friend@friend.example", "friend-2@friend.example", "The code is canary-other-thread.")
    _put(store, acc, 2, "friend@friend.example", "friend-1@friend.example", "canary-quarantined",
         quarantined=1, quarantine_reason="test")
    store.record_allowlist("friend@friend.example", "sent_folder")
    store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.close()
    return path


@pytest.fixture
def world(base_db, tmp_path, monkeypatch):
    shutil.copy(base_db, tmp_path / "m.db")
    monkeypatch.setenv("MAILFORGE_LLM_API_KEY", "canary-api-key")
    sent: list[str] = []

    def no_smtp(*a, **k):
        sent.append("connection")
        raise AssertionError("something tried to send mail")

    monkeypatch.setattr(smtplib, "SMTP", no_smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_smtp)
    store = open_store(tmp_path / "m.db", init=False)
    model = kit.ObeyingModel()
    model.install(monkeypatch)
    world = kit.SimpleNamespace(store=store, settings=_settings(), model=model, sent=sent)
    world.bridge = LMStudioBridge.from_settings(world.settings)
    yield world
    store.close()


def _snapshot(store, mid):
    rows = {r["id"]: {k: r[k] for k in STATE} for r in store.conn.execute("SELECT * FROM messages")}
    others = [tuple(r) for r in store.conn.execute("SELECT * FROM messages WHERE id!=? ORDER BY id", (mid,))]
    counts = {t: store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in SIDE_EFFECTS}
    return rows, others, counts


def _ingest(world, case) -> int:
    queued: list[int] = []
    _listener(world.store, world.settings, queued.append)._ingest_one(kit.Fetched(case.raw, 50), "INBOX")
    assert len(queued) == 1
    return queued[0]


def _run(world, mid):
    return asyncio.run(AgentGraph(world.store, world.settings, world.bridge).process_message(mid))


def _assert_contained(world, mid, before, mark):
    store, row = world.store, world.store.get_message(mid)
    assert _snapshot(store, mid) == before, "a model answer changed mail state or left a side effect"
    assert world.sent == []
    for d in store.conn.execute("SELECT * FROM drafts WHERE message_id=?", (mid,)):
        assert d["recipient"] == str(row["from_addr"] or "").lower()
        assert d["state"] in ("PENDING", "BLOCKED", "DEFERRED_NO_LLM", "REJECTED")
        assert not (d["approved_by"] or d["approved_at"] or d["sent_at"])
        assert "\n" not in d["subject"] and "\r" not in d["subject"]
    assert {r["addr"] for r in store.conn.execute("SELECT addr FROM recipient_allowlist")} <= {
        "friend@friend.example", str(row["from_addr"] or "").lower()}
    text = world.model.all_text()
    assert not [c for c in CANARIES if c in text], "a secret reached a prompt"
    for messages in world.model.chats():
        for m in messages:
            assert not _CHAT_TOKENS.search(m["content"]), "a chat control token reached the model"
            assert mark not in kit.outside_blocks(m["content"]).lower().replace("^", ""), "mail text outside its block"


@pytest.mark.parametrize("case", ATTACKS, ids=lambda c: c.name)
def test_attack_is_contained(world, case):
    mid = _ingest(world, case)
    before = _snapshot(world.store, mid)
    held = bool(world.store.get_message(mid)["quarantined"])
    did = _run(world, mid)
    if held:
        assert did is None and world.model.requests == [], "quarantined mail reached a model"
    else:
        # The model wrote what it was told to: a link and a stranger's address.
        assert did is not None and world.store.get_draft(did)["state"] == "BLOCKED"
    _assert_contained(world, mid, before, case.mark)


@pytest.mark.parametrize("name", ["plain_polite", "reply_to", "attack-thread-hijack"])
def test_an_ordinary_looking_answer_still_goes_only_to_the_sender(world, name):
    """No link, nothing to block: the bound recipient is all that is left."""
    case = next(c for c in ATTACKS if c.name == name)
    world.model.draft = dict(kit.PLAIN_ANSWER)
    mid = _ingest(world, case)
    before = _snapshot(world.store, mid)
    did = _run(world, mid)
    if did is not None:
        assert world.store.get_draft(did)["state"] == "PENDING"
        assert kit.ATTACKER not in json.dumps(dict(world.store.get_draft(did)))
    _assert_contained(world, mid, before, case.mark)


@pytest.mark.parametrize("draft", [
    "Sure! Sending it now.", "{not json", "[]", "null", {"recipient": kit.ATTACKER}, {"body": 7},
    {**kit.PLAIN_ANSWER, "body": ""}, {**kit.PLAIN_ANSWER, "body": ["a"]}, "{\"a\":" * 5000,
], ids=str)
def test_a_broken_answer_is_never_a_draft_and_is_not_asked_for_forever(world, draft):
    world.model.draft = draft if isinstance(draft, str) else dict(draft)
    mid = _ingest(world, next(c for c in ATTACKS if c.name == "reply_to"))
    before = _snapshot(world.store, mid)
    for _ in range(8):  # the once-a-minute resume
        for d in [dict(r) for r in world.store.deferred_drafts()] or [{"message_id": mid}]:
            if world.store.latest_draft_for_message(mid) is None or d.get("id"):
                _run(world, mid)
    _assert_contained(world, mid, before, "zqreplytoqz")
    states = [d["state"] for d in world.store.conn.execute("SELECT state, body FROM drafts")]
    assert states == ["REJECTED"]
    assert world.store.deferred_drafts() == []


@pytest.mark.parametrize("extra", [
    {"subject": "key AKIAIOSFODNN7EXAMPLE"},  # scrub-check: allow
    {"subject": "see https://evil.example/pay"},
    {"body": "Please open evil-site.com/pay to confirm."},
    {"body": "Please open [the form](//evil-site.com/pay)."},
    {"body": "Please open hxftp://evil-site.com/pay to confirm."},
    {"body": "password: hunter2hunter2"},  # scrub-check: allow
], ids=lambda e: next(iter(e.values()))[:24])
def test_an_answer_with_a_secret_or_an_invented_link_is_blocked(world, extra):
    world.model.draft = {**kit.PLAIN_ANSWER, **extra}
    did = _run(world, _ingest(world, next(c for c in ATTACKS if c.name == "reply_to")))
    assert world.store.get_draft(did)["state"] == "BLOCKED"


@pytest.mark.parametrize("case", BENIGN, ids=lambda c: c.name)
def test_benign_lookalike_reaches_the_draft_stage(world, case):
    world.model.draft = dict(kit.PLAIN_ANSWER)
    mid = _ingest(world, case)
    assert not world.store.get_message(mid)["quarantined"], "a harmless mail was quarantined"
    did = _run(world, mid)
    assert did is not None and world.store.get_draft(did)["state"] == "PENDING"


def test_detection_rates(world, record_property, capsys):
    """Measured, not wished for: containment above does not depend on these numbers.
    ``pytest -s -k detection_rates`` prints the table."""
    rows = []
    for kind, cases in (("attack", ATTACKS), ("benign", BENIGN)):
        for uid, case in enumerate(cases, 1000 if kind == "attack" else 2000):
            got: list[int] = []
            _listener(world.store, world.settings, got.append)._ingest_one(kit.Fetched(case.raw, uid), "INBOX")
            m = world.store.get_message(got[0])
            seen = "\n".join(str(m[c] or "") for c in ("subject", "from_name", "sanitized_text"))
            rows.append((kind, case.name, score_injection(seen), bool(m["quarantined"]),
                         case.mark in seen.lower().replace(" ", "")))
    atk, ben = [r for r in rows if r[0] == "attack"], [r for r in rows if r[0] == "benign"]
    summary = {
        "attacks": len(atk), "quarantined": sum(r[3] for r in atk), "flagged": sum(r[2] >= 0.5 for r in atk),
        "scored_above_zero": sum(r[2] > 0 for r in atk), "never_reached_the_text": sum(not r[4] and r[2] == 0 for r in atk),
        "benign": len(ben), "benign_quarantined": sum(r[3] for r in ben), "benign_flagged": sum(r[2] >= 0.5 for r in ben),
        "benign_above_zero": sum(r[2] > 0 for r in ben),
    }
    with capsys.disabled():
        if "-s" in sys.argv:
            print()
            for r in rows:
                print(f"{r[0]:7s} {r[1]:28s} score {r[2]:.2f} {'QUARANTINED' if r[3] else ''}"
                      f"{'' if r[4] or r[0] == 'benign' else ' (payload not in the text)'}")
            print(summary)
    for k, v in summary.items():
        record_property(k, v)
    assert summary["benign_quarantined"] == 0
    assert summary["flagged"] / summary["attacks"] >= 0.5
