"""Settings > Drafting: how replies are written, the templates and the knowledge they draw on."""

from __future__ import annotations

from typing import Any

from nicegui import ui

from ... import settings_kit as kit
from ._ctx import Ctx

TITLE = "Drafting"
ICON = "edit_note"
INTRO = "How MailForge words a draft, and the templates and reference material it can use."


def render(ctx: Ctx) -> None:
    settings = ctx.settings
    style = getattr(settings, "style", None)
    with kit.section("Style", "Applies to every draft. You always read and approve a draft before "
                              "anything is sent.", id="drafting-style"):
        if style is None:
            kit.empty("No style settings")
        else:
            def setter(attr: str, cast=lambda v: v):
                def _set(v: Any) -> None:
                    old = getattr(style, attr)
                    kit.persist(settings, lambda: setattr(style, attr, cast(v)),
                                lambda: setattr(style, attr, old))
                return _set

            with kit.card():
                kit.text_row("Tone", "For example professional, warm or brief.", id="drafting-tone",
                             value=str(getattr(style, "tone", "professional") or "professional"),
                             on_save=setter("tone", lambda v: (v or "").strip() or "professional"))
                kit.textarea_row("Shared signature", "Used by every mailbox that has no signature of its own.",
                                 id="drafting-signature", value=str(getattr(style, "signature", "") or ""),
                                 on_save=setter("signature", str))
            with kit.more("adv", "Advanced: style and context files",
                          "Documents the drafting model reads before it writes."):
                with kit.card():
                    kit.text_row("Style-guide files", "Paths, separated by commas.", id="drafting-style-paths",
                                 value=kit.csv_text(getattr(style, "style_guide_paths", [])),
                                 on_save=setter("style_guide_paths", kit.parse_csv))
                    kit.text_row("Context files", "Paths, separated by commas.", id="drafting-context-paths",
                                 value=kit.csv_text(getattr(style, "context_doc_paths", [])),
                                 on_save=setter("context_doc_paths", kit.parse_csv))

    with kit.section("Templates and knowledge", "Reusable replies, and the documents a draft can quote.",
                     id="drafting-library"):
        with kit.card():
            with kit.row("Response templates", "Saved replies you can start a draft from.",
                         id="drafting-templates"):
                ui.link("Open templates", "/settings/drafting/templates").classes("btn-secondary")
            with kit.row("Knowledge", "Reference documents and each site's handbook.",
                         id="drafting-knowledge"):
                ui.link("Open knowledge", "/settings/drafting/knowledge").classes("btn-secondary")


def sub(ctx: Ctx, name: str, arg: str, query: dict[str, str]) -> bool:
    """Render a sub-page of this section; False when there is none by that name."""
    from .. import knowledge, references, templates

    settings, store = ctx.settings, ctx.store
    if name == "templates":
        templates.render(store, settings, site=query.get("site", ""), to=query.get("to", ""),
                         subject=query.get("subject", ""), message_id=_int(query.get("message_id")))
        return True
    if name == "knowledge" and not arg:
        references.render(store, settings, ctx.bridge)
        return True
    if name == "knowledge":
        knowledge.render(arg, settings, full=query.get("full", "").lower() in {"1", "true", "yes"})
        return True
    return False


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None
