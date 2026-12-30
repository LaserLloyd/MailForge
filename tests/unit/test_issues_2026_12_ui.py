"""Four defects found in 0.9.0.dev1 by an independent tester.

1. the service printed its sign-in token to the journal at every start;
2. after a bulk action in the All view the rows stayed ticked ("2 selected");
3. the Plain text view showed raw ``[text](url)`` Markdown;
4. the Taxes CSV listed To-pay invoices without saying they were unpaid.
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone

import pytest

from _uiport import PORT
from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.triage import taxes as T
import subprocess
import sys
from pathlib import Path

from mailforge.ui import app as ui_app
from mailforge.ui import markdown as markdown_ui

from _triage_data import build_store

# --------------------------------------------------------------------------- 1


def test_run_ui_never_prints_token(tmp_path, monkeypatch, capsys, caplog):
    started = {}
    monkeypatch.setattr(ui_app.ui, "run", lambda **kw: started.update(kw))
    caplog.set_level("DEBUG")
    with open_store(tmp_path / "t.db") as store:
        try:
            ui_app.run_ui(store, Settings(imap_accounts=[]), None, port=PORT)
        except RuntimeError:
            pytest.skip("the shared NiceGUI app was already started by another test")
        token = ui_app._LAUNCH_TOKEN
    out = capsys.readouterr()
    seen = out.out + out.err + caplog.text
    assert started["port"] == PORT  # it did start
    assert token and token not in seen
    assert "token=" not in seen and "?k=" not in seen
    assert not re.search(r"[A-Za-z0-9_-]{40,}", seen)  # no token-shaped string at all
    assert "mailforge open" in seen  # and it says how to get a sign-in link


# --------------------------------------------------------------------------- 2


# --------------------------------------------------------------------------- 3


def test_text_view_has_no_markdown_link_syntax():
    stored = (
        "Read [the full story](https://news.example.test/a) or "
        "[https://news.example.test/b](https://news.example.test/b) now. "
        "![logo](https://img.example.test/l.png) [](https://x.example.test/c)"
    )
    shown = markdown_ui.plain_display(stored)
    assert "](" not in shown and "[" not in shown
    assert "the full story (https://news.example.test/a)" in shown
    assert shown.count("https://news.example.test/b") == 1  # label == url: once
    assert "logo (https://img.example.test/l.png)" in shown
    assert markdown_ui.plain_display("[spaced](https://x.example.test/a b) and [t](https://x.example.test/c \"title\")") == (
        "spaced (https://x.example.test/a b) and t (https://x.example.test/c)")
    assert markdown_ui.plain_display("[the wiki](https://e.example.test/w/Foo_(bar)) now") == (
        "the wiki (https://e.example.test/w/Foo_(bar)) now")
    assert markdown_ui.plain_display("a [b] c (d)") == "a [b] c (d)"  # not a link: untouched


# --------------------------------------------------------------------------- 4


def test_taxes_csv_marks_unpaid(tmp_path):
    store, ids = build_store(tmp_path / "tx.db")
    year = T.tax_year(store, datetime.now(timezone.utc).year)
    rows = list(csv.reader(io.StringIO(T.to_csv(year))))
    header = rows[0]
    assert header[: len(T.CSV_HEADER) - 1] == [
        "date", "vendor", "amount", "currency", "tag", "confidence", "mailbox", "subject",
        "message_id"]  # existing columns keep their place; the new one is appended
    assert header[-1] == "status"
    by_tag = {}
    for r in rows[1:]:
        if len(r) == len(header):
            by_tag.setdefault(r[header.index("tag")], set()).add(r[-1])
    assert by_tag["invoice"] == {"unpaid"}
    assert by_tag["receipt"] == {"paid"}
    assert by_tag["statement"] <= {"not a payment"} if "statement" in by_tag else True
    # the on-screen total is untouched: the 300.00 invoice is not in it
    assert year.totals.get("USD") == pytest.approx(12.5 + 30.0)
    assert not any("300" in str(v) for v in year.totals.values())
    store.close()


# ----------------------------------------------------- the page-level (simulated) tests
# NiceGUI's user simulation resets NiceGUI's global state, which other tests of this
# suite build on, so those tests live in _sim_ui_2026_12.py and run in their own process.


def test_simulated_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_ui_2026_12.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout


# ------------------------------------------------------- the menu order (owner request)


def test_default_menu_order_is_the_seven_entries():
    from mailforge.ui import nav_order, theme

    keys = nav_order.default_keys(theme.NAV)
    assert keys == ["inbox", "drafts", "saved", "sent", "folders", "contacts", "spam", "taxes", "settings"]
    assert nav_order.resolve_order(None, theme.NAV) == keys


def test_saved_menu_order_survives_a_restart(tmp_path):
    from mailforge.ui import nav_order, theme

    with open_store(tmp_path / "n.db") as store:
        nav_order.save_order(store, ["taxes", "inbox", "saved", "sent", "spam", "settings"])
    with open_store(tmp_path / "n.db") as store:  # a new process, the same database
        got = nav_order.load_order(store, theme.NAV)
    assert got[:2] == ["taxes", "inbox"] and sorted(got) == sorted(nav_order.default_keys(theme.NAV))


def test_landing_page_follows_the_first_menu_item(tmp_path):
    from mailforge.ui import nav_order, theme

    with open_store(tmp_path / "l.db") as store:
        assert nav_order.landing_route(store, theme.NAV) == "/mail?filter=now"
        nav_order.save_order(store, ["taxes", "inbox", "saved", "sent", "spam", "settings"])
        assert nav_order.landing_route(store, theme.NAV) == "/taxes"
        nav_order.save_order(store, ["sent", "inbox", "saved", "spam", "taxes", "settings"])
        assert nav_order.landing_route(store, theme.NAV) == "/sent"
        nav_order.reset_order(store)
        assert nav_order.landing_route(store, theme.NAV) == "/mail?filter=now"


def test_menu_order_reset_and_bad_values(tmp_path):
    from mailforge.ui import nav_order, theme

    default = nav_order.default_keys(theme.NAV)
    with open_store(tmp_path / "r.db") as store:
        nav_order.save_order(store, ["spam", "taxes", "inbox", "saved", "sent", "settings"])
        assert nav_order.load_order(store, theme.NAV)[:2] == ["spam", "taxes"]
        nav_order.reset_order(store)
        assert nav_order.load_order(store, theme.NAV) == default
    for bad in ("", "not json", "{}", "null", "[]", '["gone"]', '[1, null, "gone"]'):
        assert nav_order.resolve_order(bad, theme.NAV) == default, bad
    # unknown and repeated keys are ignored; an item the list lacks goes after its
    # nearest default neighbour
    got = nav_order.resolve_order('["gone", "sent", "sent", "inbox"]', theme.NAV)
    assert got == ["sent", "folders", "contacts", "spam", "taxes", "settings", "inbox", "drafts", "saved"]


def test_custom_order_naming_removed_entries_migrates(tmp_path):
    """An order saved by 0.10.0.dev1 (Dashboard, New, Later, Done, AI Review, Compose, Outbox)
    keeps the owner's intent: the Inbox takes the place of the first of its old items, Sent
    the Outbox's; items with no successor vanish; nothing crashes and no key repeats."""
    from mailforge.ui import nav_order, theme

    default = nav_order.default_keys(theme.NAV)
    old = ["taxes", "later", "dashboard", "new", "done", "drafts", "outbox", "compose", "settings"]
    got = nav_order.resolve_order(json.dumps(old), theme.NAV)
    assert got == ["taxes", "inbox", "drafts", "saved", "sent", "folders", "contacts", "spam", "settings"]
    assert sorted(got) == sorted(default) and len(got) == len(set(got))
    # the old default order lands on the new default order
    old_default = ["dashboard", "new", "later", "done", "saved", "taxes", "drafts", "spam",
                   "compose", "outbox", "settings"]
    assert nav_order.resolve_order(old_default, theme.NAV) == [
        "inbox", "saved", "taxes", "drafts", "spam", "sent", "folders", "contacts", "settings"]
    # and through the store, the landing page follows the migrated first item
    with open_store(tmp_path / "m.db") as store:
        store.set_triage_meta(nav_order.META_KEY, json.dumps(["compose", "taxes", "new"]))
        assert nav_order.load_order(store, theme.NAV) == [
            "taxes", "settings", "inbox", "drafts", "saved", "sent", "folders", "contacts", "spam"]
        assert nav_order.landing_route(store, theme.NAV) == "/taxes"


def test_a_new_menu_item_goes_after_its_default_neighbour():
    from mailforge.ui import nav_order, theme

    nav = [(k, k, "", "/" + k) for k in ("inbox", "drafts2", "more", "sent", "spam")]
    assert nav_order.resolve_order(["spam", "inbox", "sent"], nav) == [
        "spam", "inbox", "drafts2", "more", "sent"]
    assert nav_order.resolve_order(["sent", "spam"], nav) == ["inbox", "drafts2", "more", "sent", "spam"]
    assert nav_order.resolve_order(None, theme.NAV) == nav_order.default_keys(theme.NAV)


def test_nav_entries_in_order():
    from mailforge.ui import theme

    labels = [e[1] for e in theme.NAV]
    assert labels == ["Inbox", "Drafts", "Saved", "Sent", "Folders", "Contacts", "Spam and held", "Taxes", "Settings"]
    routes = {e[0]: e[3] for e in theme.NAV}
    assert routes["inbox"] == "/mail?filter=now" and routes["sent"] == "/sent"
    # every page key a page passes to the shell highlights a menu entry
    for page_key in ("new", "later", "done", "mail", "dashboard", "compose", "outbox"):
        assert theme.ACTIVE_ALIASES[page_key] in {e[0] for e in theme.NAV}


def test_moves():
    from mailforge.ui import nav_order as N

    k = ["a", "b", "c", "d"]
    assert N.move(k, "b", -1) == ["b", "a", "c", "d"]
    assert N.move(k, "a", -1) == k and N.move(k, "d", 1) == k and N.move(k, "zz", 1) == k
    assert N.move_to(k, "a", "c") == ["b", "c", "a", "d"]  # dragged down: lands after
    assert N.move_to(k, "d", "b") == ["a", "d", "b", "c"]  # dragged up: lands before
    assert N.move_to(k, "a", "a") == k
