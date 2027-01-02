"""Search: syntax, filters, ranking, non-Latin text, tag aliases, speed."""

from __future__ import annotations

import time

import pytest

from mailforge.triage import search as S

from _triage_data import build_store


@pytest.fixture
def mailbox(tmp_path):
    store, ids = build_store(tmp_path / "s.db")
    yield store, ids
    store.close()


def _ids(store, text, **kw):
    return S.search(store, text, **kw).ids


def test_parse_syntax():
    q = S.parse('receipt "order number" from:amazon tag:taxes has:attachment '
                'before:2026-12 after:2026-01-15 is:later in:trash account:main subject:inv')
    assert q.words == ["receipt"] and q.phrases == ["order number"]
    assert q.fields == {"from": ["amazon"], "subject": ["inv"]}
    assert q.tags == ["tax"] and q.has_attachment
    assert q.before == "2026-12-01" and q.after == "2026-01-15"
    assert q.states == ["later"] and q.places == ["trash"] and q.account == "main"
    assert S.parse('"unbalanced quote').phrases == ["unbalanced quote"]


def test_plain_word_finds_body_subject_and_sender(mailbox):
    store, ids = mailbox
    assert ids["newsletter"] in _ids(store, "bulbs")
    assert ids["receipt_coffee"] in _ids(store, "coffee")
    assert ids["invoice"] in _ids(store, "studio")


def test_receipt_finds_tagged_mail_that_never_says_receipt(mailbox):
    store, ids = mailbox
    found = _ids(store, "receipt")
    assert ids["vendor_noword"] in found  # tagged Receipt by "Order confirmation"
    assert ids["order_jp"] in found
    assert ids["receipt_coffee"] in found


def test_vendor_then_tag_combination(mailbox):
    store, ids = mailbox
    assert _ids(store, "hosting tag:receipt") == [ids["vendor_noword"]]
    assert _ids(store, "from:hosting") == [ids["vendor_noword"]]


def test_japanese_terms_match_inside_text(mailbox):
    store, ids = mailbox
    assert _ids(store, "コーヒー豆") == [ids["order_jp"]]
    assert ids["order_jp"] in _ids(store, "注文")  # 2 chars: substring fallback
    assert ids["order_jp"] in _ids(store, "領収書")  # attachment name and tag alias


def test_phrase_and_attachment_name(mailbox):
    store, ids = mailbox
    assert _ids(store, '"clay soil"') == [ids["newsletter"]]
    assert _ids(store, '"soil clay"') == []
    assert _ids(store, "INV-9") == [ids["invoice"]]


def test_filters(mailbox):
    store, ids = mailbox
    assert set(_ids(store, "has:attachment")) == {ids["order_jp"], ids["invoice"]}
    assert set(_ids(store, "tag:invoice")) == {ids["invoice"]}
    assert ids["vendor_noword"] not in _ids(store, "after:2026-01-01 is:new")
    old = _ids(store, "receipt", before=_days_ago_iso(30))
    assert old == [ids["vendor_noword"]]


def _days_ago_iso(days):
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()


def test_ranking_and_newest_toggle(mailbox):
    store, ids = mailbox
    # Subject hits outrank body-only hits.
    rel = _ids(store, "receipt")
    assert rel[0] in {ids["receipt_coffee"], ids["spammy"]}
    newest = S.search(store, "receipt", order="newest").ids
    assert newest == sorted(newest, key=lambda i: -_received(store, i).timestamp())


def _received(store, mid):
    from datetime import datetime

    return datetime.fromisoformat(store.get_message(mid)["received_at"])


def test_snippet_highlight_is_escaped(mailbox):
    store, ids = mailbox
    store.conn.execute("UPDATE messages SET sanitized_text=? WHERE id=?",
                       ("<b>bulbs</b> & more bulbs", ids["newsletter"]))
    store.index_message(ids["newsletter"])
    res = S.search(store, "bulbs")
    html = S.snippet_html(res.snippets[ids["newsletter"]])
    assert "<mark>bulbs</mark>" in html and "&lt;b&gt;" in html and "<b>" not in html


def test_purged_mail_is_not_searchable(mailbox):
    store, ids = mailbox
    store.set_messages_trashed([ids["newsletter"]])
    assert ids["newsletter"] not in _ids(store, "bulbs")  # Trash is left out
    assert ids["newsletter"] in _ids(store, "bulbs in:trash")
    store.purge_messages([ids["newsletter"]])
    assert _ids(store, "bulbs") == []
    assert store.conn.execute("SELECT COUNT(*) FROM message_fts WHERE rowid=?",
                              (ids["newsletter"],)).fetchone()[0] == 0


def test_fast_on_a_realistic_size(tmp_path):
    from _triage_data import MAILS

    many = [(f"{k}{i}", *rest) for i in range(250) for (k, *rest) in MAILS]
    store, _ = build_store(tmp_path / "big.db", many)
    start = time.perf_counter()
    for text in ("receipt", "コーヒー", "from:hosting tag:receipt", '"clay soil"'):
        S.search(store, text)
    assert (time.perf_counter() - start) / 4 < 0.5
    store.close()


def test_trash_is_left_out_unless_asked_for(mailbox):
    store, ids = mailbox
    assert ids["newsletter"] in _ids(store, "bulbs")
    store.set_messages_trashed([ids["newsletter"]])
    assert _ids(store, "bulbs") == []
    assert _ids(store, "bulbs", place="saved") == []
    assert _ids(store, "bulbs in:trash") == [ids["newsletter"]]
    assert _ids(store, "bulbs", place="trash") == [ids["newsletter"]]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the zone of a process cannot be set here")
def test_after_and_before_are_local_days(mailbox, monkeypatch):
    store, ids = mailbox
    store.conn.execute("UPDATE messages SET received_at='2026-03-09T15:30:00+00:00' WHERE id=?",
                       (ids["receipt_coffee"],))  # 00:30 on 10 March in Tokyo
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        assert ids["receipt_coffee"] in _ids(store, "coffee after:2026-03-10 before:2026-03-11")
        assert ids["receipt_coffee"] not in _ids(store, "coffee before:2026-03-10")
    finally:
        monkeypatch.undo()
        time.tzset()
