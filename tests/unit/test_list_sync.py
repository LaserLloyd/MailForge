"""What the person did must show in every list they return to (owner report,
2026-12-07: "I click delete and it doesn't go away when I'm back in the inbox").

The page-level tests live in _sim_list_sync.py and run in their own process:
NiceGUI's user simulation resets global state that other tests build on.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mailforge.ui import freshness


def test_list_sync_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_list_sync.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=600, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-4000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout


class _Probe:
    def __init__(self) -> None:
        self.value = 1
        self.redraws = 0

    def digest(self) -> int:
        return self.value

    def refresh(self) -> None:
        self.redraws += 1


def test_watch_redraws_only_when_the_stored_state_changed():
    p = _Probe()
    w = freshness.Watch(p.digest, p.refresh)
    assert w.check() is False and p.redraws == 0  # a plain return: nothing redrawn
    p.value = 2
    assert w.check() is True and p.redraws == 1
    assert w.check() is False and p.redraws == 1
    p.value = 3
    w.mark()  # the page redrew itself after its own action
    assert w.check() is False and p.redraws == 1


def test_watch_survives_a_failing_digest():
    def boom() -> int:
        raise RuntimeError("db gone")

    w = freshness.Watch(boom, lambda: None)
    assert w.check() is False  # never raises into the page


def test_return_script_reloads_from_the_back_forward_cache_and_throttles():
    js = freshness.RETURN_JS
    assert "visibilitychange" in js and "'focus'" not in js and '"focus"' in js
    assert "e.persisted" in js and "location.reload" in js
    assert freshness.EVENT in js and "now - last < 1000" in js


def test_sim_event_name_matches_the_page_event():
    import _sim_list_sync

    assert _sim_list_sync.RETURN_EVENT == freshness.EVENT
