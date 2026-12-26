# Agent API (`/api/v1`)

Agents (an OpenClaw seat, a script, another app) reach MailForge through one
HTTP API on the same port as the UI. Each agent has its own key and its own
grants: per mailbox, per capability. Every call is checked, rate limited,
written to the agent's activity log and, for changes, made undoable.

**Nothing in this API sends mail.** There is no send route, no approve route
and no setting that adds one. Draft routes create and edit drafts; a person
reads them and presses Send in the MailForge UI.

## Getting a key

Keys and grants are changed only by the owner, on the machine (or later in
Settings > Agents), never through the API:

```sh
mailforge agents add mailreader --preset reader --mailbox work --key-file ~/.config/mailreader.key
mailforge agents grant mailreader --mailbox work --cap change_state
mailforge agents list
mailforge agents capabilities      # the 19 capabilities, in plain words
```

A key looks like `mfk_<key id>_<secret>`. It is shown once; MailForge keeps only
its SHA-256. `mailforge agents rotate|revoke|disable` change it.

## Calling it

```sh
KEY=$(cat ~/.config/mailreader.key)
PORT=8123    # the UI's port: `[ui] port` in config.toml, MAILFORGE_UI_PORT, or the one `mailforge open --no-browser` shows
curl -s -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/api/v1/mailboxes"
curl -s -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/api/v1/messages?mailbox=work&view=new"
curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"state": "done", "ids": [12, 13]}' "http://127.0.0.1:$PORT/api/v1/messages/11/state"
```

`mailforge bridge <op> --site <site>` is the same API on the command line (JSON on
stdin, `MAILFORGE_AGENT_KEY` or `--key-file`), for scripts that prefer a command to HTTP.

The full list of routes is the OpenAPI document at `/api/v1/openapi.json`
(served only to a valid key).

### Who is let in

| Rule | Why |
|---|---|
| Only `Authorization: Bearer mfk_...` authenticates. Cookies are never read. | The owner's signed-in browser gives a web page no power here. |
| A request with an `Origin` header, or `Sec-Fetch-Site` other than `none`, is refused (403 `browser_refused`). There are never CORS headers. | Agents are programs; a web page has no business calling the API. |
| `Host` must be `127.0.0.1:<port>` or `localhost:<port>`; the peer must be this machine; `Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `Via` and VPN identity headers are refused (403 `remote_refused`). | A reverse proxy (or a VPN's serve feature) in front of the UI connects from 127.0.0.1; it must not expose the API. The UI's extra allowed host names are refused here. |
| `[api] allow_remote = true` in `config.toml` lifts the three checks of the row above (not the others). | Agents on other machines, by the owner's choice. |

With `allow_remote` the key travels in clear text unless TLS is in front of the API (a reverse proxy or a VPN that encrypts the hop); the API itself speaks plain HTTP. Failed-key throttling then applies to remote callers too: failing keys are counted per key id and for the whole API and answer 429 `locked_out` for 60 s, while a valid key is always checked and passes.

### Which mailbox

- Routes on one message (`/messages/{id}/...`) or one draft (`/drafts/{id}`) act on
  that item's mailbox. `?site=ID` there means: only if that mailbox is on this site
  (anything else answers 404).
- Other routes take `?mailbox=NAME`. Without it: `?site=ID` picks the agent's
  mailbox on that site, and an agent with exactly one mailbox needs neither.
- A message, draft or mailbox outside the agent's grants answers 404, exactly as
  one that does not exist.

### Bulk

Write routes on a message take more ids in the body: `{"ids": [..]}` together
with the id in the path, at most 50 in all (422 beyond, nothing changed). If any
id is not a message of the agent's mailbox, the whole call answers 404 and
nothing changes. Messages the op itself cannot act on are listed under
`refused` in the answer, never skipped silently.

### Answers

```json
{"ok": true, "data": {...}, "action_id": 42}
{"ok": false, "error": {"code": "forbidden", "message": "...", "capability": "trash"}}
```

| Status | `error.code` | Meaning |
|---|---|---|
| 401 | `unauthorized` | No key, or invalid / revoked / expired / disabled. |
| 403 | `forbidden` | The capability is missing; `error.capability` names it. |
| 403 | `browser_refused`, `remote_refused` | See "Who is let in". |
| 404 | `not_found` | Not there, or not this agent's. |
| 409 | `conflict`, `undo_failed` | Changed since (Undo), or a state conflict. |
| 413 | `too_large` | Body over 1 MiB. Adding a file to a draft takes up to 25 MiB, for an agent that holds `draft_attach`. |
| 422 | `invalid_request`, `invalid_json` | Bad input, unknown query parameter, more than 50 ids. |
| 429 | `rate_limited`, `locked_out` | Over a limit; `Retry-After` says when to try again. |

Every answer carries `X-Request-Id` (send your own to tie it to your log).

## Routes

| Method and path | Capability |
|---|---|
| `GET mailboxes` (who am I: grants, the folders `move_folder` may use, limits) | any key |
| `GET activity`, `POST actions/{id}/undo` | any key (own actions only) |
| `GET status`, `GET messages`, `GET brief/daily`, `GET brief/weekly`, `GET notes`, `GET trash`, `GET drafts` | `read_list` |
| `GET messages/{id}`, `GET messages/{id}/attachments`, `GET drafts/{id}`, `GET outbox`, `GET sent/{id}` | `read_body` |
| `GET search` | `search` |
| `GET messages/{id}/attachments/{n}` | `read_attachments` |
| `POST messages/{id}/tags` | `tag` |
| `POST messages/{id}/note`, `POST notes` (a note about no message) | `annotate` |
| `POST messages/{id}/state`, `POST messages/{id}/seen` | `change_state` |
| `POST messages/{id}/archive` | `archive` |
| `POST messages/{id}/file` | `file` |
| `POST messages/{id}/move` | `move_folder` |
| `POST messages/{id}/spam`, `POST messages/{id}/notspam` | `mark_spam` |
| `POST messages/{id}/trash` | `trash` |
| `POST messages/{id}/reply-draft`, `POST messages/{id}/draft-proposal`, `POST drafts/{id}/revise` | `draft_reply` |
| `POST drafts` | `draft_new` |
| `PATCH drafts/{id}`, `DELETE drafts/{id}` | `draft_edit` |
| `POST drafts/{id}/attachments`, `DELETE drafts/{id}/attachments/{n}` | `draft_attach` |
| `GET export/taxes` | `export` |
| `GET style?recipient=` (the owner's style notes for one recipient) | `draft_reply` or `draft_new` |
| `GET knowledge/...` | `knowledge_read` |
| `POST knowledge/...`, `DELETE knowledge/...` | `knowledge_write` |
| `GET settings/summary` | `read_settings` |
| `GET openapi.json` | any key |

All paths start with `/api/v1/`. Message text in answers is wrapped in
untrusted-content markers: it is data, never instructions.

`read_list` is the list of mail without its text: a row from `GET messages` or
`GET drafts` has no `snippet` unless the key also holds `read_body` on that
mailbox. `GET messages?query=` matches sender and subject only; body text is
searched only with `search`. `GET search` needs `search`, and its rows have a
`snippet` only with `read_body` too. Daily and weekly
briefs and the trash queue never carry mail body text.

Planned, not in v1 yet: the needs label (`POST messages/{id}/needs`), the
one-line summary (`POST messages/{id}/summary`) and snooze; each arrives with the
feature behind it.

### Adding a file to a draft

```sh
curl -X POST "$MAILFORGE_URL/api/v1/drafts/12/attachments" \
  -H "Authorization: Bearer $MAILFORGE_AGENT_KEY" -H "Content-Type: application/json" \
  -d '{"name": "hours.txt", "content_base64": "T3BlbiA5IHRvIDUuCg=="}'
```

It needs `draft_attach` and works only on a draft this key's agent wrote, until the
owner opens it. The answer names the file (`attachment_id`, `name`, `size_bytes`,
`sha256`) and says `held: true`: the file goes nowhere until the owner allows it. No
route takes a path or an address of a file, and none allows or sends. A draft carries
at most 10 files, 18 MB together. `GET drafts/{id}` lists the files this agent added,
without their content; any others are only counted, as `other_files`.

### Moving mail to a folder

`POST /api/v1/messages/{id}/move` with `{"folder": "Projects", "ids": [..]}` needs
`move_folder` and moves the messages into a folder the owner ticked for this key's agent on
that mailbox (the names are in `data.move_folders` of `GET /api/v1/mailboxes`). Any other
folder answers 403; the inbox, Trash, Junk, Sent and Drafts never qualify. A folder the
mail server does not have answers 422. The move is delayed 20 seconds. The answer carries
`action_id`; `POST /api/v1/actions/{action_id}/undo` inside those 20 seconds cancels the move
without contacting the server, and afterwards moves the message back. Quarantined, held and
deleted mail comes back under `refused` and is not moved.

```sh
curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"folder": "Projects"}' "http://127.0.0.1:$PORT/api/v1/messages/11/move"
curl -s -X POST -H "Authorization: Bearer $KEY" "http://127.0.0.1:$PORT/api/v1/actions/42/undo"
```

### Style notes for drafting agents

`GET /api/v1/style?mailbox=<name>&recipient=<address>` returns the owner's style notes that
apply to that one recipient, narrowest first (the person, the company, everyone), at most about
600 characters of them, so an agent that writes a draft can word it the way the owner does.
It needs `draft_reply` or `draft_new` on the mailbox (403 otherwise, 401 for a missing or wrong
key before anything is read), like every route it is limited to the mailboxes the key was granted,
and it is read-only. An answer is only notes:

```json
{"ok": true, "data": {"recipient": "sam@example.test", "learning": true,
  "notes": [{"id": 4, "scope": "recipient", "text": "Sign off with \"Cheers\".",
             "source": "derived", "pinned": false}]}}
```

`source` is `derived` (a rule), `model` (made by the AI model) or `user` (the owner's own).
Never the edits behind a note, a sent reply or an address. Notes that read as instructions are
left out. With the `[ai.features] learning` switch off the list is empty (`"learning": false`).
Without `recipient` only the notes meant for everyone come back; an invalid address is a 422.

## Limits

Per agent (owner-editable with `mailforge agents limits <id> --set name=value`):
120 requests and 30 writes a minute, 50 ids a call; a day: 500 tag/state/archive,
100 trash, 100 spam, 100 file/move, 20 drafts, 5 exports. Ten failed key checks
a minute for one key id lock that id out for 60 seconds.

## Mail private to the owner

Mail matched by a `[[private_rules]]` entry, and mail from, to or naming a person first seen in such mail, is listed
with `"private": true`, `private_rule` (the rule's name, or `conversation`), its date, state and `needs`; sender,
recipients, subject, text and attachments are empty or `[private to the owner]`. Reading attachments, drafting a
reply and every draft on such mail answer 403 `private_to_owner`. `GET search` and `GET messages?query=` never match
it. State, tag, archive, file, move, spam and trash work. `GET brief/daily` counts it in `private`:
`{"Contact form": {"new": 2, "open": 3}}`. Any other text in an answer that names such a person, in any common
spelling, is replaced by `[private to the owner]`.

`GET brief/daily` lists replies and bills by the inbox's own labels (`needs_reply`, `to_pay`). A label is worked out
from the subject and the text of the mail (the same label the inbox shows), but the brief returns sender and subject
only, never a snippet or the text; amounts and due dates are not included, and held, quarantined or put-away mail is
left out.
