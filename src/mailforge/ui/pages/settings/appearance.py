"""Settings > Appearance: the colour theme."""

from __future__ import annotations

from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "Appearance"
ICON = "palette"
HINT = "The colour theme"
INTRO = "Pick how MailForge looks. The choice is remembered on this device."


def render(ctx: Ctx) -> None:
    with kit.section("Colours", "", id="appearance-theme"):
        with kit.card():
            with kit.row("Theme", "Light, dark, high-contrast and a night-red one for dark rooms. Applies at once.",
                         id="appearance-picker"):
                kit.theme_select("appearance-picker-c")
