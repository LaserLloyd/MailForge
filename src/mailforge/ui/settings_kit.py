"""Builders for the shared Settings standard (same names and markup as the web-app builders it is ported from).

Every settings pane is made of these and nothing else, so a switch, a row, a card and a
button look and behave the same everywhere. The looks live in ``static/mf-settings.css``
(scoped to ``#mf-settings``); this module only produces the markup.

How a value is saved (rule 6 of the standard):

* a row saves by itself: a switch or select on change, a text field on Enter or leaving it.
  The edit is applied to the live settings, written to the config file, and rolled back
  with a reason beside the row if either step fails (:func:`persist`);
* a form card (add a mailbox, the AI backend) saves with its ONE primary button and reads
  its fields at that moment (:class:`Form`), so half-typed text is never saved;
* a secret never comes back to the page: the field is always empty and says
  "Saved. Type a new one to replace it." when one is stored (``Form.text(stored_secret=...)``).
"""

from __future__ import annotations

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
_MORE = {"sub": "settings-sub", "adv": "settings-adv", "notes": "settings-notices", "more": "set-more"}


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
    """Titled section: small upper-case title, a hint of at most two sentences, one body."""
    sec = ui.element("section").classes("dev-group")
    if id:
        _props(sec, id=id, aria_labelledby=f"{id}-h")
    with sec:
        _tag(title, "h3", "dev-group-title", id=f"{id}-h" if id else None)
        if hint:
            _tag(hint, "p", "dev-group-hint")
        yield sec


@contextmanager
def card() -> Iterator[Any]:
    """A card of rows."""
    with ui.element("div").classes("ui-settings") as c:
        yield c


def intro(text: str) -> Any:
    """The one intro sentence of a pane."""
    return _tag(text, "p", "set-intro")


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
def more(kind: str, title: str, hint: str = "", *, open: bool = False, id: str | None = None) -> Iterator[Any]:
    """A drop-down (sub, adv, notes, more): a real details element, never the bare triangle."""
    d = ui.element("details").classes(_MORE.get(kind, _MORE["more"]))
    _props(d, id=id, open=open)
    with d:
        with ui.element("summary"):
            _tag(title, "span")
            if hint:
                _tag(hint, "span", "settings-sub-hint")
        with ui.element("div").classes("settings-sub-body" if kind == "sub" else "settings-body") as body:
            yield body


# --------------------------------------------------------------------------- rows
@contextmanager
def row(
    label: str,
    hint: str = "",
    *,
    id: str,
    badges: tuple[tuple[str, str], ...] = (),
    restart: bool = False,
    block: bool = False,
) -> Iterator[RowParts]:
    """One setting row: label (a real <label for>), hint, badges, then the control at the end.

    ``id`` is the row's anchor (the settings search jumps to it); the control inside gets
    ``<id>-c`` so the label is tied to it. ``restart`` adds the "Needs a restart" badge.
    """
    r = ui.element("div").classes("ui-setting")
    _props(r, id=id, data_kind="block" if block else None)
    with r:
        with ui.element("div").classes("ui-setting__text"):
            with ui.element("div").classes("ui-setting__label"):
                _tag(label, "label", **{"for": f"{id}-c"})
                for state, text in badges:
                    pill(state, text)
                if restart:
                    pill("warn", "Needs a restart")
            if hint:
                _tag(hint, "p", "ui-setting__desc", id=f"{id}-desc")
            res = result(id=f"{id}-result")
        with ui.element("div").classes("ui-setting__control") as ctl:
            yield RowParts(r, ctl, res)


def result(*, id: str | None = None) -> Any:
    """Result line: ``say(text, ok)`` sets the words and the good/bad state."""
    el = _tag("", "span", "set-result", role="status", aria_live="polite", id=id)
    return el


def say(res: Any, text: str, ok: bool | None = None, *, clear_after: float | None = None) -> None:
    res.set_text(text)
    if ok is None:
        res._props.pop("data-state", None)
    else:
        res._props["data-state"] = "ok" if ok else "bad"
    res.update()
    if clear_after and text:
        ui.timer(clear_after, lambda: say(res, ""), once=True)


# --------------------------------------------------------------------------- controls
def _field(tag: str, control_id: str, *, type_: str | None = None, value: Any = None,
           placeholder: str | None = None, label: str = "", classes: str = "ui-input",
           **extra: Any) -> Any:
    el = ui.element(tag).classes(classes)
    _props(el, id=control_id, type=type_, placeholder=placeholder, aria_label=label or None, **extra)
    # An empty value is left out of the props on purpose: the browser re-applies a bound value on
    # every re-render, which would wipe what a person has typed into an empty field.
    if value is not None and value != "":
        el._props["value"] = value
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
    el = ui.element("input")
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
    """Run one row save; flash 'Saved.' or revert the control and show the reason."""
    try:
        do()
    except SaveError as err:
        set_dom(control_id, prop, old)
        say(res, f"Not saved: {err}", False)
        return False
    except Exception as exc:  # noqa: BLE001
        log.exception("row save failed")
        set_dom(control_id, prop, old)
        say(res, f"Not saved: {reason_of(exc)}", False)
        return False
    say(res, SAVED_WORDS, True, clear_after=3.0)
    if after_ok:
        after_ok()
    return True


def switch_row(label: str, hint: str, *, id: str, value: bool, on_change: Callable[[bool], None],
               restart: bool = False, ctx: Any = None, badges: tuple = (), disabled: bool = False) -> RowParts:
    """A switch row: applies at once. ``on_change(new)`` raises SaveError to refuse.
    A locked row (``disabled``) stays visible; say why with a badge."""
    state = {"v": bool(value)}
    with row(label, hint, id=id, restart=restart, badges=badges) as p:
        sw = switch(f"{id}-c", label=label, value=value, disabled=disabled,
                    described_by=f"{id}-desc" if hint else None)

        def commit(args: dict) -> None:
            new = bool(args.get("checked"))
            old = state["v"]
            if _run_save(p.result, f"{id}-c", "checked", old, lambda: on_change(new),
                         (ctx.restart_needed if (ctx is not None and restart) else None)):
                state["v"] = new

        _on_commit(sw, commit)
    return p


def text_row(label: str, hint: str, *, id: str, value: str, on_save: Callable[[str], None],
             restart: bool = False, ctx: Any = None, placeholder: str | None = None,
             type_: str = "text", wide: bool = False, badges: tuple = ()) -> RowParts:
    """A text field row: saves on Enter or when you leave the field."""
    state = {"v": value or ""}
    with row(label, hint, id=id, restart=restart, badges=badges) as p:
        el = _field("input", f"{id}-c", type_=type_, value=value or "", placeholder=placeholder,
                    label=label, autocomplete="off", aria_describedby=f"{id}-desc" if hint else None)

        def commit(args: dict) -> None:
            new = str(args.get("value") or "")
            if new == state["v"]:
                return
            old = state["v"]
            if _run_save(p.result, f"{id}-c", "value", old, lambda: on_save(new),
                         (ctx.restart_needed if (ctx is not None and restart) else None)):
                state["v"] = new

        _on_commit(el, commit)
    return p


def number_row(label: str, hint: str, *, id: str, value: int, minimum: int, maximum: int,
               on_save: Callable[[int], None], restart: bool = False, ctx: Any = None) -> RowParts:
    state = {"v": int(value)}
    with row(label, hint, id=id, restart=restart) as p:
        el = _field("input", f"{id}-c", type_="number", value=int(value), label=label,
                    min=minimum, max=maximum, step=1, inputmode="numeric",
                    aria_describedby=f"{id}-desc" if hint else None)

        def commit(args: dict) -> None:
            old = state["v"]
            try:
                new = int(str(args.get("value") or "").strip())
            except ValueError:
                set_dom(f"{id}-c", "value", old)
                say(p.result, "Not saved: enter a whole number", False)
                return
            if new < minimum or new > maximum:
                set_dom(f"{id}-c", "value", old)
                say(p.result, f"Not saved: use a number from {minimum} to {maximum}", False)
                return
            if new == old:
                return
            if _run_save(p.result, f"{id}-c", "value", old, lambda: on_save(new),
                         (ctx.restart_needed if (ctx is not None and restart) else None)):
                state["v"] = new

        _on_commit(el, commit)
    return p


def textarea_row(label: str, hint: str, *, id: str, value: str, on_save: Callable[[str], None],
                 rows: int = 3) -> RowParts:
    state = {"v": value or ""}
    with row(label, hint, id=id, block=True) as p:
        el = _field("textarea", f"{id}-c", value=value or "", label=label, classes="ui-textarea",
                    rows=rows, aria_describedby=f"{id}-desc" if hint else None)

        def commit(args: dict) -> None:
            new = str(args.get("value") or "")
            if new == state["v"]:
                return
            old = state["v"]
            if _run_save(p.result, f"{id}-c", "value", old, lambda: on_save(new)):
                state["v"] = new

        _on_commit(el, commit)
    return p


def select_row(label: str, hint: str, *, id: str, options: dict[str, str], value: str,
               on_save: Callable[[str], None], restart: bool = False, ctx: Any = None) -> RowParts:
    state = {"v": value}
    with row(label, hint, id=id, restart=restart) as p:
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
            if _run_save(p.result, f"{id}-c", "value", old, lambda: on_save(new),
                         (ctx.restart_needed if (ctx is not None and restart) else None)):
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
            _tag(title, "h4", "set-card-title", "mf-grid-group")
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


def button(text: str, kind: str = "secondary", *, on_click: Callable[..., Any] | None = None,
           id: str | None = None, disabled: bool = False) -> Any:
    """primary (one per card), secondary, or danger (secondary, red, last in its row)."""
    cls = {"primary": "btn-primary ui-btn ui-btn--primary", "danger": "btn-secondary danger"}.get(
        kind, "btn-secondary")
    b = _tag(text, "button", *cls.split(), type="button", id=id, disabled=disabled)
    if on_click is not None:
        b.on("click", on_click)
    return b


@contextmanager
def actions() -> Iterator[Any]:
    with ui.element("div").classes("set-actions") as a:
        yield a


# --------------------------------------------------------------------------- forms
class Form:
    """The fields of one form card, read together when its primary button is pressed."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self._fields: dict[str, tuple[str, str]] = {}  # key -> (dom id or radio name, kind)

    def text(self, key: str, label: str, hint: str = "", *, value: str = "", type_: str = "text",
             placeholder: str | None = None, number: bool = False, stored_secret: bool | None = None) -> RowParts:
        cid = f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            ph = placeholder
            if stored_secret is not None:
                ph = SECRET_STORED if stored_secret else SECRET_EMPTY
            _field("input", f"{cid}-c", type_=("number" if number else type_), value=None, placeholder=ph,
                   label=label, autocomplete="new-password" if type_ == "password" else "off",
                   aria_describedby=f"{cid}-desc" if hint else None)
            _prefill(f"{cid}-c", value)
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
            if on_change is not None:
                sel.on("change", lambda e: on_change(str(e.args.get("value") or "")),
                       js_handler="(e) => emit({value: e.target.value})")
        self._fields[key] = (f"{cid}-c", "text")
        return p

    def switch(self, key: str, label: str, hint: str, value: bool) -> RowParts:
        cid = f"{self.prefix}-{key}"
        with row(label, hint, id=cid) as p:
            switch(f"{cid}-c", label=label, value=value, described_by=f"{cid}-desc" if hint else None)
        self._fields[key] = (f"{cid}-c", "check")
        return p

    def radios(self, key: str, legend: str, options: list[tuple[str, str, str]], value: str,
               on_change: Callable[[str], None] | None = None) -> Any:
        grp = choices(f"{self.prefix}-{key}", legend, options, value, on_change)
        self._fields[key] = (f"{self.prefix}-{key}", "radio")
        return grp

    def checks(self, key: str, legend: str, options: dict[str, str], selected: set[str] | None = None) -> Any:
        """A list of tick boxes; ``values()`` gives the ticked option keys."""
        grp = checks(f"{self.prefix}-{key}", legend, options, set(selected or ()))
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


def escape(text: str) -> str:
    return html.escape(text, quote=True)


def heading(text: str) -> Any:
    """A pane's own title."""
    return _tag(text, "h2", "mf-pane-title", id="mf-pane-title")


def none_item(text: str) -> Any:
    return _tag(text, "li", "mf-result-none")


def search_box(control_id: str, on_input: Callable[[str], None], *, label: str = "Search settings") -> Any:
    """A search field that reports what is typed (a short pause after each keystroke)."""
    box = ui.element("input").classes("ui-input mf-search")
    props(box, type="search", placeholder=label, aria_label=label, autocomplete="off", id=control_id)
    box.on("input", lambda e: on_input(str((e.args or {}).get("value") or "")), throttle=0.25,
           js_handler="(e) => emit({value: e.target.value})")
    return box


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
