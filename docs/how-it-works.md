# How it works

How a message flows, the approval UI and the architecture.

## How a message flows

```
new mail (IMAP IDLE)
  → sanitize HTML → normalize unicode → strip invisibles → decode nested base64
  → symbolize links → save attachments (size-capped, disk-only, never to AI)
  → ingest injection score → QUARANTINE if >= threshold (no AI until released)
  → site screening → CONTENT, POTENTIAL SPAM, POTENTIAL ISSUE, or SPAM
       questionable/spam → sanitized human review only; no AI, no body over the bridge
       content/standard  → continue
  → spotlight-wrap (untrusted = data, never instructions)
  → plan freeze (policy + symbolic facts only — never raw content)
  → classify (typed category)
  → retrieve context (site-scoped: style guides, context docs, Knowledge library)
  → draft reply, when prepared drafts are on (recipient bound to the thread)
  → output guardrails (PII / secrets / URLs / toxicity / policy)
       PASS → PENDING  →  you Approve/Edit/Reject in the UI  →  SMTP send
       FAIL → BLOCKED  →  you are notified, nothing is sendable
  (LLM server down? → DEFERRED_NO_LLM, resumes automatically — no mail is lost)
```

---

## The approval UI

A localhost-only NiceGUI app with a theme picker in the sidebar (default Midnight
Gold; design tokens and component conventions live in **`docs/STYLE-GUIDE.md`**).
It fits phones, tablets and foldables (below 1100 px the sidebar becomes a drawer)
and can be installed as an app from the browser (PWA; nothing is cached offline):

- **Inbox (home)** — opens on **Today**: what needs you now, each with its reason
  (a bill and its date, a person and how long they have waited, mail you put away
  until today), mail you sent that got no answer, newsletters folded into one line,
  then everything else that is new. Rules only: no model, nothing is moved.
  **New** is mail you have not opened yet, grouped by day. Opening a message moves it to **Later**; **Done** clears it (New = the
  server's unread flag cleared, Later/Done = set; nothing else changes on the
  server). Tabs Today · New · Later · Done · Saved · Spam · Trash; tag chips with counts
  (Receipt, Payment, To pay, Tax, Compliance, People; the rest under More).
  Each row has one-tap buttons (Later, Done, Save, Spam, Delete, File; Not spam
  on spam), a selection bar for many rows, "select all Likely spam", keyboard
  keys and an Undo bar. The search box covers sender, recipients, subject, text
  and attachment names (local full-text index; `"phrase"`, `from:`, `tag:`,
  `has:attachment`, `before:`/`after:`, `is:`/`in:`; mail in Trash is left out unless you add `in:trash`). Messages show the sender's
  own layout in a sandboxed frame (no scripts, forms or remote images until you
  allow them) or as plain text. Under a message: Reply, Reply all (when there is
  anybody else on it; the sender goes in To, the others in Cc), Reply to other people…
  and Forward. A mail that asks for answers at another
  address says so. Mail you answered in another program moves to Done by itself.
- **Taxes** — one year's receipts, payments, tax and statement mail by month or
  vendor, totals per currency (read from the mail text, unverified), and CSV or
  zip export (CSV + rebuilt .eml + PDF attachments).
- **Dashboard** (`/dashboard`) — Received today / Unread / Needs reply / Needs
  action / AI drafts to review (plus Quarantined, Questionable and Filtered spam
  when non-zero), then *Needs a reply*, *Needs your action* and *Recent inbox*
  lists with bulk actions. Every chip and row is clickable.
- **AI Review** — state chips (Pending / Blocked / Deferred / Sent), tabs, live
  search over sender/subject/recipient/category, category and injection-risk
  badges, and red flags on external or first-time recipients. Updates push live
  over the WebSocket as mail arrives.
- **Your reply** — under the mail it answers: To and From with what is known about the
  address, Write and Preview, the text, and *Checks on this text* (first when a check
  found something, last when all are clear). Its last line is Redraft, Discard draft
  and Send…. As soon as the text differs from what you opened or last saved, a bar at the
  top offers Save and Discard changes. Send opens a pre-send check popup: hard
  failures (empty body, placeholders, an invalid or blocked recipient) hide Send;
  warnings, including an address you have never written to, need an explicit
  "I've read these warnings" tick. What you type is saved by itself about a second after
  you stop, and before the mail is closed or another opened; a line by the buttons says
  so, or says why it could not be saved, in which case the mail stays open.
- **An open mail** — Reply, AI draft, Done, Until and a More menu (Reply all, Reply to other
  people…, Forward, a template, Translate, Save, Spam, Delete, Flag for review), then one quiet line with what the
  mail needs and its tags. On a phone the buttons are a bar at the bottom that never
  covers the text. Formatted (sandboxed) or Text, an attachments card (download-only,
  never read by any AI), click-to-copy addresses, *Show links*, and a machine
  translation under non-English mail (plain text, display only).
- **The list** — Today, New, Later and Done in one row. **Filter** holds the rest:
  mailbox, tag, what a mail needs, changed by agents, Trash. A tick starts bulk Later /
  Done / Save / Spam / Delete / Restore, and every action has Undo. Save moves mail to
  **Saved**, never auto-deleted; Delete is reversible until its retention period is up
  (see **Spam and held** below). Press `?` for the keys.
- **New mail** — a mail of your own, kept as a draft until you press Send. To, with Cc and
  Bcc behind a button; all three complete addresses from the people you wrote to from
  MailForge and the senders you answered. It is saved by itself as you type, and a reload
  comes back to it. A forwarded mail's files are added with **Attach them**. Replies always
  go out through the mailbox that received the original, with that mailbox's signature. The Signature button above the text takes another one for this
  mail (Settings > Mailboxes holds them, and what new mail and replies start with).
- **Drafts** (`/drafts`) — every mail being written: your own, replies under a mail, and
  replies prepared by MailForge or an agent (tabs All, Yours, Prepared for you). Open one,
  delete one or several. A reply nobody typed in is not listed. Drafts stay on this
  computer, and nothing on the page can send.
- **Spam and held** — everything the screener held back from the AI, in three boxes
  ordered by how likely a message is to be a scam (*Potential spam* → *Likely
  scam or phishing* → *Confirmed spam*), plus the **Scheduled for deletion**
  queue with a countdown per message. Shift-click ticks a range, a click on a row opens
  a preview, and the first tick shows *Mark as spam & learn* / *Not spam* / *Delete*.
  A delete here skips the holding period and, unless `server_delete_mode` is
  `off`, removes the provider's copy too; if the mail server refuses or cannot
  be reached, the page says so and the next sweep retries.
- **Categories** — `[[category_rules]]` in `config.toml` file notification
  mail into its own View/Tag entry, out of the Inbox and away from every model,
  with a "Delete all" action. Defaults: GitHub (by sender), and Receipts,
  Payments and Site logins (by subject, only when the sender's domain
  authenticated and no forgery, phishing or spam check fired; never replies or
  forwards). A `[[category_rules]]` table replaces the default list. Security and
  account notices (new keys, tokens, sign-ins) are never filed; they stay
  visible for review.
- **Sent** — every outgoing message in one list: drafts an agent staged for
  approval and mail that was actually transmitted. Each row carries exactly one
  status (*not sent, awaiting approval*, *expired*, *sent*, *failed*, or an
  explicit "result unknown"); none of the uncertain states ever reads as sent.
  The page has no send control of its own. It shows Cc and Bcc, and
  the files, which open from here. Mail sent from another program is read from the Sent folder on
  the mail server every few minutes (the last twelve months at first, then everything new).
- **Conversation** (under an open mail) — what was received and sent in the same exchange, joined by
  the mails' own references, never by subject.
- **Folders** (`/folders`) — every folder on the mail server, read live: browse, search, open, and
  Move to Inbox to answer a mail here. In a Drafts folder, Continue writing opens a copy here.
- **Contacts** (`/contacts`) — your address book. To, Cc and Bcc complete from it first. No agent
  or model sees it.
- **Star** — the server's own flag, kept in step both ways every few minutes.
- **AI response workshop** — a right-side chat drawer: ask for a first response,
  give feedback ("shorter", "warmer"), review revisions, apply one explicitly.
  Applying never sends, and the applied text is re-checked by the guardrails.
- **Knowledge** (reference library) — upload TXT / Markdown / PDF / DOCX per site.
  Retrieval is bound to the receiving mailbox's persisted site, never to
  addresses or instructions inside an email.
- **Templates** — per-site response templates with a small, validated
  placeholder set (`{{first_name}}`, `{{site_name}}`, `{{signature}}`,
  `{{today}}`, `{{question}}`, `{{next_step}}`). A fresh database is seeded with
  a handful of neutral examples per site; edit or delete them freely — existing
  databases are never re-seeded.
- **Settings** — nine sections with a search (`/`): Mailboxes, AI, Writing replies,
  Inbox, Agents, Privacy and safety, Passwords and keys, Appearance, About. Switches and
  menus save at once and say so. A mail server is tested and saved as one group. A value
  that is refused stays in its field with the reason under it. Credentials and API keys
  stay in the keyring and are never displayed.
- **Activity log** (Privacy and safety) — the last 7 days of changes with Undo, and the
  chained-hash audit log, verified live on page load.
- **Models** (AI) — whether the model server answers and which models it serves.

## Learning from your edits

When a reply was drafted for you (by the model, an agent or a template) and you send it
changed, MailForge keeps the pair locally and works out short style notes by plain rules,
with no model call: your greeting and sign-off, sentences you cut or add, how long you write,
exclamation marks and emoji, your language. Two edits to one person make a note about that
person; a habit across two people at one domain, three edits across people in one kind of mail
or everywhere make a broader note. Up to 600 characters of the notes that apply (narrowest
first), and your last two replies to that person, go into the next draft prompt.

- **Model-assisted notes (optional, rare, capped).** When an AI model is set up, one request
  may be sent after 10 new edits (or after a day with at least 3), carrying up to 10 edits as
  short removed/added pieces: never a whole mail, an address, a greeting name or any mail that is
  held, quarantined or (for a hosted or platform model) not yet screened. A model note must cite
  at least two of the edits it was shown, passes the same privacy filter as every note, is
  dropped when it reads as an instruction, and is shown as *Model-made*. Notes are only added:
  yours and the rules' are never changed, a model note is used last, and a deleted one does not
  come back. `[ai.features] learning_daily_cap` (default 2) limits the requests a day; hosted and
  platform calls are counted, a model server of your own is not, and 0 means never ask a model.
  Agents with `draft_reply` or `draft_new` can read the notes that apply to one recipient
  (`GET /api/v1/style`, see `docs/api.md`).
- **Visible and yours.** Settings > Writing replies > *What drafting has learned* lists every note
  with how many edits it came from; each can be changed, pinned, turned off or deleted (a
  deleted note does not come back), an edit can be excluded, and *Forget everything* removes
  all notes and stored edits. The editor shows "Using N notes for this recipient".
- **Private.** Everything stays in the local database. A note never contains a web address,
  email address, phone number or account-like number, and nothing is learned from mail that
  is quarantined or held by screening.
- **One switch.** `[ai.features] learning` (Settings > AI). Off means nothing is stored and
  nothing is used. The step runs only after a send has gone out and can never block, delay
  or change a send: a failure is logged and ignored.

---

## Architecture

`src/mailforge/`: `config.py`/`secrets.py` (settings + keyring),
`accounts.py` (the single add/remove-mailbox path), `db/`
(schema + the only place SQL lives), `mail/` (IMAP/SMTP, sanitize, normalize),
`llm/` (bridge + structured output), `rag/` (chunk/embed/retrieve), `agent/`
(deterministic graph, planner, quarantined worker, restricted tools),
`security/` (the guardrail stack), `ui/` (NiceGUI app), `audit/` (hash-chain log
+ anomaly monitor), `knowledge/` (per-site handbooks), `api/` + `agents/` (the keyed agent
API), `bridge_cli.py` + `bridge_client.py` (the bridge ops and the
command-line client of the API), `service/` (systemd + WinSW), `demo.py` (demo dataset).

Paths resolve per-OS through `platformdirs`, so the same build behaves correctly
on Linux and Windows. `packaging/pyinstaller.spec` (folder mode, never one-file)
plus `installer/inno/mailforge.iss` are build skeletons for a Windows
installer; none is released yet, so use the Windows methods under Install.

---

