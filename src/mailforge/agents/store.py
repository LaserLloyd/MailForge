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
