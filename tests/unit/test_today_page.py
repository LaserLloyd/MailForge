"""Today, opening mail in place, moving on after an action: the page tests live in
_sim_today.py and run in their own process (see test_list_sync.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_today_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_today.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=600, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-4000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout
