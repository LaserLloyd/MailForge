# Agents and permissions

An agent is a program that reads or sorts your mail for you: an assistant, a script, another
app. MailForge lets you decide, mailbox by mailbox, exactly what each one may do. Everything
else is refused, and every change an agent makes can be undone.

**No agent can send mail.** There is no permission, button, route or setting for sending,
approving a draft, releasing quarantined mail, purging mail, or reading credentials. A person
presses Send in the MailForge web UI. The list of permissions is closed and fixed in the code;
a test fails if a send-like one appears.

## How it works

- Each agent has its own **key** (`mfk_<id>_<secret>`). The key is shown once when you make it;
  MailForge keeps only a fingerprint. Rotate it (the old key can keep working for 10 minutes so
  you can switch over, or stop at once) or revoke every key of the agent in one click.
- Each agent has **permissions per mailbox**. Nothing is allowed until you tick it, and a mailbox
  added later starts with none. A mailbox is named exactly; there is no "all mailboxes".
- The agent talks to MailForge over the local [agent API](api.md). It answers only on this
  computer unless you turn on `[api] allow_remote`.
- Every call is written to the agent's **activity log**, and every change is **undoable**.

## Set one up

In the web UI: Settings, Agents, Add agent, then Add agent in the bar at the top. The page shows the key once.
Pick a preset to start from, then adjust the grid.

On the command line:

```sh
mailforge agents add mailreader --preset reader --mailbox work --key-file ~/.config/mailreader.key
mailforge agents grant mailreader --mailbox work --cap change_state
mailforge agents list
mailforge agents capabilities      # every permission in plain words
mailforge agents rotate mailreader     # also: revoke, disable, enable, limits, activity, undo
```

Presets: **reader** (see the list, read text, search, add tags), **sorter** (reader, plus Later
and Done, Save, filing and spam marks), **drafter** (reader, plus reply drafts for you to check
and your knowledge library). "Nothing yet" starts empty.

## The permissions

| Permission | What it allows |
|---|---|
| `read_list` | See the mail list: sender, subject, date, state and tags. No text snippet. |
| `read_body` | Read mail text and attachment names, and the first lines of mail and drafts in the list. |
| `search` | Search mail, including its text. Without it, a list search matches sender and subject only. Search results show the first lines of a mail only with `read_body` too. |
| `read_attachments` | Download attached files. |
| `draft_attach` | Add files to drafts it wrote, and remove them, until you open the draft. Each file is held until you allow it. No preset includes it, and no existing agent gets it. |
| `tag` | Add tags from MailForge's own list. It can remove only tags it added itself; your tags always win. |
| `annotate` | Write notes about a message. |
| `change_state`, `archive` | Move mail between New, Later and Done; Save it out of the inbox. |
| `file` | File a receipt or payment into the Receipts or Payments folder. |
| `move_folder` | Move mail into a folder you tick for this agent and mailbox (below). |
| `mark_spam` | Mark spam. It never teaches MailForge to filter that sender. |
| `trash` | Move to Trash, with the full holding period so Undo works. |
| `draft_reply`, `draft_new`, `draft_edit` | Write drafts. Replies go to the sender; a new draft has one address. The agent can change only its own drafts, and only until you open them. |
| `export` | The Taxes list as a file. |
| `knowledge_read`, `knowledge_write` | Read, or change, your templates, references and guidance. |
| `read_settings` | A settings summary with no secrets. |

Reading and tagging are the safe set. Ticking anything else shows a warning, because any
program that can read the agent's key can then do the same. Keep key files private (mode 600).

## Moving mail to folders (`move_folder`)

Off for every agent until you choose folders. In Settings, Agents, open the agent; under the
grid, press **Read folders** for a mailbox: MailForge asks the mail server for its folder list
(and reuses the answer for five minutes). Switch on the folders this agent may use; the first
switch turns `move_folder` on for that mailbox, the last one off. The agent can see its
folders in the answer to `GET /api/v1/mailboxes` (`move_folders`). On the command line:
`mailforge agents grant <id> --mailbox <name> --cap move_folder --folder Projects`.

- The inbox, Trash, Junk or Spam, Sent and Drafts folders (also under their names in other
  languages, and any folder the server flags that way) are never offered and always refused.
- A folder that is not on the server is refused. The agent never creates folders.
- The move is **delayed**: it is recorded, and runs 20 seconds later. Undo inside that time
  cancels it and the server is never touched. After it ran, Undo moves the message back (a
  UID MOVE, checked against the message's Message-ID first).
- Quarantined, held and permanently deleted mail is never moved.
- If the server cannot do the move (it is down, the folder was deleted meanwhile, the login fails), MailForge tries again a few times, then gives up: the mail stays where it was, shows in New again, and the agent's activity gets an error row saying the move failed.
- Moves count against the agent's daily file-and-move limit and show in its activity.

## Undo and activity

Settings, Agents, open an agent: its activity lists what each agent did, with Undo on every change.
In the inbox, a "Changed by agents" filter shows mail an agent moved out of New, and the mail
reader shows each agent's history on that message with its Undo. "Undo everything since" reverses
a time range, newest first, after one confirmation that lists the counts.

Undo is refused ("changed since") when you or another change touched the mail afterwards: an
agent's undo never rolls back your own work. A failed undo (the server refused the move back, or
the mail was purged) is recorded as an error and never reported as done. Revoking an agent's
last working key, or switching the agent off, takes back the folder moves it queued in the last minute that the server has not done yet.
Settings, Privacy and safety, Activity log shows the last 7 days of changes by you and by agents together, each with Undo.

## Limits

Per agent, adjustable with `mailforge agents limits <id> --set name=value`: 120 calls and 30
changes a minute, 50 messages a call, and daily counts for tags and state changes, Trash, spam,
filing and folder moves, drafts, exports and notes. Ten failed key checks a minute for one key id lock
that id out for 60 seconds.

## What an agent can never do

Send, approve or release anything held, purge or empty Trash, add or remove a mailbox, read or
write passwords, change settings, grant itself permissions or make keys. These are absent from
the code, not switched off.
