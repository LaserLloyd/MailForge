"""Every operation an agent can call, each bound to ONE capability.

The handlers of today's bridge (``bridge_cli`` and ``bridge_ops``) live on
behind this table: reads reuse them after the gate has checked that every
message or draft named belongs to the called mailbox; writes are implemented
here so that each one records who did it, the state before and after, and
how to undo it. :data:`OP_CAPABILITY` maps each op name to its capability
(``IMPLICIT`` = any valid key: ``whoami``, own ``activity``, ``undo`` of own
actions).

No op sends mail, approves a draft for sending, releases quarantine, purges,
changes settings, grants or issues keys: see
:mod:`mailforge.agents.capabilities`.

Scopes:

* ``message`` - acts on message/draft ids, all of which must be in the mailbox.
* ``mailbox`` - lists or creates within the mailbox.
* ``site``    - knowledge of the mailbox's site (templates, references,
  guidance, notes); the grant on the called mailbox is enough.
* ``site_wide`` - a digest of the whole site (status, briefs, outbox): needs the
  capability on EVERY mailbox of that site, so no count of an ungranted
  mailbox leaks.
* ``agent``   - the agent's own identity and actions.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import bridge_cli as bc
from .. import privacy
from ..bridge_ops import guidance_ops, triage_ops
from ..triage.tags import TAGS
from . import store as astore
from .capabilities import Capability as C

IMPLICIT = "implicit"
#: Highest confidence an agent's tag may carry: below the 0.8 at which rules
#: count as confident (auto-filing, Trash restore).
AGENT_TAG_MAX_CONF = 0.79
#: Tags an agent may add. ``spam`` belongs to the spam mark, not to tagging.
AGENT_TAGS = frozenset(t for t in TAGS if t != "spam")
_DRAFT_EDITABLE = {"DRAFT", "PENDING", "BLOCKED", "DEFERRED_NO_LLM"}


class OpInputError(ValueError):
    """Bad input for an op (HTTP 422)."""


class OpConflict(Exception):
    """The item changed in a way that makes the op unsafe (HTTP 409)."""


@dataclass
class Ctx:
    store: Any
    settings: Any
    agent_id: str
    key_id: str
    mailbox: str
    site: str
    account_username: str
    scope: dict[str, Any] = field(default_factory=dict)
    # set by write handlers for the action log / Undo
    message_ids: list[int] = field(default_factory=list)
    draft_id: int | None = None
    undo_ref: str | None = None
    before: Any = None
    after: Any = None
    blob: Any = field(default=None, repr=False)  # the file of a draft-attach call

    @property
    def actor(self) -> str:
        return f"agent:{self.agent_id}"


Handler = Callable[[Ctx, dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class Op:
    name: str
    capability: C | None  # None = IMPLICIT
    scope: str
    write: bool
    handler: Handler
    message_ids: tuple[str, ...] = ()  # payload keys holding message ids
    draft_id: bool = False             # payload carries draft_id
    forbidden: tuple[str, ...] = ()    # payload keys refused outright
    also: tuple[C, ...] = ()           # other capabilities that open this op as well as ``capability``
    blob: str = ""                     # payload key that holds a file: taken out before anything reads it


# ------------------------------------------------------------------ helpers
def _bridge(handler: Callable[..., Any]) -> Handler:
    """Run a bridge handler with the author fixed to this agent."""

    def run(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
        return handler({**p, "author": ctx.agent_id}, ctx.site, ctx.store, ctx.settings)

    return run


def _async(name: str) -> Handler:
    def run(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run(bc._async_action(name, ctx.site, {**p, "author": ctx.agent_id},
                                            ctx.store, ctx.settings))

    return run


def ids_of(p: dict[str, Any], keys: tuple[str, ...], cap: int) -> list[int]:
    """Message ids named in the payload (deduplicated, validated)."""
    out: list[int] = []
    for key in keys:
        if key not in p or p[key] is None:
            continue
        raw = p[key]
        values = raw if isinstance(raw, list) else [raw]
        for v in values:
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise OpInputError(f"{key} must hold positive integer ids")
            if v not in out:
                out.append(v)
    if len(out) > cap:
        raise OpInputError(f"at most {cap} ids per call")
    return out


def message_in_mailbox(ctx: Ctx, mid: int) -> Any:
    row = ctx.store.get_message_for_site(int(mid), ctx.site)
    if row is None or str(row["account_name"]) != ctx.mailbox:
        return None
    return row


def draft_in_mailbox(ctx: Ctx, draft_id: int) -> Any:
    draft = ctx.store.get_draft_for_site(int(draft_id), ctx.site)
    if draft is None:
        return None
    if draft["message_id"] is not None:
        return draft if message_in_mailbox(ctx, int(draft["message_id"])) is not None else None
    sender = str(draft["sender_addr"] or "").strip().lower()
    return draft if sender and sender == ctx.account_username.lower() else None


def _need_ids(p: dict[str, Any]) -> list[int]:
    ids = ids_of(p, ("ids", "id"), 10**6)
    if not ids:
        raise OpInputError("ids must be a non-empty list of message ids")
    return ids


def _bool(p: dict[str, Any], name: str, default: bool) -> bool:
    value = p.get(name, default)
    if not isinstance(value, bool):
        raise OpInputError(f"{name} must be true or false")
    return value


def _triage_write(
    ctx: Ctx, label: str, ids: list[int], check: Callable[[Any], str | None],
    apply: Callable[[list[int], int], Any],
) -> dict[str, Any]:
    """Check each id, snapshot, record an undoable ``ui_actions`` row, apply,
    snapshot again. Refused ids are reported, never silently skipped."""
    store = ctx.store
    changed: list[int] = []
    refused: list[dict[str, Any]] = []
    for mid in ids:
        row = message_in_mailbox(ctx, mid)
        reason = "message_id not found" if row is None else check(row)
        if reason:
            refused.append({"id": mid, "reason": reason})
        else:
            changed.append(mid)
    if changed:
        before = store.snapshot(changed)
        action_id = store.record_action(label, changed, before, actor=ctx.actor)
        apply(changed, action_id)
        store.conn.commit()
        ctx.message_ids = changed
        ctx.before = before
        ctx.after = store.snapshot(changed)
        ctx.undo_ref = f"ui_action:{action_id}"
    return {"changed": changed, "refused": refused}


def _live(row: Any) -> str | None:
    if row["purged_at"]:
        return "message was permanently deleted (purged)"
    return None


def _readable(row: Any) -> str | None:
    return _live(row) or triage_ops._gate_r(row)


def _draft_snapshot(store: Any, draft_id: int) -> dict[str, Any]:
    d = store.get_draft(int(draft_id))
    if d is None:
        return {}
    return {"state": str(d["state"]), "subject": d["subject"] or "", "body": d["body"] or "",
            "recipient": d["recipient"] or "", "guardrail_flags": d["guardrail_flags"] or ""}


def _own_unopened_draft(ctx: Ctx, draft_id: int) -> Any:
    draft = draft_in_mailbox(ctx, draft_id)
    if draft is None:
        raise LookupError("draft_id not found")
    if str(draft["author"] or "") != ctx.actor:
        raise OpInputError("an agent may change only drafts it wrote itself")
    if draft["human_opened_at"] or int(draft["human_edited"] or 0):
        raise OpInputError("the owner has opened this draft; an agent can no longer change it")
    return draft


def _set_author(ctx: Ctx, draft_id: int) -> None:
    ctx.store.conn.execute("UPDATE drafts SET author=? WHERE id=? AND author IS NULL",
                           (ctx.actor, int(draft_id)))
    ctx.store.conn.commit()


# ------------------------------------------------------------------ reads
def _list(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    limit = bc._bounded_int(p, "limit", 50, 1, 200)
    query = str(p.get("query") or "").strip() or None
    view = str(p.get("view") or "inbox").strip().lower()
    if view not in bc._LIST_VIEWS:
        raise OpInputError("view must be one of " + ", ".join(sorted(bc._LIST_VIEWS)))
    read_body = astore.has_grant(ctx.store, ctx.agent_id, ctx.mailbox, C.READ_BODY)
    can_search = astore.has_grant(ctx.store, ctx.agent_id, ctx.mailbox, C.SEARCH)
    rows = ctx.store.list_received(
        limit=limit, q=query, site_id=ctx.site, account_name=ctx.mailbox, ai_caller=True,
        search_body=can_search,
        unseen_only=bool(p.get("unread_only", False)),
        needs_reply_only=bool(p.get("needs_reply_only", False)),
        needs_action_only=bool(p.get("needs_action_only", False)),
        **bc._LIST_VIEWS[view],
    )
    messages = []
    for r in rows:
        item = bc._message_json(r)
        if not read_body:
            item.pop("snippet", None)  # read_list alone is metadata, never mail text
        messages.append(item)
    return {"view": view, "mailbox": ctx.mailbox, "messages": messages}


def _drafts(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    state = str(p.get("state") or "").strip().upper()
    if state and state not in bc._DRAFT_STATES:
        raise OpInputError("state must be one of " + ", ".join(sorted(bc._DRAFT_STATES)))
    limit = bc._bounded_int(p, "limit", 25, 1, 100)
    include_inactive = _bool(p, "include_inactive", False)
    read_body = astore.has_grant(ctx.store, ctx.agent_id, ctx.mailbox, C.READ_BODY)
    sql = ("SELECT d.* FROM drafts d LEFT JOIN messages m ON m.id=d.message_id "
           "LEFT JOIN accounts a ON a.id=m.account_id WHERE d.site_id=? AND d.autosave_only=0 AND "
           "((d.message_id IS NOT NULL AND a.name=?) OR "
           "(d.message_id IS NULL AND lower(COALESCE(d.sender_addr,''))=?))")
    params: list[Any] = [ctx.site, ctx.mailbox, ctx.account_username.lower()]
    if not include_inactive:
        sql += f" AND {bc.ACTIVE_DRAFT_SQL}"
    if state:
        sql += " AND d.state=?"
        params.append(state)
    sql += " ORDER BY d.updated_at DESC, d.id DESC LIMIT ?"
    params.append(limit)
    rows = ctx.store.conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        if privacy.draft_private(ctx.store, r, actor=ctx.actor):
            continue
        row = bc._draft_row(r, ctx.store, full=False)
        if not read_body:
            row.pop("snippet", None)  # read_list alone is metadata, never draft text
        if privacy.own_words(ctx.store, r, ctx.actor):
            row = privacy.as_written(row)
        row["author"] = r["author"] or ""
        out.append(row)
    return {"drafts": out}


def _draft_get(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    out = _bridge(bc._draft_get)(ctx, {**p, "_actor": ctx.actor})  # ours, never the caller's
    draft = ctx.store.get_draft(bc._required_int(p, "draft_id"))
    return privacy.as_written(out) if privacy.own_words(ctx.store, draft, ctx.actor) else out


def _trash_queue(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from ..mail.normalize import untrusted_metadata

    limit = bc._bounded_int(p, "limit", 50, 1, 200)
    days = int(ctx.settings.security.trash_retention_days)
    rows = [r for r in ctx.store.trash_queue(retention_days=days, site_id=ctx.site)
            if str(r["account_name"]) == ctx.mailbox][:limit]
    return {"retention_days": days, "queue": [
        {"id": int(r["id"]), "from": "" if privacy.is_private(r) else untrusted_metadata(r["from_addr"], 80),
         "subject": privacy.WITHHELD if privacy.is_private(r) else untrusted_metadata(r["subject"], 80),
         "received_at": r["received_at"],
         "trashed_at": r["trashed_at"], "screening_status": r["screening_status"],
         "due_at": r["due_at"] or "next sweep (spam / scam: no holding period)"}
        for r in rows
    ]}


def _search(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from ..triage.search import search

    text = str(p.get("q") or p.get("query") or "").strip()
    if not text or len(text) > 300:
        raise OpInputError("q is required, at most 300 characters")
    limit = bc._bounded_int(p, "limit", 25, 1, 50)
    result = search(ctx.store, text, account=ctx.mailbox, order="newest", limit=300)
    read_body = astore.has_grant(ctx.store, ctx.agent_id, ctx.mailbox, C.READ_BODY)
    out: list[dict[str, Any]] = []
    for mid in result.ids:
        row = message_in_mailbox(ctx, mid)
        # Only this mailbox, and never mail whose body agents may not read: a
        # match would reveal what a withheld body says.
        # Nor private mail: a match would say who wrote it.
        if row is None or row["trashed"] or _readable(row) or privacy.is_private(row):
            continue
        item = bc._message_json(row)
        if not read_body:
            item.pop("snippet", None)  # search alone finds mail, it does not show its text
        out.append(item)
        if len(out) >= limit:
            break
    return {"q": privacy.AsWritten(text), "mailbox": ctx.mailbox, "messages": out}


def _attachment(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    mid = bc._required_int(p, "message_id")
    att_id = bc._required_int(p, "attachment_id")
    row = message_in_mailbox(ctx, mid)
    reason = _readable(row)
    if reason:
        raise OpInputError(reason)
    att = ctx.store.get_attachment(att_id)
    if att is None or int(att["message_id"]) != mid:
        raise LookupError("attachment_id not found")
    cap = int(ctx.settings.security.attachment_max_bytes)
    if not att["stored_path"]:
        raise OpInputError("this attachment was not stored: " + str(att["skipped_reason"] or ""))
    path = Path(att["stored_path"])
    size = path.stat().st_size if path.is_file() else -1
    if size < 0:
        raise OpInputError("the attachment file is missing")
    if size > cap:
        raise OpInputError(f"attachment is larger than the {cap}-byte limit")
    from ..mail.normalize import untrusted_metadata

    data = path.read_bytes()
    if privacy.file_holds(data, privacy.people(ctx.store)):
        raise OpInputError("this file names a person who is private to the owner, or is too large to be checked for one")
    return {"message_id": mid, "attachment_id": att_id,
            "filename": untrusted_metadata(att["filename"], 200),
            "mime_type": untrusted_metadata(att["content_type"], 100), "size_bytes": size,
            # just read in full, as bytes: the net need not decode it again
            "content_base64": privacy.AsWritten(base64.b64encode(data).decode("ascii")),
            "content_policy": bc.CONTENT_POLICY}


def _whoami(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from .limits import effective

    return {"agent_id": ctx.agent_id, "key_id": ctx.key_id,
            "grants": {mb: sorted(caps) for mb, caps in astore.grants_for(ctx.store, ctx.agent_id).items()},
            "move_folders": {mb: list((caps.get("move_folder") or {}).get("folders") or [])
                             for mb, caps in astore.grants_for(ctx.store, ctx.agent_id).items()
                             if "move_folder" in caps},
            "limits": effective(astore.agent_limits(ctx.store, ctx.agent_id)),
            "sending": "never: a person sends every mail in MailForge"}


def _activity(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    limit = bc._bounded_int(p, "limit", 30, 1, 200)
    rows = astore.list_actions(ctx.store, ctx.agent_id, limit)
    return {"actions": [
        {"id": int(r["id"]), "ts": r["ts"], "op": r["op"], "capability": r["capability"],
         "mailbox": r["mailbox"], "message_ids": json.loads(r["message_ids"] or "[]"),
         "draft_id": r["draft_id"], "outcome": r["outcome"], "reason": r["reason"] or "",
         "undoable": bool(r["undo_ref"]) and not r["undone_at"], "undone_at": r["undone_at"]}
        for r in rows
    ]}


# ------------------------------------------------------------------ writes: triage
def _mark_read(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    seen = _bool(p, "seen", True)
    return _triage_write(ctx, "agent:mark-read", _need_ids(p), _readable,
                         lambda ids, _a: ctx.store.mark_messages_seen(ids, seen))


def _state(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    state = str(p.get("state") or "").strip().lower()
    if state not in {"new", "later", "done"}:
        raise OpInputError("state must be new, later or done")

    def check(row: Any) -> str | None:
        if row["trashed"]:
            return "message is in Trash"
        return _readable(row)

    return _triage_write(ctx, f"agent:{state}", _need_ids(p), check,
                         lambda ids, _a: ctx.store.set_triage_state(ids, state))


def _archive(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    archived = _bool(p, "archived", True)

    def check(row: Any) -> str | None:
        if archived and row["trashed"]:
            return "message is in Trash; restore it first (archiving would silently restore it)"
        return _readable(row)

    return _triage_write(ctx, "agent:archive", _need_ids(p), check,
                         lambda ids, _a: ctx.store.set_messages_archived(ids, archived))


def _trash(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    trashed = _bool(p, "trashed", True)

    def check(row: Any) -> str | None:
        reason = _live(row)
        if reason:
            return reason
        if not trashed:
            if not row["trashed"]:
                return "message is not in Trash"
            if str(row["trashed_by"] or "") != ctx.actor:
                return "an agent can restore only mail it trashed itself"
            return None
        if row["trashed"]:
            return "message is already in Trash"
        return triage_ops._gate_r(row)

    # trashed_by=agent:<id>: kept the FULL holding period whatever its spam status.
    return _triage_write(
        ctx, "agent:trash" if trashed else "agent:restore", _need_ids(p), check,
        lambda ids, _a: ctx.store.set_messages_trashed(ids, trashed, actor=ctx.actor),
    )


def _flag(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    mid = bc._required_int(p, "id")
    label = str(p.get("label") or "POTENTIAL_SPAM").strip().upper()
    if label not in ("POTENTIAL_SPAM", "POTENTIAL_ISSUE"):
        raise OpInputError("label must be POTENTIAL_SPAM or POTENTIAL_ISSUE")
    note = str(p.get("note") or "").strip()[:2000]

    def check(row: Any) -> str | None:
        if row["trashed"]:
            return "message is in Trash; restore it before flagging"
        reason = _readable(row)
        if reason:
            return reason
        if str(row["screening_source"] or "").upper() == "USER":
            return "this message's screening was already decided; an agent cannot override it"
        return None

    def apply(ids: list[int], _a: int) -> None:
        # Literal labels, learn_similar=False: an agent's mark never teaches a
        # sender rule. spam_actor=agent:<id> keeps it off the immediate purge.
        for m in ids:
            if label == "POTENTIAL_SPAM":
                ctx.store.record_screening_feedback(m, "POTENTIAL_SPAM", actor=ctx.actor,
                                                    note=note, learn_similar=False)
            else:
                ctx.store.record_screening_feedback(m, "POTENTIAL_ISSUE", actor=ctx.actor,
                                                    note=note, learn_similar=False)

    out = _triage_write(ctx, "agent:flag", [mid], check, apply)
    if out["refused"]:
        raise OpInputError(out["refused"][0]["reason"])
    return {"id": mid, "screening_status": label,
            "next_step": "Flagged for human review; its body is now withheld from agents."}


def _notspam(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    """Take back this agent's OWN spam/issue mark (an Undo of that mark). An
    agent cannot clear a screening result it did not set: that would unlock
    a body screening withheld."""
    from .undo import UndoFailed, undo_action

    results: list[dict[str, Any]] = []
    for mid in _need_ids(p):
        row = message_in_mailbox(ctx, mid)
        if row is None:
            results.append({"id": mid, "reason": "message_id not found"})
            continue
        if str(row["spam_actor"] or "") != ctx.actor:
            results.append({"id": mid, "reason": "only this agent's own spam mark can be taken back"})
            continue
        mark = ctx.store.conn.execute(
            "SELECT id FROM agent_actions WHERE agent_id=? AND op='flag' AND outcome='ok' "
            "AND undone_at IS NULL AND message_ids=? ORDER BY id DESC LIMIT 1",
            (ctx.agent_id, json.dumps([mid])),
        ).fetchone()
        if mark is None:
            results.append({"id": mid, "reason": "no open spam mark by this agent"})
            continue
        try:
            undo_action(ctx.store, ctx.settings, int(mark["id"]), by=ctx.actor,
                        agent_id=ctx.agent_id)
        except (OpConflict, OpInputError, UndoFailed, LookupError) as e:
            # Per id: the ids taken back before this one stay reported as done.
            results.append({"id": mid, "reason": str(e)})
            continue
        except PermissionError:
            results.append({"id": mid, "reason": "this agent no longer holds the mark_spam "
                                                 "capability for that"})
            continue
        results.append({"id": mid, "ok": True})
    ctx.message_ids = [r["id"] for r in results if r.get("ok")]
    return {"changed": ctx.message_ids, "refused": [r for r in results if not r.get("ok")]}


def _tag(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    add = p.get("add") or []
    remove = p.get("remove") or []
    if not isinstance(add, list) or not isinstance(remove, list) or not (add or remove):
        raise OpInputError("add and/or remove must be lists of tag names")
    names = [str(t).strip().lower() for t in add + remove]
    bad = [t for t in names if t not in AGENT_TAGS]
    if bad:
        raise OpInputError(f"unknown tag(s) {bad}; choose from {', '.join(sorted(AGENT_TAGS))}")
    try:
        conf = float(p.get("confidence", 0.7))
    except (TypeError, ValueError):
        raise OpInputError("confidence must be a number") from None
    conf = max(0.45, min(conf, AGENT_TAG_MAX_CONF))
    reason = str(p.get("reason") or "").strip()[:140] or f"tagged by {ctx.agent_id}"
    add_set = {str(t).strip().lower() for t in add}
    remove_set = {str(t).strip().lower() for t in remove}
    skipped: list[dict[str, Any]] = []

    def apply(ids: list[int], _a: int) -> None:
        now = astore.now_iso()
        conn = ctx.store.conn
        for mid in ids:
            sender = conn.execute("SELECT from_addr FROM messages WHERE id=?", (mid,)).fetchone()
            rules = ctx.store.sender_rules(sender["from_addr"] if sender else "")
            for tag in sorted(add_set):
                cur = conn.execute("SELECT source, removed FROM message_tags WHERE message_id=? "
                                   "AND tag=?", (mid, tag)).fetchone()
                if rules.get(tag) == "remove" or (cur is not None and (
                        int(cur["removed"]) or str(cur["source"]) in ("user", "sender_rule"))):
                    skipped.append({"id": mid, "tag": tag, "reason": "the owner decided this tag"})
                    continue
                if cur is not None and str(cur["source"]) != ctx.actor:
                    skipped.append({"id": mid, "tag": tag, "reason": "already tagged"})
                    continue
                conn.execute(
                    "INSERT INTO message_tags(message_id,tag,confidence,source,reason,removed,"
                    "created_at) VALUES(?,?,?,?,?,0,?) ON CONFLICT(message_id,tag) DO UPDATE SET "
                    "confidence=excluded.confidence, reason=excluded.reason",
                    (mid, tag, conf, ctx.actor, reason, now),
                )
            for tag in sorted(remove_set):
                cur = conn.execute(
                    "DELETE FROM message_tags WHERE message_id=? AND tag=? AND source=? AND removed=0",
                    (mid, tag, ctx.actor),
                )
                if cur.rowcount != 1:
                    skipped.append({"id": mid, "tag": tag,
                                    "reason": "an agent may remove only tags it added itself"})

    out = _triage_write(ctx, "agent:tag", _need_ids(p), _readable, apply)
    out["skipped"] = skipped
    out["confidence"] = conf
    return out


def _file(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from ..triage.actions import MOVE_DELAY_S, file_role

    role = str(p.get("role") or "").strip().lower()
    if role and role not in ("receipts", "payments"):
        raise OpInputError("role must be receipts or payments")

    def check(row: Any) -> str | None:
        if row["trashed"]:
            return "message is in Trash"
        reason = _readable(row)
        if reason:
            return reason
        if not (role or file_role(ctx.store, int(row["id"]))):
            return "no Receipt or Payment tag; name the role"
        return None

    def apply(ids: list[int], action_id: int) -> None:
        for mid in ids:
            r = role or file_role(ctx.store, mid)
            ctx.store.set_messages_archived([mid], True)
            ctx.store.queue_server_move(mid, r, delay_s=MOVE_DELAY_S, reason=f"file:{r}",
                                        action_id=action_id)

    return _triage_write(ctx, "agent:file", _need_ids(p), check, apply)


def _move(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from ..triage.actions import MOVE_DELAY_S

    folder = str(p.get("folder") or "").strip()
    allowed = [str(f) for f in (ctx.scope.get("folders") or [])]
    if not folder or folder not in allowed or not astore.folder_allowed(folder):
        raise PermissionError("move_folder")  # a folder the owner did not tick
    from ..mail.folders import FOLDER_LIST_TTL_S, cached_move_targets

    acct = next((a for a in (getattr(ctx.settings, "imap_accounts", None) or [])
                 if str(a.name) == ctx.mailbox), None)
    known = cached_move_targets(acct, max_age=FOLDER_LIST_TTL_S) if acct is not None else None
    if known is not None and folder not in known:
        raise OpInputError(f"the folder {folder!r} does not exist on the mail server")

    def check(row: Any) -> str | None:
        if row["trashed"]:
            return "message is in Trash"
        if str(row["folder"] or "") == folder:
            return f"message is already in {folder}"
        return _readable(row)

    def apply(ids: list[int], action_id: int) -> None:
        for mid in ids:
            ctx.store.set_messages_archived([mid], True)
            ctx.store.queue_server_move(mid, f"folder:{folder}", delay_s=MOVE_DELAY_S,
                                        reason="agent move", action_id=action_id)

    out = _triage_write(ctx, "agent:move", _need_ids(p), check, apply)
    out["folder"] = folder
    return out


# ------------------------------------------------------------------ writes: drafts
def _reply(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    out = bc._reply_draft({**p, "author": ctx.agent_id}, ctx.site, ctx.store, ctx.settings)
    did = int(out["draft_id"])
    _set_author(ctx, did)
    ctx.draft_id = did
    ctx.after = _draft_snapshot(ctx.store, did)
    ctx.undo_ref = f"draft_create:{did}"
    return privacy.as_written(out)


def _compose(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    wanted = str(p.get("from") or "").strip().lower()
    if wanted and wanted != ctx.account_username.lower():
        raise OpInputError("from must be this mailbox's own address: " + ctx.account_username)
    data = {**p, "author": ctx.agent_id, "from": ctx.account_username}
    out = bc._compose_draft(data, ctx.site, ctx.store, ctx.settings)
    did = int(out["draft_id"])
    _set_author(ctx, did)
    ctx.draft_id = did
    ctx.after = _draft_snapshot(ctx.store, did)
    ctx.undo_ref = f"draft_create:{did}"
    return privacy.as_written(out)


def _propose(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    out = _async("propose")(ctx, p)
    if out.get("draft_id") is not None and not out.get("existing"):
        did = int(out["draft_id"])
        _set_author(ctx, did)
        ctx.draft_id = did
        ctx.after = _draft_snapshot(ctx.store, did)
        ctx.undo_ref = f"draft_create:{did}"
    return out


def _revise(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    did = bc._required_int(p, "draft_id")
    draft = draft_in_mailbox(ctx, did)
    if draft is None:
        raise LookupError("draft_id not found")
    author = str(draft["author"] or "")
    if author and author != ctx.actor:
        raise OpInputError("this draft was written by someone else")
    if draft["human_opened_at"] or int(draft["human_edited"] or 0):
        raise OpInputError("the owner has opened this draft; an agent can no longer change it")
    before = _draft_snapshot(ctx.store, did)
    out = _async("revise")(ctx, p)
    after = _draft_snapshot(ctx.store, did)
    ctx.draft_id = did
    if after != before:
        # no _set_author here: the draft stays MailForge's, so the agent gains no
        # edit/withdraw power over it; the confirm reads revised_by from the flags
        ctx.before, ctx.after, ctx.undo_ref = before, after, f"draft_edit:{did}"
    return out


def _edit_draft(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    did = bc._required_int(p, "draft_id")
    _own_unopened_draft(ctx, did)
    before = _draft_snapshot(ctx.store, did)
    out = bc._edit_draft({**p, "author": ctx.agent_id}, ctx.site, ctx.store, ctx.settings)
    ctx.draft_id = did
    ctx.before, ctx.after = before, _draft_snapshot(ctx.store, did)
    ctx.undo_ref = f"draft_edit:{did}"
    return privacy.as_written(out) if privacy.own_words(ctx.store, ctx.store.get_draft(did), ctx.actor) else out


def _withdraw(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    did = bc._required_int(p, "draft_id")
    _own_unopened_draft(ctx, did)
    before = _draft_snapshot(ctx.store, did)
    out = triage_ops._withdraw_draft({**p, "author": ctx.agent_id}, ctx.site, ctx.store,
                                     ctx.settings)
    ctx.draft_id = did
    ctx.before, ctx.after = before, _draft_snapshot(ctx.store, did)
    ctx.undo_ref = f"draft_withdraw:{did}"
    return out


def _attachable_draft(ctx: Ctx, p: dict[str, Any]) -> int:
    """The draft whose files this agent may change: its own, unopened, and not
    about mail it may not work on."""
    did = bc._required_int(p, "draft_id")
    draft = _own_unopened_draft(ctx, did)
    reason = bc._source_block_reason(ctx.store, draft["message_id"])
    if reason:
        raise OpInputError(reason)
    return did


def _draft_attach(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    did = _attachable_draft(ctx, p)
    name = p.get("name")
    if not isinstance(name, str) or not name.strip():
        raise OpInputError("name is required: the file name")
    if not isinstance(ctx.blob, str):
        raise OpInputError("content_base64 is required: the file as base64 text")
    try:
        content = base64.b64decode(ctx.blob, validate=True)
    except ValueError:
        raise OpInputError("content_base64 is not valid base64") from None
    # The store holds it (not allowed) and re-checks ownership in the statement that writes.
    f = ctx.store.add_draft_attachment(did, name, content, added_by=ctx.actor)
    ctx.draft_id = did
    ctx.after = {"attachment_id": f.id, "name": f.name, "size": f.size, "sha256": f.sha256}
    ctx.undo_ref = f"draft_attach:{f.id}"
    return {"draft_id": did, "attachment_id": f.id, "name": f.name, "size_bytes": f.size,
            "sha256": f.sha256, "held": True,
            "next_step": "Held until the owner allows it. Nothing was sent."}


def _draft_detach(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    did = _attachable_draft(ctx, p)
    fid = bc._required_int(p, "attachment_id")
    held = {f.id: f for f in ctx.store.list_draft_attachments(did)}.get(fid)
    if not ctx.store.remove_draft_attachment(did, fid, by=ctx.actor):
        raise LookupError("attachment_id not found")
    ctx.draft_id = did
    if held is not None:
        ctx.before = {"attachment_id": fid, "name": held.name, "size": held.size,
                      "sha256": held.sha256}
    return {"draft_id": did, "attachment_id": fid, "removed": True,
            "next_step": "The file was removed from the draft. Nothing was sent."}


def _note_add(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    out = bc._op_note_add({**p, "author": ctx.agent_id}, ctx.site, ctx.store, ctx.settings)
    nid = int(out["note_id"])
    row = ctx.store.conn.execute("SELECT title, body FROM agent_notes WHERE id=?", (nid,)).fetchone()
    ctx.after = {"note_id": nid, "title": row["title"], "body": row["body"]}
    ctx.undo_ref = f"note:{nid}"
    return out


def _export_taxes(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from ..triage.taxes import COUNTED_TAGS, TaxYear, tax_year, to_csv

    year = bc._bounded_int(p, "year", 0, 1990, 2200)
    data = tax_year(ctx.store, year, mailbox=ctx.mailbox)
    hidden = {int(r["id"]) for r in ctx.store.conn.execute("SELECT id FROM messages WHERE owner_private=1")}
    data.rows[:] = [r for r in data.rows if int(r.id) not in hidden]
    # Tag and amount are read from the body: held mail stays out, as in search.
    rows = []
    for r in data.rows:
        msg = message_in_mailbox(ctx, r.id)
        if msg is not None and _readable(msg) is None:
            rows.append(r)
    totals: dict[str, float] = {}
    for r in rows:
        if r.tag in COUNTED_TAGS and r.amount_value is not None and r.currency:
            totals[r.currency] = round(totals.get(r.currency, 0.0) + r.amount_value, 2)
    data = TaxYear(year=year, rows=rows, totals=totals)
    return {"year": year, "mailbox": ctx.mailbox, "rows": len(data.rows), "csv": to_csv(data)}


def _style(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    """The owner's style notes that apply to one recipient: short lines, never the edits they came
    from or any sent text. Empty while the learning switch is off."""
    from ..drafting import notes as dnotes

    recipient = " ".join(str(p.get("recipient") or "").split()).lower()
    if len(recipient) > 254 or (recipient and ("@" not in recipient or " " in recipient)):
        raise OpInputError("recipient must be one email address")
    if not dnotes.learning_enabled(ctx.settings):
        return {"recipient": privacy.AsWritten(recipient), "learning": False, "notes": []}
    # For a private person: the general notes only, as for any stranger.
    rows = dnotes.usable_notes(ctx.store, "" if privacy.holds(recipient, privacy.people(ctx.store)) else recipient)
    return {"recipient": privacy.AsWritten(recipient), "learning": True,
            "notes": [{"id": int(r["id"]), "scope": r["scope"], "text": text, "source": r["source"],
                       "pinned": bool(int(r["pinned"]))} for r, text in rows]}


def _undo(ctx: Ctx, p: dict[str, Any]) -> dict[str, Any]:
    from .undo import undo_action

    aid = bc._required_int(p, "action_id")
    return undo_action(ctx.store, ctx.settings, aid, by=ctx.actor, agent_id=ctx.agent_id)


# ------------------------------------------------------------------ the table
_NO_RECIPIENTS = ("to", "recipient", "cc", "bcc", "reply_to", "from", "attachments",
                  "attachment", "files")
_NO_ATTACH = ("cc", "bcc", "reply_to", "attachments", "attachment", "files")
#: A file is only ever bytes in the call: no path, URL or recipient.
_NO_PATH = ("path", "file", "file_path", "url", "to", "cc", "bcc", "recipient")
_G = guidance_ops.HANDLERS
_T = triage_ops.HANDLERS

OPS: dict[str, Op] = {o.name: o for o in (
    # ---- reads
    Op("status", C.READ_LIST, "site_wide", False, _bridge(bc._op_status)),
    Op("list", C.READ_LIST, "mailbox", False, _list),
    Op("get", C.READ_BODY, "message", False, _bridge(bc._op_get), ("message_id",)),
    Op("weekly-summary", C.READ_LIST, "site_wide", False, _bridge(bc._op_weekly)),
    Op("daily-brief", C.READ_LIST, "site_wide", False,
       lambda ctx, p: bc._daily_brief(ctx.store, ctx.site)),
    Op("notes", C.READ_LIST, "site_wide", False, _bridge(bc._op_notes)),
    Op("drafts", C.READ_LIST, "mailbox", False, _drafts),
    Op("draft", C.READ_BODY, "message", False, _draft_get, draft_id=True),
    Op("attachments", C.READ_BODY, "message", False, _bridge(_T["attachments"]), ("message_id",)),
    Op("outbox", C.READ_BODY, "site_wide", False, _bridge(_T["outbox"])),
    Op("sent", C.READ_BODY, "site_wide", False, _bridge(_T["sent"])),
    Op("trash-queue", C.READ_LIST, "mailbox", False, _trash_queue),
    Op("config-summary", C.READ_SETTINGS, "site_wide", False, _bridge(_T["config-summary"])),
    Op("activity", None, "agent", False, _activity),
    Op("search", C.SEARCH, "mailbox", False, _search),
    Op("attachment", C.READ_ATTACHMENTS, "message", False, _attachment, ("message_id",)),
    Op("whoami", None, "agent", False, _whoami),
    # ---- knowledge (site of the mailbox)
    Op("reference-search", C.KNOWLEDGE_READ, "site", False, _async("reference-search")),
    *(Op(name, C.KNOWLEDGE_READ, "site", False, _bridge(_G[name]))
      for name in ("guidance", "guidance-history", "templates", "template", "references",
                   "reference")),
    *(Op(name, C.KNOWLEDGE_WRITE, "site", True, _bridge(_G[name]))
      for name in ("policy-save", "guidance-refresh", "guidance-revert", "template-save",
                   "template-delete", "reference-save", "reference-delete",
                   "reference-reindex")),
    # ---- triage writes
    Op("note-add", C.ANNOTATE, "site", True, _note_add, ("message_ids",)),
    Op("mark-read", C.CHANGE_STATE, "message", True, _mark_read, ("ids", "id")),
    Op("state", C.CHANGE_STATE, "message", True, _state, ("ids", "id")),
    Op("archive", C.ARCHIVE, "message", True, _archive, ("ids", "id")),
    Op("trash", C.TRASH, "message", True, _trash, ("ids", "id")),
    Op("flag", C.MARK_SPAM, "message", True, _flag, ("id",)),
    Op("notspam", C.MARK_SPAM, "message", True, _notspam, ("ids", "id")),
    Op("tag", C.TAG, "message", True, _tag, ("ids", "id")),
    Op("file", C.FILE, "message", True, _file, ("ids", "id")),
    Op("move", C.MOVE_FOLDER, "message", True, _move, ("ids", "id")),
    # ---- drafts (never sent: a person reviews and presses Send)
    Op("propose", C.DRAFT_REPLY, "message", True, _propose, ("message_id",)),
    Op("revise", C.DRAFT_REPLY, "message", True, _revise, draft_id=True),
    Op("reply", C.DRAFT_REPLY, "message", True, _reply, ("message_id",),
       forbidden=_NO_RECIPIENTS),
    Op("compose", C.DRAFT_NEW, "mailbox", True, _compose, forbidden=_NO_ATTACH),
    Op("edit-draft", C.DRAFT_EDIT, "message", True, _edit_draft, draft_id=True,
       forbidden=_NO_RECIPIENTS),
    Op("withdraw-draft", C.DRAFT_EDIT, "message", True, _withdraw, draft_id=True),
    Op("draft-attach", C.DRAFT_ATTACH, "message", True, _draft_attach, draft_id=True,
       forbidden=_NO_PATH, blob="content_base64"),
    Op("draft-detach", C.DRAFT_ATTACH, "message", True, _draft_detach, draft_id=True),
    Op("style", C.DRAFT_REPLY, "mailbox", False, _style, also=(C.DRAFT_NEW,)),
    # ---- export
    Op("export-taxes", C.EXPORT, "mailbox", True, _export_taxes),
    # ---- own actions
    Op("undo", None, "agent", True, _undo),
)}

#: op name -> capability value, or ``IMPLICIT``.
OP_CAPABILITY: dict[str, str] = {
    name: (op.capability.value if op.capability is not None else IMPLICIT)
    for name, op in OPS.items()
}
