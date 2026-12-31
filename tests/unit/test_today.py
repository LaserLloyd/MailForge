"""Today: what needs the owner now, reminders, unanswered mail and the people rule behind it."""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from mailforge.db.store import open_store
from mailforge.triage import actions as A
from mailforge.triage import needs as N
from mailforge.triage import tags as T
from mailforge.triage import today as TD

# One moment for the whole file. With the real clock a run over midnight counted a day more than the test had written down.
NOW = datetime(2026, 12, 15, 12, 0).astimezone()


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def one_moment(monkeypatch):
    for name, module in list(sys.modules.items()):
        if name.startswith("mailforge") and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", Clock)


def _day(n: int) -> str:
    return (NOW.date() + timedelta(days=n)).isoformat()


# scrub-check: begin-allow  (synthetic sample senders)
def _add(store, key, sender, subject, body, *, days=0.0, state="new", bulk=False, status="CONTENT"):
    acc = store.upsert_account("main", "imap", "imap.example", 993, "me@example.com", "main")
    uid = store.conn.execute("SELECT COALESCE(MAX(uid),0)+1 FROM messages").fetchone()[0]
    mid = store.insert_message(
        account_id=acc, folder="INBOX", uid=uid, message_id=f"<{key}@example.test>", thread_id=key,
        from_addr=sender, from_name=key, to_addrs="me@example.com", cc_addrs="", subject=subject,
        received_at=(NOW.astimezone(timezone.utc) - timedelta(days=days)).isoformat(), raw_html=None,
        sanitized_text=body, has_attachments=0, link_count=0, screening_status=status,
        header_meta='{"list_unsubscribe": true}' if bulk else None)
    store.on_ingested(mid)
    if state != "new":
        store.set_triage_state([mid], state)
    return mid


@pytest.fixture
def store(tmp_path):
    with open_store(tmp_path / "t.db") as s:
        yield s


ASK = "Hi,\n\nCould you look at the plan and tell me if it works by Thursday?\n\nAlex"


# ------------------------------------------------------------------ the people rule
def test_a_stranger_on_a_company_address_who_asks_something_needs_a_reply(store):
    mid = _add(store, "alex", "alex@studio.example", "Can you check the plan?", ASK)
    row = store.get_message(mid)
    assert row["needs"] == "reply" and row["needs_source"] == "rule"


@pytest.mark.parametrize("sender,subject,body,meta", [
    ("noreply@shop.example", "Your order", "Hi Sam,\n\nCould you rate your purchase with us?\n\nThanks", None),
    ("sales@agency.example", "Your website", "Dear website owner,\n\nWould you like more traffic on page one?", None),
    ("kim@agency.example", "Quick question", "Hi there,\n\nCan we book a demo? Unsubscribe here.", None),
    ("ann@list.example", "News", "Hi Sam,\n\nWould you like to read our news this week?", {"list_unsubscribe": True}),
    ("info@corp.example", "Update", "Hello,\n\nPlease read the changes to your account today.", None),
])
def test_mail_merge_and_machine_mail_is_not_a_person(sender, subject, body, meta):
    r = T.tag_message(subject=subject, text=body, from_addr=sender, header_meta=meta, screening_status="CONTENT")
    assert "personal" not in r.hits


def test_the_weak_person_sign_never_reaches_rule_confidence_and_held_mail_never_gets_it():
    r = T.tag_message(subject="Plan", text=ASK, from_addr="alex@studio.example", screening_status="CONTENT")
    assert 0.6 <= r.hits["personal"].confidence < T.CONFIDENT
    held = T.tag_message(subject="Plan", text=ASK, from_addr="alex@studio.example",
                         screening_status="POTENTIAL_ISSUE")
    assert "personal" not in held.hits


def test_old_mail_is_retagged_after_the_rules_changed_and_your_label_stays(store):
    a = _add(store, "alex", "alex@studio.example", "Plan", ASK)
    b = _add(store, "bo", "bo@studio.example", "Plan", ASK)
    store.set_needs(b, "fyi", 1.0, "user", "set by you")
    store.conn.execute("UPDATE messages SET tagged_version=2, needs='fyi', needs_source='rule' WHERE id=?", (a,))
    store.conn.execute("UPDATE messages SET tagged_version=2 WHERE id=?", (b,))
    assert store.retag_outdated() == 2 and store.retag_outdated() == 0
    assert store.get_message(a)["needs"] == "reply" and store.get_message(b)["needs"] == "fyi"


# ------------------------------------------------------------------ the list
def test_today_lists_bills_by_date_and_people_by_wait_whatever_their_state(store):
    late = _add(store, "late", "billing@a.example", "Invoice 1", f"Amount due: $5.00\nDue date: {_day(-3)}",
                days=16, state="later")
    soon = _add(store, "soon", "billing@b.example", "Invoice 2", f"Amount due: $5.00\nDue date: {_day(2)}")
    far = _add(store, "far", "billing@c.example", "Invoice 3", f"Amount due: $5.00\nDue date: {_day(40)}")
    old = _add(store, "old", "alex@studio.example", "Plan", ASK, days=5, state="later")
    new = _add(store, "new", "bo@studio.example", "Plan", ASK)
    done = _add(store, "done", "cy@studio.example", "Plan", ASK, state="done")
    ad = _add(store, "ad", "news@garden.example", "Weekly tips", "Prune now.", bulk=True)
    t = TD.collect(store)
    assert [n.message_id for n in t.needs] == [late, soon, old, new]
    why = t.why
    assert why[late].why == "Overdue 3 days" and why[late].late
    assert why[soon].why.startswith("Due in 2 days") and not why[soon].late
    assert why[old].why == "Waiting 5 days" and why[new].why == "Wrote today"
    assert t.rest == [far] and t.bulk == [ad]  # not due yet: still shown as new mail, not as a need
    assert done not in t.rows


def test_an_old_need_is_found_under_any_number_of_newer_mails(store, monkeypatch):
    monkeypatch.setattr(TD, "LIST_LIMIT", 5)
    back = _add(store, "back", "news@garden.example", "Weekly tips", "Prune.", days=60, bulk=True)
    A.remind(store, [back], _day(1))
    store.conn.execute("UPDATE messages SET remind_on=? WHERE id=?", (_day(0), back))
    bill = _add(store, "bill", "billing@a.example", "Invoice 1", f"Amount due: $5.00\nDue date: {_day(-9)}",
                days=50, state="later")
    for i in range(12):
        _add(store, f"n{i}", "news@garden.example", "Weekly tips", "Prune.", days=i / 10, bulk=True, state="later")
    assert [n.message_id for n in TD.collect(store).needs] == [back, bill]


def test_a_mail_that_was_answered_or_saved_leaves_today(store):
    a = _add(store, "a", "alex@studio.example", "Plan", ASK)
    b = _add(store, "b", "bo@studio.example", "Plan", ASK)
    store.create_draft(message_id=a, thread_id="a", recipient="alex@studio.example", subject="Re", body="x",
                       state="SENT")
    A.apply(store, "archive", [b])
    assert TD.collect(store).needs == []


# ------------------------------------------------------------------ later, until a day
def test_a_reminder_hides_the_mail_until_its_day_and_undo_restores_it(store):
    mid = _add(store, "a", "alex@studio.example", "Plan", ASK)
    res = A.remind(store, [mid], _day(3))
    t = TD.collect(store)
    assert t.needs == [] and t.rest == [] and store.get_message(mid)["triage_state"] == "later"
    then = TD.collect(store, now=NOW + timedelta(days=3))
    assert [(n.message_id, n.section) for n in then.needs] == [(mid, "back")]
    assert A.undo(store, res.action_id) == 1
    row = store.get_message(mid)
    assert row["remind_on"] is None and row["triage_state"] == "new"


def test_done_and_plain_later_end_a_reminder_and_a_bad_date_changes_nothing(store):
    mid = _add(store, "a", "alex@studio.example", "Plan", ASK)
    A.remind(store, [mid], _day(1))
    A.apply(store, "done", [mid])
    assert store.get_message(mid)["remind_on"] is None
    with pytest.raises(ValueError):
        A.remind(store, [mid], "next week")
    assert store.get_message(mid)["triage_state"] == "done"


def test_mail_in_trash_or_spam_cannot_be_put_away(store):
    mid = _add(store, "a", "alex@studio.example", "Plan", ASK)
    for action in ("delete", "spam"):
        res = A.apply(store, action, [mid])
        with pytest.raises(ValueError, match="Trash or Spam"):
            A.remind(store, [mid], _day(3))
        assert store.get_message(mid)["triage_state"] == "done"
        A.undo(store, res.action_id)


def test_an_agents_undo_does_not_erase_your_reminder(store):
    from mailforge.agents.undo import _comparable

    mid = _add(store, "a", "alex@studio.example", "Plan", ASK, state="later")
    after = store.snapshot([mid])
    A.remind(store, [mid], _day(3))
    assert _comparable(after) != _comparable(store.snapshot([mid]))


def test_remind_choices_are_all_in_the_future_on_every_weekday():
    for i in range(7):
        d = date(2026, 12, 21) + timedelta(days=i)
        days = [x for _l, x in TD.remind_choices(d)]
        assert all(x > d for x in days) and len(set(days)) == len(days)


# ------------------------------------------------------------------ no answer yet
def _sent(store, to, subject, body, days):
    rid = store.begin_send_record("me@example.com", to, subject, body)
    store.finish_send_record(rid, "SENT")
    at = (NOW.astimezone(timezone.utc) - timedelta(days=days)).isoformat()
    store.conn.execute("UPDATE sent_messages SET created_at=?, completed_at=? WHERE id=?", (at, at, rid))
    store.conn.commit()
    return rid


def test_unanswered_questions_are_listed_until_any_answer_or_stop(store):
    store.upsert_account("main", "imap", "imap.example", 993, "me@example.com", "main")
    fence = _sent(store, "hello@fences.example", "Quote", "Could you send me a quote?", 8)
    _sent(store, "desk@venue.example", "Room", "Is the room free?", 8)
    _sent(store, "pal@gmail.com", "Photo", "Here it is.", 8)  # asks nothing
    _sent(store, "kim@corp.example", "Date", "When can we meet?", 1)  # too fresh
    _add(store, "venue", "other-person@venue.example", "Re: Room", "Yes it is.", days=7)
    assert [w.sent_id for w in TD.unanswered(store)] == [fence]
    assert TD.unanswered(store)[0].days == 8
    assert [w.sent_id for w in TD.unanswered(store, "main")] == [fence]
    store.stop_followup(fence)
    assert TD.unanswered(store) == []


def test_an_unconfirmed_or_failed_send_is_never_waiting(store):
    rid = store.begin_send_record("me@example.com", "a@b.example", "Q", "Can you?")
    at = (NOW.astimezone(timezone.utc) - timedelta(days=8)).isoformat()
    store.conn.execute("UPDATE sent_messages SET created_at=? WHERE id=?", (at, rid))
    assert TD.unanswered(store) == []


# ------------------------------------------------------------------ the agents' digest
def test_the_daily_brief_sees_replies_and_bills_without_a_model_and_leaks_no_held_mail(store):
    from mailforge.bridge_cli import _daily_brief

    ask = _add(store, "alex", "alex@studio.example", "Plan", ASK)
    bill = _add(store, "bill", "billing@a.example", "Invoice 1", f"Amount due: $5.00\nDue date: {_day(1)}")
    held = _add(store, "held", "billing@x.example", "Invoice 2", "Amount due: $9.00", status="POTENTIAL_ISSUE")
    away = _add(store, "away", "bo@studio.example", "Plan", ASK)
    A.remind(store, [away], _day(4))
    b = _daily_brief(store, "main")
    assert [r["id"] for r in b["needs_reply"]] == [ask] and b["triage"]["needs_reply"] == 1
    assert [r["id"] for r in b["to_pay"]] == [bill]
    assert held not in [r["id"] for r in b["to_pay"]]
    assert set(b["to_pay"][0]) == set(b["needs_reply"][0])  # the same fields as before: no amount, no text
    assert "5.00" not in str(b["to_pay"])
# scrub-check: end-allow


def test_labels_used_here_exist():
    assert {"reply", "pay"} <= set(N.LABELS)
