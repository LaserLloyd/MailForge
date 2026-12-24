# How the MailForge interface works

NiceGUI pages (Quasar underneath), drawn in Python. [STYLE-GUIDE.md](STYLE-GUIDE.md) has the rules for
looks and words; read it before a visible change.

| Change | Where (under `src/mailforge/ui/`) |
|---|---|
| Menu, header, page frame, MailForge's own styles | `theme.py` (`shell()`, `NAV`, `_CSS`) |
| The mail page: list, open mail, reply | `pages/mail.py`, `triage_view.py`, `presend.py` |
| A settings section | its file in `pages/settings/`; the list and search are in `__init__.py` there |
| Rows, saving, "Saved.", refused values, the save bar | `settings_kit.py`, `static/mf-settings.css` |
| Questions before a send or delete | `confirm.py` |
| Old addresses | `old_routes.py` |
| The themes in the list | `settings` in `forgeui.json`, then `cp forgeui.json src/mailforge/ui/forgeui.json`; a test compares them |

- Nothing sends without the person, and every page says so.
- NiceGUI redraws parts of a page: text someone is typing must survive it.
- A refused value stays in its field with the reason below it.
- Held and blocked mail is always loud: the danger colours with an icon.

Try it: `python scripts/scratch-instance.py` starts a throwaway copy with made-up mail. Test it:
`uv run pytest -q tests/unit/test_settings_standard.py tests/unit/test_ui_features.py`.
