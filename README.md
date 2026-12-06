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

- Your mail stays on your machine. The database, the credentials and the web UI are local, and you pick the model, a local server or a hosted API.
- A draft is only ever a draft. A person clicks Approve in the web UI before anything is sent, and agents cannot send at all.
- Phishing, spam and mail that tries to instruct the model are caught before a model reads them.
- You can try it with fictional mail first. No mailbox is needed for the demo.

## Features

**Never sends on its own.** The model can only propose drafts and labels. SMTP fires after a human clicks Approve, and the send path checks that an approval record exists. Recipients are limited to people already in the thread, your contacts or an allowlist. Pre-send checks (personal data, secrets, bad links, cross-thread leaks) run again after you edit. [How and why](docs/safety.md).

**Screens hostile mail before any model sees it.** Mail is cleaned, scored for prompt injection and sorted into content, potential spam or potential issue. A message that scores too high is quarantined: no model reads it until you release it. Links stay inert until you confirm them. Deleting is two-stage and can reach the mail server. [How a message flows](docs/how-it-works.md#how-a-message-flows).

**A triage dashboard for several mailboxes.** IMAP across multiple accounts, one dashboard for what needs a reply or action, an AI review queue, bulk actions, and a phone-friendly UI you can install as an app. Drafts use your own style guides and documents. [The approval UI](docs/how-it-works.md#the-approval-ui).

**Additionally:**
- An inbox that opens on New mail (New / Later / Done instead of read and unread), local full-text search, automatic tags for receipts, payments, bills, tax and compliance mail, one-tap actions with Undo, and a Taxes view with CSV and zip export ([The approval UI](docs/how-it-works.md#the-approval-ui))
- Local model server or a hosted OpenAI-compatible API, with the local server as fallback ([Configuration](docs/configuration.md))
- Automatic translation of non-English mail, shown under the original
- Tamper-evident audit log of every model call, approval and send (`mailforge audit-verify`)
- Sign-in by PIN or password, with recovery that needs only access to the machine ([Accounts](docs/accounts.md))
- A JSON bridge for local agents: read, triage, daily brief and draft, never send ([Configuration](docs/configuration.md#the-optional-agent-link))
- Per-site screening modes, knowledge library and reply templates
- Demo mode with fictional mail ([Commands](docs/commands.md#demo-mode))
- Runs as a background service or in Docker on Linux, Windows and macOS ([Install](docs/install.md))

Current version: 0.9.0.dev1 (development build), see the [changelog](CHANGELOG.md).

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
- A model: a local OpenAI-compatible server, or a hosted API key
- Linux, Windows or macOS

## Documentation

| Topic | Document |
|---|---|
| Install (Linux, Windows, macOS, Docker, upgrade) | [docs/install.md](docs/install.md), [docs/deploy/docker.md](docs/deploy/docker.md) |
| Configuration, sites, agent link | [docs/configuration.md](docs/configuration.md) |
| Commands and demo | [docs/commands.md](docs/commands.md) |
| Accounts, sign-in and lockout recovery | [docs/accounts.md](docs/accounts.md) |
| Safety design | [docs/safety.md](docs/safety.md), [SECURITY.md](SECURITY.md) |
| How it works, approval UI, architecture | [docs/how-it-works.md](docs/how-it-works.md) |
| Known limits | [docs/known-limits.md](docs/known-limits.md) |
| Licensing, contributing, changelog | [docs/LICENSING.md](docs/LICENSING.md), [CONTRIBUTING.md](CONTRIBUTING.md), [CHANGELOG.md](CHANGELOG.md) |

## How it compares

As of December 2026, from each product's own documentation.

| | MailForge | Inbox Zero | Gmail's built-in AI | Copilot in Outlook | [Proton Scribe](https://proton.me/support/proton-scribe-writing-assistant) |
|---|---|---|---|---|---|
| Self-hosted | Yes, local only | Yes, plus a hosted version | No, runs in Google's service | No, part of Microsoft 365 | No, built into Proton Mail; it can run on your own device |
| Mail providers | Any IMAP/SMTP mailbox | Gmail and Outlook | Gmail | Outlook with a work or school account; other accounts not stated in the pages we read | Proton Mail |
| Drafts replies | Yes | Yes | Yes (Help me write, suggested replies) | Yes (Draft with Copilot) | Yes |
| Summarizes mail | Yes (daily brief, weekly summary) | Not stated | Yes (thread summaries) | Yes (thread summaries) | Not stated |
| Human approval before send | Required, cannot be turned off | Not stated | You press Send | Not stated | You review and send |
| Model choice | Local server or any OpenAI-compatible API | Not stated | Google's Gemini | Not stated | Proton's servers or your own device |

Inbox Zero is the better pick if you use Gmail or Outlook and want a hosted, polished service. Gmail's own AI is the better pick if you live in Gmail and want no setup. Copilot in Outlook is the better pick if your mail is in Outlook on a work or school account that has a Microsoft 365 Copilot licence. Proton Scribe is the better pick if your mailbox is Proton Mail.

## License and contact

MIT No Attribution ([MIT-0](LICENSE)); third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Published by Laser Lloyd, https://www.laserlloyd.com
