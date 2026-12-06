"""What an agent's triage can never do: teach sender rules, outrank or remove
the owner's tags, feed Taxes / auto-filing / Trash restore, or put mail on the
immediate purge path."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, ok, settings

from mailforge.db.store import open_store


def test_agent_spam_does_not_learn_sender(tmp_path):
    s = settings()
    with open_store(tmp_path / "s.db") as store:
        m1 = inbound(store, uid=1, sender="promo@shop.example")
        key = agent(store, "bot", {"sales": ["mark_spam"]})
        ok(store, s, key, "flag", "sales", {"id": m1, "label": "POTENTIAL_SPAM"})
        fb = store.conn.execute("SELECT actor, learn_similar FROM message_screening_feedback"
                                ).fetchall()
        assert [(r["actor"], r["learn_similar"]) for r in fb] == [("agent:bot", 0)]
        assert store.learned_spam_domains("main") == set()
        assert store.conn.execute("SELECT COUNT(*) FROM sender_tag_rules").fetchone()[0] == 0
        assert store.get_message(m1)["spam_actor"] == "agent:bot"
        # its own mark can be taken back; nobody else's
        ok(store, s, key, "notspam", "sales", {"ids": [m1]})
        assert store.get_message(m1)["screening_status"] == "UNSCREENED"
        m2 = inbound(store, uid=2)
        store.record_screening_feedback(m2, "POTENTIAL_SPAM", actor="user")
        out = ok(store, s, key, "notspam", "sales", {"ids": [m2]})
        assert out["data"]["changed"] == [] and store.get_message(m2)["screening_status"] == \
            "POTENTIAL_SPAM"


def test_agent_tag_confidence_capped(tmp_path):
    s = settings()
    with open_store(tmp_path / "t.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": ["tag"]})
        out = ok(store, s, key, "tag", "sales", {"ids": [mid], "add": ["receipt"],
                                                 "confidence": 1.0})
        assert out["data"]["confidence"] == 0.79
        t = store.tags_for([mid])[mid][0]
        assert (t["tag"], t["source"], t["confidence"]) == ("receipt", "agent:bot", 0.79)
        refused = None
        try:
            ok(store, s, key, "tag", "sales", {"ids": [mid], "add": ["spam"]})
        except Exception as e:  # noqa: BLE001
            refused = e
        assert refused is not None and getattr(refused, "status", 0) == 422


def test_agent_cannot_remove_rule_or_user_tag(tmp_path):
    s = settings()
    with open_store(tmp_path / "r.db") as store:
        mid = inbound(store)
        store.write_auto_tags(mid, [("payment", 0.9, "rule")], source="rule")
        store.set_user_tag(mid, "tax", True, remember_sender=False)
        store.set_user_tag(mid, "travel", False, remember_sender=False)  # removed by the person
        key = agent(store, "bot", {"sales": ["tag"]})
        out = ok(store, s, key, "tag", "sales",
                 {"ids": [mid], "remove": ["payment", "tax"], "add": ["travel", "tax"]})
        reasons = {(x["tag"], x["reason"]) for x in out["data"]["skipped"]}
        assert ("payment", "an agent may remove only tags it added itself") in reasons
        assert ("tax", "an agent may remove only tags it added itself") in reasons
        assert ("travel", "the owner decided this tag") in reasons
        tags = {t["tag"]: t["source"] for t in store.tags_for([mid])[mid]}
        assert tags == {"payment": "rule", "tax": "user"}
        row = store.conn.execute("SELECT removed, source FROM message_tags WHERE tag='travel'"
                                 ).fetchone()
        assert (row["removed"], row["source"]) == (1, "user")


def test_agent_tags_not_in_taxes_or_autofile(tmp_path):
    from mailforge.mail.folders import auto_file_candidates
    from mailforge.triage.recovery import local_trash_candidates
    from mailforge.triage.taxes import tax_year

    s = settings()
    with open_store(tmp_path / "x.db") as store:
        mid = inbound(store, received="2026-03-02T00:00:00+00:00")
        key = agent(store, "bot", {"sales": ["tag"]})
        ok(store, s, key, "tag", "sales", {"ids": [mid], "add": ["receipt", "tax", "payment"]})
        # even at a high confidence (a planted row), the source keeps it out
        store.conn.execute("UPDATE message_tags SET confidence=0.99 WHERE message_id=?", (mid,))
        store.conn.commit()
        assert tax_year(store, 2026).rows == []
        assert auto_file_candidates(store, "2000-01-01T00:00:00+00:00") == []
        store.set_messages_trashed([mid], True)
        assert local_trash_candidates(store) == []
        # the same tag set by a rule does count (the filter is the source, not the tag)
        store.set_messages_trashed([mid], False)
        store.conn.execute("UPDATE message_tags SET confidence=0.79 WHERE message_id=?", (mid,))
        store.write_auto_tags(mid, [("receipt", 0.9, "rule")], source="rule")  # outranks 0.79
        assert [r.id for r in tax_year(store, 2026).rows] == [mid]


def test_agent_spam_then_trash_keeps_full_holding_period(tmp_path):
    s = settings()

    def due_at(store, minutes):
        later = (datetime.now(timezone.utc) + timedelta(minutes=minutes))
        store.conn.execute("UPDATE messages SET trashed_at=?",
                           ((datetime.now(timezone.utc) - (later - datetime.now(timezone.utc))
                             ).isoformat(),))
        store.conn.commit()
        return store.trash_due_ids(retention_days=60)

    with open_store(tmp_path / "h.db") as store:
        m1 = inbound(store, uid=1)
        m2 = inbound(store, uid=2)
        key = agent(store, "bot", {"sales": ["mark_spam", "trash"]})
        # agent marks spam, the owner deletes it: not the 15-minute path
        ok(store, s, key, "flag", "sales", {"id": m1, "label": "POTENTIAL_SPAM"})
        store.set_messages_trashed([m1], True)
        # the agent deletes a mail the screener had already flagged spam
        store.conn.execute("UPDATE messages SET screening_status='SPAM' WHERE id=?", (m2,))
        store.conn.commit()
        store.set_messages_trashed([m2], True, actor="agent:bot")
        assert due_at(store, 16) == []
        assert due_at(store, 59 * 24 * 60) == []
        assert sorted(due_at(store, 61 * 24 * 60)) == [m1, m2]
        queue = {r["id"]: r["due_at"] for r in store.trash_queue(retention_days=60)}
        assert queue[m1] and queue[m2]  # a date, not "next sweep"
        # the owner's own spam mark + delete still purges quickly
        m3 = inbound(store, uid=3)
        store.record_screening_feedback(m3, "SPAM", actor="user")
        store.set_messages_trashed([m3], True)
        store.conn.execute("UPDATE messages SET trashed_at=? WHERE id=?",
                           ((datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat(), m3))
        store.conn.commit()
        assert m3 in store.trash_due_ids(retention_days=60)
