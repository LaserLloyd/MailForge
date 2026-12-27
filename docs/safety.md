# Safe by design

The design target is Meta's **"Agents Rule of Two"**, class **[A]+[B]**: the app
handles *untrusted input* (email) and *private data* (your mailbox) but performs
**no autonomous external state change**. Even if every detection layer were
bypassed, the worst case stays bounded — the only thing the model can do is
*propose*.

- **No auto-send, ever.** `security.autosend_allowed` defaults to `false`, and
  the send path asserts that a human-approval record exists.
- **No destructive AI tools.** The model never gets `send` / `delete` /
  `forward` / `archive`. It gets `propose_draft` / `propose_label`.
- **Untrusted content is contained.** Raw email is sanitized → normalized →
  spotlight-wrapped before any model sees it; the planner never sees raw email.
- **Hostile mail is QUARANTINED.** A message whose ingest-time injection score
  crosses `security.quarantine_threshold` is locked: no LLM can read it and the
  machine bridge returns metadata only, until a human releases it in the UI.
  Reading it yourself is always safe (plain text, no AI, links inert unless you
  choose Show links).
- **Public inboxes can be cynical.** A site may set
  `screening_mode = "content_only"`: mail related to the site's subject matter
  proceeds, unknown/off-topic mail becomes *Potential spam*, and account, login,
  payment, renewal, or legal claims become *Potential issue*. Those bodies stay
  human-only until reviewed. **Inbound links are inert by default.** *Show links*
  first lists each real destination with warnings (look-alike hosts, text that
  does not match the target, bare IPs); only after you confirm do they become
  clickable, for that view only. For account notices, open the provider's known
  site directly.
- **Spam learning is narrow and reversible.** "Spam & learn" applies to an exact
  sender or a stable multi-word subject pattern only. It never blocks a whole
  public domain, and labelling a message never deletes it — deleting is always a
  separate, deliberate action.
- **Deleting is two-stage, and you decide how far it goes.** Deleting puts a
  message in a local holding box. Spam and scam mail is then removed
  immediately; everything else is kept for `trash_retention_days` (60) so you
  can restore it, and only then destroyed. Whether the provider's copy goes too
  is yours to set: `server_delete_mode` is `trash` (server-side move into the
  account's Trash folder, recoverable there), `expunge`, or `off`.
- **The confirm covers the files.** The send dialog lists every file on the draft, and
  exactly those bytes go out, or nothing does. A file an agent added is held until you
  allow it, and no agent can allow one.
- **A preview treats every file as hostile.** It is drawn in a sandboxed frame without
  an origin of its own (PDF with pdf.js), and no script from a file runs. A page may
  frame only MailForge's own pages, so nothing shown in a frame can take it elsewhere.
- **You confirm what cannot be undone.** Sending, deleting for good, releasing mail
  from quarantine, teaching the spam filter, discarding a reply draft and deleting a
  saved draft or template ask first. The inbox's one-tap actions do not, because
  each has an Undo. Spam and flagged mail you delete is erased after about 15
  minutes, not after the holding period, and the notice says so.
- **An interrupted send is never repeated by itself.** If the connection drops after
  the text was handed over, or MailForge stops in the middle of a send, the result is
  recorded as unknown, the draft waits for you again, and the next Send warns that the
  mail may already be out.
- **Autosave never sends and is not shown to agents.** What you type is kept in a working
  copy of the draft. Agents, the API and the bridge keep seeing only what you saved with
  Save draft (or sent); a new mail you never saved is not listed to them at all. A second
  window cannot overwrite the first silently: the later save is refused and you choose.
  A link or a prefilled form saves nothing until you change something.
- **Deleting a mail for good takes what was the mail's, never what you wrote.** Its text, its
  files and the copies of them that Attach them put on a draft are removed; a draft that lost
  files says so when you open it. A reply you wrote under it becomes a mail of its own in
  Drafts. What you quoted from it in your own text stays part of that text.
- **Bcc stays private.** Bcc addresses go only on the SMTP envelope, never into a header,
  so the copy in the server's Sent folder does not hold them. MailForge's own Sent page
  shows them to you; answers to agents and the logs do not name them. When a send with Bcc
  fails, agents read only the status code, because a server's answer can name somebody.
- **Recipients are bound, not invented.** A draft can only go to someone already
  in the thread, in your contacts, or on the auto-built allowlist.
- **Secrets never hit disk in plaintext.** Credentials live in your OS keyring.
- **The database is `chmod 0600`; the web UI binds `127.0.0.1` only**, with
  one-shot-token→signed-cookie auth and a Host-header check.
- **Output guardrails** (PII, secrets, malicious URLs, toxicity, recipient/flow
  policy) run before a draft is shown to you *and* again
  after you edit it.
- **Tamper-evident audit log** — every model call, tool call, approval, send and
  block is recorded in a SHA-256 hash chain you can verify (`mailforge audit-verify`).
  It shows edits and deleted rows. It cannot stop somebody who can write the database
  file from rebuilding the whole chain: that person is already you, on your computer.
- **Limits worth knowing.** Whether a sender passed SPF, DKIM or DMARC is read from the
  topmost header your provider adds; if yours adds none, a sender can write one. Pick your
  provider's server under Settings, Mailboxes ("Your provider's checking server") and only its results count.
  Mail is quarantined from an injection score of 0.85; a milder attempt stays readable,
  and what holds then is that a model can only propose. Text copied from another
  conversation into a draft is checked only where thread history was indexed, which
  MailForge does not do by itself.

Every heavy security layer has a regex/heuristic fallback, so the architecture
stays safe before you install any of the optional ML models.

---

## Mail private to the owner

A contact form's notification names the visitor. The owner needs the address; no agent and no model may have it.
`[[private_rules]]` in `config.toml` (or `mailforge private add`) names such mail:

```toml
[[private_rules]]
name = "Contact form"            # what agents are told
from_addr = "form@example.com"   # * matches anything; every condition given must hold
subject = "[Contact] *"
# header = "X-Form-Id: contact*" # new mail only: headers of stored mail are not kept
# mailbox = "work"
# own_addresses = ["hello@example.org"]  # yours, at a domain none of your mailboxes uses
```

The mark is decided before the message is stored; if the check fails, the message is private. Addresses at your own
mailbox domains are never treated as a visitor's. A visitor's mail that is already
stored becomes private the moment the visitor is known, and so is every
later mail in the same conversation. A rule added from a terminal holds for the running service's next mail; a rule with a `header` is applied to stored
mail once, when it is added. What the owner writes to a visitor, what the visitor answers, and a draft that
forwards or quotes private mail are private too. From a form mail the address on the
form's own "Email:" line and in Reply-To is learned; without such a line, every address in it, 20 at most. A
visitor can still type somebody else's address there: `mailforge private forget <address>` undoes it. See `mailforge/privacy.py` for the two nets behind the rules. Limits: a name without the address, an
address inside an image or a compressed file, one under several layers of encoding or oddly spaced, and anything an agent or model saw before the rule existed are not
covered. An agent that may write knowledge (templates, references, policy) can tell from the masked text that an address
it guessed is on the private list; it never learns an address it did not already have. Removing a rule does not make marked mail readable again.

Once somebody is private, an agent gets an attachment only after all of it was read for those addresses; a file over
4 MB is withheld. The two nets read generously: now and then they withhold a text that names somebody with a similar
address.
