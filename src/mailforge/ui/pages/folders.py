"""Folders: every folder of a mailbox, read live from the mail server.

For the owner's eyes only: what is shown here is not collected, not screened and
never goes to a model. Looking changes nothing on the server; the one action is
"Move to Inbox", after which the mailbox's listener collects the mail like any
new one.

Each view is a real address (``/folders?account=&folder=&page=&q=&uid=``), so the
browser's Back works. All server work runs off the page's thread
(:mod:`mailforge.mail.server_folders`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from email.utils import getaddresses
from typing import Any, Callable
from urllib.parse import urlencode

from nicegui import run, ui

from ...mail import html_render, normalize, sanitize, server_folders as S
from ...mail.draft_files import DraftFileError, size_label
from ...mail.problems import explain
from ...mail.sync_state import registry
from .. import file_viewer, links as links_ui, markdown as markdown_ui, theme
from .. import triage_view as TV

log = logging.getLogger(__name__)

#: The tree last read for each mailbox: drawn at once, then replaced by a fresh read.
_LAST_TREE: dict[str, list[S.Folder]] = {}

_ICONS = {"inbox": "inbox", "sent": "send", "drafts": "edit_note", "junk": "report"}


def url(account: str, folder: str = "", *, page: int = 0, q: str = "", uid: int = 0) -> str:
    args = {"account": account, "folder": folder, "page": page or "", "q": q, "uid": uid or ""}
    return "/folders?" + urlencode({k: v for k, v in args.items() if v})


def _when(when: datetime) -> str:
    local, now = when.astimezone(), datetime.now().astimezone()
    if local.date() == now.date():
        return local.strftime("%H:%M")
    return local.strftime("%b %d" if local.year == now.year else "%Y-%m-%d").replace(" 0", " ")


def _busy(words: str) -> None:
    with ui.row().classes("w-full items-center justify-center mf-folders__busy"):
        ui.spinner(size="24px")
        ui.label(words).classes("mf-legend")


def _failed(error: Exception, retry: Callable[[], Any]) -> None:
    problem = explain(str(error))
    log.warning("folders: %s (%s)", problem.what, type(error).__name__)
    with ui.column().classes("w-full items-start mf-folders__pad").props("data-testid=folders-failed"):
        with ui.column().classes("w-full mf-trouble").style("gap: 2px"):
            ui.label(f"This could not be read: {problem.what}.").style("font-weight: 650")
            ui.label(str(error) if problem.kind == "other" else problem.next).classes(
                "mf-folders__next").style("font-size: 13px; overflow-wrap: anywhere")
        ui.button("Try again", icon="refresh", on_click=retry).props("outline no-caps color=primary")


def _load(box: Any, words: str, fetch: Callable[[], Any], draw: Callable[[Any], None],
          *, keep: bool = False) -> Callable[[], None]:
    """Show a spinner in ``box`` at once, run ``fetch`` in a thread, then ``draw``.
    With ``keep`` the box already holds something to look at while waiting.
    Returns a function that reads again behind what is shown."""

    async def _go() -> None:
        try:
            result = await run.io_bound(fetch)
        except Exception as e:  # noqa: BLE001 - whatever the server or network did
            if not box.is_deleted:
                box.clear()
                with box:
                    _failed(e, lambda: start(spinner=True))
            return
        if not box.is_deleted:
            box.clear()
            with box:
                draw(result)

    def start(spinner: bool) -> None:
        if spinner:
            box.clear()
            with box:
                _busy(words)
        with box:
            ui.timer(0, _go, once=True)

    start(spinner=not keep)
    return lambda: start(spinner=False)


def render(store: Any, settings: Any, *, account: str = "", folder: str = "", page: int = 0,
           q: str = "", uid: int = 0) -> None:
    accounts = {a.name: a for a in getattr(settings, "imap_accounts", None) or []}
    if not accounts:
        with theme.empty("folder", "No mailbox yet", "Add one to see its folders."):
            ui.button("Add a mailbox", on_click=lambda: ui.navigate.to("/settings")).props(
                "unelevated no-caps color=primary")
        return
    if account not in accounts:
        account = next(iter(accounts))
    acct = accounts[account]
    # With no folder chosen a wide window shows the Inbox beside the list; a phone shows the list.
    chosen, folder = bool(folder), folder or "INBOX"

    if len(accounts) > 1:
        ui.select(list(accounts), value=account, label="Mailbox",
                  on_change=lambda e: ui.navigate.to(url(str(e.value)))).props(
            "outlined dense data-testid=folders-mailbox").style("min-width: 240px")

    with ui.element("div").classes("bb-card mf-folders w-full" + (" has-folder" if chosen else "")):
        tree = ui.element("nav").classes("mf-folders__tree").props('aria-label="Folders"')
        main = ui.element("div").classes("mf-folders__main")

    def _draw_tree(folders: list[S.Folder]) -> None:
        _LAST_TREE[account] = folders
        for item in folders:
            _tree_row(account, item, item.name == folder)

    if account in _LAST_TREE:
        with tree:
            _draw_tree(_LAST_TREE[account])
    reread_tree = _load(tree, "Asking the mail server…", lambda: S.list_folders(acct), _draw_tree,
                        keep=account in _LAST_TREE)

    label = "Inbox" if folder.upper() == "INBOX" else next(
        (f.label for f in _LAST_TREE.get(account, []) if f.name == folder),
        folder.replace("/", ".").rsplit(".", 1)[-1])
    with main:
        if uid:
            _open_mail(store, acct, folder, uid, label, url(account, folder, page=page, q=q), reread_tree)
        else:
            _mail_list(store, acct, folder, label, page=page, q=q)


def _tree_row(account: str, item: S.Folder, current: bool) -> None:
    classes = "mf-folder" + (" mf-folder--on" if current else "") + (" mf-folder--unread" if item.unread else "")
    tip = item.name
    if item.total is not None:
        tip += f" · {item.total} mail{'s' if item.total != 1 else ''}, {item.unread or 0} unread"
    row = (ui.link(target=url(account, item.name)) if item.selectable
           else ui.element("div")).classes(classes + ("" if item.selectable else " mf-folder--still"))
    row._props["title"] = tip
    row.style(f"padding-left: {12 + 18 * item.depth}px")
    if current:
        row._props["aria-current"] = "page"
    with row:
        ui.icon(_ICONS.get(item.role, "folder"), size="18px")
        ui.label(item.label).classes("mf-folder__name")
        if item.unread:
            ui.label(str(item.unread)).classes("mf-folder__unread")
        if item.total is not None:
            ui.label(str(item.total)).classes("mf-folder__total")


def _mail_list(store: Any, acct: Any, folder: str, label: str, *, page: int, q: str) -> None:
    account = acct.name
    with ui.row().classes("w-full items-center mf-folders__head"):
        ui.button("Folders", icon="arrow_back", on_click=lambda: ui.navigate.to(url(account))).props(
            "flat no-caps dense").classes("mf-folders__back")
        ui.label(label).classes("mf-h mf-folders__title").tooltip(folder)
        search = ui.input(placeholder=f"Search {label}", value=q).props(
            'outlined dense clearable enterkeyhint=search data-testid=folders-search').classes("mf-search")
        with search.add_slot("prepend"):
            ui.icon("search")
        search.on("keydown.enter", lambda: ui.navigate.to(
            url(account, folder, q=str(search.value or "").strip())))
        if q:
            search.on("clear", lambda: ui.navigate.to(url(account, folder)))
    body = ui.column().classes("w-full").style("gap: 0")

    def _fetch() -> S.Listing:
        return S.list_mails(acct, folder, page=page, query=q)

    def _draw(found: S.Listing | None) -> None:
        if found is None:
            with theme.empty("folder_off", "This folder is no longer here",
                             "It was renamed or deleted on the mail server."):
                ui.button("All folders", on_click=lambda: ui.navigate.to(url(account))).props(
                    "unelevated no-caps color=primary")
            return
        if q:
            with ui.row().classes("w-full items-center mf-folders__count"):
                ui.label(f"{found.total} mail{'s' if found.total != 1 else ''} with “{q}”").props(
                    "data-testid=folders-hits")
                ui.button("Clear search", on_click=lambda: ui.navigate.to(url(account, folder))).props(
                    "flat no-caps dense color=primary")
        if not found.rows:
            theme.empty("search_off" if q else "folder_open",
                        "Nothing found" if q else "This folder is empty",
                        "The mail server found no mail with these words in this folder." if q else "")
            return
        stored = S.stored_ids(store, account, folder, [(r.uid, r.message_id) for r in found.rows])
        to_whom = found.role in ("sent", "drafts")
        for row in found.rows:
            target = (f"/mail/{stored[row.uid]}" if row.uid in stored
                      else url(account, folder, page=found.page, q=q, uid=row.uid))
            _row(row, target, to_whom)
        if found.total > S.PAGE_SIZE:
            first = found.page * S.PAGE_SIZE + 1
            with ui.row().classes("w-full items-center justify-between mf-folders__pager"):
                newer = ui.button("Newer", icon="chevron_left", on_click=lambda: ui.navigate.to(
                    url(account, folder, page=found.page - 1, q=q))).props("outline no-caps")
                ui.label(f"{first}–{first + len(found.rows) - 1} of {found.total}").classes("mf-legend")
                older = ui.button("Older", on_click=lambda: ui.navigate.to(
                    url(account, folder, page=found.page + 1, q=q))).props("outline no-caps icon-right=chevron_right")
            newer.set_enabled(found.page > 0)
            older.set_enabled(first + len(found.rows) - 1 < found.total)

    with body:
        _load(body, "Asking the mail server…", _fetch, _draw)


def _row(row: S.Row, target: str, to_whom: bool) -> None:
    link = ui.link(target=target).classes("mf-frow" + (" mf-frow--unread" if row.unread else ""))
    link._props["data-testid"] = "folder-mail"
    with link:
        ui.element("span").classes("mf-dot" + ("" if row.unread else " mf-dot--off"))
        with ui.element("div").classes("mf-frow__text"):
            with ui.element("div").classes("mf-frow__line"):
                who = row.who or "(no address)"
                ui.label(f"To: {who}" if to_whom else who).classes("mf-frow__who")
                ui.label(_when(row.date)).classes("mf-frow__date")
            with ui.element("div").classes("mf-frow__line"):
                ui.label(theme.clean_subject(row.subject)).classes("mf-frow__subject")
                if row.has_files:
                    ui.icon("attach_file", size="16px").classes("mf-frow__clip").tooltip("Has files")


def _open_mail(store: Any, acct: Any, folder: str, uid: int, label: str, back: str,
               moved_away: Callable[[], None]) -> None:
    ui.button(label, icon="arrow_back", on_click=lambda: ui.navigate.to(back)).props(
        "flat no-caps dense").classes("mf-folders__up")
    body = ui.column().classes("w-full mf-folders__pad").style("gap: 12px")

    def _draw(mail: S.Mail | None) -> None:
        if mail is None:
            _gone(label, back)
            return
        known = S.stored_ids(store, acct.name, folder, [(uid, mail.message_id)])
        if uid in known:  # MailForge has it: its own reader, and Back skips this address
            ui.run_javascript(f"location.replace('/mail/{known[uid]}')")
            return
        _reader(store, acct, folder, mail, label, back, body, moved_away)

    with body:
        _load(body, "Opening the mail…", lambda: S.read_mail(acct, folder, uid), _draw)


def _gone(label: str, back: str) -> None:
    with theme.empty("mail", "This mail is no longer here",
                     f"It was moved or deleted on the mail server, or {label} itself is gone."):
        ui.button(f"Back to {label}", on_click=lambda: ui.navigate.to(back)).props(
            "unelevated no-caps color=primary")


def _reader(store: Any, acct: Any, folder: str, mail: S.Mail, label: str, back: str, box: Any,
            moved_away: Callable[[], None]) -> None:
    theme.subject_label(mail.subject, full=True, style="font-size: 19px; font-weight: 750")
    with ui.column().classes("w-full").style("gap: 2px"):
        sender_name = next((n for n, _a in getaddresses([mail.sender]) if n), "")
        for name, value in ((f"From {sender_name}".strip(), mail.sender), ("To", mail.to), ("Cc", mail.cc)):
            if value:
                theme.copyable_addresses(value, prefix=name, style="font-size: 13px")
        ui.label(f"{mail.date.astimezone():%Y-%m-%d %H:%M} · in {folder}").classes("mf-legend")

    if mail.role == "drafts":
        def _continue() -> None:
            try:
                draft_id, refused = continue_draft(store, acct, mail)
            except Exception as e:  # noqa: BLE001
                log.warning("folders: a draft could not be taken over (%s)", type(e).__name__)
                ui.notify(f"Not opened: {e}", type="negative", multi_line=True)
                return
            if mail.in_reply_to and store.get_draft(draft_id)["about_message_id"] is None:
                ui.notify("It answers a mail MailForge does not have, so it goes out as a new mail.",
                          type="warning", timeout=8000)
            for name, why in refused:
                ui.notify(f"{name}: {why}", type="warning", timeout=0, close_button=True)
            ui.navigate.to(f"/compose?draft_id={draft_id}")

        with ui.row().classes("items-center").style("gap: 8px 12px"):
            ui.button("Continue writing", icon="edit", on_click=_continue).props(
                "unelevated no-caps color=primary data-testid=folders-continue")
            ui.label("Opens a copy in MailForge. The draft on the mail server stays as it is.").classes("mf-legend")
    elif folder.upper() != "INBOX":
        async def _move() -> None:
            move.props("loading")
            try:
                moved = await run.io_bound(S.move_to_inbox, acct, folder, mail)
            except Exception as e:  # noqa: BLE001
                log.warning("folders: move to Inbox failed (%s)", type(e).__name__)
                move.props(remove="loading")
                ui.notify(f"Not moved: {e}", type="negative", multi_line=True)
                return
            if moved:
                registry.request_refresh(acct.name)
            if box.is_deleted:
                return
            if moved:
                moved_away()  # the counts changed
            box.clear()
            with box:
                if not moved:
                    _gone(label, back)
                    return
                with theme.empty("move_to_inbox", "Moved to Inbox",
                                 "MailForge is fetching it now and screens it like any new mail. "
                                 "It shows up in your Inbox, where you can answer it."):
                    ui.button("Go to Inbox", on_click=lambda: ui.navigate.to("/mail?filter=now")).props(
                        "unelevated no-caps color=primary")
                    ui.button(f"Back to {label}", on_click=lambda: ui.navigate.to(back)).props(
                        "flat no-caps color=primary")

        with ui.row().classes("items-center").style("gap: 8px 12px"):
            move = ui.button("Move to Inbox", icon="move_to_inbox", on_click=_move).props(
                "unelevated no-caps color=primary data-testid=folders-move")
            ui.label("To answer it in MailForge, move it to the Inbox.").classes("mf-legend")

    _body(store, mail)
    if mail.attachments:
        _attachments(mail.attachments)


def continue_draft(store: Any, acct: Any, mail: S.Mail) -> tuple[int, list[tuple[str, str]]]:
    """A draft begun in another program, as a draft here: ``(its id, [(file, why not taken)])``.
    An answer to a mail MailForge has stays an answer to it."""
    about = store.conn.execute(
        "SELECT id FROM messages WHERE message_id=? AND purged_at IS NULL LIMIT 1", (mail.in_reply_to,)
    ).fetchone() if mail.in_reply_to else None
    kind = "reply" if about is not None else "new"
    draft_id = store.ensure_blank_draft(acct.username, acct.site_id, kind=kind,
                                        about=int(about["id"]) if about is not None else None)

    def _plain(header: str) -> str:
        return ", ".join(a for _n, a in getaddresses([header]) if a)

    text = mail.text if mail.text.strip() else html_render.extract_text(mail.html)
    store.autosave_draft(draft_id, from_addr=acct.username, recipient=_plain(mail.to), cc=_plain(mail.cc),
                         bcc=_plain(mail.bcc), subject=mail.subject, body=text.replace("\r", ""), expect_rev=0)
    refused = []
    for f in mail.attachments:
        try:
            store.add_draft_attachment(draft_id, f.name, f.payload)
        except DraftFileError as e:
            refused.append((f.name, str(e)))
    return draft_id, refused


def _body(store: Any, mail: S.Mail) -> None:
    """The same two safe views as the reader of a collected mail."""
    is_html = not mail.text.strip()
    norm = normalize.normalize_email(
        mail.html if is_html else sanitize.prefer_plain(mail.text, None), is_html=is_html)
    text = norm.text or "(no text content)"
    links = [links_ui.analyze(*link) for link in norm.links]
    risky = mail.role == "junk"
    revealed = {"on": False}

    @ui.refreshable
    def _words() -> None:
        if revealed["on"]:
            links_ui.render_revealed(text, links)
        else:
            markdown_ui.plain_text(text)

    def _reveal() -> None:
        revealed["on"] = True
        _words.refresh()

    def _text_view() -> None:
        if links and not revealed["on"]:
            dialog = links_ui.warning_dialog(links, risky=risky, on_confirm=_reveal)
            ui.button(f"Show links ({len(links)})", icon="link", on_click=dialog.open).props(
                "outline no-caps dense")
        _words()

    TV.message_body(store, {"raw_html": mail.html or None, "from_addr": mail.from_addr},
                    render_text=_text_view, links=links, risky=risky,
                    on_links_revealed=lambda _count: None)


def _attachments(files: list[S.Attachment]) -> None:
    with ui.card().classes("w-full bb-card").style("padding: 8px 12px; gap: 2px"):
        ui.label(f"Attachments ({len(files)})").style("font-weight: 700")
        for item in files:
            def _preview(a: S.Attachment = item) -> None:
                file_viewer.open_panel(a.name, len(a.payload), lambda: a.payload)

            def _download(a: S.Attachment = item) -> None:
                ui.download.content(a.payload, filename=a.name, media_type="application/octet-stream")

            with ui.row().classes("w-full items-center mf-folders__file"):
                ui.icon("image" if item.content_type.startswith("image/") else "description",
                        size="18px")
                with ui.column().classes("col").style("gap: 0; min-width: 0"):
                    ui.label(item.name).style("font-weight: 600; font-size: 13px; overflow-wrap: anywhere")
                    ui.label(size_label(len(item.payload))).classes("mf-legend")
                ui.button("Preview", on_click=_preview).props("outline no-caps dense").classes("mf-act")
                ui.button("Download", icon="download", on_click=_download).props(
                    "flat no-caps dense").classes("mf-act")
