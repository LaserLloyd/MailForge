"""Newsletters by sender: counts, clearing with Undo, and what is never touched."""

from __future__ import annotations

from datetime import timedelta, timezone

from mailforge.db.store import open_store
from mailforge.triage import actions as A
from mailforge.triage import senders as S

from test_today import NOW, _add, one_moment  # noqa: F401  (the clock the made-up mail is dated by)


# scrub-check: begin-allow  (synthetic sample senders)
def test_senders_are_ranked_and_clearing_one_is_undoable(tmp_path):
    with open_store(tmp_path / "s.db") as store:
        garden = [_add(store, f"g{i}", "News@garden.example", "Weekly tips", "Prune.", days=i, bulk=True)
                  for i in range(3)]
        for i in range(2):
            _add(store, f"d{i}", "promo@deals.example", "50% off", "Shop now", days=i, bulk=True)
        _add(store, "once", "one@single.example", "Weekly tips", "Hello.", bulk=True)
        receipt = _add(store, "r", "news@garden.example", "Your receipt #12", "Total: $9.00")
        A.apply(store, "archive", [garden[2]])
        rows = S.bulk_senders(store)
        assert [(s.addr, s.count, s.waiting) for s in rows] == [
            ("news@garden.example", 3, 2), ("promo@deals.example", 2, 2)]
        ids = S.mail_of(store, "news@garden.example")
        assert sorted(ids) == sorted(garden[:2]) and receipt not in ids
        res = A.apply(store, "done", ids)
        assert S.bulk_senders(store)[0].waiting == 0
        A.undo(store, res.action_id)
        assert sorted(S.mail_of(store, "news@garden.example")) == sorted(garden[:2])


def test_mail_that_keeps_coming_after_you_asked_is_counted(tmp_path):
    with open_store(tmp_path / "s.db") as store:
        for d in (0.1, 5, 9, 20):
            _add(store, f"m{d}", "news@garden.example", "Weekly tips", "Prune.", days=d, bulk=True)
        S.note_asked(store, "News@garden.example")
        store.set_triage_meta("unsub:news@garden.example",
                              (NOW.astimezone(timezone.utc) - timedelta(days=10)).isoformat())
        s = S.bulk_senders(store)[0]
        assert s.asked_at and s.since == 2
# scrub-check: end-allow
