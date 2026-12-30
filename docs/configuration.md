# Configuration

Everything lives in one TOML file:

| OS | Path |
|---|---|
| Linux | `~/.config/mailforge/config.toml` (data in `~/.local/share/mailforge/`) |
| Windows | `%LOCALAPPDATA%\mailforge\config.toml` (data in the same folder) |

Set `MAILFORGE_HOME=/some/dir` to relocate both (`<dir>/config`,
`<dir>/data`) — that is how demo mode isolates itself. Any setting can also come
from the environment with the `MAILFORGE_` prefix and `__` nesting
(`MAILFORGE_SECURITY__QUARANTINE_THRESHOLD=0.9`). **Passwords are never
stored here** — they go to the OS keyring.

```toml
[[imap_accounts]]
name = "support"                 # unique label; also the keyring service name
site_id = "main"                 # must match a [sites.<id>] entry
host = "imap.example.com"
port = 993
username = "support@example.com"
auth_method = "password"         # or "xoauth2"
folders = ["INBOX"]
poll_interval_s = 30
# optional per-account SMTP override (mailbox on a different provider)
smtp_host = ""
smtp_port = 587
smtp_starttls = true
auth_server = ""                 # your provider's name in Authentication-Results; set = only its checks count
signature = ""                   # this mailbox's signature; empty = the [compose] one
signature_new = ""               # what new mail starts with: a name from below, "None", or "" = the one above
signature_reply = ""             # the same for replies and forwards; "" = as new mail
# signatures = [{ name = "Short", text = "Alex" }]   # more of them; written by Settings > Mailboxes

[smtp]                           # global relay used when an account has no override
host = "smtp.example.com"
port = 587
username = "support@example.com"
starttls = true

[sites.main]
name = "Northwind Studio"        # display name; fills {{site_name}}
guidance = "Do not invent prices, stock, availability, or delivery dates."
screening_mode = "standard"      # or "content_only" (see above)
triage_guidance = ""             # extra policy text shown to the triage prompt

[compose]
signature = "Alex"               # fills {{signature}} in templates and the composer

[llm]
lm_studio_host = "127.0.0.1:1234"   # any OpenAI-compatible server (StudioForge gateway, not the :8080 panel); "https://host:port" keeps TLS
api_key_env = "MAILFORGE_LLM_API_KEY"  # sent as Authorization: Bearer; STUDIOFORGE_API_KEY is the fallback
chat_model = "your-chat-model"
embedding_model = "your-embedding-model"
embedding_base_url = ""           # where embedding_model runs when it is not the server above, e.g. "http://127.0.0.1:8081/v1"; this machine or your own network only
embedding_key_env = ""            # variable with that server's key; the chat server's key is never sent there
# Against StudioForge both ids are `publisher/repo/stem`; run `mailforge llm-check` to verify them.
ttl_seconds = 1800
context_length = 8192
primary = "local"                 # or "api": a hosted model does chat work (set in Settings, AI)
api_preset = ""                   # minimax | deepseek | openai | openrouter | custom
api_base_url = ""                 # https (plain http only on loopback or a private network)
api_model = ""
cloud_key_env = "MAILFORGE_CLOUD_API_KEY"  # optional override; the key normally lives in the keyring
fallback_to_local = true          # use the local server when the API fails (e.g. 402)

[security]
require_human_approval = true    # invariant: must stay true
autosend_allowed = false         # invariant: must stay false
quarantine_enabled = true
quarantine_threshold = 0.85
prompt_guard_threshold = 0.85
recipient_allowlist_domains = []
recipient_block_domains = []
link_allowlist_domains = []
approvals_per_hour = 60
attachment_max_bytes = 15728640
attachment_max_count = 25
server_delete_mode = "trash"     # trash | expunge | off — what a delete does
                                 # to the copy on the mail server
trash_retention_days = 60        # how long deleted mail is kept before it is
                                 # destroyed (spam/scam is never held)

[style]
style_guide_paths = []           # documents embedded by `mailforge ingest`
context_doc_paths = []
tone = "professional"

[openclaw]                       # optional link to an external agent system
enabled = true
prompt_override_dir = ""         # default: <config dir>/prompts
heavy_lift_base_url = ""         # any OpenAI-compatible endpoint; "" => local only
heavy_lift_model = ""
heavy_lift_key_env = "MAILFORGE_HEAVY_KEY"
agent_send_enabled = false       # no longer used: the bridge has no send action

[ui]
port = 0                         # 0 = a random port, chosen once and remembered; a number pins it
                                 # (clients that cannot read the data folder need a fixed address;
                                 # MAILFORGE_UI_PORT in the environment still wins)

[api]
allow_remote = false             # the agent API answers only plain loopback requests (docs/api.md)

[translation]                    # non-English mail, translated for display only
enabled = true
held_mail = false                # true: your local model may translate mail held for review too
backfill_days = 14
max_chars = 4000
local_only = false               # true: never send mail text to an API model for this
```

`db_path` may be set at the top level to move the SQLite database.

### Sites

A *site* is one brand/business. Every mailbox belongs to exactly one, and
retrieval, templates and the bridge are all site-scoped. Adding a site is
config-only — the database migrates itself on the next start:

```toml
[sites.shop]
name = "Acme Workshop"
guidance = "Never invent prices, stock, lead times, or delivery dates."
screening_mode = "content_only"
```

Sites also carry the knowledge-handbook keys used by
`mailforge references-refresh`, which builds one canonical, indexed
handbook per site from your own source material:

| Key | Meaning |
|---|---|
| `knowledge_root` | Directory of source pages the handbook is built from |
| `knowledge_pages` | Explicit list of pages to include (overrides discovery) |
| `knowledge_required_pages` | Pages that must be present, else the build reports an error |
| `knowledge_exclude_patterns` | Glob/regex patterns to leave out (drafts, private notes) |
| `knowledge_intro` | Optional sentence introducing the full-text section |
| `policy_file` | A policy/rules document merged into the handbook |
| `site_url` | Public site URL used for links in the handbook |
| `openclaw_workspace` | Folder that also receives a copy of `SITE-HANDBOOK.md` |

### The optional agent link

The app is a stand-alone client — with no external agent system present it is
fully functional on your local LLM server. When one is present:

- **Prompt updates** — drop updated `<name>.txt` templates (`system_planner`,
  `system_worker`, `classify`, `draft`, `revise`) into the prompt-override dir
  (`<config dir>/prompts/`, or `MAILFORGE_PROMPT_DIR`); they win over the
  packaged defaults with no restart. `openclaw.enabled = false` ignores them.
- **Heavy lifting when online** — point `heavy_lift_base_url` at any
  OpenAI-compatible endpoint (`https`, or plain `http` on this machine or a private
  network); when set *and reachable* the draft step uses it,
  and on any error it falls back to the local model.
- **The bridge** — `mailforge bridge <action> --site <id>` speaks JSON on
  stdin/stdout, but it no longer opens the mail store: it calls the agent API
  (`/api/v1`, see [api.md](api.md)) **as one agent, with that agent's key**
  (`MAILFORGE_AGENT_KEY=mfk_...` or `--key-file <file>`; `--url` or `MAILFORGE_URL`
  when the address is not `127.0.0.1` on the UI's port). Without a key it refuses
  and says how to make one: `mailforge agents add <name> --preset reader
  --mailbox <mailbox> --key-file <file>`. What an action may do is decided by
  the agent's grants (per mailbox, per capability), not by the command: the
  actions are the same as before (`status`, `list`, `get`, `propose`, `revise`,
  `daily-brief`, `weekly-summary`, `reference-search`, `notes`, `note-add`, the
  draft actions (also `draft-attach` with `--file` and `--name`, and
  `draft-detach`), `mark-read`, `archive`, `trash`, `flag`, `attachments`, `outbox`,
  `sent`, `trash-queue`, `config-summary`, `activity` and the site guidance), and
  `author` is ignored: the key says who is acting. `--site` limits a call to that
  site's mailboxes; on a site with several granted mailboxes the mailbox-wide
  actions (`list`, `drafts`, `trash-queue`, `compose`) take a `mailbox` field.
  Quarantined and screened-out messages are **metadata only**; eligible bodies
  come wrapped in explicit untrusted-content markers with a content-policy field.
  The API cannot send, purge, release quarantine, forward, or reach credentials,
  the filesystem or a shell.
- **The port** — the UI and the API share one port. `[ui] port` (or
  `MAILFORGE_UI_PORT`) pins it, so a client that cannot read MailForge's data
  folder (an OpenClaw plugin in a sandbox) can be given `baseUrl =
  http://127.0.0.1:<port>`. Left at 0, the port is random and stored in the data
  folder.
- **Agent compose** — `compose` (`to`, `subject`, `body`, optional `from` =
  one of the site's mailboxes) saves a *new* email as a draft in Compose →
  Drafts and never sends it (`from` names the mailbox, which the agent must hold the
  `draft_new` grant on). Content guardrails apply (an explicitly blocked
  recipient domain still refuses); `openclaw.agent_compose_per_day` (default
  20, `0` = off) caps drafts per rolling 24 h. A human reviews and presses Send.
- **No agent send.** The bridge has no `prepare-send` / `send` action; every email is
  sent by a human in the MailForge UI. `openclaw.agent_send_*` keys are still read so old
  configs load, but do nothing.

---

