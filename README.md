# MailForge

Email triage that runs on your own machine: it screens and sorts incoming mail, drafts replies with a model you choose, and sends nothing until you approve it.

<img src="docs/screenshots/readme/today.png" alt="MailForge on a desktop, dark theme: the Today list with overdue and upcoming bills and people waiting for an answer, and an open message with its actions">

<sub><b>Today.</b> What needs you now, each with its reason: a bill and its date, a person and how long they have waited. The rest is one tab away.</sub>

<table>
  <tr>
    <td width="62%"><img src="docs/screenshots/readme/send-confirm.png" alt="The send confirmation: from, to, subject, the text that will go out and the checks that ran, with a Send button"><br><sub><b>Nothing sends without you.</b> The confirm shows the exact addresses and text, and what the checks found.</sub></td>
    <td width="38%" rowspan="2"><img src="docs/screenshots/readme/phone-today.png" alt="The Today list on a phone"><br><sub><b>On a phone.</b> The same list; install it as an app from the browser.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/readme/reader-light.png" alt="The inbox with an open message in the light Paper theme"><br><sub><b>Light, dark and high-contrast themes.</b> Shown: Paper.</sub></td>
  </tr>
</table>

<sub>All pictures: a scratch instance with invented people and mail.</sub>

## Why MailForge

- Your mail stays on your machine. The database, the credentials and the web UI are local, and you choose whether a model sees your mail at all: none, one on your network, or a hosted service.
- A draft is only ever a draft. A person clicks Approve in the web UI before anything is sent, and agents cannot send at all.
- A program that helps with your mail gets only the permissions you tick, per mailbox, and every change it makes can be undone.
- Phishing, spam and mail that tries to instruct a model are caught before a model reads them.

## Features

**Never sends on its own.** The model can only propose drafts and labels. SMTP fires after a human clicks Approve, and the send path checks that an approval record exists. Recipients are limited to people already in the thread, your contacts or an allowlist. Pre-send checks (personal data, secrets, bad links) run again after you edit. [How and why](docs/safety.md).

**Agents with exact permissions.** Give an assistant or a script its own key and tick what it may do in each mailbox: read, tag, move between New, Later and Done, file, move to folders you choose, write drafts. There is no permission to send, approve, purge or read passwords. Every call is logged and every change has an Undo, including a folder move after it ran. [Agents and permissions](docs/agents.md), [the API](docs/api.md).

**Works with no AI, and with any AI.** With AI off, rules still sort, tag, label and search your mail. Switch on a local model server, a hosted provider (MiniMax, DeepSeek, OpenAI, OpenRouter, Anthropic or any OpenAI-compatible API) or an agent platform, one level at a time, with a daily cap on hosted calls. Quarantined mail never goes to any model, and held mail only if you let your own local one translate it. [AI backends](docs/ai-backends.md).

**Additionally:**
- Mail is screened before any model sees it: cleaned, scored for prompt injection, quarantined when too risky, links inert until you confirm ([How a message flows](docs/how-it-works.md#how-a-message-flows))
- A first screen that says what needs you today (bills by due date, people waiting, reminders, questions of yours nobody answered), then New / Later / Done, local full-text search, automatic tags for receipts, payments, tax and compliance mail, one-tap actions and keyboard shortcuts with Undo, and a Taxes view with CSV and zip export ([The approval UI](docs/how-it-works.md#the-approval-ui))
- Reply, Reply all and Forward, with Cc, Bcc and address completion; drafts save by themselves; mail you answered in another program moves to Done by itself
- Drafts and Sent beside the inbox views, per mailbox and searchable; Sent also shows mail sent from other programs; the whole conversation stands under an open mail
- A star shared with your other mail programs, an address book, several signatures per mailbox, and printing
- Every folder on the mail server: browse, search, open, and move a mail to the Inbox to answer it
- One label per mail saying what it needs from you (Reply, Pay, File, FYI, Junk), with a one-line reason
- Several IMAP mailboxes, a phone-friendly UI you can install as an app, drafts in your own style ([Configuration](docs/configuration.md))
- Automatic translation of non-English mail, shown under the original
- Tamper-evident audit log of every model call, approval, send and agent change (`mailforge audit-verify`)
- Daily checked snapshots of the mail database, and one place that lists every password and key by status
- Settings with a search, where a refused value says why and nothing you typed is lost
- Sign-in by PIN or password, with recovery that needs only access to the machine ([Accounts](docs/accounts.md))
- Runs as a background service or in Docker on Linux, Windows and macOS; demo mode with fictional mail ([Install](docs/install.md), [Commands](docs/commands.md#demo-mode))

Current version: 0.19.1, see the [changelog](CHANGELOG.md).

## Quick start

On Linux or macOS with `uv` installed (other systems and methods: [docs/install.md](docs/install.md)):

```bash
uv tool install --python 3.12 "mailforge[llm,rag] @ git+https://github.com/LaserLloyd/MailForge"   # scrub-check: allow (public repo URL)
mailforge version
mailforge demo
```

`mailforge demo` opens the approval UI in your browser with about 25 fictional messages. Review a draft and press Approve, Edit or Reject; in the demo nothing is sent. Ctrl-C stops it and deletes the demo data.

To use your own mail, run `mailforge setup-wizard`, then `mailforge llm-check`, then `mailforge serve` and open the printed URL.

## Requirements

- Python 3.12 or newer (uv fetches it for you)
- An IMAP/SMTP mailbox
- Optional: a model, either a local OpenAI-compatible server or a hosted API key (MailForge works without one)
- Linux, Windows or macOS

## Keys, backups and trouble

| You want to | Do this |
|---|---|
| Set, replace or test a password or key | Settings > Passwords and keys, or `mailforge keys` (`set`, `test`, `remove`). They live in the system password store; no value is ever shown again. |
| Back up | Nothing: a checked snapshot is made daily and before each new version. `mailforge backup` makes one now. Include the data folder in your own backup. |
| Restore | Stop the service, `mailforge backup --list`, `mailforge restore <snapshot>`, start it. [Details](docs/install.md#upgrade-and-uninstall) |
| Know why no mail arrives | The inbox says which mailbox, since when and why. `mailforge health` says it in a terminal. |
| Undo something from yesterday | Settings > Privacy and safety > Activity log: 7 days of changes, each with Undo. |

<img src="docs/screenshots/readme/keys.png" alt="Settings, Passwords and keys: each password and key by name with its status, and buttons to replace, test and remove it">

What it cannot do: work without an IMAP mailbox, or send by itself. More under [known limits](docs/known-limits.md).

## Documentation

| Topic | Document |
|---|---|
| Install (Linux, Windows, macOS, Docker, upgrade) | [docs/install.md](docs/install.md), [docs/deploy/docker.md](docs/deploy/docker.md) |
| Configuration, sites, agent link | [docs/configuration.md](docs/configuration.md) |
| Agents and permissions | [docs/agents.md](docs/agents.md), [docs/api.md](docs/api.md) |
| AI backends: none, local, hosted, platform | [docs/ai-backends.md](docs/ai-backends.md) |
| Commands and demo | [docs/commands.md](docs/commands.md) |
| Accounts, sign-in and lockout recovery | [docs/accounts.md](docs/accounts.md) |
| Safety design | [docs/safety.md](docs/safety.md), [SECURITY.md](SECURITY.md) |
| How it works, approval UI, architecture | [docs/how-it-works.md](docs/how-it-works.md) |
| Known limits | [docs/known-limits.md](docs/known-limits.md) |
| Licensing, contributing, changelog | [docs/LICENSING.md](docs/LICENSING.md), [CONTRIBUTING.md](CONTRIBUTING.md), [CHANGELOG.md](CHANGELOG.md) |

## How it compares

As of December 2026, from each product's own documentation. "Not stated" means the pages we read did not say; the two rows marked with an asterisk were read for Inbox Zero's GitHub page only, so the other columns say "Not compared" there.

| | MailForge | Inbox Zero | Gmail's built-in AI | Copilot in Outlook | [Proton Scribe](https://proton.me/support/proton-scribe-writing-assistant) |
|---|---|---|---|---|---|
| Self-hosted | Yes, local only | Yes, plus a hosted version | No, runs in Google's service | No, part of Microsoft 365 | No, built into Proton Mail; it can run on your own device |
| Mail providers | Any IMAP/SMTP mailbox | Gmail and Outlook | Gmail | Outlook with a work or school account; other accounts not stated in the pages we read | Proton Mail |
| Drafts replies | Yes | Yes | Yes (Help me write, suggested replies) | Yes (Draft with Copilot) | Yes |
| Summarizes mail | Yes (daily brief, weekly summary) | Not stated | Yes (thread summaries) | Yes (thread summaries) | Not stated |
| Human approval before send | Required, cannot be turned off | Not stated | You press Send | Not stated | You review and send |
| Model choice | None, a local server, or a hosted provider you pick | Not stated | Google's Gemini | Not stated | Proton's servers or your own device |
| Works with AI switched off* | Yes, rules do the sorting | Not stated | Not compared | Not compared | Not compared |
| Per-agent permissions and Undo for programs that use your mail* | Yes (per mailbox, per permission, every change undoable) | Not stated | Not compared | Not compared | Not compared |

Inbox Zero is the better pick if you use Gmail or Outlook and want a hosted, polished service. Gmail's own AI is the better pick if you live in Gmail and want no setup. Copilot in Outlook is the better pick if your mail is in Outlook on a work or school account that has a Microsoft 365 Copilot licence. Proton Scribe is the better pick if your mailbox is Proton Mail.

<!-- themeforge:start -->
## Interface

The look, the controls and some of the scripts come from [CoreForge](https://github.com/LaserLloyd/CoreForge) and are committed here, so nothing has to be downloaded. How the interface works and how to change it: [docs/UI.md](docs/UI.md).
<!-- themeforge:end -->

## License and contact

MIT No Attribution ([MIT-0](LICENSE)); third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Published by Laser Lloyd, https://www.laserlloyd.com

## Recent updates

- **2027-01-02 (0.19.1):** Newsletters and receipts that used to be stored empty are read in full, a receipt's total is no longer its subtotal, and tax years and `after:` / `before:` go by your own midnight.
- **2027-01-01 (0.19.0):** Saving is in plain sight: a bar with Save and Discard appears at the top as soon as something differs from what is saved, in Settings and while you write. Settings has a Close button. The interface kit is now CoreForge 3.0.
- **2026-12-31:** The interface kit is on its release 2.6.2: the Enter that ends a Japanese, Chinese or Korean word no longer saves a form, in Safari too.
- **2026-12-31 (0.18.0):** Several signatures per mailbox: pick one for each mail in the editor, with a default for new mail and another for replies.
- **2026-12-30 (0.17.0):** A star that your other mail programs show too, an address book, printing, and drafts begun on another device can be finished here.
- **2026-12-30 (0.16.0):** Drafts and Sent are one press from the inbox, on a phone too, with their own search. Drafts save by themselves, with Cc and Bcc. Sent also shows what you sent from other programs, with its files. An open mail shows its whole conversation. Folders opens every folder on your mail server.
- **2026-12-26 (0.15.0):** Files on new mail and replies, with a preview panel; files from agents wait until you allow them. A clearer web UI. An open mail has its text high on the screen with Reply, Done and Until in one row; the list has one row of tabs and one Filter; Settings has nine sections with a search, tests a mail server before saving it, and keeps what you typed when a value is refused.
- **2026-12-24 (0.14.0):** A translation or rewrite you click goes ahead of background work on a shared model server, and an automatic translation that met a busy server is tried again instead of being given up. The model that searches your reference documents can run on its own small server.
- **2026-12-23 (0.13.0):** Reply all and Forward. Mail you answered in another program is Done here too, and changes to your mail can be undone for 7 days. A full disk or a damaged mail database is now said in plain words, with the way back.
- **2026-12-23 (0.12.0):** Security update: mail goes to exactly the addresses the Send confirm shows, and a send that was cut off is never repeated without a warning.
- **2026-12-23 (0.11.0):** A Today screen with what needs you and why, one page for every password and key, and daily backups with a restore command.

Older versions are in the [changelog](CHANGELOG.md).
