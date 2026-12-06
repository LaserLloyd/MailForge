"""What every settings pane is handed: the app's store, settings and bridge, plus the
page-level "restart" band that rows needing a restart switch on."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Ctx:
    store: Any
    settings: Any
    bridge: Any = None
    restart_band: Any = None
    pending: dict[str, Any] = field(default_factory=dict)

    def restart_needed(self) -> None:
        """A saved row needs a restart to take effect: show the pane's one restart band."""
        if self.restart_band is not None:
            self.restart_band.set_visibility(True)
