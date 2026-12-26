"""Model tagging: consent, batching, minimal payload, failures queue and retry."""

from __future__ import annotations

import asyncio

import pytest

from mailforge.config import Settings, TaggingSettings
from mailforge.triage import model_tagger as M

from _triage_data import build_store

# scrub-check: begin-allow  (synthetic sample senders)
UNCERTAIN = [
    ("u1", "a@vendor.example", "Vendor", "Hello", "Here is the receipt for last week. "
     + "x" * 2000, 1, ["scan.pdf"], 0),
    ("u2", "b@vendor.example", "Vendor", "Following up", "Please see the receipt attached", 2,
     [], 0),
    ("held", "c@vendor.example", "Vendor", "Hi", "the receipt", 2, [], 0),
]
# scrub-check: end-allow


def _settings(on: bool):
    return Settings(tagging=TaggingSettings(model_enabled=on))


@pytest.fixture
def store(tmp_path):
    s, ids = build_store(tmp_path / "m.db", UNCERTAIN)
    s.conn.execute("UPDATE messages SET screening_status='POTENTIAL_ISSUE' WHERE id=?",
                   (ids["held"],))
    s.conn.commit()
    s.ids = ids
    yield s
    s.close()


def run(coro):
    return asyncio.run(coro)


def test_rules_queue_uncertain_mail(store):
    queued = {r[0] for r in store.conn.execute("SELECT message_id FROM tag_queue")}
    assert {store.ids["u1"], store.ids["u2"]} <= queued


def test_consent_off_means_no_call(store):
    calls = []

    async def post(messages, schema):
        calls.append(messages)
        return {}

    res = run(M.run_batch(store, _settings(False), post=post))
    assert res.status == "off" and calls == []


def test_batch_sends_minimum_and_never_held_mail(store):
    seen = []

    async def post(messages, schema):
        seen.append(messages[1]["content"])
        return {"items": [{"id": store.ids["u1"], "tags": [{"tag": "receipt", "confidence": 0.95},
                                                            {"tag": "payment", "confidence": 0.6}]},
                          {"id": store.ids["u2"], "tags": []}]}

    first = run(M.run_batch(store, _settings(True), post=post, model_name="fake"))
    second = run(M.run_batch(store, _settings(True), post=post, model_name="fake"))
    assert first.status == second.status == "done"
    assert first.tagged == first.sent == second.tagged == second.sent == 1
    assert len(seen) == 2 and all(text.count("<UNTRUSTED_EMAIL id=") == 1 for text in seen)
    text = "\n".join(seen)
    assert "scan.pdf" in text and "a@vendor.example" in text  # scrub-check: allow (sample)
    assert "x" * (M.EXCERPT_CHARS + 1) not in text  # body trimmed
    assert "c@vendor.example" not in text  # scrub-check: allow (held mail never sent)
    tags = store.tags_for([store.ids["u1"]])[store.ids["u1"]]
    by = {t["tag"]: t for t in tags}
    assert by["receipt"]["confidence"] <= M.MODEL_MAX_CONFIDENCE or by["receipt"]["source"] == "rule"
    assert "payment" not in by  # exclusive with receipt
    status = dict(store.conn.execute("SELECT message_id, status FROM tag_queue").fetchall())
    assert status[store.ids["u1"]] == "done" and status[store.ids["held"]] == "skipped"


def test_failure_keeps_mail_queued_with_backoff(store):
    async def busy(messages, schema):
        raise M.ModelBusy("503")

    res = run(M.run_batch(store, _settings(True), post=busy))
    assert res.status == "busy"
    row = store.conn.execute("SELECT status, attempts, next_try_at FROM tag_queue WHERE message_id=?",
                             (store.ids["u1"],)).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 1 and row["next_try_at"]
    # Not retried before the back-off ends: the next mail is tried instead.
    res2 = run(M.run_batch(store, _settings(True), post=busy))
    assert res2.status == "busy"
    row = store.conn.execute("SELECT status, attempts FROM tag_queue WHERE message_id=?",
                             (store.ids["u1"],)).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 1
    other = store.conn.execute("SELECT status, attempts FROM tag_queue WHERE message_id=?",
                               (store.ids["u2"],)).fetchone()
    assert other["status"] == "pending" and other["attempts"] == 1


def test_user_tags_are_never_overwritten_by_model(store):
    mid = store.ids["u1"]
    store.set_user_tag(mid, "receipt", False)

    async def post(messages, schema):
        return {"items": [{"id": mid, "tags": [{"tag": "receipt", "confidence": 0.99}]}]}

    run(M.run_batch(store, _settings(True), post=post))
    assert "receipt" not in {t["tag"] for t in store.tags_for([mid])[mid]}


def test_estimate_counts_only_eligible_mail(store):
    est = M.estimate(store)
    assert est["eligible"] == 2 and est["batches"] == 2
    assert est["prompt_tokens"] > M.PROMPT_OVERHEAD_TOKENS


def test_m5_one_mail_per_request_and_other_ids_are_ignored(store):
    sent = []

    async def post(messages, schema):
        sent.append(messages[1]["content"])
        # A hostile answer naming another mail must not tag that mail.
        return {"items": [{"id": store.ids["u1"], "tags": [{"tag": "receipt", "confidence": 0.9}]},
                          {"id": store.ids["u2"], "tags": [{"tag": "newsletter", "confidence": 0.9}]}]}

    res = run(M.run_batch(store, _settings(True), post=post, model_name="fake"))
    assert M.BATCH == 1
    assert res.sent == res.tagged == 1 and len(sent) == 1
    assert sent[0].count("<UNTRUSTED_EMAIL id=") == 1
    assert store.ids["u2"] in {r[0] for r in store.conn.execute(
        "SELECT message_id FROM tag_queue WHERE status='pending'")}
    tags = store.tags_for([store.ids["u2"]])[store.ids["u2"]]
    assert "newsletter" not in {t["tag"] for t in tags if t["source"] == "model"}
