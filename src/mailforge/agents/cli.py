"""``mailforge agents ...``: the owner's local commands for agents.

These run as the owner on this machine. No agent call reaches them: agents,
keys and grants change only here (and later in the owner's UI session).
"""

from __future__ import annotations

import json
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import typer

from . import store as astore
from .capabilities import FROZEN, LABELS, PRESETS, Capability

agents_app = typer.Typer(
    no_args_is_help=True,
    help=("Keyed agents (OpenClaw seats, scripts): add, grant capabilities per mailbox, "
          "rotate or revoke keys, see and undo what they did. Agents never send mail."),
)


@contextmanager
def _open() -> Iterator[tuple[Any, Any]]:
    from ..config import load_settings
    from ..db.store import open_store
    from ..security.datadir import DataDirError, ensure_db_folder_private
    from ..security.logging_filter import install_redaction

    install_redaction()
    settings = load_settings()
    try:
        ensure_db_folder_private(settings.resolved_db_path().parent)
    except DataDirError as e:
        typer.secho(f"Refusing: {e}", fg="red", err=True)
        raise typer.Exit(code=1) from None
    with open_store(settings.resolved_db_path()) as store:
        yield store, settings


def _fail(message: str, code: int = 2) -> None:
    typer.secho(message, fg="red", err=True)
    raise typer.Exit(code=code)


def _mailboxes(settings: Any) -> list[str]:
    return [a.name for a in settings.imap_accounts]


def _caps(value: str) -> list[str]:
    return [c.strip() for c in str(value or "").split(",") if c.strip()]


def _write_key_file(path: Path, key: str, force: bool) -> None:
    path = path.expanduser()
    if path.exists() and not force:
        _fail(f"{path} exists; pass --force to replace it")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # never leave a key behind in a temp file
        raise


def _hand_out_key(key: str, key_id: str, key_file: Path | None, force: bool) -> None:
    if key_file is not None:
        _write_key_file(key_file, key, force)
        typer.echo(f"Key {key_id} written to {key_file} (mode 0600). It is not stored anywhere else.")
    else:
        typer.echo(key)
        typer.secho(f"Key {key_id}: shown once; MailForge keeps only its hash.", err=True,
                    fg="yellow")


@agents_app.command("add")
def add(
    agent_id: str = typer.Argument(..., help="Short id, e.g. mailreader."),
    name: str = typer.Option("", "--name", help="Display name (default: the id)."),
    description: str = typer.Option("", "--description"),
    preset: str = typer.Option("reader", "--preset", help="reader | sorter | drafter | none"),
    mailbox: list[str] = typer.Option([], "--mailbox", help="Mailbox to grant the preset on (repeat)."),
    key_file: Path = typer.Option(None, "--key-file", help="Write the key here (0600) instead of printing it."),
    force: bool = typer.Option(False, "--force", help="Replace an existing --key-file."),
) -> None:
    """Create an agent and its first key; grant the preset on each --mailbox."""
    from .keys import issue_key

    if preset != "none" and preset not in PRESETS:
        _fail(f"preset must be one of {', '.join(sorted(PRESETS))} or none")
    with _open() as (store, settings):
        known = _mailboxes(settings)
        for mb in mailbox:
            if mb not in known:
                _fail(f"no mailbox named {mb!r}; mailboxes: {', '.join(known) or '(none)'}")
        try:
            aid = astore.add_agent(store, agent_id, name, description)
        except astore.AgentError as e:
            _fail(str(e))
        if preset != "none":
            for mb in mailbox:
                astore.grant(store, aid, mb, PRESETS[preset], known_mailboxes=known)
        key, key_id = issue_key(store, aid)
        _hand_out_key(key, key_id, key_file, force)
        if not mailbox:
            typer.secho("No grants yet: use 'mailforge agents grant'.", err=True)


@agents_app.command("list")
def list_cmd(as_json: bool = typer.Option(False, "--json")) -> None:
    """Agents, their keys (ids only) and grants."""
    from .keys import list_keys

    with _open() as (store, _settings):
        out = []
        for a in astore.list_agents(store):
            out.append({
                "id": a["id"], "name": a["display_name"], "disabled": bool(a["disabled_at"]),
                "keys": list_keys(store, a["id"]),
                "grants": {mb: sorted(c) for mb, c in astore.grants_for(store, a["id"]).items()},
                "limits": astore.agent_limits(store, a["id"]),
            })
        if as_json:
            typer.echo(json.dumps(out, indent=2))
            return
        if not out:
            typer.echo("No agents.")
        for a in out:
            state = " (disabled)" if a["disabled"] else ""
            typer.echo(f"{a['id']}{state}: {a['name']}")
            for k in a["keys"]:
                status = ("revoked" if k["revoked_at"] else
                          f"valid until {k['grace_until']}" if k["grace_until"] else "live")
                typer.echo(f"  key {k['key_id']}  {status}  last used {k['last_used_at'] or '-'}"
                           f" from {k['last_used_peer'] or '-'}")
            for mb, caps in a["grants"].items():
                typer.echo(f"  {mb}: {', '.join(caps)}")


@agents_app.command("grant")
def grant(
    agent_id: str = typer.Argument(...),
    mailbox: str = typer.Option(..., "--mailbox"),
    cap: str = typer.Option(..., "--cap", help="Comma list, e.g. read_list,tag (or a preset name)."),
    folder: list[str] = typer.Option([], "--folder", help="move_folder only: a folder it may move to."),
) -> None:
    """Grant capabilities on ONE mailbox."""
    caps = list(PRESETS[cap]) if cap in PRESETS else _caps(cap)
    with _open() as (store, settings):
        try:
            special: set[str] = set()
            if folder:
                from ..mail.folders import special_use_names

                acct = next((a for a in settings.imap_accounts if a.name == mailbox), None)
                if acct is not None:
                    special = special_use_names(acct)
            added = astore.grant(store, agent_id, mailbox, caps,
                                 known_mailboxes=_mailboxes(settings), folders=folder,
                                 special_use=special)
        except (astore.AgentError, ValueError) as e:
            _fail(str(e))
        typer.echo(f"{agent_id} on {mailbox}: granted {', '.join(added)}")


@agents_app.command("revoke-grant")
def revoke_grant(
    agent_id: str = typer.Argument(...),
    mailbox: str = typer.Option(..., "--mailbox"),
    cap: str = typer.Option("", "--cap", help="Comma list; empty = every grant on the mailbox."),
) -> None:
    """Take capabilities away (at once)."""
    with _open() as (store, _settings):
        try:
            n = astore.revoke_grant(store, agent_id, mailbox, _caps(cap) or None)
        except ValueError as e:
            _fail(str(e))
        typer.echo(f"{n} grant(s) removed")


@agents_app.command("rotate")
def rotate(
    agent_id: str = typer.Argument(...),
    grace_min: float = typer.Option(10.0, "--grace-min", help="Minutes the old key keeps working (0 = none)."),
    key_file: Path = typer.Option(None, "--key-file"),
    force: bool = typer.Option(False, "--force"),
) -> None:
    """Issue a new key; the old key keeps working for --grace-min minutes."""
    from .keys import rotate_key

    with _open() as (store, _settings):
        try:
            key, key_id = rotate_key(store, agent_id, grace_s=int(grace_min * 60))
        except astore.AgentError as e:
            _fail(str(e))
        _hand_out_key(key, key_id, key_file, force)


@agents_app.command("revoke")
def revoke(
    agent_id: str = typer.Argument(...),
    key_id: str = typer.Option("", "--key-id", help="One key; default every key of the agent."),
) -> None:
    """Revoke keys at once."""
    from .keys import revoke_key

    with _open() as (store, _settings):
        n = revoke_key(store, agent_id, key_id or None)
        typer.echo(f"{n} key(s) revoked")


@agents_app.command("disable")
def disable(agent_id: str = typer.Argument(...)) -> None:
    """Refuse every key of the agent (grants are kept)."""
    with _open() as (store, _settings):
        try:
            astore.set_disabled(store, agent_id, True)
        except astore.AgentError as e:
            _fail(str(e))
        typer.echo(f"{agent_id} disabled")


@agents_app.command("enable")
def enable(agent_id: str = typer.Argument(...)) -> None:
    """Accept the agent's live keys again."""
    with _open() as (store, _settings):
        try:
            astore.set_disabled(store, agent_id, False)
        except astore.AgentError as e:
            _fail(str(e))
        typer.echo(f"{agent_id} enabled")


@agents_app.command("limits")
def limits(
    agent_id: str = typer.Argument(...),
    set_: list[str] = typer.Option([], "--set", help="name=value (repeat)."),
    clear: list[str] = typer.Option([], "--clear", help="Back to the default (repeat)."),
) -> None:
    """Show or change one agent's rate limits."""
    from .limits import effective

    with _open() as (store, _settings):
        try:
            for item in set_:
                name, _, value = item.partition("=")
                if not value.strip().isdigit():
                    _fail("--set takes name=whole-number")
                astore.set_agent_limit(store, agent_id, name.strip(), int(value))
            for name in clear:
                astore.set_agent_limit(store, agent_id, name.strip(), None)
        except astore.AgentError as e:
            _fail(str(e))
        typer.echo(json.dumps(effective(astore.agent_limits(store, agent_id)), indent=2))


@agents_app.command("activity")
def activity(
    agent_id: str = typer.Argument(None, help="One agent (default: all)."),
    limit: int = typer.Option(30, "--limit"),
) -> None:
    """What agents did, newest first (refusals included)."""
    with _open() as (store, _settings):
        for r in astore.list_actions(store, agent_id, limit):
            undo = "undone" if r["undone_at"] else ("undoable" if r["undo_ref"] else "")
            typer.echo(f"#{r['id']} {r['ts'][:19]} {r['agent_id'] or '-'} {r['op']} "
                       f"[{r['capability'] or '-'}] {r['mailbox'] or '-'} {r['outcome']} "
                       f"ids={r['message_ids'] or '[]'} {undo} {r['reason'] or ''}".rstrip())


@agents_app.command("undo")
def undo(action_id: int = typer.Argument(..., help="Action number from 'agents activity'.")) -> None:
    """Undo one agent action as the owner (refused if the mail changed since)."""
    from .owner import owner_undo
    from .ops import OpConflict, OpInputError
    from .undo import UndoFailed

    with _open() as (store, settings):
        try:
            result = owner_undo(store, settings, action_id)
        except UndoFailed as e:
            _fail(f"Undo failed (recorded): {e}", 1)
        except (OpConflict, OpInputError, LookupError) as e:
            _fail(f"Undo refused: {e}")
        typer.echo(json.dumps(result))


@agents_app.command("capabilities")
def capabilities() -> None:
    """The capability names (there is none that sends mail)."""
    for c in sorted(FROZEN):
        typer.echo(f"{c:18} {LABELS[Capability(c)]}")


@agents_app.command("try")
def try_op(
    op: str = typer.Argument(..., help="Op name, e.g. list, get, tag, trash."),
    mailbox: str = typer.Option("", "--mailbox"),
    data: str = typer.Option("", "--data", help="JSON payload; '-' reads it from stdin (default: {})."),
    key_file: Path = typer.Option(None, "--key-file", help="Key file (default: $MAILFORGE_AGENT_KEY)."),
) -> None:
    """Call the agent gate as an agent would (key, grants, limits, log all apply)."""
    from .gate import GateError, call

    if key_file is not None:
        key = key_file.expanduser().read_text(encoding="utf-8").strip()
    else:
        key = os.environ.get("MAILFORGE_AGENT_KEY", "").strip()
    raw = sys.stdin.read() if data == "-" else data
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as e:
        _fail(f"payload is not JSON: {e.msg}")
    if not isinstance(payload, dict):
        _fail("payload must be a JSON object")
    with _open() as (store, settings):
        try:
            out = call(store, settings, key, op, mailbox, payload, peer="cli")
        except GateError as e:
            typer.echo(json.dumps(e.as_json(), ensure_ascii=False))
            raise typer.Exit(code=2 if e.status < 500 else 1) from None
        typer.echo(json.dumps(out, ensure_ascii=False, default=str))
