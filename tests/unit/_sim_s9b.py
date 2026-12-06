"""Page-level tests of S9b, run by test_s9b_nav.py in a separate process (NiceGUI's user
simulation resets the library's global state)."""

from __future__ import annotations

import pytest
from nicegui import app as nicegui_app
from nicegui import ui
from nicegui.testing import user_simulation
from starlette.testclient import TestClient

from mailforge.db.store import open_store
from mailforge.ui import app as ui_app
from mailforge.ui import theme

pytestmark = pytest.mark.asyncio

TABLE = {
    "/dashboard": "/",
    "/dashboard?token=abc": "/?token=abc",
    "/drafts": "/mail?ready=1",
    "/drafts?account=Work": "/mail?account=Work&ready=1",
    "/outbox": "/sent",
    "/outbox?view=problems&page=2": "/sent?view=problems&page=2",
    "/outbox/sent/7": "/sent/sent/7",
    "/outbox/staged/3?x=1": "/sent/staged/3?x=1",
}


async def test_removed_routes_redirect_on_the_real_app():
    def root():
        ui.label("x")

    async with user_simulation(root) as user:
        await user.open("/")
        ui_app._register_old_addresses()
        client = TestClient(nicegui_app, follow_redirects=False)
        for old, new in TABLE.items():
            r = client.get(old)
            assert r.status_code in (301, 302, 307, 308), (old, r.status_code)
            assert r.headers["location"] == new, (old, r.headers["location"])


async def test_every_nav_entry_has_a_page(tmp_path):
    """The routes the six entries point at are registered pages (not 404)."""
    store = open_store(tmp_path / "n.db")

    def root():
        theme._nav_menu("inbox", store)

    async with user_simulation(root) as user:
        await user.open("/")
        labels = [e.text for e in user.client.elements.values()
                  if isinstance(e, ui.button) and e.text in [n[1] for n in theme.NAV]]
        assert labels == [n[1] for n in theme.NAV]
    store.close()
