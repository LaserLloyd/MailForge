"""Settings > Appearance: the colour theme."""

from __future__ import annotations

from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "Appearance"
ICON = "palette"
INTRO = "Pick how MailForge looks. The choice is remembered on this device."


def render(ctx: Ctx) -> None:
    with kit.section("Theme", "Ten themes, including high-contrast and a night-red one for dark rooms.",
                     id="appearance-theme"):
        with kit.card():
            with kit.row("Theme", "Applies at once and stays after you close the page.",
                         id="appearance-picker"):
                kit.theme_select("appearance-picker-c")
