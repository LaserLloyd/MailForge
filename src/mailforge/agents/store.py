"""Agents, grants and the action log (tables in :mod:`mailforge.db.agents_store`).

Agents, keys and grants change only from the owner's side (the local CLI
``mailforge agents ...`` and, later, the owner's UI session). Nothing an agent
can call reaches the functions that write them.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .capabilities import Capability, parse

AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")

#: Folder names an agent may never be granted as a move target (compared on the
#: last path part, case-insensitive): mail moved there can be deleted by the
#: provider without passing MailForge's Trash holding period.
FORBIDDEN_FOLDER_WORDS = frozenset({
    "trash", "junk", "spam", "bulk", "deleted", "deleted items", "deleted messages",
    "bin", "papierkorb", "corbeille", "papelera", "cestino", "prullenbak",
    "ゴミ箱", "迷惑メール", "削除済みアイテム", "junk e-mail", "junk email",
    # localized Trash / Junk names the common providers use
    "junk-e-mail", "junk-email", "junk mail", "gelöschte elemente", "gelöschte objekte", "gelöschte nachrichten", "gelöscht",
    "elementos eliminados", "elementos borrados", "papelera de reciclaje", "correo no deseado",
    "courrier indésirable", "indésirables", "éléments supprimés", "messages supprimés",
    "lixeira", "itens excluídos", "itens apagados", "lixo eletrônico", "lixo",
    "kosz", "elementy usunięte", "wiadomości-śmieci",
    "posta eliminata", "posta indesiderata", "elementi eliminati",
    "verwijderde items", "ongewenste e-mail", "ongewenst",
    "корзина", "спам", "удалённые", "удаленные", "wastebasket", "rubbish",
    # Sent and Drafts are the owner's own record, not a place to file into
    "sent", "sent items", "sent mail", "sent messages", "drafts", "outbox",
    "gesendet", "gesendete elemente", "entwürfe", "brouillons", "envoyés", "éléments envoyés",
    "enviados", "borradores", "rascunhos", "bozze", "inviati",
})

#: IMAP special-use attributes (RFC 6154) that make a folder off limits.
FORBIDDEN_SPECIAL_USE = frozenset({"\\trash", "\\junk", "\\drafts", "\\sent"})


def folder_word_forbidden(name: str) -> bool:
    """True when the folder's last path part (or whole name) is a Trash / Junk /
    Sent / Drafts word in any common language."""
    folder = str(name or "").strip()
    last = re.split(r"[/.]", folder)[-1].strip().lower()
    return last in FORBIDDEN_FOLDER_WORDS or folder.lower() in FORBIDDEN_FOLDER_WORDS


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ago_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class AgentError(ValueError):
    """Bad input to an owner-side agent command."""


# ---------------------------------------------------------------- agents
def validate_agent_id(agent_id: str) -> str:
    value = str(agent_id or "").strip().lower()
    if not AGENT_ID_RE.match(value):
        raise AgentError(
            "agent id: 2-40 characters, a lowercase letter first, then letters, digits, - or _"
        )
    return value


def add_agent(store: Any, agent_id: str, display_name: str = "", description: str = "") -> str:
    aid = validate_agent_id(agent_id)
    if get_agent(store, aid) is not None:
        raise AgentError(f"agent {aid} already exists")
    store.conn.execute(
        "INSERT INTO agents(id,display_name,description,created_at) VALUES(?,?,?,?)",
        (aid, (display_name or aid).strip()[:80], str(description or "")[:300], now_iso()),
    )
    store.conn.commit()
    return aid


def get_agent(store: Any, agent_id: str) -> Any:
    return store.conn.execute("SELECT * FROM agents WHERE id=?", (str(agent_id),)).fetchone()


def list_agents(store: Any) -> list[Any]:
    return store.conn.execute("SELECT * FROM agents ORDER BY id").fetchall()


def set_disabled(store: Any, agent_id: str, disabled: bool) -> None:
    if get_agent(store, agent_id) is None:
        raise AgentError(f"no agent {agent_id}")
    store.conn.execute(
        "UPDATE agents SET disabled_at=? WHERE id=?",
        (now_iso() if disabled else None, str(agent_id)),
    )
    store.conn.commit()
    if disabled:
        from .undo import cancel_queued

        cancel_queued(store, agent_id)


def agent_limits(store: Any, agent_id: str) -> dict[str, int]:
    row = get_agent(store, agent_id)
    try:
        data = json.loads(row["limits_json"] or "{}") if row is not None else {}
    except ValueError:
        data = {}
    return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}


def set_agent_limit(store: Any, agent_id: str, name: str, value: int | None) -> dict[str, int]:
    from .limits import DEFAULTS

    if name not in DEFAULTS:
        raise AgentError(f"unknown limit {name!r}; choose from {', '.join(sorted(DEFAULTS))}")
    if get_agent(store, agent_id) is None:
        raise AgentError(f"no agent {agent_id}")
    limits = agent_limits(store, agent_id)
    if value is None:
        limits.pop(name, None)
    else:
        if int(value) < 0 or int(value) > 100000:
            raise AgentError("a limit is a whole number from 0 to 100000")
        limits[name] = int(value)
    store.conn.execute("UPDATE agents SET limits_json=? WHERE id=?",
                       (json.dumps(limits, sort_keys=True), str(agent_id)))
    store.conn.commit()
    return limits


# ---------------------------------------------------------------- grants
def _check_folder(name: str, special_use: Iterable[str] = ()) -> str:
    folder = str(name or "").strip()
    if not folder or len(folder) > 200 or any(ord(c) < 32 for c in folder):
        raise AgentError("a folder name is one line of 1-200 characters")
    if folder_word_forbidden(folder) or folder.upper() == "INBOX" \
            or folder in set(special_use):
        raise AgentError(f"{folder!r} cannot be a move target for an agent "
                         "(Trash, Junk, Spam, Sent, Drafts and the inbox are never allowed)")
    return folder


def folder_allowed(name: str) -> bool:
    try:
        _check_folder(name)
    except AgentError:
        return False
    return True


def grant(
    store: Any, agent_id: str, mailbox: str, capabilities: Iterable[Capability | str],
    *, known_mailboxes: Iterable[str], granted_by: str = "owner",
    folders: Iterable[str] | None = None, special_use: Iterable[str] = (),
) -> list[str]:
    """Add grants. ``special_use``: folder names the server flags \\Trash, \\Junk,
    \\Drafts or \\Sent (never a move target, whatever they are called). ``known_mailboxes``: the configured mailbox names (a grant
    names exactly one existing mailbox; there is no wildcard)."""
    if get_agent(store, agent_id) is None:
        raise AgentError(f"no agent {agent_id}")
    if mailbox not in set(known_mailboxes):
        raise AgentError(f"no mailbox named {mailbox!r}")
    caps = [parse(c) for c in capabilities]
    folder_list = [_check_folder(f, special_use) for f in (folders or [])]
    if folder_list and Capability.MOVE_FOLDER not in caps:
        raise AgentError("--folder only applies with the move_folder capability")
    if Capability.MOVE_FOLDER in caps and not folder_list:
        raise AgentError("move_folder needs at least one --folder the agent may move mail to")
    added: list[str] = []
    for cap in caps:
        scope = json.dumps({"folders": sorted(set(folder_list))}) \
            if cap == Capability.MOVE_FOLDER else None
        store.conn.execute(
            "INSERT INTO agent_grants(agent_id,mailbox,capability,granted_at,granted_by,scope_json) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(agent_id,mailbox,capability) DO UPDATE SET "
            "scope_json=excluded.scope_json, granted_at=excluded.granted_at, "
            "granted_by=excluded.granted_by",
            (str(agent_id), mailbox, cap.value, now_iso(), str(granted_by)[:80], scope),
        )
        added.append(cap.value)
    store.conn.commit()
    return added


def set_folder_tick(store: Any, agent_id: str, mailbox: str, folder: str, on: bool, *,
                    known_mailboxes: Iterable[str], available: Iterable[str] | None = None,
                    special_use: Iterable[str] = (), granted_by: str = "owner") -> list[str]:
    """Allow or stop allowing one folder for ``move_folder`` on one mailbox (owner side only).
    The first folder switches the capability on, the last one off. ``available`` is the server's
    folder list: a folder not in it is refused. Returns the folders now allowed."""
    cap = Capability.MOVE_FOLDER
    if mailbox not in set(known_mailboxes):
        raise AgentError(f"no mailbox named {mailbox!r}")
    current = {str(f) for f in (grant_scope(store, agent_id, mailbox, cap).get("folders") or [])}
    if on:
        if available is not None and folder not in set(available):
            raise AgentError(f"there is no folder {folder!r} on the server")
        current.add(folder)
    else:
        current.discard(folder)
    if current:
        grant(store, agent_id, mailbox, [cap], known_mailboxes=known_mailboxes,
              granted_by=granted_by, folders=sorted(current), special_use=special_use)
    else:
        revoke_grant(store, agent_id, mailbox, [cap])
    return sorted(current)


def revoke_grant(store: Any, agent_id: str, mailbox: str,
                 capabilities: Iterable[Capability | str] | None = None) -> int:
    """Remove grants (all of this agent's on ``mailbox`` when ``capabilities`` is None)."""
    if capabilities is None:
        cur = store.conn.execute("DELETE FROM agent_grants WHERE agent_id=? AND mailbox=?",
                                 (str(agent_id), mailbox))
    else:
        caps = [parse(c).value for c in capabilities]
        ph = ",".join("?" * len(caps))
        cur = store.conn.execute(
            f"DELETE FROM agent_grants WHERE agent_id=? AND mailbox=? AND capability IN ({ph})",
            (str(agent_id), mailbox, *caps),
        )
    store.conn.commit()
    return int(cur.rowcount)


def drop_mailbox_grants(store: Any, mailbox: str) -> int:
    """Delete every agent's grants on a mailbox that was removed, so a mailbox
    added later under the same name starts with none."""
    cur = store.conn.execute("DELETE FROM agent_grants WHERE lower(mailbox)=lower(?)",
                             (str(mailbox),))
    store.conn.commit()
    return int(cur.rowcount)


def grants_for(store: Any, agent_id: str) -> dict[str, dict[str, Any]]:
    """``{mailbox: {capability: scope or None}}``."""
    out: dict[str, dict[str, Any]] = {}
    for r in store.conn.execute(
        "SELECT mailbox, capability, scope_json FROM agent_grants WHERE agent_id=? "
        "ORDER BY mailbox, capability", (str(agent_id),),
    ):
        try:
            scope = json.loads(r["scope_json"]) if r["scope_json"] else None
        except ValueError:
            scope = None
        out.setdefault(str(r["mailbox"]), {})[str(r["capability"])] = scope
    return out


def has_grant(store: Any, agent_id: str, mailbox: str, capability: Capability) -> bool:
    return store.conn.execute(
        "SELECT 1 FROM agent_grants WHERE agent_id=? AND mailbox=? AND capability=?",
        (str(agent_id), mailbox, capability.value),
    ).fetchone() is not None


def grant_scope(store: Any, agent_id: str, mailbox: str, capability: Capability) -> dict[str, Any]:
    row = store.conn.execute(
        "SELECT scope_json FROM agent_grants WHERE agent_id=? AND mailbox=? AND capability=?",
        (str(agent_id), mailbox, capability.value),
    ).fetchone()
    try:
        data = json.loads(row["scope_json"]) if row is not None and row["scope_json"] else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------- actions
def record_action(store: Any, **f: Any) -> int:
    def js(value: Any) -> str | None:
        return None if value is None else json.dumps(value, ensure_ascii=False, default=str)

    cur = store.conn.execute(
        "INSERT INTO agent_actions(ts,agent_id,key_id,op,capability,mailbox,message_ids,draft_id,"
        "request_id,outcome,reason,before_json,after_json,undo_ref) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            now_iso(), f.get("agent_id"), f.get("key_id"), str(f["op"])[:60],
            f.get("capability"), f.get("mailbox"), js(f.get("message_ids")),
            f.get("draft_id"), f.get("request_id"), f["outcome"],
            (str(f["reason"])[:500] if f.get("reason") else None),
            js(f.get("before")), js(f.get("after")), f.get("undo_ref"),
        ),
    )
    store.conn.commit()
    return int(cur.lastrowid or 0)


def get_action(store: Any, action_id: int) -> Any:
    return store.conn.execute("SELECT * FROM agent_actions WHERE id=?", (int(action_id),)).fetchone()


def list_actions(store: Any, agent_id: str | None = None, limit: int = 50) -> list[Any]:
    if agent_id is None:
        return store.conn.execute(
            "SELECT * FROM agent_actions ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return store.conn.execute(
        "SELECT * FROM agent_actions WHERE agent_id=? ORDER BY id DESC LIMIT ?",
        (str(agent_id), int(limit)),
    ).fetchall()


def prune_reads(store: Any, days: int = 90) -> int:
    """Read rows are kept 90 days; writes (anything with an undo or a before
    state) are kept."""
    cur = store.conn.execute(
        "DELETE FROM agent_actions WHERE ts<? AND before_json IS NULL AND undo_ref IS NULL "
        "AND outcome='ok' AND op NOT IN ('undo')",
        (ago_iso(days * 86400),),
    )
    store.conn.commit()
    return int(cur.rowcount)


# ---------------------------------------------------------------- owner's views (Settings, inbox, reader)
#: Ops that can take mail out of New (state, Saved, Trash, spam, filed, moved).
MOVED_OUT_OPS = frozenset({"mark-read", "state", "archive", "file", "move", "trash", "flag"})

#: Plain words for what an agent did, for Activity and History (never raw op names).
OP_WORDS: dict[str, str] = {
    "mark-read": "Changed read state", "state": "Moved between New, Later and Done",
    "archive": "Saved", "trash": "Moved to Trash", "flag": "Marked as spam",
    "notspam": "Marked as not spam", "tag": "Added tags", "file": "Filed",
    "move": "Moved to a folder", "reply": "Wrote a reply draft", "propose": "Wrote a reply draft",
    "revise": "Rewrote a reply draft", "compose": "Wrote a new-mail draft",
    "edit-draft": "Edited its draft", "withdraw-draft": "Withdrew its draft",
    "draft-attach": "Attached a file to its draft", "draft-detach": "Removed a file from its draft",
    "note-add": "Wrote a note", "export-taxes": "Exported the Taxes list", "undo": "Undid an action",
    "list": "Read the mail list", "get": "Read a message", "search": "Searched mail",
    "drafts": "Read drafts", "draft": "Read a draft", "attachments": "Read attachment names",
    "attachment": "Downloaded an attachment", "status": "Read the status", "whoami": "Checked its permissions",
    "activity": "Read its own activity", "config-summary": "Read a settings summary",
}
#: What a row chip says, by op ("Sorted by X", "Tagged by X", "Draft by X").
_CHIP_VERB = {"tag": "Tagged by", "reply": "Draft by", "propose": "Draft by", "revise": "Draft by",
              "compose": "Draft by", "edit-draft": "Draft by", "draft-attach": "Draft by",
              "draft-detach": "Draft by", "note-add": "Noted by"}


def op_words(op: str) -> str:
    return OP_WORDS.get(op, op.replace("-", " ").capitalize())


def _ids_of(raw: Any) -> list[int]:
    try:
        data = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [int(i) for i in data if isinstance(i, int)] if isinstance(data, list) else []


def display_name(store: Any, agent_id: str) -> str:
    row = get_agent(store, agent_id)
    return str(row["display_name"] or row["id"]) if row is not None else str(agent_id or "an agent")


def _write_rows(store: Any, days: float) -> list[Any]:
    """Successful, not-undone writes of the last ``days`` days, oldest first."""
    return store.conn.execute(
        "SELECT * FROM agent_actions WHERE outcome='ok' AND undo_ref IS NOT NULL "
        "AND undone_at IS NULL AND op!='undo' AND ts>=? ORDER BY id",
        (ago_iso(days * 86400),),
    ).fetchall()


def changed_by_agents(store: Any, days: float = 7) -> dict[int, dict[str, Any]]:
    """``{message id: latest agent write}`` for mail an agent changed in the last
    ``days`` days (undone actions do not count). Drafts count through their mail."""
    out: dict[int, dict[str, Any]] = {}
    for r in _write_rows(store, days):
        ids = _ids_of(r["message_ids"])
        if not ids and r["draft_id"]:
            d = store.conn.execute("SELECT message_id FROM drafts WHERE id=?",
                                   (int(r["draft_id"]),)).fetchone()
            ids = [int(d["message_id"])] if d is not None and d["message_id"] else []
        for mid in ids:
            out[mid] = {"action_id": int(r["id"]), "agent_id": r["agent_id"], "op": r["op"],
                        "ts": r["ts"]}
    return out


def row_chip_text(store: Any, change: dict[str, Any]) -> str:
    verb = _CHIP_VERB.get(str(change["op"]), "Sorted by")
    return f"{verb} {display_name(store, str(change['agent_id']))}"


def _in_new_view(snap: dict[str, Any]) -> bool:
    return (snap.get("triage_state") == "new" and not snap.get("archived") and not snap.get("trashed")
            and str(snap.get("screening_status") or "").upper() not in {"SPAM", "POTENTIAL_SPAM"})


def moved_out_of_new(store: Any, days: float = 7) -> list[int]:
    """Mail an agent took OUT of New in the last ``days`` days (Done, Later, Saved, filed,
    moved, spam, Trash) and that has not been put back since: the "Changed by agents" list."""
    found: dict[int, int] = {}
    for r in _write_rows(store, days):
        if r["op"] not in MOVED_OUT_OPS:
            continue
        try:
            before = {int(s["id"]): s for s in json.loads(r["before_json"] or "[]")}
            after = {int(s["id"]): s for s in json.loads(r["after_json"] or "[]")}
        except (TypeError, ValueError, KeyError):
            continue
        for mid, b in before.items():
            a = after.get(mid)
            if a is not None and _in_new_view(b) and not _in_new_view(a):
                found[mid] = int(r["id"])
    if not found:
        return []
    ph = ",".join("?" * len(found))
    live = store.conn.execute(
        f"SELECT id, triage_state, archived, trashed, screening_status FROM messages "
        f"WHERE id IN ({ph}) AND purged_at IS NULL AND found_in_trash=0", list(found)).fetchall()
    return sorted(int(m["id"]) for m in live if not _in_new_view(dict(m)))


def message_history(store: Any, message_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """What agents changed on one message, newest first (undone ones included, marked)."""
    mid = int(message_id)
    rows = store.conn.execute(
        "SELECT a.* FROM agent_actions a WHERE a.outcome='ok' AND a.undo_ref IS NOT NULL "
        "AND a.op!='undo' AND (EXISTS (SELECT 1 FROM json_each(COALESCE(a.message_ids,'[]')) j "
        "WHERE j.value=?) OR a.draft_id IN (SELECT id FROM drafts WHERE message_id=?)) "
        "ORDER BY a.id DESC LIMIT ?", (mid, mid, int(limit))).fetchall()
    return [_action_view(store, r) for r in rows]


def _action_view(store: Any, r: Any) -> dict[str, Any]:
    return {
        "id": int(r["id"]), "ts": r["ts"], "agent_id": r["agent_id"],
        "agent": display_name(store, str(r["agent_id"])) if r["agent_id"] else "owner",
        "op": r["op"], "what": op_words(str(r["op"])), "mailbox": r["mailbox"],
        "outcome": r["outcome"], "reason": r["reason"] or "", "ids": _ids_of(r["message_ids"]),
        "undoable": bool(r["undo_ref"]) and r["outcome"] == "ok" and not r["undone_at"],
        "undone": bool(r["undone_at"]), "undone_by": r["undone_by"] or "",
    }


ACTIVITY_SHOW = {"all": "Everything", "changes": "Changes", "refused": "Refused", "undoable": "Can be undone"}


def activity(store: Any, agent_id: str, show: str = "all", limit: int = 40) -> list[dict[str, Any]]:
    """An agent's recent calls for the Activity list, newest first, one of :data:`ACTIVITY_SHOW`."""
    where, params = "agent_id=?", [str(agent_id)]
    if show == "changes":
        where += " AND outcome='ok' AND (undo_ref IS NOT NULL OR before_json IS NOT NULL) AND op!='undo'"
    elif show == "refused":
        where += " AND outcome!='ok'"
    elif show == "undoable":
        where += " AND outcome='ok' AND undo_ref IS NOT NULL AND undone_at IS NULL AND op!='undo'"
    rows = store.conn.execute(
        f"SELECT * FROM agent_actions WHERE {where} ORDER BY id DESC LIMIT ?",
        (*params, int(limit))).fetchall()
    return [_action_view(store, r) for r in rows]


def usage(store: Any, agent_id: str) -> dict[str, Any]:
    """Last use (time, where from) and the last 24 h's calls, for the agent list."""
    keys = list_keys_summary(store, agent_id)
    row = store.conn.execute(
        "SELECT SUM(outcome='ok') AS ok, SUM(outcome!='ok') AS refused, "
        "SUM(outcome='ok' AND undo_ref IS NOT NULL AND op!='undo') AS changes "
        "FROM agent_actions WHERE agent_id=? AND ts>=?", (str(agent_id), ago_iso(86400))).fetchone()
    last = max((k for k in keys if k["last_used_at"]), key=lambda k: k["last_used_at"], default=None)
    return {"last_used_at": last["last_used_at"] if last else None,
            "last_used_peer": last["last_used_peer"] if last else None,
            "calls": int(row["ok"] or 0) + int(row["refused"] or 0), "changes": int(row["changes"] or 0),
            "refused": int(row["refused"] or 0), "keys": keys}


def list_keys_summary(store: Any, agent_id: str) -> list[dict[str, Any]]:
    """Key ids and dates (never a hash or a key)."""
    from .keys import list_keys

    return list_keys(store, agent_id)


# ---------------------------------------------------------------- owner's grid and presets
#: Capabilities a program can hold without a warning: reading and tagging. The box check that
#: guards keys other programs can read fails above exactly this set.
SAFE_CAPABILITIES = frozenset({"read_list", "read_body", "search", "knowledge_read",
                               "read_settings", "tag"})


def beyond_reading(capability: str) -> bool:
    return str(capability) not in SAFE_CAPABILITIES


def set_tick(store: Any, agent_id: str, mailbox: str, capability: str, on: bool,
             *, known_mailboxes: Iterable[str], granted_by: str = "owner") -> None:
    """One tick of the permission grid. Owner side only (the Settings page); no API route
    and no agent call reaches this. Folder moves need a folder choice, so they are ticked
    folder by folder with :func:`set_folder_tick`; here they can only be switched off."""
    cap = parse(capability)
    if on:
        if cap == Capability.MOVE_FOLDER:
            raise AgentError("Folder moves need a folder choice: pick the folders in the "
                             "list below the grid")
        grant(store, agent_id, mailbox, [cap], known_mailboxes=known_mailboxes, granted_by=granted_by)
    else:
        revoke_grant(store, agent_id, mailbox, [cap])


def apply_preset(store: Any, agent_id: str, mailbox: str, preset: str, *,
                 known_mailboxes: Iterable[str]) -> list[str]:
    """Make one mailbox's ticks exactly the preset's (replaces what was there)."""
    from .capabilities import PRESETS

    if preset not in PRESETS:
        raise AgentError(f"unknown preset {preset!r}")
    if get_agent(store, agent_id) is None:
        raise AgentError(f"no agent {agent_id}")
    if mailbox not in set(known_mailboxes):
        raise AgentError(f"no mailbox named {mailbox!r}")
    revoke_grant(store, agent_id, mailbox, None)
    return grant(store, agent_id, mailbox, PRESETS[preset], known_mailboxes=known_mailboxes)
