"""What an agent may be allowed to do: a closed set of capabilities.

An agent (a keyed client such as an OpenClaw seat) holds grants of the form
(agent, mailbox, capability). Every grant is a row; nothing is wildcarded, and
a mailbox added later has no grants for existing agents.

SENDING IS ABSENT BY CONSTRUCTION. There is no capability, op, route, CLI
subcommand or config key that sends mail, approves a draft for sending,
releases quarantine, purges or expunges mail, adds or removes a mailbox, reads
or writes credentials, changes settings, grants capabilities or issues keys.
A person presses Send in the MailForge UI; nothing else can.
``tests/unit/test_agents_no_send_static.py`` pins this: ``set(Capability)``
must equal :data:`FROZEN`, and no member may name any of those powers.

Snooze is not a member: it waits for the owner's answer (plan Q7).
"""

from __future__ import annotations

from enum import StrEnum


class Capability(StrEnum):
    READ_LIST = "read_list"
    READ_BODY = "read_body"
    SEARCH = "search"
    TAG = "tag"
    READ_ATTACHMENTS = "read_attachments"
    ANNOTATE = "annotate"
    CHANGE_STATE = "change_state"
    ARCHIVE = "archive"
    FILE = "file"
    MOVE_FOLDER = "move_folder"
    MARK_SPAM = "mark_spam"
    TRASH = "trash"
    DRAFT_REPLY = "draft_reply"
    DRAFT_NEW = "draft_new"
    DRAFT_EDIT = "draft_edit"
    DRAFT_ATTACH = "draft_attach"
    EXPORT = "export"
    KNOWLEDGE_READ = "knowledge_read"
    KNOWLEDGE_WRITE = "knowledge_write"
    READ_SETTINGS = "read_settings"


#: The complete set. A change here is a security change and must be deliberate.
FROZEN = frozenset({
    "read_list", "read_body", "search", "tag", "read_attachments", "annotate",
    "change_state", "archive", "file", "move_folder", "mark_spam", "trash",
    "draft_reply", "draft_new", "draft_edit", "draft_attach", "export", "knowledge_read",
    "knowledge_write", "read_settings",
})

#: A new agent's grants on a mailbox when the owner gives it nothing else.
DEFAULTS = (Capability.READ_LIST, Capability.READ_BODY, Capability.SEARCH, Capability.TAG)

#: UI/CLI shortcuts that fill the grid; only the resulting rows are stored.
PRESETS: dict[str, tuple[Capability, ...]] = {
    "reader": DEFAULTS,
    "sorter": DEFAULTS + (
        Capability.CHANGE_STATE, Capability.ARCHIVE, Capability.FILE, Capability.MARK_SPAM,
    ),
    "drafter": DEFAULTS + (
        Capability.DRAFT_REPLY, Capability.DRAFT_EDIT, Capability.KNOWLEDGE_READ,
    ),
}

#: Plain names for people (CLI, Settings).
LABELS: dict[Capability, str] = {
    Capability.READ_LIST: "See the mail list (sender, subject, date, state, tags)",
    Capability.READ_BODY: "Read mail text and attachment names",
    Capability.SEARCH: "Search mail",
    Capability.TAG: "Add tags (never removes yours)",
    Capability.READ_ATTACHMENTS: "Download attachments",
    Capability.ANNOTATE: "Write notes",
    Capability.CHANGE_STATE: "Move between New, Later and Done",
    Capability.ARCHIVE: "Save (out of the inbox)",
    Capability.FILE: "File into Receipts or Payments",
    Capability.MOVE_FOLDER: "Move to folders you tick",
    Capability.MARK_SPAM: "Mark spam (never teaches sender rules)",
    Capability.TRASH: "Move to Trash (full holding period)",
    Capability.DRAFT_REPLY: "Write reply drafts (to the sender only)",
    Capability.DRAFT_NEW: "Write new-mail drafts",
    Capability.DRAFT_EDIT: "Edit or withdraw its own drafts until you open them",
    Capability.DRAFT_ATTACH: "Attach files to its own drafts until you open them",
    Capability.EXPORT: "Export the Taxes list",
    Capability.KNOWLEDGE_READ: "Read templates, references and guidance",
    Capability.KNOWLEDGE_WRITE: "Change templates, references and guidance",
    Capability.READ_SETTINGS: "Read a settings summary (no secrets)",
}


def parse(value: str) -> Capability:
    """A capability from its name; ``ValueError`` for anything else."""
    try:
        return Capability(str(value or "").strip().lower())
    except ValueError:
        raise ValueError(
            f"unknown capability {value!r}; choose from {', '.join(sorted(FROZEN))}"
        ) from None
