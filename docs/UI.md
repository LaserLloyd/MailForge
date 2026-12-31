# How the MailForge interface works

NiceGUI pages (Quasar underneath), drawn in Python. [STYLE-GUIDE.md](STYLE-GUIDE.md) has the rules for
looks and words; read it before a visible change.

| Change | Where (under `src/mailforge/ui/`) |
|---|---|
| Menu, header, page frame, MailForge's own styles | `theme.py` (`shell()`, `NAV`, `_CSS`) |
| The mail page: list, open mail, reply | `pages/mail.py`, `triage_view.py`, `presend.py` |
| Drafts, Sent, their shared bar | `pages/drafts.py`, `pages/outbox.py`, `triage_view.box_bar`; the Sent folder is read in `mail/sent_sync.py` |
| The conversation under a mail | `conversation.py`, `Store.conversation` |
| Contacts, printing | `pages/contacts.py`, `print_mail.py` |
| Server folders | `pages/folders.py`; the IMAP work is in `mail/server_folders.py` |
| A settings section | its file in `pages/settings/`; the list and search are in `__init__.py` there |
| Rows, saving, "Saved.", refused values | `settings_kit.py`, `static/mf-settings.css` |
| The save bar (settings panes and editors) | `settings_kit.SaveBar`; `autosave.EditorPart` for the editors; editor position in `theme.py` |
| Questions before a send or delete | `confirm.py` |
| Old addresses | `old_routes.py` |
| The themes in the list | `settings` in `forgeui.json`, then `cp forgeui.json src/mailforge/ui/forgeui.json`; a test compares them |

- Nothing sends without the person, and every page says so.
- NiceGUI redraws parts of a page: text someone is typing must survive it.
- A refused value stays in its field with the reason below it.
- Held and blocked mail is always loud: the danger colours with an icon.

Both editors save by themselves (`autosave.py`): about a second after a change, one write at a
time, into the draft's working copy, and `flush()` before an editor is taken off the page. Any new
way of leaving an editor without loading a page must call it and stay when it answers False.
To, Cc and Bcc in the new-mail editor complete addresses (`address_field.py`): a plain listbox
under the field, because a Quasar menu would take the focus from the input.

Both editors have a Files block (`draft_files.py`): Add files or drop them on it, then preview,
download, rename or remove each one. A file an agent added is marked "not yet allowed" and offers
Preview, Allow and Remove. A click on a name opens the preview panel (`file_viewer.py`) beside the
page, full screen when narrow: the file is drawn in a sandboxed frame, and a kind it cannot show
is offered as a download. While files upload, the block says "Uploading…" and Send… refuses; after
10 minutes without an answer from the browser it stops waiting.

Try it: `python scripts/scratch-instance.py` starts a throwaway copy with made-up mail. Test it:
`uv run pytest -q tests/unit/test_settings_standard.py tests/unit/test_ui_features.py`.

<!-- themeforge:start 3.0.0, generated: change CoreForge, not this -->
## Shared parts in this repository

Copied from CoreForge 3.0.0 into `src/mailforge/ui/static/ui-theme/`. **Never edit files there.**

| Part | Use it for | Directions |
|---|---|---|
| core | themes, buttons, fields, lists, dialogs, menus, toasts, settings | `src/mailforge/ui/static/ui-theme/parts/core.md` |

This app carries only these files of core: `ui-theme.js`, `ui-theme-base.css`, `ui-components.css`, `ui-theme.css`, `themes.json`, `adapters/quasar.js`, `adapters/quasar.css`.

- Read the one page above that you need, never the scripts and stylesheets themselves.
- Something else needed? `src/mailforge/ui/static/ui-theme/parts/index.md` lists every part; add its name to `parts` in `forgeui.json`.
- Colours, sizes and order on the page: only the `var(--...)` names in `core.md`.
- Wrong in a shared part? Fix it in CoreForge, then refresh. Needed only here? This app's own files.
- `python scripts/themeforge/check.py`: finds a copied file that was edited, is missing or is out of date.
- Update: `python -m forgeui refresh <this folder>` from a CoreForge checkout or the installed package. Undo: revert that one commit. `forgeui.lock.json` says what is here.
<!-- themeforge:end -->
