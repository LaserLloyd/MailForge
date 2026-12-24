"""Settings > Writing replies: how replies are written, the templates and the knowledge they draw on."""

from __future__ import annotations

import json
import logging
from typing import Any

from nicegui import ui

from ....drafting import notes as dnotes
from ....drafting import offers as doffers
from ... import settings_kit as kit
from .agents import _confirm, ago
from ._ctx import Ctx

log = logging.getLogger(__name__)

TITLE = "Writing replies"
ICON = "edit_note"
HINT = "Tone, signature, templates, knowledge"
INTRO = "How MailForge words a draft, and the templates and reference material it can use."


def render(ctx: Ctx) -> None:
    settings = ctx.settings
    style = getattr(settings, "style", None)

    def setter(attr: str, cast=lambda v: v):
        def _set(v: Any) -> None:
            old = getattr(style, attr)
            kit.persist(settings, lambda: setattr(style, attr, cast(v)), lambda: setattr(style, attr, old))
        return _set

    with kit.section("Tone and signature", "Applies to every draft. You always read and approve a draft before "
                              "anything is sent.", id="drafting-style"):
        if style is None:
            kit.empty("No style settings")
        else:
            with kit.card():
                kit.text_row("Tone", "For example professional, warm or brief.", id="drafting-tone",
                             value=str(getattr(style, "tone", "professional") or "professional"),
                             on_save=setter("tone", lambda v: (v or "").strip() or "professional"))
                kit.textarea_row("Shared signature", "Used by every mailbox that has no signature of its own.",
                                 id="drafting-signature", value=str(getattr(style, "signature", "") or ""),
                                 on_save=setter("signature", str))
    _learned(ctx)

    with kit.section("Templates and knowledge", "Reusable replies, and the documents a draft can quote.",
                     id="drafting-library"):
        with kit.card():
            with kit.row("Templates", "Saved replies you can start a draft from.",
                         id="drafting-templates"):
                kit.link_button("Open templates", "/settings/drafting/templates")
            with kit.row("Knowledge", "Reference documents and each site's handbook.",
                         id="drafting-knowledge"):
                kit.link_button("Open knowledge", "/settings/drafting/knowledge")

    if style is not None:
        with kit.more("adv", "Advanced", "Style-guide files, context files", id="drafting-advanced"):
            with kit.card():
                kit.text_row("Style-guide files", "Files on this computer the AI reads before it writes. Paths, "
                             "separated by commas.", id="drafting-style-paths",
                             value=kit.csv_text(getattr(style, "style_guide_paths", [])),
                             on_save=setter("style_guide_paths", kit.parse_csv))
                kit.text_row("Context files", "Background the AI may use. Paths, separated by commas.",
                             id="drafting-context-paths",
                             value=kit.csv_text(getattr(style, "context_doc_paths", [])),
                             on_save=setter("context_doc_paths", kit.parse_csv))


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


# ---------------------------------------------------------------------- what drafting has learned
SCOPE_TITLES = {
    "recipient": ("For one person", "Used only when you reply to that address."),
    "domain": ("For one company or site", "Used for everyone at that web domain."),
    "kind": ("For a kind of mail", "Used for mail that needs the same thing from you, such as a reply to a person."),
    "global": ("For everyone", "Used in every draft."),
}
KIND_WORDS = {"reply": "needs a reply", "pay": "needs a payment", "file": "to file", "fyi": "for your information",
              "junk": "junk"}
CLASS_WORDS = {"person": "from a person", "company": "from a company", "authority": "from an authority"}
SCOPE_ORDER = ("recipient", "domain", "kind", "global")
RULE_WORDS = {"greeting": "your greeting", "signoff": "your sign-off", "cut": "sentences you cut",
              "added": "sentences you add", "length": "how long your replies are",
              "plain": "your tone", "language": "your language"}


def _kind_text(key: str) -> str:
    label, _, cls = key.partition(":")
    return f"Mail that {KIND_WORDS.get(label, label)}, {CLASS_WORDS.get(cls, cls)}".strip(", ")


def _where(row: Any) -> str:
    if row["scope"] == "global":
        return "everyone"
    if row["scope"] == "kind":
        return _kind_text(str(row["scope_key"]))
    return str(row["scope_key"])


def _learned(ctx: Ctx) -> None:
    store, settings = ctx.store, ctx.settings
    with kit.section("Learned notes",
                     "How you word replies, noted from what you change before sending, and used in the next draft. "
                     "Rules on this computer write the notes. When an AI model is set up it writes some too, marked "
                     "Model-made; it is sent only short pieces of what you changed, never a whole mail.",
                     id="drafting-learned"):
        on = dnotes.learning_enabled(settings)
        if not on:
            kit.band("warn", "Learning is off: nothing is being noted and the notes below are not used.",
                     id="drafting-learned-off")
            with kit.card():
                with kit.row("Turn learning on", "It is one switch, in the AI settings.", id="drafting-learned-link"):
                    kit.link_button("Open AI settings", "/settings/ai#ai-learning")

        @ui.refreshable
        def listing() -> None:
            counts = store.learning_counts()
            rows = list(store.style_notes_all())
            if not rows:
                kit.empty("Nothing learned yet",
                          "When you change a draft before sending it, MailForge notices what you changed. "
                          "After a couple of edits to the same person, a note shows up here.")
            else:
                for scope in SCOPE_ORDER:
                    group = [r for r in rows if r["scope"] == scope]
                    if not group:
                        continue
                    title, hint = SCOPE_TITLES[scope]
                    with kit.more("sub", f"{title} ({len(group)})", hint, open=True, id=f"drafting-notes-{scope}"):
                        with kit.card():
                            for r in group:
                                _note_row(ctx, r, listing.refresh)
            with kit.card():
                with kit.row("Add a note", "Your own note about how you write. It is used as it is.",
                             id="drafting-learned-add"):
                    kit.button("Add a note", "secondary", on_click=lambda: _add_note_dialog(ctx, listing.refresh))
                with kit.row("Forget everything",
                             f"Deletes {_n(counts['notes'], 'note')} and {_n(counts['pairs'], 'stored edit')}. "
                             "Nothing else changes.", id="drafting-learned-forget"):
                    kit.button("Forget everything", "danger", on_click=lambda: _confirm(
                        "Forget everything drafting has learned?",
                        "All notes and the stored edits are deleted from this computer. This cannot be undone.",
                        "Forget everything", lambda: _forget(store, listing.refresh)))

        listing()


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _forget(store: Any, refresh: Any) -> None:
    store.learning_forget_everything()
    refresh()


def _note_row(ctx: Ctx, r: Any, refresh: Any) -> None:
    store = ctx.store
    nid = int(r["id"])
    bits = [_where(r)]
    ev = int(r["evidence"] or 0)
    if r["source"] == "user" and not r["rule"]:
        bits.append("written by you")
    elif r["source"] == "model":
        bits.append(f"made by the AI model from {ev} edit{'s' if ev != 1 else ''}, not by a rule")
    else:
        bits.append(f"from {ev} edit{'s' if ev != 1 else ''}" if ev else "from your edits")
        if r["source"] == "user":
            bits.append("worded by you")
    if int(r["pinned"]):
        bits.append("pinned")
    badges = (("info", "Model-made"),) if r["source"] == "model" else ()
    badges += () if int(r["enabled"]) else (("idle", "Off"),)
    name = str(r["text"])
    with kit.row(name, " · ".join(bits), id=f"note-{nid}", badges=badges):
        pair_ids = [int(i) for i in json.loads(r["pair_ids"] or "[]")]
        kit.button("Edit", "secondary", on_click=lambda: _edit_dialog(ctx, nid, refresh))
        with kit.menu_button(f"More for the note {name}"):
            if pair_ids:
                kit.menu_item("See the edits behind it", lambda: _edits_dialog(ctx, pair_ids, refresh))
            kit.menu_item("Unpin" if int(r["pinned"]) else "Pin",
                          lambda: (store.style_note_set_flag(nid, "pinned", not int(r["pinned"])), refresh()))
            kit.menu_item("Turn on" if not int(r["enabled"]) else "Turn off",
                          lambda: (store.style_note_set_flag(nid, "enabled", not int(r["enabled"])), refresh()))
            kit.menu_item("Delete", lambda: _delete_note(ctx, nid, refresh), danger=True)


def _delete_note(ctx: Ctx, nid: int, refresh: Any) -> None:
    """Delete at once, with Undo: the note comes back exactly as it was."""
    kept = ctx.store.style_note_remove(nid)
    if kept is None:
        return
    client = ui.context.client  # before the refresh removes the row this came from
    refresh()

    def undo() -> None:
        ctx.store.style_note_put_back(kept)
        refresh()

    kit.undo_note(client, "Note deleted.", undo)


def _dialog_card() -> Any:
    return ui.card().classes("bb-card").style("width: min(520px, 94vw); padding: 18px")


def _edit_dialog(ctx: Ctx, nid: int, refresh: Any) -> None:
    store = ctx.store
    row = store.style_note(nid)
    if row is None:
        return
    with ui.dialog() as dialog, _dialog_card():
        ui.label("Change this note").classes("text-subtitle1 text-weight-bold")
        form = kit.Form(f"noteedit{nid}")
        form.text("text", "Note", "One line, up to 140 characters. No web addresses, email addresses or numbers.",
                  value=str(row["text"]))
        res = kit.result(id=f"noteedit{nid}-result")

        async def save() -> None:
            text = dnotes.clean_note(str((await form.values()).get("text") or ""))
            if text is None:
                kit.say(res, "Not saved: use one line of at most 140 characters, with no web address, "
                             "email address or long number.", False)
                return
            store.style_note_set_text(nid, text)
            dialog.close()
            dialog.delete()
            refresh()

        with ui.row().classes("justify-end w-full q-gutter-sm"):
            ui.button("Cancel", on_click=lambda: (dialog.close(), dialog.delete())).props("flat no-caps")
            ui.button("Save", on_click=save).props("no-caps color=primary")
    dialog.open()


def _add_note_dialog(ctx: Ctx, refresh: Any) -> None:
    store = ctx.store
    with ui.dialog() as dialog, _dialog_card():
        ui.label("Add a note").classes("text-subtitle1 text-weight-bold")
        form = kit.Form("noteadd")
        form.text("text", "Note", "For example: Keep it short and friendly.", value="")
        form.text("who", "Only for this address (optional)", "Leave empty to use it in every draft.", value="")
        res = kit.result(id="noteadd-result")

        async def save() -> None:
            vals = await form.values()
            text = dnotes.clean_note(str(vals.get("text") or ""))
            who = str(vals.get("who") or "").strip().lower()
            if text is None:
                kit.say(res, "Not saved: use one line of at most 140 characters, with no web address, "
                             "email address or long number.", False)
                return
            if who and ("@" not in who or " " in who):
                kit.say(res, "Not saved: that is not an email address.", False)
                return
            store.style_note_insert(scope="recipient" if who else "global", scope_key=who, rule="", sig="",
                                    text=text, source="user", evidence=0, pair_ids=[])
            dialog.close()
            dialog.delete()
            refresh()

        with ui.row().classes("justify-end w-full q-gutter-sm"):
            ui.button("Cancel", on_click=lambda: (dialog.close(), dialog.delete())).props("flat no-caps")
            ui.button("Add note", on_click=save).props("no-caps color=primary")
    dialog.open()


def _edits_dialog(ctx: Ctx, pair_ids: list[int], refresh: Any) -> None:
    """What changed in the edits behind a note (sentences only; never a whole mail)."""
    store = ctx.store
    with ui.dialog() as dialog, _dialog_card():
        ui.label("The edits behind this note").classes("text-subtitle1 text-weight-bold")
        ui.label("Only what you changed is shown. Turn an edit off to stop learning from it.").style(
            "font-size: 12.5px")
        for pid in pair_ids[-6:]:
            pair = store.learning_pair(pid)
            if pair is None:
                continue
            try:
                f = json.loads(pair["diff_json"] or "{}")
            except ValueError:
                f = {}
            with ui.element("div").classes("ui-setting").style("display:block"):
                ui.label(f"Reply to {pair['recipient']}, {ago(pair['sent_at'])}").style("font-weight: 600")
                lines = []
                go, gs = f.get("greeting") or [None, None]
                if go != gs:
                    lines.append(f"Greeting: {go or '(none)'} -> {gs or '(none)'}")
                so, ss = f.get("signoff") or [None, None]
                if so != ss:
                    lines.append(f"Sign-off: {so or '(none)'} -> {ss or '(none)'}")
                lines += [f"Removed: {x}" for x in (f.get("cut") or [])[:3]]
                lines += [f"Added: {x}" for x in (f.get("added") or [])[:3]]
                for line in lines or ["Wording changed."]:
                    ui.label(line).style("font-size: 12.5px")

                def off(_e: Any = None, pid: int = pid, who: dict = pair) -> None:
                    store.learning_exclude_pair(pid, True)
                    doffers.refresh_after_change(store, who)
                    dialog.close()
                    dialog.delete()
                    refresh()

                ui.button("Do not learn from this edit", on_click=off).props("outline no-caps size=sm")
        with ui.row().classes("justify-end w-full"):
            ui.button("Close", on_click=lambda: (dialog.close(), dialog.delete())).props("flat no-caps")
    dialog.open()
