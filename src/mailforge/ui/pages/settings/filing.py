"""Where receipts and payments go on the mail server: a part of Settings > Inbox."""

from __future__ import annotations

from datetime import datetime, timezone

from ... import settings_kit as kit
from ._ctx import Ctx


def render(ctx: Ctx) -> None:
    settings, store = ctx.settings, ctx.store
    tg = getattr(settings, "tagging", None)
    with kit.section("Filing and taxes", "Filing moves mail on the server, and only when the rules are sure. "
                               "Only mail that arrives after you turn it on is filed.", id="filing-folders"):
        if tg is None:
            kit.empty("Not available")
            return

        def set_auto(v: bool) -> None:
            was = bool(tg.auto_file)
            kit.persist(settings, lambda: setattr(tg, "auto_file", bool(v)),
                        lambda: setattr(tg, "auto_file", was))
            if v and not was:
                store.set_triage_meta("auto_file_since", datetime.now(timezone.utc).isoformat())

        def folder(attr: str, default: str):
            def _set(v: str) -> None:
                old = getattr(tg, attr)
                kit.persist(settings, lambda: setattr(tg, attr, (v or "").strip() or default),
                            lambda: setattr(tg, attr, old))
            return _set

        with kit.card():
            kit.switch_row("File receipts and payments automatically",
                           "Into the folders below, on the mail server.", id="filing-auto",
                           value=bool(tg.auto_file), on_change=set_auto)
            kit.text_row("Receipts folder", "Its name on the mail server.", id="filing-receipts", value=tg.receipts_folder,
                         on_save=folder("receipts_folder", "Receipts"))
            kit.text_row("Payments folder", "Its name on the mail server.", id="filing-payments", value=tg.payments_folder,
                         on_save=folder("payments_folder", "Payments"))
            with kit.row("Taxes", "Receipts and payments by year, with a file to hand on.", id="filing-taxes"):
                kit.link_button("Open taxes", "/taxes")
