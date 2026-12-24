"""Saving in Settings (page-level tests in _sim_settings_save.py, their own process) and the
sections that moved."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from mailforge.db.store import open_store
from mailforge.ui.pages import settings as settings_page


@pytest.mark.parametrize(("old", "new"), [
    ("/settings/triage", "/settings/inbox"),
    ("/settings/filing", "/settings/inbox"),
])
def test_sections_that_became_part_of_another_redirect(old: str, new: str) -> None:
    assert settings_page.redirect_target(old, "") == new
    assert settings_page.redirect_target(old, "a=1") == new + "?a=1"


def test_every_section_has_an_icon_and_a_hint() -> None:
    for name, mod in settings_page.SECTIONS.items():
        assert mod.ICON and mod.HINT and mod.HINT == mod.HINT.strip(), name


def test_a_note_put_back_is_the_same_note(tmp_path: Path) -> None:
    store = open_store(tmp_path / "n.db")
    nid = store.style_note_insert(scope="global", scope_key="", rule="sign_off", sig="x", text="End with Best.",
                                  source="learned", evidence=4, pair_ids=[1, 2])
    before = dict(store.style_note(nid))
    kept = store.style_note_remove(nid)
    assert store.style_note(nid) is None
    assert store.style_note_blocked("global", "", "sign_off", "x"), "deleted: not learned again"
    assert store.style_note_put_back(kept)
    assert dict(store.style_note(nid)) == before
    assert not store.style_note_blocked("global", "", "sign_off", "x")
    assert store.style_note_put_back(kept) is False, "a second Undo does nothing"
    assert store.style_note_remove(10**6) is None
    store.close()


def test_simulated_save_tests_pass_in_their_own_process(tmp_path: Path) -> None:
    here = Path(__file__).parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(here.parents[1] / "src"), os.environ.get("PYTHONPATH", "")])}
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "t"),
         "_sim_settings_save.py"],
        cwd=here, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-6000:] + r.stderr[-2000:]
