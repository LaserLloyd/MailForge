"""Builders for the settings pages.

Every settings pane is made of these and nothing else, so a switch, a row, a card and a
button look and behave the same everywhere. The looks come from the vendored theme's own
settings page (``ui-components.css``: ``.ui-settings-page``, ``.ui-setting``, ``.ui-savebar``);
``static/mf-settings.css`` (scoped to ``#mf-settings``) adds only what that lacks. This module
produces the same markup as the theme's sample page and does the behaviour in Python, because
the theme's own script would fight the page updates NiceGUI makes.

How a value is saved (rule 6 of the standard):

* a row saves by itself: a switch or select on change, a text field on Enter or leaving it.
  The edit is applied to the live settings, written to the config file, and rolled back if
  either step fails (:func:`persist`). A refused switch or select goes back to what is stored;
  a refused text keeps what was typed, with the reason under the field and a button that puts
  the stored value back;
* values that only work together (one mail server) save as one group (:class:`SaveGroup`),
  with Test connection beside the fields;
* a form card (add a mailbox, the AI backend) reads its fields when it is saved
  (:class:`Form`), so half-typed text is never saved;
* both are saved by the one bar of the pane (:class:`SaveBar`), which shows only while
  something is not saved;
* a secret never comes back to the page: the field is always empty and says
  "Saved. Type a new one to replace it." when one is stored (``Form.text(stored_secret=...)``).
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from nicegui import ui

log = logging.getLogger(__name__)

SAVED_WORDS = "Saved."
SECRET_STORED = "Saved. Type a new one to replace it."
SECRET_EMPTY = "Paste it here"

_PILL = {"ok": "success", "warn": "warning", "bad": "danger", "idle": "idle", "info": "info"}
_STATE = {True: "saved", False: "error"}


class SaveError(Exception):
    """An edit that could not be saved; the message is the reason shown beside the row."""


def reason_of(exc: BaseException) -> str:
    """A short, plain reason for a failed save (never a traceback)."""
    text = " ".join(str(exc).split())
    return (text or exc.__class__.__name__)[:200]


def persist(settings: Any, apply: Callable[[], None], revert: Callable[[], None]) -> None:
    """Apply an edit to the live settings and write it to the config file.

    On any failure the in-memory change is undone and :class:`SaveError` carries the reason,
    so what the page shows is always what is stored.
    """
    try:
        apply()
        check = getattr(settings, "assert_invariants", None)
        if callable(check):
            check()
        settings.save()
    except Exception as exc:  # noqa: BLE001 - reported to the person, state rolled back
        try:
            revert()
        except Exception:  # noqa: BLE001
            log.exception("could not roll back a failed settings edit")
        log.warning("settings save refused: %s", reason_of(exc))
        raise SaveError(reason_of(exc)) from exc


def csv_text(values: Any) -> str:
    if not values:
        return ""
    return ", ".join(sorted(str(v) for v in values))


def parse_csv(text: str) -> list[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


# --------------------------------------------------------------------------- helpers
def _props(el: Any, **props: Any) -> Any:
    for key, value in props.items():
        if value is None or value is False:
            el._props.pop(key.replace("_", "-"), None)
        else:
            el._props[key.replace("_", "-")] = True if value is True else value
    el.update()
    return el


props = _props


def _tag(text: str, tag: str, *classes: str, **props: Any) -> ui.label:
    el = ui.label(text)
    el.tag = tag
    if classes:
        el.classes(" ".join(classes))
    return _props(el, **props)


def tag(text: str, name: str, *classes: str, **attrs: Any) -> Any:
    """A text element with a chosen HTML tag (a list item, a paragraph) and attributes."""
    return _tag(text, name, *classes, **attrs)


def set_dom(control_id: str, prop: str, value: Any) -> None:
    """Set a DOM property of a control by id (used to undo a refused edit and to clear secrets)."""
    ui.run_javascript(
        f"(function(){{var e=document.getElementById({json.dumps(control_id)});"
        f"if(e)e[{json.dumps(prop)}]={json.dumps(value)};}})()"
    )


@dataclass
class RowParts:
    row: Any
    control: Any
    result: Any


# --------------------------------------------------------------------------- structure
@contextmanager
def section(title: str, hint: str = "", *, id: str | None = None) -> Iterator[Any]:
    """A titled group: a title, a hint of at most two sentences, one body."""
    sec = ui.element("section").classes("dev-group ui-settings-group")
    if id:
        _props(sec, id=id, aria_labelledby=f"{id}-h" if title else None)
    with sec:
        if title:
            _tag(title, "h3", "dev-group-title", "ui-settings-group__title", id=f"{id}-h" if id else None)
        if hint:
            _tag(hint, "p", "dev-group-hint", "ui-settings-group__desc")
        yield sec


@contextmanager
def card() -> Iterator[Any]:
    """A card of rows."""
    with ui.element("div").classes("ui-settings") as c:
        yield c


def intro(text: str) -> Any:
    """The one intro sentence of a pane."""
    return _tag(text, "p", "set-intro", "ui-settings-pane__desc")


def pill(state: str, text: str) -> Any:
    kind = _PILL.get(state)
    return _tag(text, "span", "ui-badge", *([f"ui-badge--{kind}"] if kind else []), data_state=state)


def band(state: str, text: str, *, id: str | None = None, hidden: bool = False) -> Any:
    """The pane's status band (at most one)."""
    el = ui.element("div").classes("set-band")
    _props(el, data_state=state, role="status", id=id)
    with el:
        _tag(text, "span", "set-band-text")
    if hidden:
        el.set_visibility(False)
    return el


def empty(title: str, text: str = "", action: Any = None) -> Any:
    with ui.element("div").classes("ui-empty") as e:
        _tag(title, "p", "ui-empty__title")
        if text:
            _tag(text, "p", "ui-empty__desc")
        if action is not None:
            with ui.element("div").classes("ui-empty__actions"):
                action()
    return e


@contextmanager
def more(kind: str, title: str, names: str = "", *, open: bool = False, id: str | None = None) -> Iterator[Any]:
    """Rows that are rarely needed, folded away. ``names`` says what is inside, so nobody has to
    open it to find out. ``kind``: "adv" (rarely changed) or "sub" (a named part of the page)."""
    d = ui.element("details").classes("ui-details ui-settings-more")
    _props(d, id=id, open=open, data_kind=kind)
    with d:
        with ui.element("summary"):
            _tag(title, "span")
            if names:
                _tag(names, "span", "ui-settings-more__names")
        with ui.element("div").classes("mf-more-body") as body:
            yield body


# --------------------------------------------------------------------------- rows
@contextmanager
def row(
    label: str,
    hint: str = "",
    *,
    id: str,
    badges: tuple[tuple[str, str], ...] = (),
    block: bool = False,
) -> Iterator[RowParts]:
    """One setting row: label (a real <label for>), hint, badges, then the control at the end.

    ``id`` is the row's anchor (the settings search jumps to it); the control inside gets
    ``<id>-c`` so the label is tied to it.
    What happened to the last change is said beside the control (``result``).
    """
    r = ui.element("div").classes("ui-setting")
    _props(r, id=id, data_kind="block" if block else None)
    with r:
        with ui.element("div").classes("ui-setting__text"):
            with ui.element("div").classes("ui-setting__label"):
                _tag(label, "label", **{"for": f"{id}-c"})
                for state, text in badges:
                    pill(state, text)
            if hint:
                _tag(hint, "p", "ui-setting__desc", id=f"{id}-desc")
        with ui.element("div").classes("ui-setting__control") as ctl:
            res = result(id=f"{id}-result").classes("ui-setting__status")
            yield RowParts(r, ctl, res)


def fact(label: str, value: str, *, id: str, hint: str = "") -> Any:
    """Something to know, not something to set: a name and its value on one quiet line."""
    with ui.element("div").classes("mf-fact") as f:
        _props(f, id=id)
        _tag(label, "span", "mf-fact__name")
        _tag(value, "span", "mf-fact__value")
        if hint:
            _tag(hint, "p", "mf-fact__hint")
    return f


@contextmanager
def facts() -> Iterator[Any]:
    """A plain list of facts (no card, no controls), so nobody tries to change them."""
    with ui.element("div").classes("mf-facts") as f:
        yield f


def command(text: str, *, id: str) -> Any:
    """A command to run in a terminal, with a button that copies it."""
    with ui.element("div").classes("mf-command") as c:
        _tag(text, "code", id=id)
        res = result(id=f"{id}-result")

        def copy() -> None:
            ui.run_javascript(f"navigator.clipboard && navigator.clipboard.writeText({json.dumps(text)})")
            say(res, "Copied", True, clear_after=2.5)

        b = button("Copy", "ghost", on_click=copy)
        _props(b, aria_label=f"Copy the command {text}")
    return c


def result(*, id: str | None = None) -> Any:
    """Result line: ``say(text, ok)`` sets the words and the good/bad state."""
    el = _tag("", "span", "set-result", role="status", aria_live="polite", id=id)
    return el


def say(res: Any, text: str, ok: bool | None = None, *, clear_after: float | None = None) -> None:
    res.set_text(text)
    if ok is None:
        res._props.pop("data-state", None)
    else:
        res._props["data-state"] = _STATE[bool(ok)]
    res.update()
    if clear_after and text:
        # only what this call said: a later message is not wiped by an earlier timer
        ui.timer(clear_after, lambda: say(res, "") if res.text == text else None, once=True)


# --------------------------------------------------------------------------- controls
def _field(tag: str, control_id: str, *, type_: str | None = None, value: Any = None,
           placeholder: str | None = None, label: str = "", classes: str = "ui-input",
           **extra: Any) -> Any:
    el = ui.element(tag).classes(classes)
    _props(el, id=control_id, type=type_, placeholder=placeholder, aria_label=label or None, **extra)
    # The starting value goes into ``defaultValue``, never ``value``: the browser side re-applies a
    # bound ``value`` on every page update (a "Saved" elsewhere, a live count), which would wipe
    # what a person is typing. A default only shows until the field is touched.
    if value is not None and value != "":
        el._props["defaultValue"] = value
        el.update()
    return el


def _prefill(control_id: str, value: Any) -> None:
    """Put a starting value into a form field ONCE, after it is drawn.

    A value kept in the element's props is re-applied by the browser on every later update
    of the page (a Test result, a flash), which would wipe what a person had typed since.
    So form fields start empty in the props and get their starting value here, one time.
    """
    if value is None or value == "":
        return
    js = (f"(function(){{var e=document.getElementById({json.dumps(control_id)});"
          f"if(e&&(e.tagName!=='INPUT'||e.value===''))e.value={json.dumps(value)};}})()")
    ui.timer(0.05, lambda: ui.run_javascript(js), once=True)


def switch(control_id: str, *, label: str, value: bool, disabled: bool = False,
           described_by: str | None = None) -> Any:
    el = ui.element("input").classes("ui-switch")
    _props(el, id=control_id, type="checkbox", role="switch", aria_label=label,
           aria_describedby=described_by, disabled=disabled)
    el._props["checked"] = bool(value)
    el.update()
    return el


def _on_commit(el: Any, handler: Callable[[dict], None]) -> None:
    el.on(
        "change", lambda e: handler(e.args),
        js_handler="(e) => emit({value: e.target.value, checked: e.target.checked})",
    )


def _run_save(res: Any, control_id: str, prop: str, old: Any, do: Callable[[], None],
              after_ok: Callable[[], None] | None = None) -> bool:
    """Run one save of a switch, tick or menu; say 'Saved.' or put the control back with the reason."""
    try:
        do()
    except SaveError as err:
        why = str(err)
    except Exception as exc:  # noqa: BLE001
        log.exception("row save failed")
        why = reason_of(exc)
    else:
        say(res, SAVED_WORDS, True, clear_after=3.0)
        if after_ok:
            after_ok()
        return True
    set_dom(control_id, prop, old)
    say(res, f"Not saved: {why}", False)
    return False


class _Typed:
    """A field that saves when you leave it. A refused text stays in the field, marked, with the
    reason and what to do under it; a button puts the stored value back."""

    def __init__(self, parts: RowParts, el: Any, control_id: str, stored: str) -> None:
        self.res, self.el, self.cid, self.stored = parts.result, el, control_id, stored
        with parts.control:
            self.back = button("Put back the saved value", "ghost", on_click=self.put_back, id=f"{control_id}-back")
        self.back.classes("ui-btn--sm mf-putback")
        self.back.set_visibility(False)

    def _mark(self, bad: bool) -> None:
        _props(self.el, aria_invalid="true" if bad else None)
        self.back.set_visibility(bad)

    def refuse(self, why: str) -> None:
        self._mark(True)
        why = why.strip().rstrip(".")
        say(self.res, f"Not saved: {why}. Change it, or put back the saved value.", False)

    def put_back(self, _e: Any = None) -> None:
        set_dom(self.cid, "value", self.stored)
        self._mark(False)
        say(self.res, "")

    def commit(self, new: str, do: Callable[[], None], after_ok: Callable[[], None] | None = None) -> bool:
        if new == self.stored:  # back to what is stored: nothing to save, and nothing is wrong any more
            self._mark(False)
            if self.res._props.get("data-state") == "error":
                say(self.res, "")
            return False
        try:
            do()
        except SaveError as err:
            self.refuse(str(err))
            return False
        except Exception as exc:  # noqa: BLE001
            log.exception("row save failed")
            self.refuse(reason_of(exc))
            return False
        self.stored = new
        self._mark(False)
        say(self.res, SAVED_WORDS, True, clear_after=3.0)
        if after_ok:
            after_ok()
        return True


def switch_row(label: str, hint: str, *, id: str, value: bool, on_change: Callable[[bool], None], badges: tuple = (), disabled: bool = False) -> RowParts:
    """A switch row: applies at once. ``on_change(new)`` raises SaveError to refuse.
    A locked row (``disabled``) stays visible; say why with a badge."""
    state = {"v": bool(value)}
    with row(label, hint, id=id, badges=badges) as p:
        sw = switch(f"{id}-c", label=label, value=value, disabled=disabled,
                    described_by=f"{id}-desc" if hint else None)

        def commit(args: dict) -> None:
            new = bool(args.get("checked"))
            old = state["v"]
            if _run_save(p.result, f"{id}-c", "checked", old, lambda: on_change(new)):
                state["v"] = new

        _on_commit(sw, commit)
    return p


def text_row(label: str, hint: str, *, id: str, value: str, on_save: Callable[[str], None], placeholder: str | None = None,
             type_: str = "text", badges: tuple = ()) -> RowParts:
    """A text field row: saves on Enter or when you leave the field."""
    with row(label, hint, id=id, badges=badges) as p:
        el = _field("input", f"{id}-c", type_=type_, value=value or "", placeholder=placeholder,
                    label=label, autocomplete="off", aria_describedby=f"{id}-desc {id}-result" if hint else f"{id}-result")
        typed = _Typed(p, el, f"{id}-c", value or "")

        def commit(args: dict) -> None:
            new = str(args.get("value") or "")
            typed.commit(new, lambda: on_save(new))

        _on_commit(el, commit)
    return p


def whole_number(text: Any, minimum: int, maximum: int) -> int:
    """The number typed, or a ValueError that says what to enter instead."""
    try:
        new = int(str(text if text is not None else "").strip())
    except ValueError:
        raise ValueError("enter a whole number") from None
    if new < minimum or new > maximum:
        raise ValueError(f"use a number from {minimum} to {maximum}")
    return new


def number_row(label: str, hint: str, *, id: str, value: int, minimum: int, maximum: int,
               on_save: Callable[[int], None]) -> RowParts:
    with row(label, hint, id=id) as p:
        el = _field("input", f"{id}-c", type_="number", value=int(value), label=label, classes="ui-input mf-num",
                    min=minimum, max=maximum, step=1, inputmode="numeric",
                    aria_describedby=f"{id}-desc {id}-result" if hint else f"{id}-result")
        typed = _Typed(p, el, f"{id}-c", str(int(value)))

        def commit(args: dict) -> None:
            text = str(args.get("value") or "").strip()
            try:
                new = whole_number(text, minimum, maximum)
            except ValueError as exc:
                typed.refuse(str(exc))
                return
            typed.commit(str(new), lambda: on_save(new))

        _on_commit(el, commit)
    return p


def textarea_row(label: str, hint: str, *, id: str, value: str, on_save: Callable[[str], None],
                 rows: int = 3) -> RowParts:
    with row(label, hint, id=id, block=True) as p:
        el = _field("textarea", f"{id}-c", value=value or "", label=label, classes="ui-textarea",
                    rows=rows, aria_describedby=f"{id}-desc {id}-result" if hint else f"{id}-result")
        typed = _Typed(p, el, f"{id}-c", value or "")

        def commit(args: dict) -> None:
            new = str(args.get("value") or "")
            typed.commit(new, lambda: on_save(new))

        _on_commit(el, commit)
    return p


def select_row(label: str, hint: str, *, id: str, options: dict[str, str], value: str,
               on_save: Callable[[str], None]) -> RowParts:
    state = {"v": value}
    with row(label, hint, id=id) as p:
        sel = _field("select", f"{id}-c", label=label, classes="ui-select",
                     aria_describedby=f"{id}-desc" if hint else None)
        with sel:
            for key, text in options.items():
                _tag(text, "option", value=key, selected=(key == value))

        def commit(args: dict) -> None:
            new = str(args.get("value") or "")
            old = state["v"]
            if new == old:
                return
            if _run_save(p.result, f"{id}-c", "value", old, lambda: on_save(new)):
                state["v"] = new

        _on_commit(sel, commit)
    return p


def choices(name: str, legend: str, options: list[tuple[str, str, str]], value: str,
            on_change: Callable[[str], None] | None = None) -> Any:
    """Radio options (two to five, each with a sentence): ``(value, label, hint)``."""
    grp = ui.element("div").classes("set-choices")
    _props(grp, role="radiogroup", aria_label=legend)
    with grp:
        for val, text, hint in options:
            with ui.element("label").classes("ui-check"):
                r = ui.element("input").classes("ui-radio")
                _props(r, type="radio", name=name, value=val)
                r._props["checked"] = (val == value)
                r.update()
                if on_change is not None:
                    r.on("change", lambda e, v=val: on_change(v),
                         js_handler="(e) => e.target.checked && emit({})")
                _tag(text, "span")
                if hint:
                    _tag(hint, "small", "ui-check__hint")
    return grp


def checks(name: str, legend: str, options: dict[str, str], selected: set[str],
           on_change: Callable[[list[str]], None] | None = None) -> Any:
    """A checkbox list; every tick calls ``on_change(all ticked values)`` (none: a form field
    read later by :class:`Form`)."""
    chosen = set(selected)
    grp = ui.element("div").classes("set-checks")
    _props(grp, role="group", aria_label=legend)
    with grp:
        for key, text in options.items():
            with ui.element("label").classes("ui-check"):
                box = ui.element("input").classes("ui-checkbox")
                _props(box, type="checkbox", name=name, value=key, id=f"{name}-{key}")
                box._props["checked"] = key in chosen
                box.update()

                def commit(args: dict, k: str = key) -> None:
                    (chosen.add if args.get("checked") else chosen.discard)(k)
                    if on_change is not None:
                        on_change([x for x in options if x in chosen])

                if on_change is not None:
                    _on_commit(box, commit)
                _tag(text, "span")
    return grp


@dataclass
class GridRow:
    """One row of a tick grid: what it lets an agent do, which columns are ticked."""

    key: str
    label: str
    hint: str = ""
    warn: str = ""            # shown while any column of the row is ticked
    ticked: set[str] | None = None
    locked: str = ""          # a reason: the row stays visible but cannot be ticked here


def tick_grid(name: str, legend: str, columns: list[tuple[str, str]],
              groups: list[tuple[str, list[GridRow]]],
              on_tick: Callable[[str, str, bool], None]) -> Any:
    """A permission grid: rows are things to allow, columns are places (mailboxes).

    Every tick saves by itself: ``on_tick(column key, row key, ticked)`` raises
    :class:`SaveError` to refuse, and the box goes back with the reason beside the row (rule 6).
    A row with a ``warn`` text shows it while any of its boxes is ticked. On a phone each row
    becomes a card whose boxes carry the column's name.
    """
    grid = ui.element("div").classes("ui-settings mf-grid")
    _props(grid, role="group", aria_label=legend, id=name, data_cols=len(columns))
    grid.style(f"--mf-cols: {len(columns)}")
    with grid:
        with ui.element("div").classes("mf-grid-head"):
            _tag("", "span")
            for _key, text in columns:
                _tag(text, "span", "mf-grid-col")
        for title, rows in groups:
            _tag(title, "h4", "mf-grid-group")
            for r in rows:
                ticked = {k for k in (r.ticked or set())}
                rid = f"{name}-{r.key}"
                line = ui.element("div").classes("ui-setting mf-grid-row")
                _props(line, id=rid)
                with line:
                    with ui.element("div").classes("ui-setting__text"):
                        with ui.element("div").classes("ui-setting__label"):
                            _tag(r.label, "span")
                            if r.locked:
                                pill("idle", r.locked)
                        if r.hint:
                            _tag(r.hint, "p", "ui-setting__desc")
                        warn = _tag(r.warn, "p", "mf-tick-warn", role="note", id=f"{rid}-warn") if r.warn else None
                        if warn is not None and not ticked:
                            warn.set_visibility(False)
                        res = result(id=f"{rid}-result")
                    for i, (ckey, ctext) in enumerate(columns):
                        cid = f"{rid}-c{i}"
                        cell = ui.element("label").classes("mf-grid-cell")
                        with cell:
                            box = ui.element("input").classes("ui-checkbox")
                            _props(box, type="checkbox", id=cid, name=name, value=f"{ckey}|{r.key}",
                                   aria_label=f"{r.label}: {ctext}", disabled=bool(r.locked))
                            box._props["checked"] = ckey in ticked
                            box.update()
                            _tag(ctext, "span", "mf-grid-cellname")

                            def commit(args: dict, ck: str = ckey, row: GridRow = r, bid: str = cid,
                                       rres: Any = res, rwarn: Any = warn, state: set[str] = ticked) -> None:
                                new = bool(args.get("checked"))
                                old = ck in state
                                if new == old:
                                    return

                                def after() -> None:
                                    (state.add if new else state.discard)(ck)
                                    if rwarn is not None:
                                        rwarn.set_visibility(bool(state))

                                _run_save(rres, bid, "checked", old, lambda: on_tick(ck, row.key, new), after)

                            if not r.locked:
                                _on_commit(box, commit)
    return grid


_BUTTON = {"primary": "btn-primary ui-btn ui-btn--primary", "danger": "btn-secondary danger ui-btn ui-btn--ghost ui-btn--danger",
           "ghost": "btn-secondary ui-btn ui-btn--ghost", "secondary": "btn-secondary ui-btn"}


def button(text: str, kind: str = "secondary", *, on_click: Callable[..., Any] | None = None,
           id: str | None = None, disabled: bool = False) -> Any:
    """primary (one per card), secondary, ghost (quiet), or danger (quiet and red, last in its row)."""
    b = _tag(text, "button", *_BUTTON.get(kind, _BUTTON["secondary"]).split(), type="button", id=id, disabled=disabled)
    if on_click is not None:
        b.on("click", on_click)
    return b


def close_button(label: str, js: str, *, id: str) -> Any:
    """The settings page's Close (the kit's finished markup): first in the page; ``js`` runs on a press."""
    b = ui.element("button").classes("ui-settings-page__close")
    _props(b, id=id, type="button", aria_label=label, title=label)
    b.on("click", js_handler=js)
    return b


def link_button(text: str, href: str, *, label: str | None = None, new_tab: bool = False) -> Any:
    """A link that opens another page, drawn as a button. ``label``: the full name when the
    word on it ("Open") is not enough by itself."""
    a = ui.link(text, href, new_tab=new_tab).classes("btn-secondary ui-btn")
    return _props(a, aria_label=label)


class AddPanel:
    """What :func:`add_panel` hands to its form. Calling it draws Cancel; ``close`` folds the
    panel away; while the pane's bar waits for this form, Cancel is not there (Discard is)."""

    def __init__(self, close: Callable[[], None] | None) -> None:
        self._close = close
        self.button: Any = None

    def __call__(self) -> None:
        if self._close is not None:
            self.button = button("Cancel", "ghost", on_click=self._close, id=self.cancel_id)

    cancel_id = ""

    def close(self) -> None:
        if self._close is not None:
            self._close()

    def waiting(self, on: bool) -> None:
        if self.button is not None:
            self.button.set_visibility(not on)


@contextmanager
def add_panel(text: str, *, id: str, focus: str, open: bool) -> Iterator[AddPanel]:
    """A form that is there when you ask for it: a button, and the form in its place once pressed.
    ``open`` shows the form at once (nothing exists yet, so adding is the next step)."""
    closed, panel = actions_box(), ui.element("div").classes("mf-addpanel")

    def show(on: bool) -> None:
        closed.set_visibility(not on)
        panel.set_visibility(on)
        if on:
            ui.run_javascript(f"setTimeout(function(){{var e=document.getElementById({json.dumps(focus)});"
                              "if(e){e.focus();e.scrollIntoView({block:'center'});}},60)")

    with closed:
        _props(button(text, "secondary", on_click=lambda: show(True), id=f"{id}-open"), data_jump_open=True)
    ctl = AddPanel(None if open else lambda: show(False))
    ctl.cancel_id = f"{id}-cancel"
    with panel:
        yield ctl
    closed.set_visibility(not open)
    panel.set_visibility(open)


@contextmanager
def menu_button(label: str) -> Iterator[Any]:
    """A More button and its menu, for the less used actions of a row."""
    b = ui.element("button").classes("btn-secondary ui-btn ui-btn--ghost ui-btn--icon")
    _props(b, type="button", aria_label=label, aria_haspopup="menu")
    with b:
        ui.icon("more_vert")
        with ui.menu().classes("mf-menu") as menu:
            yield menu


def menu_item(text: str, on_click: Callable[[], Any], *, danger: bool = False) -> Any:
    item = ui.menu_item(on_click=on_click).classes("mf-entry" + (" mf-entry--danger" if danger else ""))
    with item:
        ui.label(text)
    return item


def undo_note(client: Any, text: str, on_undo: Callable[[], Any], seconds: float = 12.0) -> None:
    """'Deleted. Undo' at the bottom of the page for a while. Drawn on the page itself, because the row it
    is about is gone (take ``client`` before removing it)."""
    with client.content:
        bar = ui.row().classes("mf-undo items-center")
        _props(bar, role="status")
        with bar:
            _tag(text, "span")

            def go() -> None:
                on_undo()
                bar.delete()

            ui.button("Undo", icon="undo", on_click=go).props("flat no-caps dense color=none data-act=undo")
            ui.timer(seconds, lambda: None if bar.is_deleted else bar.delete(), once=True)


def actions_box() -> Any:
    return ui.element("div").classes("set-actions")


@contextmanager
def actions() -> Iterator[Any]:
    with actions_box() as a:
        yield a


# --------------------------------------------------------------------------- forms
class Form:
    """The fields of one form card, read together when it is saved. ``on_change`` hears of every
    edit; ``initial`` is what each field held when drawn, ``now`` what it holds."""

    def __init__(self, prefix: str, *, on_change: Callable[[], None] | None = None) -> None:
        self.prefix = prefix
        self.on_change = on_change
        self.initial: dict[str, Any] = {}
        self.now: dict[str, Any] = {}
        self._fields: dict[str, tuple[str, str]] = {}  # key -> (dom id or radio name, kind)

    def _start(self, key: str, value: Any) -> None:
        self.initial[key] = self.now[key] = value

    def took(self, key: str, value: Any) -> None:
        if self.now.get(key) == value:
            return
        self.now[key] = value
        if self.on_change is not None:
            self.on_change()

    def _watch(self, el: Any, key: str, *, check: bool = False) -> None:
        js = "(e) => emit({value: e.target.value, checked: e.target.checked})"

        def heard(e: Any) -> None:
            a = e.args or {}
            self.took(key, bool(a.get("checked")) if check else str(a.get("value") or ""))

        if not check:
            el.on("input", heard, throttle=0.15, js_handler=js)
        el.on("change", heard, js_handler=js)

    def changed(self) -> list[str]:
        return [k for k in self.initial if self.now[k] != self.initial[k]]

    def set(self, key: str, value: str) -> None:
        """Put a value into a field from here, as if it was typed."""
        set_dom(self._fields[key][0], "value", value)
        self.took(key, value)

    def reset(self) -> None:
        """Every field back to what it held when drawn."""
        for key, (cid, kind) in self._fields.items():
            value = self.initial[key]
            if kind == "radio":
                ui.run_javascript(f"document.querySelectorAll('input[name=\"{cid}\"]').forEach("
                                  f"function(e){{e.checked=e.value==={json.dumps(value)};}})")
            elif kind == "checks":
                ui.run_javascript(f"document.querySelectorAll('input[name=\"{cid}\"]').forEach("
                                  f"function(e){{e.checked={json.dumps(value)}.indexOf(e.value)>=0;}})")
            else:
                set_dom(cid, "checked" if kind == "check" else "value", value)
            self.now[key] = value

    def text(self, key: str, label: str, hint: str = "", *, value: str = "", type_: str = "text",
             placeholder: str | None = None, number: bool = False, stored_secret: bool | None = None) -> RowParts:
        cid = f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            ph = placeholder
            if stored_secret is not None:
                ph = SECRET_STORED if stored_secret else SECRET_EMPTY
            el = _field("input", f"{cid}-c", type_=("number" if number else type_), value=None, placeholder=ph,
                        label=label, autocomplete="new-password" if type_ == "password" else "off",
                        aria_describedby=f"{cid}-desc" if hint else None)
            _prefill(f"{cid}-c", value)
            self._watch(el, key)
        self._start(key, value or "")
        self._fields[key] = (f"{cid}-c", "text")
        return p

    def select(self, key: str, label: str, hint: str, options: dict[str, str], value: str,
               on_change: Callable[[str], None] | None = None) -> RowParts:
        cid = f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            sel = _field("select", f"{cid}-c", label=label, classes="ui-select",
                         aria_describedby=f"{cid}-desc" if hint else None)
            with sel:
                for k, text in options.items():
                    _tag(text, "option", value=k)
            _prefill(f"{cid}-c", value)
            self._watch(sel, key)
            self._start(key, value)
            if on_change is not None:
                sel.on("change", lambda e: on_change(str(e.args.get("value") or "")),
                       js_handler="(e) => emit({value: e.target.value})")
        self._fields[key] = (f"{cid}-c", "text")
        return p

    def switch(self, key: str, label: str, hint: str, value: bool) -> RowParts:
        cid = f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            el = switch(f"{cid}-c", label=label, value=value, described_by=f"{cid}-desc" if hint else None)
            self._watch(el, key, check=True)
        self._start(key, bool(value))
        self._fields[key] = (f"{cid}-c", "check")
        return p

    def radios(self, key: str, legend: str, options: list[tuple[str, str, str]], value: str,
               on_change: Callable[[str], None] | None = None) -> Any:
        def picked(v: str) -> None:
            self.took(key, v)
            if on_change is not None:
                on_change(v)

        self._start(key, value)
        grp = choices(f"{self.prefix}-{key}", legend, options, value, picked)
        self._fields[key] = (f"{self.prefix}-{key}", "radio")
        return grp

    def checks(self, key: str, legend: str, options: dict[str, str], selected: set[str] | None = None) -> Any:
        """A list of tick boxes; ``values()`` gives the ticked option keys."""
        self._start(key, [k for k in options if k in (selected or ())])
        grp = checks(f"{self.prefix}-{key}", legend, options, set(selected or ()),
                     on_change=lambda ticked: self.took(key, ticked))
        self._fields[key] = (f"{self.prefix}-{key}", "checks")
        return grp

    async def values(self) -> dict[str, Any]:
        spec = {k: list(v) for k, v in self._fields.items()}
        js = (
            "(function(spec){var out={};for(var k in spec){var id=spec[k][0],kind=spec[k][1];"
            "if(kind==='radio'){var r=document.querySelector('input[name='+JSON.stringify(id)+']:checked');"
            "out[k]=r?r.value:'';}else if(kind==='checks'){out[k]=Array.prototype.map.call("
            "document.querySelectorAll('input[name='+JSON.stringify(id)+']:checked'),function(e){return e.value;});}else{var e=document.getElementById(id);"
            "out[k]=!e?'':(kind==='check'?e.checked:e.value);}}return out;})("
            + json.dumps(spec) + ")"
        )
        return await ui.run_javascript(js)

    def clear(self, key: str) -> None:
        set_dom(self._fields[key][0], "value", "")


# --------------------------------------------------------------------------- the save bar
class Part:
    """Something a :class:`SaveBar` saves. ``count()`` is how many changes wait (0: nothing)."""

    save_label = "Save"
    #: leaving the page with these changes asks first (the browser's own question)
    asks_on_leave = False

    def count(self) -> int:
        raise NotImplementedError

    def blocked(self) -> str:
        """Why Save is off for now, or ""."""
        return ""

    def message(self) -> str:
        """The bar's words, when "N changes not saved" is not the right thing to say."""
        return ""

    async def save(self) -> str | None:
        """Save; None when done, else the reason (what was typed stays)."""
        raise NotImplementedError

    def discard(self) -> str | None:
        """Put the saved values back; a reason when that could not be done."""
        raise NotImplementedError

    def on_draw(self, waiting: bool) -> None:
        """The bar shows (or not) because of this part."""


class SaveBar:
    """The one bar of a pane or an editor: there only while something differs from what is saved,
    at the top of what scrolls, with Discard and Save. The kit's finished markup; the server
    sets its states (hidden, "N changes not saved", "Saving...", failed with the reason)."""

    def __init__(self, id: str = "mf-savebar", *, discard_label: str = "Discard") -> None:
        self.parts: dict[str, Part] = {}
        self._busy = False
        self._asks = False
        with ui.element("div").classes("ui-savebar") as self.el:
            _props(self.el, id=id, role="group", aria_label="Changes that are not saved")
            self.words = _tag("", "span", "ui-savebar__text", role="status", aria_live="polite")
            self.discard_button = button(discard_label, "secondary", on_click=self.discard, id=f"{id}-discard")
            self.discard_button._props["data-ui-discard"] = True
            self.discard_button.mark("save-bar-discard")
            self.save_button = button("Save", "primary", on_click=self.save, id=f"{id}-save")
            self.save_button._props["data-ui-save"] = True
            self.save_button.mark("save-bar-save")
        self.el.set_visibility(False)
        parent = self.el.parent_slot.parent if self.el.parent_slot else None
        if parent is not None:  # a field the keyboard moves to stops below the bar
            _props(parent, data_ui_savebar="top")

    def add(self, key: str, part: Part) -> None:
        self.parts[key] = part

    def _dirty(self) -> list[Part]:
        return [p for p in self.parts.values() if p.count()]

    def draw(self) -> None:
        """Show what waits now. Called after every change."""
        if self.el.is_deleted:
            return
        dirty = self._dirty()
        for part in self.parts.values():
            part.on_draw(part in dirty)
        self.el.set_visibility(bool(dirty))
        asks = any(p.asks_on_leave for p in dirty)
        if asks != self._asks:
            self._asks = asks
            ui.run_javascript(f"(window.mfUnsaved=window.mfUnsaved||{{}})"
                              f"[{json.dumps(self.el._props['id'])}]={json.dumps(asks)};")
        if not dirty or self._busy:
            return
        _props(self.el, data_state=None)
        n = sum(p.count() for p in dirty)
        why = next((p.blocked() for p in dirty if p.blocked()), "")
        self.words.set_text(why or (dirty[0].message() if len(dirty) == 1 else "")
                            or f"{n} change{'s' if n != 1 else ''} not saved")
        labels = {p.save_label for p in dirty}
        self.save_button.set_text(labels.pop() if len(labels) == 1 else "Save")
        _props(self.save_button, disabled=bool(why))

    def fail(self, reason: str) -> None:
        if self.el.is_deleted:
            return
        self.el.set_visibility(True)
        _props(self.el, data_state="error")
        self.words.set_text(reason)

    def _working(self, on: bool) -> None:
        self._busy = on
        _props(self.save_button, aria_busy="true" if on else None, disabled=on)
        _props(self.discard_button, disabled=on)

    async def save(self, _e: Any = None) -> None:
        dirty = self._dirty()
        if self._busy or not dirty:
            return
        # a part that reloads the page (an add form) goes last
        dirty.sort(key=lambda p: p.save_label != "Save")
        self._working(True)
        _props(self.el, data_state=None)
        self.words.set_text("Saving\u2026")
        reason = None
        try:
            await asyncio.sleep(0.05)  # let "Saving..." reach the page
            for part in dirty:
                reason = await part.save()
                if reason:
                    break
        except Exception as exc:  # noqa: BLE001 - shown in the bar, the typed text stays
            log.exception("save failed")
            reason = f"Not saved: {reason_of(exc)}. What you typed is still here."
        finally:
            if not self.el.is_deleted:
                self._working(False)
        self.draw()
        if reason:
            self.fail(reason)

    def discard(self, _e: Any = None) -> None:
        reasons = [why for why in [part.discard() for part in self._dirty()] if why]
        self.draw()
        if reasons:
            self.fail(reasons[0])


class FormPart(Part):
    """A form as part of the bar: it waits while a field differs from what it held when drawn."""

    def __init__(self, form: Form, *, on_save: Callable[[], Any], on_discard: Callable[[], None] | None = None,
                 save_label: str = "Save", on_draw: Callable[[bool], None] | None = None) -> None:
        self.form, self._save, self._discard, self._draw_hook = form, on_save, on_discard, on_draw
        self.save_label = save_label

    def count(self) -> int:
        return len(self.form.changed())

    async def save(self) -> str | None:
        return await self._save()

    def discard(self) -> None:
        self.form.reset()
        if self._discard is not None:
            self._discard()

    def on_draw(self, waiting: bool) -> None:
        if self._draw_hook is not None:
            self._draw_hook(waiting)


class SaveGroup(Part):
    """Values that only work together (the address, port and name of one mail server).

    Nothing is stored while you type. The pane's bar appears with the first change; Save checks
    every field first, and a field that is wrong keeps its text with the reason under it.
    ``Test connection`` tries what is in the fields now.
    """

    asks_on_leave = True

    def __init__(self, prefix: str, *, bar: SaveBar, on_save: Callable[[dict[str, Any]], None],
                 on_test: Callable[[dict[str, Any]], str] | None = None,
                 restart_note: str = "") -> None:
        self.prefix, self.on_save, self.on_test = prefix, on_save, on_test
        self.bar = bar
        bar.add(prefix, self)
        self.restart_note = restart_note
        self.stored: dict[str, str | bool] = {}
        self.now: dict[str, str | bool] = {}
        self._fields: dict[str, dict[str, Any]] = {}

    # -- fields
    def _add(self, key: str, parts: RowParts, el: Any, stored: str | bool, prop: str,
             check: Callable[[Any], Any]) -> None:
        self.stored[key] = self.now[key] = stored
        self._fields[key] = {"res": parts.result, "el": el, "cid": str(el._props["id"]), "prop": prop, "check": check}

        def took(e: Any) -> None:
            args = e.args or {}
            self.changed(key, bool(args.get("checked")) if prop == "checked" else str(args.get("value") or ""))

        js = "(e) => emit({value: e.target.value, checked: e.target.checked})"
        if prop == "value":
            el.on("input", took, throttle=0.15, js_handler=js)
        el.on("change", took, js_handler=js)

    def text(self, key: str, label: str, hint: str, *, value: str, check: Callable[[str], str] = str,
             id: str | None = None) -> RowParts:
        cid = id or f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            el = _field("input", f"{cid}-c", type_="text", value=value or "", label=label, autocomplete="off",
                        aria_describedby=f"{cid}-desc {cid}-result" if hint else f"{cid}-result")
        self._add(key, p, el, value or "", "value", check)
        return p

    def number(self, key: str, label: str, hint: str, *, value: int, minimum: int, maximum: int,
               id: str | None = None) -> RowParts:
        cid = id or f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            el = _field("input", f"{cid}-c", type_="number", value=int(value), label=label, classes="ui-input mf-num",
                        min=minimum, max=maximum, step=1, inputmode="numeric",
                        aria_describedby=f"{cid}-desc {cid}-result" if hint else f"{cid}-result")
        self._add(key, p, el, str(int(value)), "value", lambda v: whole_number(v, minimum, maximum))
        return p

    def select(self, key: str, label: str, hint: str, *, options: dict[str, str], value: str,
               id: str | None = None) -> RowParts:
        cid = id or f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            sel = _field("select", f"{cid}-c", label=label, classes="ui-select",
                         aria_describedby=f"{cid}-desc" if hint else None)
            with sel:
                for k, text in options.items():
                    _tag(text, "option", value=k, selected=(k == value))
        self._add(key, p, sel, value, "value", str)
        return p

    def switch(self, key: str, label: str, hint: str, *, value: bool, id: str | None = None) -> RowParts:
        cid = id or f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            sw = switch(f"{cid}-c", label=label, value=value, described_by=f"{cid}-desc" if hint else None)
        self._add(key, p, sw, bool(value), "checked", bool)
        return p

    # -- the test button
    def footer(self) -> None:
        """Test connection and its result. Call once, after the card of fields."""
        if self.on_test is not None:
            with actions():
                button("Test connection", "secondary", on_click=self._test, id=f"{self.prefix}-test")
                self.test_res = result(id=f"{self.prefix}-test-result")
        self.note = band("warn", self.restart_note, id=f"{self.prefix}-restart", hidden=True)

    def dirty(self) -> list[str]:
        return [k for k in self.stored if self.now[k] != self.stored[k]]

    def count(self) -> int:
        return len(self.dirty())

    def changed(self, key: str, value: str | bool) -> None:
        if value == self.now[key]:
            return
        self.now[key] = value
        self._field_error(key, "")
        if self.on_test is not None:
            say(self.test_res, "")  # the last test was of other values
        self.bar.draw()

    def _field_error(self, key: str, why: str) -> None:
        f = self._fields[key]
        _props(f["el"], aria_invalid="true" if why else None)
        say(f["res"], why, False if why else None)

    def _checked(self) -> dict[str, Any] | None:
        """Every value as it would be stored, or None after marking the fields that are wrong."""
        out, first = {}, ""
        for key, f in self._fields.items():
            try:
                out[key] = f["check"](self.now[key])
                self._field_error(key, "")
            except ValueError as exc:
                why = reason_of(exc)
                self._field_error(key, why[:1].upper() + why[1:] + ".")
                first = first or f["cid"]
        if first:
            ui.run_javascript(f"var e=document.getElementById({json.dumps(first)});if(e)e.focus()")
            return None
        return out

    def discard(self) -> None:
        for key, f in self._fields.items():
            set_dom(f["cid"], f["prop"], self.stored[key])
            self.now[key] = self.stored[key]
            self._field_error(key, "")

    async def save(self) -> str | None:
        keys = self.dirty()
        if not keys:
            return None
        values = self._checked()
        if values is None:
            return "Not saved. Fix the marked field first."
        try:
            self.on_save({k: values[k] for k in keys})
        except Exception as exc:  # noqa: BLE001 - SaveError or not: the reason is shown, nothing is stored
            if not isinstance(exc, SaveError):
                log.exception("group save failed")
            return f"Not saved: {reason_of(exc)}. What you typed is still here."
        self.stored = dict(self.now)
        if self.on_test is not None:
            say(self.test_res, "")
        if self.restart_note:
            self.note.set_visibility(True)
        elif self.on_test is not None:
            say(self.test_res, SAVED_WORDS, True, clear_after=3.0)
        return None

    async def _test(self, _e: Any = None) -> None:
        from nicegui import run

        values = self._checked()
        if values is None:
            say(self.test_res, "Fix the marked field first.", False)
            return
        say(self.test_res, "Trying the server...", None)
        try:
            text = await run.io_bound(self.on_test, values)
        except Exception as exc:  # noqa: BLE001 - any server or network failure is the answer
            say(self.test_res, f"It did not work: {reason_of(exc)}", False)
            return
        say(self.test_res, text + (" Save the changes to use it." if self.dirty() else ""), True)


def escape(text: str) -> str:
    return html.escape(text, quote=True)


def heading(text: str) -> Any:
    """A pane's own title."""
    return _tag(text, "h2", "mf-pane-title", "ui-settings-pane__title", id="mf-pane-title")


def search_box(control_id: str, on_input: Callable[[str], None], *, results_id: str,
               label: str = "Search settings") -> Any:
    """The settings search: reports what is typed (a short pause after each keystroke). The arrow
    keys, Enter and Escape are handled in the browser (``SEARCH_JS`` in the settings page)."""
    with ui.element("div").classes("ui-search") as wrap:
        ui.icon("search").classes("ui-icon")
        box = ui.element("input").classes("ui-input mf-setsearch")
        props(box, type="search", placeholder=label, aria_label=label, autocomplete="off", id=control_id,
              role="combobox", aria_expanded="false", aria_controls=results_id, aria_autocomplete="list")
        box.on("input", lambda e: on_input(str((e.args or {}).get("value") or "")), throttle=0.2,
               js_handler="(e) => emit({value: e.target.value})")
        clear = ui.element("button").classes("ui-search__clear")
        props(clear, type="button", aria_label="Clear the search", id=f"{control_id}-clear")
        with clear:
            ui.icon("close")
    return wrap


def theme_select(control_id: str) -> Any:
    """The theme picker: a select the theme runtime fills and keeps in step with the menu's one."""
    sel = ui.element("select").classes("ui-select")
    props(sel, id=control_id, data_ui_theme_picker=True, aria_label="Theme")
    ui.timer(
        0.05,
        lambda: ui.run_javascript(
            "window.UITheme && document.querySelectorAll('select[data-ui-theme-picker]')"
            ".forEach(function (s) { if (!s.options.length) window.UITheme.mountPicker(s); });"
        ),
        once=True,
    )
    return sel
