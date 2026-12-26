"""Every route of the agent HTTP API, declared once.

The API is generated from :data:`ROUTES` and nothing else registers under
``/api/``. Each route runs exactly one agent op from
:data:`mailforge.agents.ops.OPS` through the gate (key, grant, limits, action
log, undo), except the OpenAPI document, which only needs a valid key.

THERE IS NO SEND ROUTE. No route sends mail, approves a draft for sending,
releases quarantine, purges, changes settings, or touches agents, keys or
grants. Draft routes create or edit drafts that only a person sends, from the
MailForge UI. ``tests/unit/test_agent_api_no_send.py`` pins this.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..agents.ops import IMPLICIT, OP_CAPABILITY, OPS

PREFIX = "/api/v1"

#: Where the mailbox a call acts on comes from.
#:  message  - the path ``{id}`` is a message id; its mailbox is used
#:  draft    - the path ``{id}`` is a draft id; its mailbox is used
#:  mailbox  - the ``mailbox`` parameter (or ``site``, or the agent's only mailbox)
#:  agent    - none: the agent's own identity and actions
#:  meta     - not an op (the OpenAPI document)
TARGETS = ("message", "draft", "mailbox", "agent", "meta")

#: Parameter types (query and body): int, bool, str, number, int[], str[].
Param = tuple[str, str, str]  # (name, type, description)


@dataclass(frozen=True)
class RouteSpec:
    method: str
    path: str
    op: str | None
    capability: str
    target: str
    summary: str
    path_params: tuple[tuple[str, str], ...] = ()  # (path name, payload key)
    query: tuple[Param, ...] = ()
    body: tuple[Param, ...] = ()
    bulk: str | None = None  # payload key that a body ``ids`` list fills
    max_body: int = 0        # bytes; 0 = the normal cap (a larger one only with the capability)

    @property
    def write(self) -> bool:
        return bool(self.op and OPS[self.op].write)


_MBX: tuple[Param, ...] = (
    ("mailbox", "str", "Mailbox name. Optional when the agent holds one mailbox, or with site."),
    ("site", "str", "Site id: picks the agent's mailbox on that site."),
)
_LIMIT = ("limit", "int", "Most rows to return.")
_IDS = ("ids", "int[]", "More message ids to act on with the one in the path (at most 50 in all).")


def _r(method: str, path: str, op: str | None, target: str, summary: str,
       *, path_params: tuple[tuple[str, str], ...] = (), query: tuple[Param, ...] = (),
       body: tuple[Param, ...] = (), bulk: str | None = None, max_body: int = 0) -> RouteSpec:
    cap = OP_CAPABILITY[op] if op is not None else IMPLICIT
    if target == "mailbox":
        query = _MBX + query
    elif target in ("message", "draft"):
        query = (("mailbox", "str", "Optional; when given, it must be the item's mailbox."),
                 ("site", "str", "Optional; when given, the item's mailbox must be on this site.")
                 ) + query
    if bulk:
        body = body + (_IDS,)
    return RouteSpec(method, PREFIX + path, op, cap, target, summary, path_params, query,
                     body, bulk, max_body)


_MSG = (("id", "message_id"),)

ROUTES: tuple[RouteSpec, ...] = (
    # ---------------------------------------------------------------- meta
    _r("GET", "/openapi.json", None, "meta", "This API's OpenAPI document (needs a valid key)."),
    _r("GET", "/mailboxes", "whoami", "agent",
       "Who this key is: agent id, key id, its mailboxes with their capabilities, its limits."),
    _r("GET", "/activity", "activity", "agent", "This agent's own recent actions.",
       query=(_LIMIT,)),
    _r("POST", "/actions/{id}/undo", "undo", "agent", "Undo one of this agent's own actions.",
       path_params=(("id", "action_id"),)),
    # ---------------------------------------------------------------- reads
    _r("GET", "/status", "status", "mailbox", "Counts and state for the mailbox's site."),
    _r("GET", "/messages", "list", "mailbox", "List messages in a mailbox.",
       query=(("view", "str", "inbox (default), new, later, done, all, ..."), _LIMIT,
              ("query", "str", "Words to match."),
              ("unread_only", "bool", ""), ("needs_reply_only", "bool", ""),
              ("needs_action_only", "bool", ""))),
    _r("GET", "/messages/{id}", "get", "message", "One message with its text (untrusted content).",
       path_params=_MSG),
    _r("GET", "/messages/{id}/attachments", "attachments", "message",
       "Attachment names and sizes of a message.", path_params=_MSG),
    _r("GET", "/messages/{id}/attachments/{n}", "attachment", "message",
       "Download one attachment (base64).",
       path_params=(("id", "message_id"), ("n", "attachment_id"))),
    _r("GET", "/search", "search", "mailbox", "Full-text search in a mailbox.",
       query=(("q", "str", "Search text (from:, tag:, has:attachment, before:, after:)."),
              _LIMIT)),
    _r("GET", "/brief/daily", "daily-brief", "mailbox", "Daily brief of the mailbox's site."),
    _r("GET", "/brief/weekly", "weekly-summary", "mailbox", "Weekly summary of the site.",
       query=(("days", "int", "Days to cover."),)),
    _r("GET", "/notes", "notes", "mailbox", "Agent notes of the site.",
       query=(("days", "int", ""), _LIMIT)),
    _r("GET", "/trash", "trash-queue", "mailbox", "Mail waiting in MailForge Trash.",
       query=(_LIMIT,)),
    _r("GET", "/outbox", "outbox", "mailbox",
       "Drafts waiting for a person to review and send (read only).",
       query=(("kind", "str", ""), _LIMIT)),
    _r("GET", "/sent/{id}", "sent", "mailbox", "One message a person sent (read only).",
       path_params=(("id", "id"),)),
    _r("GET", "/settings/summary", "config-summary", "mailbox", "Settings summary (no secrets)."),
    _r("GET", "/export/taxes", "export-taxes", "mailbox", "Taxes list of a year as CSV text.",
       query=(("year", "int", "Calendar year."),)),
    # ---------------------------------------------------------------- triage writes
    _r("POST", "/messages/{id}/tags", "tag", "message",
       "Add tags, or remove tags this agent added (closed vocabulary).", path_params=(("id", "id"),),
       body=(("add", "str[]", ""), ("remove", "str[]", ""), ("confidence", "number", ""),
             ("reason", "str", "")), bulk="ids"),
    _r("POST", "/messages/{id}/state", "state", "message", "Move to New, Later or Done.",
       path_params=(("id", "id"),), body=(("state", "str", "new, later or done"),), bulk="ids"),
    _r("POST", "/messages/{id}/seen", "mark-read", "message", "Mark read or unread.",
       path_params=(("id", "id"),), body=(("seen", "bool", "Default true."),), bulk="ids"),
    _r("POST", "/messages/{id}/archive", "archive", "message", "Save out of the inbox (or back).",
       path_params=(("id", "id"),), body=(("archived", "bool", "Default true."),), bulk="ids"),
    _r("POST", "/messages/{id}/file", "file", "message", "File to Receipts or Payments.",
       path_params=(("id", "id"),), body=(("role", "str", "receipts or payments"),), bulk="ids"),
    _r("POST", "/messages/{id}/move", "move", "message", "Move to a folder the owner ticked.",
       path_params=(("id", "id"),), body=(("folder", "str", ""),), bulk="ids"),
    _r("POST", "/messages/{id}/spam", "flag", "message",
       "Mark as spam or as an issue for a person to review.", path_params=(("id", "id"),),
       body=(("label", "str", "POTENTIAL_SPAM or POTENTIAL_ISSUE"), ("note", "str", ""))),
    _r("POST", "/messages/{id}/notspam", "notspam", "message",
       "Take back this agent's own spam mark.", path_params=(("id", "id"),), bulk="ids"),
    _r("POST", "/messages/{id}/trash", "trash", "message",
       "Move to MailForge Trash (full holding period); trashed=false restores what this "
       "agent trashed.", path_params=(("id", "id"),),
       body=(("trashed", "bool", "Default true."),), bulk="ids"),
    _r("POST", "/messages/{id}/note", "note-add", "message", "Write a note about messages.",
       path_params=(("id", "message_ids"),),
       body=(("title", "str", ""), ("body", "str", ""), ("kind", "str", "")),
       bulk="message_ids"),
    _r("POST", "/notes", "note-add", "mailbox", "Write a note that is about no message in particular.",
       body=(("title", "str", ""), ("body", "str", ""), ("kind", "str", ""))),
    # ---------------------------------------------------------------- drafts (never sent here)
    _r("GET", "/drafts", "drafts", "mailbox", "Drafts of a mailbox.",
       query=(("state", "str", ""), _LIMIT, ("include_inactive", "bool", ""))),
    _r("GET", "/drafts/{id}", "draft", "draft", "One draft.",
       path_params=(("id", "draft_id"),), query=(("history", "bool", ""),)),
    _r("POST", "/messages/{id}/reply-draft", "reply", "message",
       "Write a reply draft. The server sets the one recipient: the sender of the message.",
       path_params=_MSG, body=(("body", "str", ""), ("subject", "str", ""))),
    _r("POST", "/messages/{id}/draft-proposal", "propose", "message",
       "Ask MailForge's own model for a reply draft.", path_params=_MSG),
    _r("POST", "/drafts", "compose", "mailbox", "Write a new-mail draft to one address.",
       body=(("to", "str", "One address."), ("subject", "str", ""), ("body", "str", ""))),
    _r("PATCH", "/drafts/{id}", "edit-draft", "draft",
       "Edit a draft this agent wrote, until a person opens it.",
       path_params=(("id", "draft_id"),), body=(("subject", "str", ""), ("body", "str", ""))),
    _r("DELETE", "/drafts/{id}", "withdraw-draft", "draft",
       "Withdraw a draft this agent wrote, until a person opens it.",
       path_params=(("id", "draft_id"),)),
    _r("POST", "/drafts/{id}/attachments", "draft-attach", "draft",
       "Add a file to a draft this agent wrote, until a person opens it. It is held until "
       "a person allows it.",
       path_params=(("id", "draft_id"),),
       body=(("name", "str", "File name."), ("content_base64", "str", "The file as base64.")),
       max_body=25 * 1024 * 1024),
    _r("DELETE", "/drafts/{id}/attachments/{n}", "draft-detach", "draft",
       "Remove a file this agent added to its draft, until a person opens it.",
       path_params=(("id", "draft_id"), ("n", "attachment_id"))),
    _r("POST", "/drafts/{id}/revise", "revise", "draft",
       "Ask MailForge's own model to revise a draft.", path_params=(("id", "draft_id"),),
       body=(("feedback", "str", ""),)),
    _r("GET", "/style", "style", "mailbox",
       "The owner's style notes that apply to one recipient (needs draft_reply or draft_new). "
       "Short lines only: never the edits they came from or any sent text; empty while learning is off.",
       query=(("recipient", "str", "The one address the draft is for."),)),
    # ---------------------------------------------------------------- knowledge (the site's)
    _r("GET", "/knowledge/guidance", "guidance", "mailbox", "Policy or handbook text.",
       query=(("kind", "str", "policy, handbook or full-text"), ("max_chars", "int", ""))),
    _r("GET", "/knowledge/guidance/history", "guidance-history", "mailbox",
       "Versions of a policy, template or reference.",
       query=(("kind", "str", "policy, reference or template"), ("id", "int", ""),
              ("version", "str", ""), ("max_chars", "int", ""))),
    _r("POST", "/knowledge/guidance/policy", "policy-save", "mailbox", "Save the policy text.",
       body=(("text", "str", ""), ("expected_sha256", "str", ""))),
    _r("POST", "/knowledge/guidance/refresh", "guidance-refresh", "mailbox",
       "Rebuild the site's handbook."),
    _r("POST", "/knowledge/guidance/revert", "guidance-revert", "mailbox",
       "Go back to an earlier version.",
       body=(("kind", "str", ""), ("id", "int", ""), ("version", "str", ""))),
    _r("GET", "/knowledge/templates", "templates", "mailbox", "Reply templates of the site."),
    _r("GET", "/knowledge/templates/{id}", "template", "mailbox", "One template.",
       path_params=(("id", "id"),)),
    _r("POST", "/knowledge/templates", "template-save", "mailbox",
       "Create a template, or update one (id).",
       body=(("id", "int", ""), ("name", "str", ""), ("category", "str", ""),
             ("subject", "str", ""), ("body", "str", ""), ("shortcut", "str", ""),
             ("expected_sha256", "str", ""))),
    _r("DELETE", "/knowledge/templates/{id}", "template-delete", "mailbox", "Delete a template.",
       path_params=(("id", "id"),)),
    _r("GET", "/knowledge/references", "references", "mailbox", "Reference documents of the site."),
    _r("GET", "/knowledge/references/search", "reference-search", "mailbox",
       "Search the reference documents.", query=(("query", "str", ""), _LIMIT)),
    _r("GET", "/knowledge/references/{id}", "reference", "mailbox", "One reference document.",
       path_params=(("id", "id"),), query=(("max_chars", "int", ""),)),
    _r("POST", "/knowledge/references", "reference-save", "mailbox",
       "Create a reference document, or update one (id).",
       body=(("id", "int", ""), ("filename", "str", ""), ("text", "str", ""),
             ("expected_sha256", "str", ""))),
    _r("DELETE", "/knowledge/references/{id}", "reference-delete", "mailbox",
       "Delete a reference document.", path_params=(("id", "id"),)),
    _r("POST", "/knowledge/references/{id}/reindex", "reference-reindex", "mailbox",
       "Re-index a reference document.", path_params=(("id", "id"),)),
)


def route_for_op(op: str) -> RouteSpec:
    return next(r for r in ROUTES if r.op == op)


# ------------------------------------------------------------------ OpenAPI
_SCHEMA = {
    "int": {"type": "integer"}, "bool": {"type": "boolean"}, "str": {"type": "string"},
    "number": {"type": "number"}, "int[]": {"type": "array", "items": {"type": "integer"}},
    "str[]": {"type": "array", "items": {"type": "string"}},
}

_ERRORS = {
    "401": "No key, or a key that is invalid, revoked, expired or of a disabled agent.",
    "403": "The agent lacks the capability (named in error.capability), or the request came "
           "from a browser, another host or a forwarding proxy.",
    "404": "Not found, or outside this agent's mailboxes (the two are not told apart).",
    "409": "The item changed since (undo), or the operation conflicts with its state.",
    "422": "Invalid input (also: more than 50 ids).",
    "429": "Rate or day limit reached; see the Retry-After header.",
}


def openapi() -> dict[str, Any]:
    """The OpenAPI 3.1 document, built from :data:`ROUTES` (deterministic)."""
    paths: dict[str, Any] = {}
    twice = {r.op for r in ROUTES if r.op and sum(1 for q in ROUTES if q.op == r.op) > 1}
    for r in ROUTES:
        params: list[dict[str, Any]] = []
        for name, _key in r.path_params:
            params.append({"name": name, "in": "path", "required": True,
                           "schema": {"type": "integer", "minimum": 1}})
        for name, typ, desc in r.query:
            p: dict[str, Any] = {"name": name, "in": "query", "required": False,
                                 "schema": dict(_SCHEMA[typ])}
            if desc:
                p["description"] = desc
            params.append(p)
        op: dict[str, Any] = {
            "operationId": (r.op or "openapi").replace("-", "_")
            + (f"_{r.target}" if r.op in twice else ""),
            "summary": r.summary,
            "x-mailforge-op": r.op or "",
            "x-mailforge-capability": r.capability,
            "security": [{"agentKey": []}],
            "responses": {"200": {"$ref": "#/components/responses/Ok"},
                          **{code: {"$ref": f"#/components/responses/E{code}"}
                             for code in _ERRORS}},
        }
        if params:
            op["parameters"] = params
        if r.body:
            props = {}
            for name, typ, desc in r.body:
                props[name] = dict(_SCHEMA[typ])
                if desc:
                    props[name]["description"] = desc
            op["requestBody"] = {"required": False, "content": {"application/json": {"schema": {
                "type": "object", "properties": props}}}}
        paths.setdefault(r.path, {})[r.method.lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "MailForge agent API",
            "version": "1",
            "description": "Agents read and sort mail and write drafts. Nothing here sends "
                           "mail: a person sends every message from the MailForge UI.",
        },
        "paths": paths,
        "components": {
            "responses": {
                "Ok": {"description": "ok", "content": {"application/json": {"schema": {
                    "$ref": "#/components/schemas/Ok"}}}},
                **{f"E{code}": {"description": text, "content": {"application/json": {
                    "schema": {"$ref": "#/components/schemas/Error"}}}}
                   for code, text in _ERRORS.items()},
            },
            "securitySchemes": {"agentKey": {"type": "http", "scheme": "bearer",
                                             "description": "An agent key, mfk_..."}},
            "schemas": {
                "Ok": {"type": "object", "required": ["ok", "data"], "properties": {
                    "ok": {"const": True}, "data": {}, "action_id": {"type": "integer"}}},
                "Error": {"type": "object", "required": ["ok", "error"], "properties": {
                    "ok": {"const": False},
                    "error": {"type": "object", "required": ["code", "message"], "properties": {
                        "code": {"type": "string"}, "message": {"type": "string"},
                        "status": {"type": "integer"}, "capability": {"type": "string"},
                        "retry_after": {"type": "integer"}}}}},
            },
        },
    }


if __name__ == "__main__":  # python -m mailforge.api.registry > tests/unit/snapshots/...
    import json

    print(json.dumps(openapi(), indent=1, sort_keys=True))
