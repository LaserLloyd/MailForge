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
from .. import freshness, theme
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

    with ui.element("div").classes("mf-bar"):
        ui.select({y: str(y) for y in years}, value=year, label="Year",
                  on_change=lambda e: ui.navigate.to(_url(year=e.value))).props(
            "dense outlined").classes("w-28")
        TV.tab_row("Group", [("month", "By month"), ("vendor", "By vendor")], group, lambda g: _url(group=g))
        # Exports read the store when clicked, not the page: mail deleted or
        # re-tagged since the page was drawn must not end up in the file.
        with ui.element("div").classes("mf-bar__end"):
            ui.button("Export CSV", icon="download", on_click=lambda: ui.download(
                T.to_csv(T.tax_year(store, year)).encode("utf-8"), f"mailforge-taxes-{year}.csv",
                "text/csv")).props("outline no-caps")
            ui.button("Export zip", icon="folder_zip", on_click=lambda: ui.download(
                T.to_zip(store, T.tax_year(store, year)), f"mailforge-taxes-{year}.zip",
                "application/zip")).props("outline no-caps").tooltip("The CSV, the mails and their PDFs")

    def _digest() -> list[tuple[Any, ...]]:
        return [(r.id, r.tag, r.amount, r.vendor) for r in T.tax_year(store, year).rows]

    # A mail opened from here and deleted or re-tagged in another tab or window:
    # coming back redraws the year (nothing on this page is typed into).
    freshness.watch(_digest, ui.navigate.reload)

    with ui.card().classes("w-full bb-card").style("padding: 16px; gap: 6px"):
        counts: dict[str, int] = {}
        for r in data.rows:
            counts[r.tag] = counts.get(r.tag, 0) + 1
        if data.totals:
            ui.label("Receipts and payments with an amount").classes("mf-note")
            ui.label(" · ".join(f"{cur} {amt:,.2f}" for cur, amt in sorted(data.totals.items()))).classes("mf-total")
        else:
            ui.label("No amounts found for this year yet.").classes("mf-note")
        with ui.row().classes("items-center").style("gap: 6px; margin: 2px 0"):
            for key in T.TAX_VIEW_TAGS:
                ui.html(f'<span class="{TV.tag_chip_class(key)}">{TAGS[key].label} '
                        f'{counts.get(key, 0)}</span>')
        theme.note(
            T.UNVERIFIED_NOTE + " Totals add Receipt and Payment mail only (a statement or "
            "tax form repeats money already counted; a bill To pay is not paid yet). Mail you "
            "deleted is left out. Fix a wrong tag in the message itself.")

    groups = data.by_month if group == "month" else data.by_vendor
    if not data.rows:
        theme.empty("receipt_long", f"No receipts, payments or tax mail for {year}",
                    "Mail gets these tags as it arrives. Tag one by hand from the message if it was missed.")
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
        caption = f"{len(rows)} mail{'s' if len(rows) != 1 else ''}" + (
            " · " + " · ".join(f"{c} {v:,.2f}" for c, v in sorted(sub.items())) if sub else "")
        with ui.expansion(f"{title}: {caption}", value=group == "month" and key == keys[0]).classes(
                "w-full bb-card mf-fold-list"):
            with ui.element("div").classes("mf-list"):
                for r in rows:
                    _row(r)


def _row(r: Any) -> None:
    with ui.row().classes("w-full items-center no-wrap bb-row").style("gap: 12px").on(
            "click", lambda mid=r.id: ui.navigate.to(f"/mail?message_id={mid}&filter=all")):
        with ui.column().classes("col").style("gap: 2px; min-width: 0"):
            ui.label(r.vendor or "(unknown)").classes("bb-clip-1").style("font-weight: 650; font-size: 14px")
            with ui.row().classes("w-full items-center no-wrap").style("gap: 8px"):
                ui.label(_day(r.date)).classes("mf-time").props(f"title={r.date[:10]}")
                ui.label(r.subject).classes("bb-clip-1").style("font-size: 13px; color: var(--text-secondary)")
        if r.has_attachments:
            ui.icon("attach_file", size="16px").style("color: var(--text-tertiary)")
        ui.html(f'<span class="{TV.tag_chip_class(r.tag)}">{TAGS[r.tag].label}</span>')
        ui.label(r.amount or "\u2013").classes("mf-money").style("min-width: 76px")


def _day(date: str) -> str:
    try:
        return datetime.strptime(date[:10], "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return date


def _month_title(key: str) -> str:
    try:
        return datetime.strptime(key + "-01", "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return key
