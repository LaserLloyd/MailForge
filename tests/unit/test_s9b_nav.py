"""S9b: six menu entries, old addresses redirect."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mailforge.ui import old_routes

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft


def test_old_routes_redirect(tmp_path):
    rt = old_routes.redirect_target
    # every removed address, with and without a query string (a launch token survives the hop)
    assert rt("/dashboard") == "/"
    assert rt("/dashboard", "token=abc") == "/?token=abc"
    assert rt("/drafts") == "/mail?ready=1"
    assert rt("/drafts", "account=Work") == "/mail?account=Work&ready=1"
    assert rt("/drafts", "ready=0") == "/mail?ready=1"
    assert rt("/outbox") == "/sent"
    assert rt("/outbox", "view=problems&page=2") == "/sent?view=problems&page=2"
    assert rt("/outbox/sent/7") == "/sent/sent/7"
    assert rt("/outbox/staged/3", "x=1") == "/sent/staged/3?x=1"
    assert rt("/outbox/") == "/sent"
    # addresses that are not old stay put
    for path in ("/", "/mail", "/mail/5", "/spam", "/taxes", "/compose", "/settings", "/sent"):
        assert rt(path) is None, path
    # /detail/<id>: the mail's reader with the draft open, or compose for a draft without a mail
    store, ids = build_store(tmp_path / "d.db", MAILS + EN_JA)
    try:
        assert old_routes.draft_target(store, 999) == "/"
        mid = ids["ask_en"]
        did = _with_draft(store, mid, "DRAFT")
        assert old_routes.draft_target(store, did) == f"/mail/{mid}?draft=open"
        loose = store.create_draft(message_id=None, thread_id="t", recipient="x@example.test",
                                   subject="s", body="b", state="DRAFT")
        assert old_routes.draft_target(store, loose) == f"/compose?draft_id={loose}"
    finally:
        store.close()


def test_simulated_s9b_pages_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_s9b.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout
