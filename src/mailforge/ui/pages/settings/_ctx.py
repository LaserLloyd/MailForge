"""What every settings pane is handed: the app's store, settings and bridge."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Ctx:
    store: Any
    settings: Any
    bridge: Any = None
    pending: dict[str, Any] = field(default_factory=dict)
