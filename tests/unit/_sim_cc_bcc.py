"""The Send confirm in a simulated page, run by test_cc_bcc.py in its own process."""

from __future__ import annotations

import pytest
from nicegui import ui
from nicegui.testing import user_simulation

from mailforge.db.store import open_store
from mailforge.ui import presend

pytestmark = pytest.mark.asyncio


async def test_every_address_has_its_field(tmp_path):
    store = open_store(tmp_path / "s.db")
    info = presend.make_confirm_info(store, recipients="to@example.test", cc="cc@example.test",
                                     bcc="bcc@example.test", subject="S", body="hello")

    async def transmit(_overridden):
        raise AssertionError("sent")

    def root():
        async def ask():
            await presend.confirm(title="Send this email?", info=info,
                                  facts=[("From", "me@example.test"), ("To", "to@example.test")],
                                  collect=lambda: [], transmit=transmit, store=store)

        ui.button("Send…", on_click=ask)

    async with user_simulation(root) as user:
        await user.open("/")
        user.find(kind=ui.button, content="Send…").click()
        await user.should_see("Send now")
        rows = [e for e in user.client.elements.values()
                if e._props.get("data-testid") == "presend-recipient"]
        assert [e.text for e in rows] == [
            "To: to@example.test", "Cc: cc@example.test", "Bcc: bcc@example.test"]
    store.close()
