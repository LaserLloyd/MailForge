"""Page-level checks of the first-run wizard, run by test_s10_setup.py in their own process."""

from __future__ import annotations

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.ui.pages import setup

pytestmark = pytest.mark.asyncio


def _texts(user):
    out = []
    for e in user.client.elements.values():
        t = getattr(e, "text", None)
        if t:
            out.append(str(t))
        c = e._props.get("content") if hasattr(e, "_props") else None
        if c:
            out.append(str(c))
    return " | ".join(out)


def _ids(user):
    return {e._props.get("id") for e in user.client.elements.values() if e._props.get("id")}


async def test_the_mailbox_step_has_the_form_and_no_ai_text(tmp_path):
    store = open_store(tmp_path / "w.db")

    def root():
        setup.render(store, Settings(), None)

    async with user_simulation(root) as user:
        await user.open("/")
        ids = _ids(user)
        assert {"setup-add", "setup-test", "setup-user", "setup-secret", "setup-provider"} <= ids
        assert "Step 1 of 4" in _texts(user)
        assert "OpenClaw" not in _texts(user)
    store.close()


async def test_outlook_shows_the_not_supported_line_and_no_form(tmp_path):
    store = open_store(tmp_path / "w.db")

    def root():
        setup.render(store, Settings(), None, draft={"provider": "outlook"})

    async with user_simulation(root) as user:
        await user.open("/")
        ids = _ids(user)
        assert "setup-unsupported" in ids and "setup-add" not in ids and "setup-secret" not in ids
        assert "needs a Microsoft sign-in" not in _texts(user)  # the plain sentence below is the one shown
        assert "not support" in _texts(user)
    store.close()
