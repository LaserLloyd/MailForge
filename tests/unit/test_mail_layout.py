"""The mail page's layout: one row of views, one Filter button, and an open mail with
Reply, Done, Until and a More menu that still holds everything.

The page-level tests live in _sim_mail_layout.py and run in their own process (see
test_list_sync.py); the pure helper is tested here."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from mailforge.ui import triage_view as TV


def _url(**ch: str) -> str:
    return "/mail?" + "&".join(f"{k}={v}" for k, v in sorted(ch.items()))


def test_active_filters_name_what_narrows_the_list():
    assert TV.active_filters("new", "", "", False, {}, _url) == []
    assert TV.active_filters("now", "", "", False, {}, _url) == []
    words = [w for w, _to in TV.active_filters("later", "", "pay", False, {}, _url)]
    assert words == ["Needs: Pay"]
    assert [w for w, _ in TV.active_filters("new", "", "", True, {}, _url)] == ["Draft ready"]
    assert [w for w, _ in TV.active_filters("all", "t:receipt", "", False, {}, _url)] == ["Tag: Receipt"]
    assert [w for w, _ in TV.active_filters("trash", "", "", False, {}, _url)] == ["Trash"]
    assert [w for w, _ in TV.active_filters("urgent", "", "", False, {}, _url)] == ["Urgent"]


def test_no_place_stands_in_two_rows():
    from mailforge.ui import theme

    tabs = {label for _k, label, _h in TV.STATE_TABS}
    menu = {label for _k, label, _i, _r in theme.NAV}
    assert tabs == {"Today", "New", "Later", "Done"}
    assert not tabs & menu and not {label for _k, label, _h in TV.PLACES} & (tabs | menu)


def test_mail_layout_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_mail_layout.py"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(Path(__file__).resolve().parents[2] / "src"), str(here.parent)])}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "sim"),
         str(here)], cwd=here.parent, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
