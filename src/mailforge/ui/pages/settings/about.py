"""Settings > About: version, health and licence."""

from __future__ import annotations

from importlib import metadata

from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "About"
ICON = "info"
HINT = "Version, health and licence"
INTRO = "Which version is running and whether it is healthy."


def _version() -> str:
    try:
        return metadata.version("mailforge")
    except metadata.PackageNotFoundError:
        return "unknown"


def render(ctx: Ctx) -> None:
    with kit.section("This install", "", id="about-install"):
        with kit.facts():
            kit.fact("Version", _version(), id="about-version")
            kit.fact("Licence", "MIT-0", id="about-licence", hint="Free to use, change and share.")
        with kit.card():
            with kit.row("Health", "A plain status page for monitors.", id="about-health"):
                kit.link_button("Open /healthz", "/healthz", new_tab=True)
