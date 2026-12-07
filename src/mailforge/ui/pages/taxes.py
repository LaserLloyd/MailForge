"""Taxes: one year's Receipts, Payments, Tax and Statement mail (and bills
still to pay), grouped by month or vendor, with totals per currency and
local exports. Amounts are read from the mail text and are not verified."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from nicegui import ui

from ...triage import taxes as T
from ...triage.tags import TAGS
from .. import freshness
from .. import triage_view as TV


def render(store: Any, *, year: int | None = None, group: str = "month") -> None:
    try:
        years = T.years(store)
    except Exception:  # noqa: BLE001
        years = []
    this_year = datetime.now().year
    if not years:
        years = [this_year]
    year = int(year) if year else (this_year if this_year in years else years[0])
    if year not in years:
        years = sorted({*years, year}, reverse=True)
    group = "vendor" if group == "vendor" else "month"
    data = T.tax_year(store, year)

    def _url(**c: Any) -> str:
        cur = {"year": year, "group": group, **c}
        return "/taxes?" + urlencode(cur)

    with ui.row().classes("w-full items-center bb-toolbar").style("gap: 10px; flex-wrap: wrap"):
        ui.select({y: str(y) for y in years}, value=year, label="Year",
                  on_change=lambda e: ui.navigate.to(_url(year=e.value))).props(
            "dense outlined").classes("w-32")
        ui.toggle({"month": "By month", "vendor": "By vendor"}, value=group,
                  on_change=lambda e: ui.navigate.to(_url(group=e.value))).props("dense no-caps")
        ui.space()
        # Exports read the store when clicked, not the page: mail deleted or
        # re-tagged since the page was drawn must not end up in the file.
        ui.button("Export CSV", icon="download", on_click=lambda: ui.download(
            T.to_csv(T.tax_year(store, year)).encode("utf-8"), f"mailforge-taxes-{year}.csv",
            "text/csv")).props("unelevated no-caps color=primary")
        ui.button("Export zip (CSV + mails + PDFs)", icon="folder_zip", on_click=lambda: ui.download(
            T.to_zip(store, T.tax_year(store, year)), f"mailforge-taxes-{year}.zip",
            "application/zip")).props("outline no-caps")

    def _digest() -> list[tuple[Any, ...]]:
        return [(r.id, r.tag, r.amount, r.vendor) for r in T.tax_year(store, year).rows]

    # A mail opened from here and deleted or re-tagged in another tab or window:
    # coming back redraws the year (nothing on this page is typed into).
    freshness.watch(_digest, ui.navigate.reload)

    with ui.card().classes("w-full bb-card").style("padding: 12px 14px; gap: 6px"):
        counts: dict[str, int] = {}
        for r in data.rows:
            counts[r.tag] = counts.get(r.tag, 0) + 1
        with ui.row().classes("items-center").style("gap: 6px; flex-wrap: wrap"):
            for key in T.TAX_VIEW_TAGS:
                ui.html(f'<span class="{TV.tag_chip_class(key)}">{TAGS[key].label} '
                        f'{counts.get(key, 0)}</span>')
        if data.totals:
            totals = " · ".join(f"{cur} {amt:,.2f}" for cur, amt in sorted(data.totals.items()))
            ui.label(f"Receipts and payments with an amount: {totals}").style(
                "font-weight: 800; font-size: 15px")
        else:
            ui.label("No amounts found for this year yet.").style("color: var(--text-secondary)")
        ui.label(
            T.UNVERIFIED_NOTE + " Totals add Receipt and Payment mail only (a statement or "
            "tax form repeats money already counted; a bill To pay is not paid yet). Mail you "
            "deleted is left out. Fix a wrong tag in the message itself."
        ).classes("mf-legend")

    groups = data.by_month if group == "month" else data.by_vendor
    if not data.rows:
        with ui.column().classes("w-full items-center q-pa-xl mf-empty"):
            ui.icon("receipt_long", size="38px").style("color: var(--text-tertiary)")
            ui.label(f"No receipts, payments or tax mail found for {year}. Mail gets these tags "
                     "as it arrives; tag one by hand from the message if it was missed.")
        return
    keys = sorted(groups, reverse=(group == "month")) if group == "month" else sorted(
        groups, key=lambda k: (-len(groups[k]), k.lower()))
    for key in keys:
        rows = groups[key]
        sub: dict[str, float] = {}
        for r in rows:
            if r.tag in T.COUNTED_TAGS and r.amount_value is not None and r.currency:
                sub[r.currency] = sub.get(r.currency, 0.0) + r.amount_value
        title = _month_title(key) if group == "month" else key
        caption = f"{len(rows)} mail" + (
            " · " + " · ".join(f"{c} {v:,.2f}" for c, v in sorted(sub.items())) if sub else "")
        with ui.expansion(f"{title} — {caption}", value=group == "month" and key == keys[0]).classes(
                "w-full bb-card").style("padding: 0 6px"):
            for r in rows:
                with ui.row().classes("w-full items-center no-wrap bb-row").style(
                        "gap: 8px; padding: 7px 10px").on(
                        "click", lambda mid=r.id: ui.navigate.to(f"/mail?message_id={mid}&filter=all")):
                    ui.label(r.date).style("font-size: 12px; color: var(--text-tertiary); "
                                           "flex-shrink: 0; width: 84px")
                    ui.html(f'<span class="{TV.tag_chip_class(r.tag)}">{TAGS[r.tag].label}</span>')
                    with ui.column().classes("col").style("gap: 0; min-width: 0"):
                        ui.label(r.vendor or "(unknown)").classes("bb-clip-1").style(
                            "font-weight: 700; font-size: 13px")
                        ui.label(r.subject).classes("bb-clip-1").style(
                            "font-size: 12px; color: var(--text-secondary)")
                    if r.has_attachments:
                        ui.icon("attach_file", size="15px").style("color: var(--text-tertiary)")
                    ui.label(r.amount or "—").style(
                        "font-weight: 700; font-size: 13px; flex-shrink: 0; text-align: right")


def _month_title(key: str) -> str:
    try:
        return datetime.strptime(key + "-01", "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return key
