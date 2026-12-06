"""Settings > About: version, health and licence."""

from __future__ import annotations

from importlib import metadata

from nicegui import ui

from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "About"
ICON = "info"
INTRO = "Which version is running and whether it is healthy."


def _version() -> str:
    try:
        return metadata.version("mailforge")
    except metadata.PackageNotFoundError:
        return "unknown"


def render(ctx: Ctx) -> None:
    with kit.section("This install", "", id="about-install"):
        with kit.card():
            with kit.row("Version", "", id="about-version"):
                ui.label(_version())
            with kit.row("Health", "A plain status page for monitors.", id="about-health"):
                ui.link("Open /healthz", "/healthz", new_tab=True).classes("btn-secondary")
            with kit.row("Licence", "Free to use, change and share.", id="about-licence"):
                ui.label("MIT-0")
