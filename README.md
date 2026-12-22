# MailForge

Email triage that runs on your own machine: it screens and sorts incoming mail, drafts replies with a model you choose, and sends nothing until you approve it.

<table>
  <tr>
    <td width="50%"><img src="docs/screenshots/readme/dashboard.png" alt="MailForge dashboard on the Glacier theme: counts of new, unread, quarantined and filtered mail, one card per inbox, and what needs your action"><br><sub><b>Dashboard.</b> Every mailbox at a glance: what is new, what needs a reply, what was quarantined or filtered.</sub></td>
    <td width="50%"><img src="docs/screenshots/readme/draft-approval.png" alt="MailForge draft approval screen: the incoming message, provenance and guardrail checks, a new-external-recipient notice and the Approve and Send button"><br><sub><b>Approval.</b> Nothing sends without you: edit the draft, read the pre-send checks, then Approve &amp; Send.</sub></td>
  </tr>
</table>

<sub>Captured in <code>mailforge demo</code>: fictional mail, no mailbox connected, and a stand-in local model server.</sub>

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
- A first screen that says what needs you today (bills by due date, people waiting, reminders, questions of yours nobody answered), then New / Later / Done, local full-text search, automatic tags for receipts, payments, tax and compliance mail, one-tap actions with Undo, and a Taxes view with CSV and zip export ([The approval UI](docs/how-it-works.md#the-approval-ui))
- One label per mail saying what it needs from you (Reply, Pay, File, FYI, Junk), with a one-line reason
- Several IMAP mailboxes, a phone-friendly UI you can install as an app, drafts in your own style ([Configuration](docs/configuration.md))
- Automatic translation of non-English mail, shown under the original
- Tamper-evident audit log of every model call, approval, send and agent change (`mailforge audit-verify`)
- Daily checked snapshots of the mail database, and one place that lists every password and key by status
- Sign-in by PIN or password, with recovery that needs only access to the machine ([Accounts](docs/accounts.md))
- Runs as a background service or in Docker on Linux, Windows and macOS; demo mode with fictional mail ([Install](docs/install.md), [Commands](docs/commands.md#demo-mode))

Current version: 0.12.0, see the [changelog](CHANGELOG.md).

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

## License and contact

MIT No Attribution ([MIT-0](LICENSE)); third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Published by Laser Lloyd, https://www.laserlloyd.com
