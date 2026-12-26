# Commands and demo mode

| Command | What it does |
|---|---|
| `mailforge demo` | Throwaway install seeded with fictional mail — nothing real is touched |
| `mailforge setup-wizard` | Interactive account / credential / config / DB setup |
| `mailforge account-add` | Add another mailbox without replacing existing configuration |
| `mailforge account-list` / `account-remove <name>` | Inspect / detach mailboxes (history is kept) |
| `mailforge users list\|add\|passwd\|delete` | The same mailbox logins under the verbs every forge uses; `account-passwd <name>` replaces one mailbox password |
| `mailforge unlock status\|reset` | Credential store: where it is and whether it opens; wipe it when its password is lost |
| `mailforge token show\|rotate` | Web-UI launcher URL; new keys that sign every browser out |
| `mailforge ui-pin set\|clear\|status` | PIN or password sign-in for the web UI (see [Sign in with a PIN or password](accounts.md#sign-in-with-a-pin-or-password)) |
| `mailforge serve` | Run the listener + agent + web UI |
| `mailforge serve --no-ui` | Headless (e.g. under the service) |
| `mailforge open` | Start the background service if needed, then open an authenticated browser session |
| `mailforge ingest` | Embed your style guides / context docs for retrieval |
| `mailforge references-refresh` | Rebuild the managed per-site knowledge handbooks. `--reindex` indexes every reference document again: do that after `embedding_model` or `embedding_base_url` changed, because entries made by another model give wrong matches. Stop MailForge, change the setting, run this, start MailForge. Style guides and context documents added with `mailforge ingest` are not covered |
| `mailforge bridge <action> --site <id> [--key-file F] [--url U]` | JSON stdin/stdout client of the agent API, as the agent whose key it is given (`MAILFORGE_AGENT_KEY`); refuses without a key. `draft-attach` takes `--file F` (a regular file, at most 18 MB) and `--name N` |
| `mailforge keys` | Every password and key by name and status, never a value (exit 1 when one is missing or refused); `keys set <id>`, `keys test <id>`, `keys remove <id>` |
| `mailforge private add\|list\|remove\|forget` | Mail private to you (a contact form, for example): agents and models never see who wrote it ([Safety](safety.md#mail-private-to-the-owner)) |
| `mailforge backup [--list]` | Snapshot the mail database now (checked; safe while the service runs), or list the snapshots |
| `mailforge restore <snapshot>` | Put a snapshot back; stop the service first. The present database is set aside, not deleted |
| `mailforge purge-trash` | Report the deletion queue; `--yes` runs the sweep now (`--now` ignores the holding period) |
| `mailforge rescreen [--site <id>] [--apply]` | Re-apply spam screening and category rules (e.g. GitHub) to stored mail; dry run by default |
| `mailforge triage-backfill` | Build the search index, previews and rule tags for stored mail (local, no model) |
| `mailforge search "<query>"` | Search stored mail like the search box (`--newest`) |
| `mailforge tag-cost` | Size (and, with `--price-in/--price-out`, cost) of a model pass over mail the rules left unsure; sends nothing |
| `mailforge trash-scan` | Read-only: what the provider's Trash and Junk hold, which of it is money mail, what is already gone |
| `mailforge trash-restore [--go]` | Move confident receipts/payments/bills/tax mail out of Trash (receipts and payments into their folders); logged, `trash-restore-undo --log` reverses |
| `mailforge taxes-export --year Y --out F.csv\|F.zip` | The Taxes view as a file |
| `mailforge audit-verify` | Verify the audit hash chain is intact |
| `mailforge health` | Print the running service's `/healthz` JSON (exit 0 only when every mailbox is healthy; a fresh install with no mailbox is `degraded`, 503) |
| `mailforge llm-check` | Is the LLM server reachable, is the API key accepted, are the configured model ids served? (exit 0 / 1 fix needed / 2 unreachable; default ids and overrides: see [Install](install.md)) |
| `mailforge eval-screening` | Leave-one-out replay of your own screening labels against the current rules |
| `mailforge service install\|start\|stop\|desktop` | Manage the background service / launcher |
| `mailforge redteam` | Run offline red-team suites (garak / promptfoo) |
| `mailforge version` | Print the installed version |

### Demo mode

`mailforge demo [--port N] [--no-browser] [--keep]` creates a temporary
application home (config + database) under your system temp directory, seeds ~25
fictional messages across two sites, and starts the normal UI against it. It
configures **no** IMAP account, so no mail is ever fetched or sent, and it never
opens your real config or database. The directory is deleted when you stop it.

---

