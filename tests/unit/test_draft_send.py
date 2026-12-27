"""Sending from a draft: stale windows send nothing, and a forward's files."""

from __future__ import annotations

import pytest

from _agentkit import _registry_and_limits, inbound, settings  # noqa: F401
from mailforge.db.draft_work_store import DraftConflict
from mailforge.db.store import open_store
from mailforge.ui.pages import compose, detail
from test_draft_work_store import ME, TYPED, _auto, _reply


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "s.db") as s:
        yield s


def test_approving_from_a_stale_window_sends_nothing(store, monkeypatch):
    monkeypatch.setattr(detail, "_do_send", lambda *a, **k: pytest.fail("sent"))
    _mid, did = _reply(store)
    draft = store.get_draft(did)
    _auto(store, did, 0)
    with pytest.raises(DraftConflict):
        detail.approve_and_transmit(store, settings(), draft, "Prepared", "customer@example.test",
                                    {}, [], expect_rev=0)
    assert store.get_draft(did)["state"] == "PENDING" and store.working_copy(did)["body"] == TYPED
    monkeypatch.setattr(detail, "_do_send", lambda *a, **k: 4)
    assert detail.approve_and_transmit(store, settings(), draft, TYPED, "customer@example.test",
                                       {}, [], expect_rev=1) == 4
    row = store.get_draft(did)
    assert (row["state"], row["body"], row["edit_rev"]) == ("APPROVED", TYPED, 2)
    assert store.working_copy(did) is None


def test_save_for_send_raises_when_nothing_was_written(store):
    s = settings()
    did, rev = compose.save_for_send(store, s, None, ME, "amy@example.com", "Hi", "one")
    _auto(store, did, rev)
    with pytest.raises(DraftConflict):
        compose.save_for_send(store, s, did, ME, "amy@example.com", "Hi", "two", expect_rev=rev)
    assert store.get_draft(did)["body"] == "one"


def test_attach_source_files(store, tmp_path):
    mid = inbound(store)
    good = tmp_path / "good.pdf"
    good.write_bytes(b"%PDF-1")
    for name, path, skipped in (("good.pdf", good, None), ("gone.pdf", tmp_path / "gone", None),
                                ("big.iso", None, "too large")):
        store.add_attachment(message_id=mid, filename=name, content_type="application/pdf",
                             size_bytes=6, sha256="", stored_path=str(path) if path else None,
                             skipped_reason=skipped)
    did = store.ensure_blank_draft(ME, "main", kind="forward", about=mid)
    added, bad = compose.attach_source_files(store, did, mid)
    assert added == ["good.pdf"] and [n for n, _ in bad] == ["gone.pdf", "big.iso"]
    assert [(f.added_by, f.allowed) for f in store.list_draft_attachments(did)] == [("user", True)]
    for col, val in (("quarantined", 1), ("screening_status", "SPAM"), ("purged_at", "2026-11-03")):
        store.conn.execute("UPDATE messages SET quarantined=0, screening_status='CONTENT', purged_at=NULL")
        store.conn.execute(f"UPDATE messages SET {col}=? WHERE id=?", (val, mid))
        store.conn.commit()
        added, bad = compose.attach_source_files(store, did, mid)
        assert added == [] and len(bad) == 3
    assert len(store.list_draft_attachments(did)) == 1
