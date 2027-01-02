# Changelog

All notable changes to this project are documented here. Dates are ISO-8601.
Published by Laser Lloyd — https://www.laserlloyd.com

## 0.19.1 — 2027-01-02

- Mail from the common newsletter and receipt builders is read in full. It was stored with no text (every wrapper is at font size zero), so search, tags, spam and screening saw only the subject. Mail already stored keeps the text it has.
- The amount of a receipt is its total, not its subtotal. Lines with both are read right too.
- Taxes cuts the year, and search cuts `after:` and `before:`, at your local midnight instead of UTC's.
- Deleting for good removes the AI summary with the text.
- One mail that a server move left without a number no longer stops every later permanent delete.

## 0.19.0 — 2027-01-01

- **One save bar.** It shows only while something differs from what is saved, stays at the top of what scrolls, and has Save and Discard. In Settings it saves the mail servers (all of them at once), a new mailbox or agent, a preset and the AI choice; the reason of a failed save is written in it and what you typed stays.
- **In the editors** it appears as soon as a new message or a reply differs from what was opened or last saved with it. **Save draft** left the footer; **Discard changes** puts the earlier text back (a new message that was never saved leaves no draft behind), also after "Apply this version". The draft still saves by itself.
- **Close** on Settings goes back to the page it was opened from.
- On a wide screen, opening a reply no longer scrolls the whole page and pushes the top of the mail under the header.
- The interface kit is now CoreForge 3.0.
- Leaving a Settings page while its bar shows asks first, on every pane as it did for mail servers. Mail you are writing never asks: it is saved by itself.

## 0.18.0 — 2026-12-31

- **Several signatures per mailbox.** Settings > Mailboxes: add signatures by name, and choose what new mail and what replies and forwards start with (also "No signature"). Both editors have a Signature button above the text to take another one for this mail.
- The choice stays with the draft. Another From mailbox brings its own signature of the same name, else its usual one. A signature you changed by hand is your text and is never replaced.
- Drafts written by the AI or an agent carry the default of the mailbox for their kind.
- Inserting a template keeps the signature in use, once, at the end.
- A star that the mail server refuses no longer stops a mail from being filed, and prints wait for their pictures.

## 0.17.0 — 2026-12-30

- **A star** on an open mail. Starred mail is under Filter, Starred, and `is:starred` finds it. It is the server's own flag, so a star set in another program shows here and the other way round.
- **Contacts**: names, addresses and notes, with Write, mail from them and mail to them. "Add to contacts" is in the More menu of a mail. To, Cc and Bcc complete from Contacts first. Agents and models never see them.
- **Print** in the More menu prints the mail without the app around it.
- **Continue writing** on a mail in the server's Drafts folder (Folders) opens a copy here, with its files and in its thread. The draft on the server stays as it is.

## 0.16.0 — 2026-12-30

**Drafts, Sent and folders**

- **Drafts and Sent stand beside Today, New, Later and Done**, on a phone too, and follow the chosen mailbox. Each has its own search, and a search in the inbox says how many mails match in the other two.
- **Sent also shows mail sent from other programs.** It is read from the Sent folder on the mail server every few minutes: the last twelve months at first, then everything new. Mail deleted there leaves Sent. Nothing is changed on the server, and agents and models never see it.
- **The files of a sent mail open** from Sent: preview or download.
- **An open mail shows its conversation**: what was received and what you sent, from any program.
- **A Folders page** lists every folder on the mail server: browse, search, open mail and its files without marking it read, and Move to Inbox to answer it. It is read live; nothing from it is stored, screened or given to a model, and agents have no route to it.
- **Add people** on a reply opens it in the full editor with To, Cc and Bcc; the text and the files come along.
- **Bold, italic, link and list buttons** above the text in both editors.
- **A send that failed says why in plain words**, is marked in Drafts, and leads from Sent back to its draft.
- "You haven't emailed this address before" and the address completion know the mail in the server's Sent folder.
- An answer names the first mail of its thread as well, so the next answer stays in the same conversation.
- Inserting a template no longer replaces what you had written: it goes above it.
- The Sent folder is found by the server's own mark, so its name may be in any language.

**Writing mail**

- **A Drafts page** in the menu after Inbox: your own mails, replies being written and replies prepared for you, with delete for one or several. A reply nobody typed in is not listed. `/drafts` is this page again (the "Draft ready" filter stays in Filter).
- **Autosave** in both editors, about a second after you stop typing and before you leave. A line says "Saved", or why not. Two windows cannot overwrite each other silently. Agents keep seeing only what you saved with Save draft.
- **Cc and Bcc** on a new mail. Reply all puts the sender in To and the others in Cc. "Reply to other people…" in the More menu lets you choose who gets the answer.
- **Address completion** in To, Cc and Bcc, from people you wrote to from MailForge and senders you answered.
- **Attach them** on a forward adds the files of the mail.
- **A reopened reply stays in its thread** and marks the answered mail when it goes.
- The new-mail page has Discard draft and a link to all drafts; its two lists of saved and sent mail are gone (see Drafts and Sent).
- The Sent page shows Cc and Bcc.
- Deleting a mail for good keeps a reply you wrote under it (in Drafts) and removes the files a draft took from it; the draft says so.

**Going back to 0.15.0:** it ignores the Cc and Bcc of drafts that are still open (check before you send one), and it does not show text that was only autosaved, not saved with Save draft.

## 0.15.0 — 2026-12-26

**Files on drafts**

- **You can send files.** New mail and replies have a Files block: add files or drop them on it, then download, rename or remove them. A draft carries at most 10 files, 18 MB together.
- **A preview panel** shows PDF, PNG, JPEG, GIF, WebP and plain text beside the page, in a locked frame that runs nothing from the file.
- The send dialog lists the files. Exactly those go out, or nothing does. Send waits while a file is uploading.
- **An agent may add and remove files on its own draft** with the new permission `draft_attach`, until you open the draft. **No existing agent gets it**, and no preset includes it. It can never send.
- **A file an agent added is held** until you allow it.
- Forward still passes on the text only. Files of a sent or discarded draft are kept 7 days.

**Safety**

- The "Show links" warning in the Formatted view lists the links that view will actually turn on, and marks hosts that are not in the saved link list.
- Links written in uppercase, or right after "(", a digit, "_" or a non-Latin letter, are now hidden behind `[link_N]` tokens as well. This applies to mail as it arrives: stored mail keeps addresses as they were at arrival.
- An agent with only `read_list` no longer sees the first lines of mail or drafts, or finds words that are only in the body. To see the first lines of a mail or draft an agent now needs `read_body`; to search the body it needs `search`.
- AI answers, agent-written templates, the draft preview and the preview of a new mail no longer show live links.
- One mail can no longer put "junk" on, or write summaries for, other mail in the same request: junk from a batch is asked about that mail alone, summaries go one mail per request (so the daily summaries cap now counts single mails), and model tags go one mail per request.
- orjson is kept out of lock-based installs and never loaded by the program, which uses Python's own JSON instead, until its open memory-safety advisories have a fix.
- The certificate list and HTML cleaner libraries have fresh minimum versions.
- The agent API shows a fixed sentence instead of the model's own words as a model screening reason, and strips delimiter look-alikes from other screening reasons.
- Signing out writes an audit entry only when the browser had a valid session.
- The "(host)" label after a link sits outside the link, so the mail's own style cannot hide where it goes.
- A local model server over plain http is accepted only on this machine or a private network, not on the open internet, also in the older `[llm] lm_studio_host` setting. Accepted are private and overlay addresses, names without a dot, and names ending in `.local`, `.lan`, `.internal`, `.home`, `.localdomain`, `.home.arpa` or `.ts.net`. Any other name needs https or its IP address; until then the local route is off and the log says so.

**A clearer look for the whole web UI.** Nothing was taken away: every setting saves the same key with the same value, and every action is still there.

**Mail**

- **An open mail shows its text high on the screen.** Reply, AI draft, Done, Until and a More menu are one row, and what the mail needs and its tags are one quiet line. On a phone the buttons are a bar at the bottom that never covers the text. Spam and Delete of an open mail are under More; their keys `!` and `#` work as before.
- **The list has one row of controls**: New mail, the tabs, one Filter button and search. Mailbox, tag, "needs", changed by agents and Trash are in Filter, and what is picked shows as a chip you can close. On a phone each row has Done and More.
- **The reply is one card**: the address with what is known about it, the text, the checks, and Send… at the end. When a check finds something it stands above the text.
- The Send confirm words a failed check as the problem it found, not by the name of the check.

**Settings**

- **Nine sections with icons, a hint each and a search** (`/`, arrows, Enter, Escape). Triage and Filing are one section, Inbox; the old addresses still work.
- **A value that is refused stays in its field**, with the reason under it and a button to put the saved one back. Before, what you typed was gone.
- **A mail server is saved as one group**: Test connection, Discard changes, Save changes. Before, each field saved alone, so a half-changed server was in use between two fields.
- A mailbox's password is changed on the mailbox itself. Add mailbox and Add agent open behind their buttons. A deleted style note can be put back with Undo.
- Facts are shown as facts, not as switched-off fields, and a command to run has a Copy button.

**Everywhere**

- Every page starts at the same left edge. Buttons, badges and headings are in sentence case. Buttons on a phone are at least 44 px high.
- **Release, Allow and Spam on held mail can be read in the light themes.** Their text was 1.5:1 on Paper; all text on 20 pages in six themes is now at least 4.5:1.
- **The shared look is ThemeForge 2.2.0, updated by one command.** Switches show a tick or a cross, so on and off are clear without colour. The copy in this repository holds only the files MailForge uses, `scripts/themeforge/check.py` checks it offline, and `docs/UI.md` says how to change the interface, update the copy and undo it.

## 0.14.0 — 2026-12-24

- **The model that searches your reference documents can have its own server** (`embedding_base_url`, `embedding_key_env` under `[llm]`), for example a small one on this machine. Not set: as before, the chat server. Only this machine or your own network is accepted, and the chat server's key is not sent there. After a change, stop MailForge, run `mailforge references-refresh --reindex` once and start it again.
- **On a model server that other programs share, a translation or a rewrite you click goes ahead** of background work (priority 1). Arriving mail and automatic translation wait their turn (3; they were sent as 2).
- **An automatic translation put off by a busy server is tried again later.** It counted as a failed try, and after three the mail stayed untranslated.
- `mailforge llm-check` names the embedding server and says when it does not answer.

## 0.13.0 — 2026-12-23

**Answering**

- **Reply all and Forward** in the reader. Reply all goes to the address the mail asks for (else its sender) and everybody else on it, without your own mailboxes. Forward starts with nobody in To and carries the text only; files that stay behind are named. Both open Compose: you read the text, see the exact addresses and press Send, as for any mail. Held mail offers neither.
- **A mail that wants its answer somewhere else says so** (its Reply-To differs from the sender), with a button to write there. Reply itself still goes to the sender. Agents do not see the address. Mail collected before this version does not show it.
- **Mail you answered in another program moves to Done**, once, from the server's "answered" mark. It counts as one change with Undo. The first check after the update also settles older mail that was answered elsewhere, except what you put in New or Later yourself. A mail you put back, or put away until a day, stays where you put it.

**Undo**

- Settings > Privacy and data > Activity lists the changes to your mail of the last 7 days, yours (from this version on) and the agents', each with Undo. An Undo is refused when anything was decided about the mail since, such as a spam mark or a tag of yours; before, it could take that back too. The full-page view of a mail has the Undo bar too.
- Revoking an agent's last key, or switching the agent off, also takes back the folder moves it queued in the last minute that the server has not done yet.

**Safety**

- **A forward or a quoted answer of mail private to you is private too**, also when no listed address is in it: no agent sees the draft or the sent copy. A rule added later also learns the address in Reply-To.
- **A mail whose formatted part says something else than its plain text** is screened on both. Before, only the plain part was read by the screening while you saw the other one. More such mail may land in review.
- **Your provider's checking server** can be picked for each mailbox (`auth_server`). Then only that server's SPF, DKIM and DMARC results are believed, also where a sender wrote some himself. Not set: as before.
- The heavy-lift endpoint is refused over plain `http` on an internet address, and its calls for arriving mail count against the daily limit when it is on another machine.
- A refused mailbox password is reported as that. Before, the sign-in went on to a second method without reading its answer.
- A send cut off by a stop comes back as a draft at the next start, no longer ten minutes later. As before, nothing is resent and the next Send warns first.

**Everything else**

- After a mail server renumbered a folder, mail without a Message-ID is found again by sender and date.
- When mail cannot be stored because the disk is full, the inbox and `mailforge health` say so. Before, the mailbox kept reading "checked" while mail waited on the server. Nothing is lost: it is collected once there is space.
- A damaged mail database stops the start with one plain message that names the restore commands, not a traceback.
- A copy that could not be stored in the Sent folder says why in plain words. The DeepSeek preset uses the current model name.
- **Tests.** `tests/drive/` starts the real service against a mail server, a password store, a model and a disk that fail on demand, and checks what a person sees.

## 0.12.0 — 2026-12-23

**Security: update from 0.11.0.**

- **An agent with only the `tag` permission could run script in the owner's page**, through the reason text of a tag, and so act as the owner. Text from outside is no longer built into element properties anywhere, and a test checks that.
- **Mail goes to exactly the addresses the Send confirm shows.** A recipient field such as `x@one.example <y@two.example>` showed one address and went to the other; `a@…; b@…` showed two and went to one. An address with invisible characters is refused.
- **A send whose result is unknown is never called "Not sent".** When the connection drops after the text was handed over, or MailForge stops mid-send, the result is recorded as unknown and the next Send warns first. A mail the server accepted is never offered again, whatever state its draft is in. Nothing is sent when it cannot be recorded first. Stopping MailForge in the middle of a send no longer marks the draft as sent.
- **Mail text stays data in every prompt.** Chat control tokens and look-alikes of the data markers are removed before a request leaves, and links a model invents are blocked.

**Which mail a model reads**

- **Mail held for review reaches no model.** Translating it was on by default, against the documentation. The new switch is `translation.held_mail`, off; the old `include_held` is ignored.
- **Prepared drafts obey their switch**, "Prepare reply drafts ahead of time", which is off by default and was ignored until now. If you want them, switch it on.
- **A hosted service or platform only gets arriving mail the screening recognised as about your site.** The rest of the ordinary mail goes there only with the new switch "Let a hosted service read all ordinary mail". A local model is not affected. The same rule now holds for model tags and for a heavy-lift endpoint on another machine, and "No AI" also stops model tags.

**Keys**

- The key of a local model server can be saved, tested and removed under Settings > Keys (`mailforge keys set model:local`). An environment variable still wins. A changed model key is used at once, and a key that was locked away at the start is read as soon as the password store opens.
- A saved key is never tried on another service: choosing one asks for its own key.
- Test no longer accepts a wrong key from a service that shows its model list to anyone: it sends one made-up word to the model, and says so when a key could not be confirmed.

**Everything else**

- **Collecting mail.** A message that cannot be parsed no longer blocks the mailbox or vanishes: it is stored with what could be read, held for review. A few kilobytes of crafted text no longer stall collection.
- **An outage of a hosted model** no longer makes MailForge give up on mail after half an hour, or spend the day's limit on retries.
- **Deleting and moving on the server** is refused when the folder was renumbered. A second delete starts a new holding period.
- **Asking first.** Releasing quarantined mail, teaching the spam filter, discarding a draft and deleting a saved draft or template ask. Undo refuses, with a reason, when the mail changed since.
- The Send confirm lists "Nothing copied from someone else's emails" only when it could compare. The audit log no longer holds the subject of mail you write, and `audit-verify` notices rows removed from its end. Agents may add 50 notes a day.
- Reply scrolls to the editor. Backups work on Windows.
- **Tests.** 52 attacks and 17 harmless look-alikes run through the real ingest and drafting with a model that obeys the attacker (`tests/fixtures/adversarial/`).

## 0.11.0 — 2026-12-23

- **Today is the first screen.** It lists what needs you now, with the reason on each row: bills by due date (overdue ones marked), people waiting for an answer and for how long, official mail nobody has dealt with, and mail you asked to have back. Then the mail you sent from MailForge that asks something and got no answer in 3 days, newsletters and ads folded into one line (Show, All done, Stop them), and the rest of New. It is worked out from stored mail by rule: no model, nothing moved, nothing sent. New, Later and Done are unchanged and one tab away.
- **People you have not written to count as people.** A mail from a company or private domain that greets you or signs off, has no mailing-list headers and does not read like a form letter gets the People tag, so a question in it shows as Reply. Before, only known correspondents and free-mail addresses did. Stored mail is re-tagged once, locally; your own tags and labels stay.
- **Later until a day.** "Until…" (key `b`) puts a mail away until tomorrow, the weekend, next week or any date; it comes back in Today on that day. Undo works.
- **Triage without page loads.** A mail opens in place; Done, Later, Save, Spam and Delete on the open mail go straight to the next one (Settings > Tags and quick picks can switch that back to the list). A mail the app opened by itself stays New until it has been on screen for three seconds. Undo returns to the mail it was about. The browser's Back button closes the open mail. New keys: `a` answer, `b` until, `Esc` back, `?` the list of keys.
- **A calmer list, and a real phone layout.** Row actions are plain words on one line (with a mouse they appear on the row under the pointer). On a phone the open mail gets the whole screen, its text comes first and Reply, Done, Until, Save, Spam and Delete sit at the bottom edge; tapping a sender's name in the list opens the mail instead of copying the address.
- **Newsletters** (`/senders`): one line per sender with how many mails came in 90 days, Clear (Done, with Undo) and Unsubscribe (opens the sender's page or prepares a mail; MailForge contacts nobody). It remembers when you asked and says when mail keeps coming.
- **Mailbox trouble in plain words**, above the list and on a phone too: which mailbox, since when, why, and what happens next. A locked password store is looked at again every 30 seconds instead of backing off for minutes, and Settings opens at once while it is locked.
- **A renumbered folder repairs itself.** When the server resets UIDVALIDITY, stored mail is matched again by Message-ID and what arrived meanwhile is collected. Until now new mail could be missed until the account was re-synced by hand.
- **Keys** (Settings > Keys, `mailforge keys`): every password and key by name and status (saved, missing, refused, store locked) with when it last worked; Replace tries the new value first and saves it only if it works; Test and Remove. Values go to the system keyring only and are never shown.
- **Backups.** A checked snapshot of the database every day (7 kept) and before each new version (3 kept), `mailforge backup`, `mailforge restore`, and Settings > Privacy and data > Backups. Attachments and passwords are not in a snapshot.
- **Mail private to you.** A rule (`mailforge private add --name "Contact form" --from ... --subject ...`, or `[[private_rules]]`) names mail that carries somebody's address you need and nobody else may see, such as a website's contact form. Agents then see that such a message exists, when it came, which rule matched and what it needs, and can sort it; never who wrote it, the subject, the text or attachments. Agent searches do not match it, drafts and sent mail to that person are left out, and mail from, to or quoting that person is private as well. No model, local or hosted, is asked about it. Behind the rules, every agent answer and every model request is checked for those addresses in common spellings (escapes, "at/dot", base64) and withheld or not sent. Your own screens show everything. The daily brief counts such mail per rule (`private`).
- **The agents' daily brief** counts replies and bills by the inbox's own labels (`to_pay` is new), so it is right without a model. Same fields per mail as before; held and quarantined mail is not included in the new lists.
- **ThemeForge 2.1.** Dates of this year read "6 Dec".

## 0.10.0 — 2026-12-07

- **Search leaves out Trash.** Deleted mail no longer turns up in the search box, `mailforge search` or the agents' `GET /api/v1/search`; add `in:trash` to search it. Inbox, Saved and Spam are still searched.

- **Folder moves for agents, and the documentation.** `move_folder` is off for every agent until the owner picks folders: Settings > Agents and permissions lists the mailbox's folders (read from the server on request, cached for five minutes; the inbox, Trash, Junk, Sent, Drafts and any folder the server flags that way are never offered), the first ticked folder turns the permission on for that mailbox and the last one off, and the grid shows it with the usual warning. A move is delayed 20 seconds: Undo inside that time cancels it without touching the server, Undo afterwards moves the message back (checked against its Message-ID). A folder the server does not have is refused (422 when the cached list is fresh, otherwise the move fails and is recorded); held, quarantined and deleted mail is never moved. `GET /api/v1/mailboxes` lists the folders an agent may use (`move_folders`). The README follows the project README standard, with new guides `docs/agents.md` and `docs/ai-backends.md`, and `docs/api.md` describes the move route. Settings > Mailboxes no longer tells you to restart after adding a mailbox: its mail is collected from your next inbox visit. Version 0.10.0.

- **First-run setup.** While no mailbox exists the app opens `/setup` instead of an empty inbox: your mailbox (a provider table for Gmail, iCloud Mail, Fastmail, Yahoo Mail and generic IMAP, with the app-password hint; Outlook.com / Microsoft 365 say plainly "not supported yet"), the AI level (the same four-level choice as Settings > AI, default No AI; a model server found on localhost:1234, :11434 or :8080 with a real model list is offered), a sign-in PIN (can be skipped only when the UI is bound to this computer alone), and done. The password is checked against the incoming and outgoing servers (login only, no mail sent) before anything is saved; a wrong password saves nothing. The mailbox is added by the one function Settings > Mailboxes also uses, which now writes the keyring, the database row and `config.toml` as one step and undoes all three if any fails (a failed database write used to be ignored). A mailbox added while the service runs starts collecting at once. `[openclaw]` and OpenClaw wording is gone from the interface (the config key still reads). `docs/install.md` starts with first run, the four AI levels and the agents pointer; core imports without the `llm` extra (tested).
- **Clients use the API.** `mailforge bridge <op> --site <site>` is now a client of the agent API: it needs an agent key (`MAILFORGE_AGENT_KEY` or `--key-file`; without one it refuses and says how to make one), so every call is checked against that agent's grants and limits and written to its activity log; it no longer opens the mail store, and `author` is taken from the key. `[ui] port` in `config.toml` pins the UI/API port for clients that cannot read the data folder. The API gained `POST /api/v1/notes` (a note about no message) and `?site=` on message and draft routes (the item must be on that site). Version 0.10.0.dev2.
- **Inbox triage.** Home opens on **New** (unopened mail, grouped by day); New / Later / Done replace read/unread (opening = Later; Done = handled; New clears the server's unread flag, Later/Done set it). Existing mail migrates locally (unread = New, read in the last 14 days = Later, older/saved/deleted/spam = Done); nothing is moved on the server.
- **Search.** Local SQLite FTS5 index (trigram, so Japanese and partial words match) over sender, recipients, subject, text and attachment names; `"phrase"`, `from:`, `to:`, `subject:`, `tag:`, `has:attachment`/`has:pdf`, `before:`/`after:`, `is:`, `in:`, `account:`; best match or newest first; highlighted snippets. A tag word (receipt, invoice, 領収書…) also finds mail with that tag.
- **Automatic tags** by local rules (English and Japanese): Receipt, Payment, To pay, Tax, Compliance, People (main chips) and Statement, Renewal, Travel, Shipping, Account security, Newsletter / promo, Likely spam. Each has a confidence and a reason; amounts, currency, due date and vendor are extracted. One-tap edits are remembered per sender and never overwritten. Optional model pass for unsure mail (off by default; local server at background priority, or the API model).
- **Quick picks** on every row (configurable), multi-select bar, "select all Likely spam", keyboard keys, Undo for 12 s and afterwards from the action log. Spam teaches the sender; Delete only moves to Trash (spam is now purged only after a 15-minute Undo window).
- **Receipts / Payments folders** on the mail server: "File" moves a tagged message (UID MOVE, Message-ID checked, deferred so Undo cancels it); optional automatic filing for rule-sure new mail. **Taxes** page and CSV / zip export. `trash-scan` / `trash-restore` recover deleted money mail from the provider's Trash (logged, reversible); unsure finds wait under "Found in Trash".
- **Message display.** HTML mail is extracted to readable text (layout tables flattened, hidden preheaders, tracking pixels and "view in browser" lines removed; real data tables kept) and shown formatted in a sandboxed frame (allowlist sanitiser, CSP, no scripts/forms/external CSS, remote images and links only on request). Plain-text mail is never rendered as Markdown.
- **Fixes.** The service no longer prints or logs the sign-in token at start: it says the UI is up and how to get a sign-in link (`mailforge open --no-browser`; in Docker `docker compose exec app mailforge open --no-browser`). After any bulk action the selection clears and the bar hides, in every view (the All view kept rows ticked). The Plain text view reads `label (url)` instead of raw `[label](url)`. The Taxes CSV has a final `status` column: `paid` (receipts, payments), `unpaid` (To-pay invoices, not in the total), `not a payment` (tax forms, statements).
- **Six menu entries.** The menu is Inbox, Saved, Sent, Spam & held, Taxes and Settings. The Inbox page holds the New / Later / Done views (their addresses `/mail?filter=new|later|done` are unchanged) and "New mail" is a button on it, not a menu item; the mailbox switcher in the Inbox header shows each mailbox's New count (what the Dashboard showed). Sent is the old Outbox (`/sent`: waiting, in flight, sent and failed in one list). Old addresses redirect, query string kept: `/dashboard` to `/`, `/drafts` to `/mail?ready=1` (the "Draft ready" filter), `/detail/<id>` to the draft's mail with the draft open in the reader (or to `/compose?draft_id=` for a draft with no mail), `/outbox` and `/outbox/<kind>/<id>` to `/sent`. A menu order the owner saved with the old items keeps its intent (the Inbox takes the place of the first of Dashboard / New / Later / Done, Sent the Outbox's; AI Review and Compose drop out); Arrange menu and Reset order work on the six. Version 0.10.0.dev2.
- **Reader holds the editor; Send confirms.** Opening a mail with a draft opens the draft in the reader (edit in place, Save, Discard, Reply starts a draft there); Send... opens a confirm listing the recipients (first-time addresses marked and needing a tick), the subject, the body that will go out and, for an agent's draft, who wrote it and whether you have read it; the text sent must equal the text confirmed. Approval records carry the body hash, author and read tick. Compose is the same editor.
- **Agents and permissions (Settings).** Per-agent grid of capabilities by mailbox with a warning when a tick goes beyond read and tag, key shown once, rotate (optionally stop now), activity with Undo and a capped Undo-since; "Changed by agents" chip in the Inbox, agent chips on rows, History and Undo in the reader.
- **Web-UI secrets in their own folder.** The launcher key, the PIN/password hash and the cookie-signing secret (`ui_launcher_key`, `ui_pin`, `ui_storage_secret`) live in `<data>/private/` (0700, files 0600), with the port file `ui_port` (it says where `mailforge open` sends the launcher key, so whoever can rewrite it can redirect the key) and the record of which browser is signed in (NiceGUI's session store, which defaulted to `./.nicegui` in the working directory). A deployment can hide that one folder from other local processes (a sandbox, a container mount) that still read the mail store; a folder rather than single files, because the launcher key is replaced after every launch. The first start moves existing files there (atomic, once; the old paths are removed; the PIN and the cookie secret are kept). A start that cannot move them, or finds the folder unsafe (a link, another owner), refuses to run and says why. Browsers sign in once more after the upgrade (the session store starts empty). Tools that read the launcher key or the port directly must read `private/ui_launcher_key` and `private/ui_port`.
- **Settings on the shared standard.** Settings is now a section list (with a search box that jumps to the row) and one pane per section: Mailboxes, AI, Drafting, Tags and quick picks, Filing and taxes, Appearance, Privacy and data, About. Every pane is built from the same parts as the DisPatch settings (intro line, one status band, titled sections of rows, closed Advanced drop-downs, switches that apply at once, one primary button per form card); a refused save puts the old value back and says why beside the row, and secret fields are always empty. Same settings as before, nothing added. Templates, Knowledge, Activity and Models moved out of the menu into Settings (Drafting, Privacy and data, AI); their old addresses (`/templates`, `/references`, `/knowledge/<site>`, `/activity`, `/models`) redirect. The vendored ThemeForge bundle is 2.0.1.
- **AI settings pane.** Settings > AI is now one choice with four levels, each with a sentence: No AI, Local model, Hosted service, Platform. A status band says the current level and where mail text goes; the chosen level shows its own form (address, model, key that never comes back to the page, Test, Save). A hosted or platform level cannot be saved until Test has passed for exactly those settings and you have confirmed a dialog that lists every field that would leave this computer (quarantined and held mail never does). Features (model tags, needs, summaries, prepared drafts, learning, translation) are switches; the fallback, the time limit and the context length sit under Advanced. Everything saves to `[ai]` and keeps the older `[llm]`, `[tagging]` and `[translation]` keys in step; the running app follows a saved choice at once. With No AI nothing asks any model server for anything (chat, probes, model lists, embeddings). When the chosen model is not answering the header says "AI unavailable, using rules" and mail keeps working. New key `[ai] timeout_s`; a platform key lives in the keyring entry `llm/platform` (or the variable named by `[ai.platform] key_env`). Form fields now keep what you type while the page updates.
- **What each mail needs.** Every list row has one chip saying what the mail needs from you (Reply, Pay, File, FYI, Junk), a one-line "why" under the subject (the extracted fact such as "Invoice from Studio: 300.00 USD, due 15 Jan", else the first sentence, never empty) and, when a reply has been drafted for you, a Draft ready chip that opens the mail straight into the draft. Filter chips above the list (with counts) show one need or the mail with a draft ready; the tag chips moved under More filters. Rules decide first (English and Japanese). A model is asked only about mail the rules are unsure of, up to 8 mails per request, a mail at most twice, never mail that is held, quarantined or not screened, and at most `[ai.features] needs_daily_cap` requests a day (default 100; at the cap the rules carry on alone and the inbox says so quietly). One-line summaries by a model are off by default (`summaries = true`, `summaries_daily_cap`, default 100; junk and mail with a fact line are skipped). Your own choice (the Needs buttons in the reader) beats an agent's, which beats a model's, which beats a rule's. A label never moves, hides or deletes mail: Junk stays in New. New message columns (`needs`, `needs_source`, `needs_conf`, `needs_reason`, `needs_asks`, `summary`, `summary_asks`) are added on the first start; old mail is labelled locally by rule.
- **Tester kit.** `scripts/scratch-instance.py start` runs a throwaway instance with a fake IMAP server (TLS, synthetic mailbox), a recording SMTP sink and a fake model, under `/var/tmp`; `tests/fakes/` holds the fakes. `--keep` reuses an existing scratch home on a restart instead of wiping it.

## 0.8.0 — 2026-12-02

### Added
- **Run on an API model.** Settings → AI model: keep the local model server, or pick a hosted
  OpenAI-compatible provider (presets: MiniMax, DeepSeek, OpenAI, OpenRouter, or any other) as the
  primary model for triage, drafts, revisions and translation, with the local server as an
  optional fallback (e.g. when a plan limit answers 402). The key is entered once and kept in the
  OS credential store (`MAILFORGE_CLOUD_API_KEY` may override it); it is never written to
  config.toml or logged. Hosted URLs must be https. Changes apply without a restart, and a
  "Test connection" button checks URL, model and key. Embeddings stay on the local server.
  Translation follows the chosen model; `translation.local_only` keeps it local.
- **Automatic translation of non-English mail.** Settings → Translation (on by default): mail
  that is not in English is translated by the chosen AI model and the English text is shown under the
  original as plain text (no Markdown/HTML, links stay disabled), labelled as a machine translation.
  A cheap script/stop-word check means English mail never costs a model call. Display-only: stored
  in `message_translations`, never given to triage, drafting, RAG or the agent bridge, deleted
  with the message on purge. Quarantined mail is never translated; mail held for review is
  translated unless `translation.include_held = false`; SPAM/FILED only on request (Translate
  button). Frame markers in the email are defanged, output control/bidi characters stripped.
- Subject filters (default rules, any sender): **Receipts**, **Payments** and **Site logins**. They file mail only when the sender's own domain authenticated (DMARC, aligned DKIM or aligned SPF), after the forgery, phishing, learned-label and spam checks found nothing, and never replies/forwards. Filed mail stays out of the Inbox and away from AI (login codes never reach a model).
- **Saved box.** "Archive" is now **Saved** (bookmark icon, sidebar entry, `?filter=saved`):
  mail you want to keep but not see in the inbox. Saved mail is never auto-deleted.
- Reader: **Not spam — this one only** / **Allow — this one only** clears one message for reply and AI drafts without learning anything; **Translate** button on any message the translator may see.
- **Click an email address to copy it.** Addresses in the inbox list, the reading pane and detail
  page (From, To, Cc), Outbox, Drafts, the sent history and Settings' mailbox list copy the bare
  address on click, with a "Copied" toast, a pointer cursor and a "Click to copy" tooltip. The
  click does not open the row underneath.
- **Signatures per mailbox.** Each mailbox in Settings can have its own signature (config
  `signature` on the `[[imap_accounts]]` entry, with a live preview); the shared signature is the
  fallback. Compose adds the From mailbox's signature as a `-- ` block when the body is empty and
  swaps it when From changes (only a block MailForge inserted, never your text). Replies, AI
  drafts and agent `compose`/`reply` drafts use the replying mailbox's signature and never add it
  twice; agents can pass `add_signature: false`. Guardrails run on the final text.
- **Show links.** A "Show links (N)" button on the reading pane and detail page opens a warning
  listing each real destination (host first; flags text/target mismatches, http, bare-IP and
  look-alike hosts; stronger red warning for suspicious or quarantined mail). After confirming,
  `[link_N]` become clickable (http, https, mailto only; new tab, no referrer) for that view only,
  with a copy button per link. Audited as `links_revealed` (count, no URLs). Agents still see tokens only.
- Read/unread now syncs with the mail server. Marking mail read or unread in
  MailForge (opening it, bulk Read/Unread, the agent `mark-read` action) sets
  or clears `\Seen` at the provider through the listener's session, in the
  background, retried every cycle until it lands; a failure shows once on the
  sync chip. Mail read in another app shows read here (checked every 5 min and
  at ingest); an unpushed local change always wins. Sending a reply marks the
  mail it answers, and the thread before it, as read. New columns
  `messages.seen_sync_pending` / `seen_sync_error` (idempotent migration).
- **Install MailForge as an app (PWA).** A web app manifest (`/manifest.webmanifest`: name, standalone,
  dark theme colours, 192/512/maskable gold-envelope icons), a pass-through service worker (`/sw.js`;
  it never caches or answers anything, so no mail is stored) and the head tags let Chrome offer
  "Install app". The routes hold no data, sit before the sign-in gate and stay behind the Host/Origin
  guard. Icons regenerate with `scripts/make_pwa_icons.py`.
- **PIN or password sign-in for the web UI**, so a phone can open it without a launcher link.
  `mailforge ui-pin set | clear | status` (the secret is typed twice at a hidden prompt or piped on
  stdin, never on the command line; a numeric PIN needs 6+ digits, a password 8+ characters). Only a
  salted PBKDF2-HMAC-SHA256 hash (200,000 rounds) is stored, in `ui_pin` beside `ui_launcher_key`
  (mode 0600). With a PIN set, a visitor who is not signed in sees a plain sign-in page (with
  "Remember this device": 30 days, otherwise until the browser closes) instead of "Access denied";
  a header "Sign out" button ends the session. Wrong tries are throttled per device (5, then a
  growing wait), per client address (15) and install-wide (60 in 10 minutes); the client address
  comes from `X-Forwarded-For` only when the request arrives from loopback (a same-machine proxy). Every
  sign-in, failure, lockout and sign-out is written to the audit log. Changing or clearing the PIN
  signs every browser out. The launcher key and one-shot token keep working, and with no PIN set
  nothing changes.
- **Agents can work with drafts** through the OpenClaw bridge: `drafts` (list), `draft` (read one),
  `reply` (save the agent's own reply text under a message, PENDING for human approval; shares the
  compose daily cap) and `edit-draft` (replace a draft's text; refused unchanged if the guardrails
  fail; the old text stays in the revision history). None of them can send.
- **Agent triage and guidance actions on the bridge.** `mark-read`, `archive` (Saved), `trash` (the local,
  restorable Trash; spam and scam that would be deleted at the provider at once are refused), `flag`
  (Potential spam / Potential issue), `withdraw-draft`, `attachments`, `outbox`, `sent`, `trash-queue`,
  `config-summary` and `activity`, plus the guidance reads (`guidance`, `references`, `reference`, `templates`,
  `template`) and versioned writes (`policy-save`, `reference-save` / `-delete` / `-reindex`,
  `template-save` / `-delete`, `guidance-history` / `-refresh` / `-revert`). All are site-bound, audited and capped at 200 message
  writes a day; none can send, delete permanently, release quarantine or change settings. `get` also
  returns parsed header facts.
- **Pre-send check popup.** Send (AI Review and Compose) opens a dialog listing every check. Soft
  warnings (possible secrets or personal details, links, text from another thread, recipient rules, a
  guardrail that could not run) can be sent anyway after ticking "I've read these warnings"; the
  override is audited. Hard gates (empty body, placeholders, an invalid or blocked recipient, the rate
  limit, a trashed source) hide Send. Compose now runs the content guardrails too.

### Changed
- **No more re-typing the recipient.** Approve & Send no longer waits for the address to be typed
  again. The pre-send popup shows the recipient large, and an address you have never written to (not
  allowlisted, not in the thread) adds an overridable "You haven't emailed this address before" row,
  covered by the usual "I've read these warnings" tick. Invalid or blocked recipients still stop the
  send.
- **Delete, Save and Spam take effect at once.** The row (and the open message) disappears
  immediately instead of after a 2.6 s toast-then-reload, and marking spam no longer takes you to
  the spam page — the message just leaves the list, like Delete.
- **The web UI now fits phones, tablets and foldables.** Below 1100 px the sidebar becomes a drawer
  (hamburger in the header) so pages get the full width. In the Inbox the list and the reading pane
  sit side by side only when the page is at least 780 px wide (the pane never drops under about
  420 px); narrower, the list and the open message take turns and a "Back to inbox" button returns
  to the list. The reading pane's subject, action buttons and notices wrap by the pane's own width
  (two-column button grid, status cards stack), the bulk-action bar drops its keyboard hint, and
  Outbox / Activity rows stack instead of squeezing text into a sliver. Buttons are at least 40 px
  tall under 1100 px. Layout and CSS only; desktop widths look the same. New `tests/ui/` check
  (`check_responsive.py`, see its README) measures horizontal scroll, one-letter-per-line text and
  overlapping buttons at five viewport sizes against a scratch instance.
- **New MailForge mark** (ivory envelope outline with "MF"), used for the favicon, sidebar logo,
  desktop launcher and app icons.

### Removed
- **The bridge no longer has `prepare-send` and `send`.** Agents can read, draft, edit and triage;
  only a human sends, in the MailForge UI. The `openclaw.agent_send_*` config keys are still read so
  older configs load, but nothing uses them.

### Fixed
- **Mail accounts no longer stay offline after a boot with a locked keyring.** A credential read that
  started while the login keyring was locked could hang forever, even after the keyring was unlocked,
  and every later read for that account waited on the stuck one, so its IMAP listener never
  reconnected until MailForge was restarted. A read stuck for more than 2 minutes is now abandoned
  and tried again (the wait doubles each time, up to 30 minutes, so a keyring that stays locked can't
  pile up threads). Nothing to configure.
- **Replying to someone who wrote to you is no longer blocked** just because their domain isn't in the
  automatically built allowlist yet (rule b). A cc-only address still needs the allowlist, and
  explicitly blocked domains still block.
- **A reply to mail you sent is no longer screened as possible spam.** On content-only sites a vendor's
  answer to your own email was marked POTENTIAL SPAM (and hidden from agents) because it doesn't talk
  about the site's topics. Mail in a thread you started is now trusted, unless a human marked the sender
  as spam or the sender's authentication failed. Run `mailforge rescreen` to re-check existing mail.
- A reply threaded off the correspondent's own earlier reply (no reference to your mail) is now recognized as part of your thread.
- **Order and reference numbers such as `123-4567890-7654321` are no longer flagged as phone numbers.**
- **A keyring that was locked at service start no longer needs a restart.** A missed credential read now
  re-detects the keyring backend (at most every 30 s), so IMAP logins recover once the login keyring is
  unlocked.
- **A bad SMTP reply to QUIT after a delivered message** no longer reports the mail as not sent.
- **Draft writes are compare-and-swap.** Approve, Sent, Restore, Save, Reject and Revise only act on the
  state the page showed, so two tabs or an agent edit can no longer overwrite each other or send twice.

## 0.7.1 — 2026-11-01

### Changed
- **The GPL `html2text` dependency is gone.** HTML-to-text now uses `markdownify` (MIT, already in the
  lock file, with `beautifulsoup4`) behind the same lxml + bleach sanitising stages; links, lists,
  emphasis and headings keep the same Markdown shapes, images and in-page `#` links are still dropped.
  The installer and Docker image no longer bundle any GPL-licensed library. Run `uv sync` after
  updating; nothing else to do. Closes #8.
- Docs: Docker secret files (`MAILFORGE_KEYRING_PASSWORD_FILE`) must use LF line endings; a CRLF
  file derives a different password.

## 0.7.0 — 2026-11-01

### Changed
- **Licence: MIT No Attribution (MIT-0).** You can use, copy, change and ship MailForge with no
  conditions; no copyright notice has to be kept. You don't need to credit this project — but if
  you do, a link back is appreciated. `LICENSE`, `pyproject.toml`, the Docker image label, the
  README and `docs/LICENSING.md` say so; the scrub check accepts the MIT-0 notice form
  (`Copyright <year> <holder>`, no "(c)"). Releases up to 0.6.0 were MIT. (0.7.1 removed the GPL `html2text` dependency.)
- **UI theme: ForgeUI 1.2.0.** `ui/static/ui-theme/` was a pre-release copy (`ui-theme
  2026-09-24 638060cc7dc6`); it is now the pristine ForgeUI 1.2.0 bundle (`ThemeForge 1.2.0
  82d997e2846d`), vendored by `python -m forgeui vendor` from a new repository-root manifest,
  `forgeui.json`. The picker gains **Slate**, **High Contrast** and **High Contrast Light**
  (opt-in themes stay out; Night Red stays in). The theme list, default (`midnight-gold`) and
  storage key (`mailforge.theme`) now live only in `forgeui.json`; `ui/theme.py` reads a
  packaged copy (`ui/forgeui.json`, kept identical by a test). The unused `clawchat-compat`
  and `dispatch-compat` adapters were dropped. Update procedure: `docs/STYLE-GUIDE.md` section 2.

### Added
- **Agent compose: `mailforge bridge compose` (`to`, `subject`, `body`, optional `from`).** An agent can write a
  NEW email as the same manual draft Compose → Save draft writes (`/compose?draft_id=N`); it never sends —
  `prepare-send` still refuses first-contact recipients, so a human presses Send. Content guardrails scan the
  subject and the body; recipient addresses reject control characters and subjects must be one printable line.
  Explicitly blocked domains still refuse; `openclaw.agent_compose_per_day` (default 20, `0` = off) caps drafts
  per rolling 24 h, counted from the audit log, and guardrail-blocked attempts count toward the cap. Every
  compose and every block is audited. An `audit_log(ts)` index keeps the cap count off a full table scan.
- **Accounts and lockout recovery** (README section of the same name; Docker: `docs/deploy/docker.md`).
  - `mailforge users list | add | passwd | delete`: the mailbox logins under the verbs every forge uses
    (MailForge has no separate web-UI user). `account-passwd <name>` replaces one mailbox's stored IMAP password
    without touching `config.toml` or the database; a stored SMTP password is kept unless `--also-smtp`, a second stdin line
    or `--smtp-password-env` says otherwise (a missing one is filled in). `users add` / `account-add` take the label as an argument.
  - Passwords come from `--password-stdin` or the new `--password-env VAR` (`account-add`, `account-passwd`), never argv.
  - `mailforge unlock status | reset`: where the credential store is, whether it opens, and a wipe for a lost password
    (store file renamed to `*.reset-<time>.bak`, newest 3 kept; `--no-backup` only deletes MailForge's own file, never the shared
    native `python_keyring` one; an OS keyring loses only the configured mailboxes'
    entries). Config, mail database and audit log are kept.
  - `mailforge token show | rotate`: the web-UI launcher URL, and a new launcher key + cookie-signing secret.
  - **`RESET_LOGIN` sentinel** in the data folder (or `MAILFORGE_HOME`, i.e. the Docker volume root): read once at
    `mailforge serve` start, deleted before anything is reset, never replays; if it cannot be deleted nothing is done.
    Empty/`all`, `unlock` or `ui`. No web route reads or creates it (tested).
  - Every `users`, `account-*`, `unlock` and `token` command prints the config and data folders it is acting on (stderr).
- `tests/unit/test_recovery.py`: every verb, both keyring kinds, a real encrypted store with a forgotten
  password, sentinel consumption/replay/unknown content/read-only, and HTTP probes that cannot trigger the sentinel.
- `tests/unit/test_forgeui_vendor.py` and a CI step run `forgeui vendor --check`, so the
  vendored bundle cannot drift or be hand-edited unnoticed.

### Fixed
- **A locked login keyring no longer wedges the IMAP listeners.** At boot a locked Secret Service made
  `keyring.get_password` block forever in an unlock prompt, leaving a listener in state `connecting` with no retry.
  Reads, writes and deletes now run with a timeout (`MAILFORGE_KEYRING_TIMEOUT_S`, default 30 s); one in-flight reader
  per credential, so retries do not pile up threads; one warning per credential until the store answers again
  ("reachable again"); a write or delete that times out raises `credential store did not answer within N s`.
- A wrong `MAILFORGE_KEYRING_PASSWORD` reports `wrong password for the credential store` instead of a raw
  `MAC check failed` traceback (#2).
- Pages requested without a session answer HTTP 403 instead of 200 with an "Access denied" body, so monitors can
  tell denied from served (#4).
- `account-add` / `users add` no longer write environment-derived settings (for example the LLM host) into
  `config.toml`; only the new mailbox is appended. `account-remove` rewrites only the mailbox list the same way (#5).
- The HTTP 401/403 API-key hint from the LLM probe is logged once per process instead of on every `is_up()` call (#6).
- `llm-check` reads served models listed by `path` as well as `id` and `model_key`, matching the model resolver, so a
  server that lists by `path` no longer shows "NO MODELS" (#7).
- A malformed or out-of-range `MAILFORGE_UI_PORT` logs a warning instead of silently falling back (#15).
- A served model id ending in `/` no longer matches every configured id in the model-mismatch hint (#17).
- The UI URL printed for an IPv6 `MAILFORGE_UI_HOST` brackets the address (`http://[::1]:PORT/`) (#18).
- Docs recommend `MAILFORGE_KEYRING_PASSWORD_FILE` (a Docker secret, with a `compose.secret.yml` override recipe)
  over the plain variable, which is visible in `docker inspect` and `docker compose config` (#3).
- Accounts and lockout recovery hardening: `token rotate` reports each key's outcome and exits non-zero when a key
  file could not be rewritten (it used to print "Rotated." regardless); the help now says browsers are signed out at
  the next restart. `RESET_LOGIN` is read without following symlinks, only when owned by you, a UTF-8 BOM is
  accepted, and several sentinel files in one start are all consumed but acted on once. `unlock reset --no-backup`
  treats a store as dedicated only under `MAILFORGE_HOME` or, in a container, `/data`, so a shared native keyring
  file is never hard-deleted. `account-add --password-stdin` strips CRLF. `account-remove` finishes with a clear
  message when the credential purge fails, and credential-save errors name only the exception class.
  `account-list` never prompts for a keyring password (rows read "credentials not checked" when the store is not
  open).
- **Bridge `status` and `reference-search` say why the LLM link is down.** A process started
  before the API key existed (e.g. an agent gateway running the plugin) got `model.up: false`
  with empty `notes`, and `reference-search` returned an empty result that read as "the
  references say nothing". `status.model.notes` now names an unreachable server, a missing key
  (and that a long-running parent must be restarted to see it) or a refused key;
  `reference-search` adds `searched: false` and a `note` when the server or the embedding model
  did not answer (additive fields).
- LLM warnings name a timeout (`ReadTimeout (no answer within the client timeout)`) instead of
  ending in `failed: ` with no cause; the 401 hint also mentions `STUDIOFORGE_API_KEY`.
- Docs used a look-alike allow marker the scrub gate does not recognise; public repository and image
  URLs now carry the real `scrub-check: allow` pragma (a test rejects the look-alike).
- Docker docs told a user who lost the credential password to re-run `setup-wizard`, which rewrites `config.toml`;
  they now point at `unlock reset` + `users passwd`.
- `scripts/scrub_check.py` no longer reports the bundle's `files.json` sha256 table as
  `secret-blob` (that one file, that one category, and only 64-hex digests; any other
  blob in it is still reported; covered by a test).
- **Container: an `https://` `LLM_BASE_URL` stays https.** The entrypoint reduced it to a
  bare `host:port`, so the bridge spoke plain HTTP and sent the API key in clear.
- **Container: `docker compose exec` commands unlock the credential store** (they skip the
  entrypoint; the keyring helper now reads `MAILFORGE_KEYRING_PASSWORD[_FILE]` itself). A wrong
  password is a plain "did not unlock ... wrong password?" error, not a `MAC check failed`
  traceback.
- **Container: the `compose.puid.yml` override works for a PUID other than 1000** (setpriv
  `--init-groups` aborted because the read-only image has no passwd entry for that UID).
- `MAILFORGE_UI_ALLOWED_HOSTS` / `UI_EXTRA_HOSTS`: an entry on `:443`/`:80` also accepts the bare
  name browsers send, so a TLS reverse proxy no longer gets 403 on every request.
- The PyInstaller spec bundles `ui/static/` and `ui/forgeui.json` (the UI could not import
  without the manifest); `[tool.uv] cache-keys` cover every package-data kind.
- `mailforge llm-check` no longer prints OK when `/v1/models` lists no models or is not a model
  list; a heavy-lift 401 names `openclaw.heavy_lift_key_env`, not the local key variable.
- Tests: the hermetic socket guard now also covers asyncio on Windows (the proactor loop
  bypassed it, so async HTTP clients could reach real ports).

## 0.6.0 — 2026-10-18

### Added
- **API key for the LLM server.** `Authorization: Bearer <key>` is now sent on
  every request to `llm.lm_studio_host` (probe, model list, chat, embeddings),
  so MailForge works with a StudioForge gateway that enforces keys. The key
  comes from the environment only: the variable named by the new
  `[llm] api_key_env` (default `MAILFORGE_LLM_API_KEY`), with
  `STUDIOFORGE_API_KEY` as a fallback. It is never written to `config.toml`,
  logged, or shown. The separate heavy-lift endpoint keeps its own key.
- **`mailforge llm-check`**: reports whether the server is reachable, whether
  an API key is set and accepted, and whether the configured chat and
  embedding model ids are ones the server serves (exit 0 ok, 1 fix needed, 2
  unreachable).
- Plain-language model-id mismatch message on the Models page, in
  `mailforge bridge status` (`model.notes`, additive) and in the chat warning
  log. StudioForge names models `publisher/repo/stem`; the shipped defaults
  are LM Studio ids, which it answers with HTTP 404. Behaviour is unchanged:
  the draft is still deferred, but now the reason is stated.
- StudioForge contract tests (`tests/contract_studioforge/`) pinning the
  OpenAI-compatible surface MailForge relies on, derived from the client code.
- `THIRD_PARTY_NOTICES.md` and `docs/LICENSING.md`: `html2text` is
  GPL-3.0-or-later and a core dependency. It stays (owner decision); the notes
  describe the obligations for a bundled installer and the MIT replacements
  (`markdownify`, `html-to-markdown`) with the files they would touch.

### Changed
- Tests are hermetic: a socket guard refuses every connection except to
  ephemeral loopback ports a test opens itself, and every test runs on the
  heuristic fallbacks even when the `security-ml` extra is installed (no Hugging
  Face or spaCy downloads). Tests that exercise the model tier are marked `ml`
  and skip unless the weights are already cached.
- Docs and comments that pointed the heavy-lift example at the StudioForge
  panel port (`:8080`) now point at the gateway (`http://127.0.0.1:1234/v1`).

### Fixed
- `[llm] lm_studio_host` written as an `https://` URL is no longer downgraded
  to plain HTTP (which would have sent the new bearer key in clear); the scheme
  is kept for every request. The LM Studio SDK path still receives a bare
  `host:port`.
- The container workflow now also runs on pushes to `master` (the default
  branch), not only `main`.

### Upgrading
- Nothing to do for existing installs. To use an authenticated server, export
  `MAILFORGE_LLM_API_KEY` and run `mailforge llm-check`. Against StudioForge,
  set `[llm] chat_model` and `embedding_model` to ids the server lists.

## 0.5.0 — 2026-10-10

### Added
- **Stronger spam and phishing screening.** Scored rules on subject, sender
  and provider authentication results file clear cold outreach and brand
  impersonation as spam instead of leaving it in the Inbox as "potential
  spam". Standard sites now get the forged-sender, phishing and learned-spam
  checks too. Add your own providers to `[security].impersonated_brands`.
- **Category rules** (`[[category_rules]]`, GitHub by default): notification
  mail is filed into its own View/Tag entry, kept out of the Inbox and away
  from every AI, with a "Delete all" action. Security and account notices are
  never filed.
- **`mailforge rescreen [--site ID] [--apply]`** re-applies screening and
  category rules to stored mail (dry run by default; never overrides a human
  decision or releases withheld mail to AI).

### Fixed
- **Mark as spam no longer lands on a 500 page.** The View/Tag picker now
  resolves `tag=spam` / `tag=quarantined` to their views, and any stale tag,
  unknown account (including a mailbox removed with `account-remove`) or
  non-numeric page falls back to a valid view instead of crashing. The same
  guard covers the Activity filters and Compose templates.
- Action toasts (spam, archive, restore, release, mark unread) survive the
  navigation that follows them.
- A message that repeatedly fails ingest is skipped after three attempts
  instead of blocking its mailbox; a locked database or full disk never
  counts towards that limit. UIDVALIDITY changes are detected and reported.
- Background tasks (retention sweep, anomaly monitor) use their own database
  connections and keep running after an error; the monitor no longer
  re-reports old sends after a restart.
- Deferred drafts that can never resume are retired instead of retrying
  forever.

### Security
- IMAP connections verify the server certificate and hostname everywhere.
- Provider deletes target single UIDs (UID MOVE, or UID COPY + STORE + UID
  EXPUNGE) after checking the stored Message-ID; a folder-wide EXPUNGE is
  never sent, and a server without MOVE/UIDPLUS is refused.
- SMTP refuses to authenticate without TLS (loopback relays excepted); port
  465 uses implicit TLS.
- The Origin check now covers plain HTTP requests as well as WebSockets.
- Mail can no longer imitate the untrusted-content markers to close its own
  block in a model prompt; subject and sender sit inside the block too.
- One fail-closed gate decides which screening statuses an AI may read.
- Dependencies upgraded (NiceGUI 3.18, FastAPI 0.143, Starlette 1.7, bleach
  6.4, python-multipart 0.0.32, cryptography 50); `pip-audit` is clean for
  the base, `llm` and `rag` installs.

### Upgrading
- Two additive columns (`messages.header_meta`,
  `mailbox_cursors.uidvalidity`) are created on first start.
- Run `mailforge rescreen` (dry run), then `mailforge rescreen --apply`, to
  apply the new rules and the GitHub category to mail already stored.

### Changed
- **Renamed SiftForge to MailForge** (2026-08-27). The project, CLI, package,
  systemd unit, and every path moved to the new name: command `mailforge`,
  env var `MAILFORGE_HOME`, config `~/.config/mailforge/`, data
  `~/.local/share/mailforge/`, keyring services `mailforge.imap.<label>` and
  `mailforge.smtp.<username>`. Existing installs need their config, data, and
  keyring entries migrated; nothing is moved automatically.

### Added
- **Outbox & Sent page** (sidebar) — every outgoing message in one list, newest
  first: those an agent staged for approval and those that were transmitted.
  Each row carries exactly one status chip and there are no ambiguous states —
  *NOT SENT — awaiting approval* (amber), *EXPIRED — never sent* (grey),
  *SENT &lt;local time&gt;* (green), *FAILED — reason* (red), plus two explicit red
  "we do not know" states: a transmission whose result was never recorded, and
  a one-time token consumed with no transmission behind it. Neither ever reads
  as sent. Row detail shows the content verbatim, the mailbox it leaves from,
  and (for staged rows) a link to the existing approval screen. The page has no
  send control of its own.
- **Durable send log** (`sent_messages`). Every send attempt from any path —
  the approval page, Compose, or the agent bridge — records timestamp, mailbox,
  recipients, subject, verbatim body, outcome, SMTP message-id, and the result
  of the Sent-folder copy. The row is written *before* the SMTP socket opens,
  so a crash mid-send is visible rather than silent.
- **Sent mail is appended to the account's IMAP Sent folder** after a
  successful send (folder discovered per account, `Sent` as fallback), so mail
  sent from MailForge shows up in every other mail client. Best effort by
  design: a failed append is noted on the outbox row and never turns a
  delivered message into a failed one.
- **Header chip** beside "Mail checked" counting messages awaiting approval and
  any unresolved send, so a staged message cannot sit unnoticed.

## 0.4.0 — 2026-08-24

### Added
- **Spam & Deletion page** (sidebar) — everything the inbound screener held back
  from the AI, in three boxes ordered by how likely it is to be a scam
  (*Potential spam* → *Likely scam or phishing* → *Confirmed spam*), plus the
  **Scheduled for deletion** queue. Each box has select-all, shift-click range
  selection, an inline preview on row click, and bulk **Mark as spam & learn**
  (records human screening feedback so later mail from the same sender or
  subject template is filtered), **Not spam**, and **Delete**.
- **Provider-side delete.** Deleting a message can now remove the copy on the
  mail server as well — `[security] server_delete_mode`: `trash` (default;
  server-side MOVE into the account's Trash/Deleted folder, recoverable there),
  `expunge` (`\Deleted` + EXPUNGE), or `off` (pre-0.4 behaviour). Configurable
  in Settings → Deleting mail.
- **Retention policy.** Spam and scam mail is deleted immediately; everything
  else you delete is held in the local Trash for `[security]
  trash_retention_days` (60) and then permanently removed, locally and at the
  provider. A background sweep runs every six hours; `mailforge
  purge-trash` reports the queue and (with `--yes`) runs it by hand.
- New `messages` columns: `trashed_at`, `purged_at`, `server_deleted_at`,
  `server_delete_error`. Existing trash has its retention clock started at
  upgrade, never backdated to the received date.

### Changed
- Deleting explains what will happen and when, in the Inbox toast, the Trash
  banner, and the delete confirmation — and the toast is no longer destroyed by
  the reload that follows it.
- Trash view gained **Delete permanently**, which skips the holding period.

### Notes
- A purge keeps a one-line tombstone rather than dropping the row: message
  content, links, and attachment files are destroyed, but the learned spam rules
  taught from that message (`message_screening_feedback` cascades on delete)
  survive.
- A provider that refuses or cannot be reached is recorded on the message and
  reported in the UI; the local content is still shredded and the next sweep
  retries the server.

## 0.3.1 — 2026-08-19

### Added
- **Demo mode** — `mailforge demo` builds a throwaway application home,
  seeds ~25 fictional messages across two example sites, and opens the normal
  UI. No mailbox is configured, and your real config/database are never opened.
- **Live sync chip + Refresh** in the UI header: per-account listener state
  (idle / fetching / error, last sync time) with a manual refresh that wakes the
  IMAP listener instead of waiting for the next poll.
- **Dashboard bulk actions** — multi-select with Read / Unread / Archive /
  Delete / Restore across the triage lists; Delete is a reversible *local*
  trash and never changes the server mailbox.
- **Publication gate** — `scripts/scrub_check.py` (standalone denylist
  scanner with `--self-test`).
- `MAILFORGE_HOME` relocates config and data together; `run_serve()` and
  `run_ui()` accept an explicit UI port.
- `[compose] signature` configures the name used by templates and the composer.

### Changed
- **Generic by default.** Site ids, display names, drafting guidance, response
  templates, screening vocabulary and every example are configuration now, not
  code. A fresh install ships one `[sites.main]` entry; existing configurations
  keep working unchanged.
- **Response templates are seeded once**, on a brand-new database only, with
  neutral examples per configured site. Existing databases are never re-seeded,
  so edited or deleted templates stay that way across upgrades.
- Inbound screening takes its topical vocabulary and brand names from config
  (`content_terms`, the site's display name) instead of hard-coded terms.

### Security
- Ingest hardening: attachment size/count caps enforced before disk writes,
  duplicate-UID inserts roll back the write lock they took, and messages that
  never reached triage are re-queued instead of being silently dropped.
- Screening hardening: a forged own-domain sender outranks any learned
  "content" label; account/security/payment claims in a subject always require
  direct-site verification; brand mentions alone can never buy CONTENT.
- Test isolation: the suite runs against a throwaway application home, so it can
  never read or write a real configuration.

## 0.2.0
- Quarantine for injection-scored mail, site-scoped reference library, managed
  per-site knowledge handbooks, agent bridge with metadata-only withholding.

## 0.1.0
- First working agent: IMAP ingest, sanitize/normalize, classify, draft,
  guardrails, hash-chained audit log, localhost approval UI, no auto-send.
