"""The agent HTTP API (``/api/v1``): agents reach MailForge only through it.

Routes are declared in :mod:`.registry`, authenticated in :mod:`.auth` and run
through the agent gate in :mod:`.routes`. No route sends mail.
"""

from .routes import mount_api

__all__ = ["mount_api"]
