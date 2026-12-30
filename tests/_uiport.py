"""The one port, and the one way, every test in the main process builds the UI.

NiceGUI has one app per process, and its Host guard is installed with the port of whichever test
builds it first. A test with a port of its own turns every later request into a 403.
"""

from __future__ import annotations

from typing import Any

PORT = 45871


def build(store: Any) -> None:
    """The app on ``store``, also when a request of an earlier test has started it already: then
    nothing can be added to it, and only what the routes read is set."""
    from mailforge.config import Settings
    from mailforge.ui import app as ui_app

    if ui_app.nicegui_app.middleware_stack is None:
        ui_app.build_app(store, Settings(imap_accounts=[]), None, port=PORT)
        return
    ui_app._STORAGE_SECRET = ui_app._load_or_create_storage_secret()
    ui_app._STORE = store
    ui_app._LAUNCHER_KEY = ui_app.launcher_key()
    ui_app._register_signin()
    ui_app._register_health()
