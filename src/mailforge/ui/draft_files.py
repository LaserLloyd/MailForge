"""The "Files" block of both editors: add, preview, download, rename, remove.

The store holds the rules (limits, which draft may change, who may change it);
this module only shows them. File names are always label text or element props,
never part of an HTML, props or script string. Names are never logged.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable

from nicegui import ui

from ..mail import draft_files as _df
from ..mail.draft_files import DraftFile, DraftFileError, content_type, size_label
from . import file_viewer, presend

log = logging.getLogger(__name__)

_WARNED = "This draft can no longer be changed."
UPLOADING = "A file is still uploading."
#: After this long an upload that never reported back no longer holds up Send.
BUSY_SECONDS = 600
_clock: Callable[[], float] = time.monotonic
#: Browsers write ", CR and LF in a multipart file name as %22, %0D and %0A. A name
#: that really holds "%22" arrives the same way and cannot be told apart from it.
_ESCAPED = re.compile(r"%(22|0[Dd]|0[Aa])")


def _browser_name(name: str) -> str:
    return _ESCAPED.sub(lambda m: chr(int(m.group(1), 16)), str(name))


def _rejection(name: str, why: str) -> str:
    reason = {
        "max-file-size": f"a file may be at most {_limit_label()}",
        "max-total-size": f"files on one draft may be {_limit_label()} together",
        "max-files": f"a draft can carry at most {_df.MAX_FILES} files",
        "duplicate": "it is already being uploaded",
    }.get(why)
    return f"{_df.clean_name(name)} was not added" + (f": {reason}." if reason else ".")


def _limit_label() -> str:
    return f"{_df.MAX_TOTAL_BYTES // (1024 * 1024)} MB"


def _icon_for(name: str) -> str:
    main, sub = content_type(name)
    if main == "image":
        return "image"
    return "picture_as_pdf" if sub == "pdf" else "description"


def _agent_of(meta: DraftFile) -> str:
    """The agent that added the file, or "" for the owner's own."""
    if not meta.added_by.startswith("agent:"):
        return ""
    return presend.agent_label(meta.added_by) or "an agent"


def _button(marker: str, aria: str, *, icon: str | None = None, text: str = "",
            on_click: Callable[..., Any]) -> ui.button:
    button = ui.button(text, icon=icon, on_click=on_click).props("flat dense no-caps").mark(marker)
    button._props["aria-label"] = aria
    if not text:
        button.props("round")
    return button


def render(
    store: Any,
    *,
    draft_id: Callable[[], int | None],
    ensure_draft: Callable[[], int],
    editable: Callable[[], bool],
    on_change: Callable[[], Any] | None = None,
) -> Callable[[], None]:
    """Draw the block where it is called; returns the function that redraws it.
    Its ``busy()`` says whether a file is still on its way."""
    # storing: batches the server is saving; until: the browser is sending
    flying: dict[str, float] = {"storing": 0, "until": 0.0}
    block = ui.column().classes("w-full mf-files").style("gap: 6px")

    def busy() -> bool:
        return flying["storing"] > 0 or _clock() < flying["until"]

    def _files() -> list[DraftFile]:
        did = draft_id()
        return list(store.list_draft_attachments(int(did))) if did is not None else []

    def _content(meta: DraftFile) -> bytes | None:
        """The stored bytes of exactly the file that was shown, else None."""
        did = draft_id()
        if did is None:
            return None
        got = store.draft_attachment_content(int(did), meta.id)
        return got[1] if got is not None and got[0].sha256 == meta.sha256 else None

    def _download(meta: DraftFile) -> None:
        data = _content(meta)
        if data is None:
            ui.notify("This file is no longer on the draft.", type="warning")
            refresh()
            return
        ui.download.content(data, filename=meta.name, media_type="application/octet-stream")

    def _remove(meta: DraftFile) -> None:
        did = draft_id()
        if did is None or not editable() or not store.remove_draft_attachment(int(did), meta.id):
            ui.notify(_WARNED, type="warning")
        else:
            ui.notify(f"Removed {meta.name}. You can add the file again.")
        refresh()

    def _allow(meta: DraftFile) -> None:
        did = draft_id()
        if did is None or not editable() or not store.allow_draft_attachment(
                int(did), meta.id, meta.sha256):
            ui.notify("This file changed or the draft can no longer be changed.", type="warning")
        refresh()

    def _rename(meta: DraftFile) -> None:
        with dialogs, ui.dialog() as dialog, ui.card().classes("bb-card").style("min-width: 280px"):
            ui.label("Rename file").classes("mf-h")
            field = ui.input("Name", value=meta.name).props("outlined dense autofocus").classes(
                "w-full").mark("rename-input")

            def _save() -> None:
                did = draft_id()
                if did is None or not editable() or not store.rename_draft_attachment(
                        int(did), meta.id, str(field.value or "")):
                    ui.notify(_WARNED, type="warning")
                dialog.close()
                refresh()

            field.on("keydown.enter", _save)
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
                ui.button("Rename", on_click=_save).props("unelevated no-caps color=primary").mark(
                    "rename-save")
        dialog.on("hide", dialog.delete)
        dialog.open()

    def _preview(meta: DraftFile) -> None:
        agent = _agent_of(meta)
        held = not meta.allowed
        note = ""
        if agent:
            note = f"added by {agent}" + (", not yet allowed" if held else "")
        may = held and editable()
        file_viewer.open_panel(
            meta.name, meta.size, lambda: _content(meta), note=note,
            on_allow=(lambda: _allow(meta)) if may else None,
            on_remove=(lambda: _remove(meta)) if may else None,
        )

    def _chip(meta: DraftFile, may_change: bool) -> None:
        agent = _agent_of(meta)
        held = not meta.allowed
        with ui.element("div").classes("mf-file" + (" mf-file--held" if held else "")):
            ui.icon(_icon_for(meta.name), size="18px")
            name = ui.label(meta.name).classes("mf-file__name").mark("file-open")
            name._props["role"] = "button"
            name._props["tabindex"] = "0"
            name.tooltip(meta.name)
            name.on("click", lambda _e, m=meta: _preview(m))
            name.on("keydown.enter", lambda _e, m=meta: _preview(m))
            ui.label(size_label(meta.size)).classes("mf-file__meta")
            if held:
                ui.label(f"added by {agent or 'an agent'}, not yet allowed").classes(
                    "mf-file__meta mf-file__warn")
            elif agent:
                ui.label(f"added by {agent}").classes("mf-file__meta")
            with ui.element("div").classes("mf-file__actions"):
                if held:
                    _button("file-preview", f"Preview {meta.name}", text="Preview",
                            on_click=lambda _e, m=meta: _preview(m))
                    if may_change:
                        _button("file-allow", f"Allow {meta.name}", text="Allow",
                                on_click=lambda _e, m=meta: _allow(m))
                        _button("file-remove", f"Remove {meta.name}", text="Remove",
                                on_click=lambda _e, m=meta: _remove(m))
                    return
                _button("file-download", f"Download {meta.name}", icon="download",
                        on_click=lambda _e, m=meta: _download(m))
                if may_change:
                    _button("file-rename", f"Rename {meta.name}", icon="edit",
                            on_click=lambda _e, m=meta: _rename(m))
                    _button("file-remove", f"Remove {meta.name}", icon="close",
                            on_click=lambda _e, m=meta: _remove(m))

    @ui.refreshable
    def _list() -> None:
        files = _files()
        total = sum(f.size for f in files)
        ui.label(f"Files ({len(files)}, {size_label(total)} of {_limit_label()})").classes("mf-h")
        may_change = editable()
        with ui.element("div").classes("mf-files__chips"):
            for meta in files:
                _chip(meta, may_change)
            if busy():
                with ui.element("div").classes("mf-file").mark("file-uploading"):
                    ui.spinner(size="16px")
                    ui.label("Uploading…").classes("mf-file__meta")

    async def _added(event: Any) -> None:
        client = ui.context.client
        flying["storing"] += 1  # before the first await
        try:
            if not editable():
                ui.notify(_WARNED, type="warning")
                return
            try:
                did = ensure_draft()  # before the first await: one draft per mail
            except Exception as e:  # noqa: BLE001
                log.warning("could not save the draft for a file: %s", type(e).__name__)
                ui.notify("The draft could not be saved, so no file was added.", type="negative")
                return
            for upload_file in event.files:
                name = _browser_name(upload_file.name)
                try:
                    if upload_file.size() > _df.MAX_TOTAL_BYTES:
                        raise DraftFileError(f"Files on one draft may be {_limit_label()} together.")
                    content = await upload_file.read()
                    store.add_draft_attachment(int(did), name, content)
                except DraftFileError as e:
                    presend.safe_notify(
                        client, f"{_df.clean_name(name)}: {e}", type="warning")
                except Exception as e:  # noqa: BLE001
                    log.warning("could not add a file: %s", type(e).__name__)
                    presend.safe_notify(
                        client, f"{_df.clean_name(name)} could not be added.",
                        type="negative")
        finally:
            flying["storing"] -= 1
            presend.safe_ui(client, refresh)

    def _started() -> None:
        flying["until"] = _clock() + BUSY_SECONDS
        watch.activate()
        _list.refresh()

    def _finished() -> None:
        flying["until"] = 0.0
        _list.refresh()

    def _watch() -> None:
        if not busy():  # also the end of the time limit
            watch.deactivate()
            _list.refresh()

    def _failed(event: Any) -> None:
        names = ", ".join(_df.clean_name(str(n)) for n in event.args or [])
        ui.notify(f"Upload failed: {names}. Check the list of files before you send.",
                  type="negative")

    def _rejected(event: Any) -> None:
        for name, why in event.args or []:
            ui.notify(_rejection(str(name), str(why)), type="warning")

    uploader: dict[str, Any] = {"element": None}

    def _sync_uploader() -> None:
        wanted = editable()
        if wanted == (uploader["element"] is not None):
            return
        if not wanted:
            uploader["element"] = None
            flying["until"] = 0.0
            adder.clear()
            return
        with adder:
            upload = ui.upload(
                label="Add files", multiple=True, auto_upload=True,
                max_file_size=_df.MAX_TOTAL_BYTES, max_total_size=_df.MAX_TOTAL_BYTES,
                max_files=_df.MAX_FILES, on_multi_upload=_added,
            ).classes("mf-files__uploader")
            uploader["element"] = upload
            # The form field is named after the file by default, and of two files with one
            # name in a batch only the last would arrive.
            upload._props[":field-name"] = "(f) => 'file-' + Math.random().toString(36).slice(2)"
            queue = f"getElement({upload.id}).$refs.qRef"
            upload.on("added", _started, args=[])
            # Reset only here, in the browser, once nothing is in flight: a reset
            # aborts every upload that is still running.
            upload.on("finish", _finished, js_handler=(
                f"() => {{ const q = {queue}; if (!q.isUploading) q.reset(); emit(); }}"))
            upload.on("failed", _failed,
                      js_handler="(info) => emit(info.files.map((f) => f.name))")
            upload.on("rejected", _rejected, js_handler=(
                "(list) => emit(list.map((r) => [r.file.name, r.failedPropValidation]))"))
            with ui.row().classes("items-center").style("gap: 8px"):
                # Quasar's own picker is gone while it uploads, so a second batch
                # picked then goes through a passing input.
                ui.button("Add files", icon="attach_file").props("outline no-caps color=primary").on(
                    "click", js_handler=(
                        f"() => {{ const q = {queue}; if (!q.isUploading) return q.pickFiles();"
                        " const i = document.createElement('input'); i.type = 'file';"
                        " i.multiple = true; i.onchange = () => q.addFiles(i.files); i.click(); }"))
                ui.label("or drop them here").classes("mf-file__meta")
        file_viewer.run_with_script(
            "drop.js", "mfDrop", f"window.mfDrop.attach({json.dumps(block.id)}, "
            f"{json.dumps(upload.id)})")

    def refresh() -> None:
        _list.refresh()
        _sync_uploader()
        if on_change is not None:
            on_change()

    with block:
        watch = ui.timer(1.0, _watch, active=False)
        _list()
        adder = ui.column().classes("w-full").style("gap: 0")
        dialogs = ui.element("div")
    refresh.busy = busy  # type: ignore[attr-defined]
    _sync_uploader()
    return refresh
