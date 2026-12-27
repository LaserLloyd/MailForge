"""The mail client pages (Drafts, autosave, Cc, completion), in their own process
(NiceGUI's user simulation resets the library's global state)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mailforge.ui.pages import drafts


def test_first_line_is_the_owners_own():
    quoted = "\n\nOn 2026-01-01 10:00, Bob wrote:\n> hi\n> there\n"
    assert drafts.first_line(quoted) == ""
    assert drafts.first_line("Yes, Friday.\n" + quoted) == "Yes, Friday."
    assert drafts.first_line("\n\n---------- Forwarded message ----------\nFrom: a") == ""
    assert drafts.first_line("\n\n--\nSignature") == ""


def test_simulated_mail_client_pages(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_mail_client.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-6000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout
