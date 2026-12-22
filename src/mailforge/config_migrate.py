"""``mailforge migrate``: bring an older ``config.toml`` up to the current layout.

What it does (and nothing else):

* adds an ``[ai]`` table derived from the old ``[llm]`` / ``[tagging]`` /
  ``[translation]`` keys (``ai/legacy.py`` holds the one mapping);
* renames ``[openclaw]`` to ``[agents]`` and drops the dead agent-send keys;
* leaves every other byte of the file alone (comments, ``[security]``, mailboxes).

The file is edited as text, never re-serialised, so untouched tables stay
byte-identical. A ``.bak-ai-<date>`` copy is written (and checked) first; a
second run finds nothing to do and writes nothing. No secret is read, copied or
printed: the file holds only names of environment variables, and the hosted key
stays in the OS keyring.
"""

from __future__ import annotations

import copy
import logging
import re
import socket
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

import tomli_w

from .ai.legacy import Note, map_legacy
from .config import REMOVED_AGENT_KEYS, AiSettings, Settings

log = logging.getLogger("mailforge.config")

_HEADER = re.compile(r"^\s*(\[\[?)\s*([^\]\[]+?)\s*(\]\]?)\s*(?:#.*)?$")
_HANDLED = {"llm", "tagging", "translation", "openclaw", "agents", "ai"}


class MigrationError(Exception):
    """The file could not be migrated safely; nothing was written."""


@dataclass
class Plan:
    old_text: str
    new_text: str
    notes: list[Note] = field(default_factory=list)
    ai_block: str = ""

    @property
    def changed(self) -> bool:
        return self.new_text != self.old_text


def _table_name(line: str) -> tuple[str, bool] | None:
    """(dotted name, is_array_of_tables) for a header line, else None."""
    m = _HEADER.match(line.rstrip("\n"))
    if not m:
        return None
    name = ".".join(p.strip().strip('"').strip("'") for p in m.group(2).split("."))
    return name, m.group(1) == "[["


def _rename_openclaw(lines: list[str]) -> int:
    n = 0
    for i, line in enumerate(lines):
        info = _table_name(line)
        if info is None:
            continue
        name, array = info
        if array or not (name == "openclaw" or name.startswith("openclaw.")):
            continue
        lines[i] = re.sub(r"\bopenclaw\b", "agents", line, count=1)
        n += 1
    return n


def _drop_dead_keys(lines: list[str]) -> list[str]:
    """Remove the dead agent-send key lines inside the ``[agents]`` table."""
    dropped: list[str] = []
    current: str | None = None
    out: list[str] = []
    key_re = re.compile(r"^\s*[\"']?(" + "|".join(REMOVED_AGENT_KEYS) + r")[\"']?\s*=")
    for line in lines:
        info = _table_name(line)
        if info is not None:
            current = info[0]
        elif current == "agents":
            m = key_re.match(line)
            if m:
                dropped.append(m.group(1))
                continue
        out.append(line)
    return dropped, out  # type: ignore[return-value]


def security_text(text: str) -> str:
    """The raw text of ``[security]`` and its sub-tables (for the byte check)."""
    keep: list[str] = []
    inside = False
    for line in text.splitlines(keepends=True):
        info = _table_name(line)
        if info is not None:
            inside = info[0] == "security" or info[0].startswith("security.")
        if inside:
            keep.append(line)
    return "".join(keep)


def _expected_after(before: dict[str, Any], ai: dict[str, Any] | None, renamed: bool, dead: list[str]) -> dict[str, Any]:
    want = copy.deepcopy(before)
    if renamed and "openclaw" in want:
        want["agents"] = want.pop("openclaw")
    if dead and isinstance(want.get("agents"), dict):
        for k in dead:
            want["agents"].pop(k, None)
    if ai is not None:
        want["ai"] = ai
    return want


def plan_migration(text: str) -> Plan:
    """What ``migrate`` would do to ``text``. Raises ``MigrationError`` when the
    file is not valid TOML or the result would not verify."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise MigrationError(f"config.toml is not valid TOML ({exc}); nothing changed") from exc

    notes: list[Note] = []
    lines = text.splitlines(keepends=True)

    # 1. [openclaw] -> [agents], dead send keys out.
    renamed = False
    if "openclaw" in data and "agents" not in data:
        if _rename_openclaw(lines):
            renamed = True
            notes.append(Note("[openclaw]", "mapped", "renamed to [agents] (0.10 name; the old one is still read)"))
        else:
            notes.append(Note("[openclaw]", "kept", "written without a [openclaw] header (dotted keys); still read as [agents]"))
    elif "openclaw" in data:
        notes.append(Note("[openclaw]", "kept", "both [agents] and [openclaw] exist: [agents] is used, [openclaw] left as it is"))
    dead: list[str] = []
    agents_tbl = data.get("agents") if "agents" in data else data.get("openclaw")
    editable = renamed or "agents" in data
    if editable:
        dead_found, lines = _drop_dead_keys(lines)  # type: ignore[misc]
        dead = list(dead_found)
        # the table that is (or becomes) [agents] is the one to check, whichever name it has now
        present = [k for k in REMOVED_AGENT_KEYS if isinstance(agents_tbl, dict) and k in agents_tbl]
        if set(present) - set(dead):
            raise MigrationError(
                "a dead agent-send key is written in a layout migrate cannot edit safely "
                "(inline table or multi-line value); remove it by hand. Nothing changed."
            )
    if isinstance(agents_tbl, dict):
        for key in agents_tbl:
            if key in dead:
                notes.append(Note(f"agents.{key}", "dropped", "agents never send mail; the key was dead"))
            else:
                extra = " (the heavy-lift route; unrelated to the AI level)" if key.startswith("heavy_lift") else ""
                notes.append(Note(f"agents.{key}", "kept", extra.strip()))

    # 2. [ai].
    ai: dict[str, Any] | None = None
    ai_block = ""
    if "ai" in data:
        notes.append(Note("[ai]", "kept", "already present, left as written"))
    else:
        has_accounts = bool(data.get("imap_accounts"))
        ai, ai_notes = map_legacy(data.get("llm"), data.get("tagging"), data.get("translation"), has_accounts=has_accounts)
        notes.extend(ai_notes)
        ai_block = tomli_w.dumps({"ai": ai})
        body = "".join(lines)
        if body and not body.endswith("\n"):
            body += "\n"
        lines = [body, "\n# AI backend (written by `mailforge migrate`; keys live in the OS keyring, never here)\n", ai_block]

    # Keys of the touched tables that nothing above mentioned stay as they are.
    noted = {n.key for n in notes}
    for table in ("llm", "tagging", "translation"):
        tbl = data.get(table)
        if isinstance(tbl, dict):
            for key in tbl:
                if f"{table}.{key}" not in noted:
                    notes.append(Note(f"{table}.{key}", "kept", "unchanged"))

    # 3. Every other table / key: kept.
    for name in data:
        if name in _HANDLED:
            continue
        what = "byte-identical (verified)" if name == "security" else "unchanged"
        notes.append(Note(f"[{name}]" if isinstance(data[name], (dict, list)) else name, "kept", what))

    new_text = "".join(lines)
    if new_text == text:
        return Plan(text, text, notes, ai_block)

    # Verify before anything is written.
    try:
        after = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - defensive
        raise MigrationError(f"internal error: the migrated file would not parse ({exc}); nothing changed") from exc
    if after != _expected_after(data, ai, renamed, dead):
        raise MigrationError("internal error: the migrated file differs from the plan beyond the expected keys; nothing changed")
    if security_text(new_text) != security_text(text):
        raise MigrationError("internal error: [security] would change; nothing changed")
    if ai is not None:
        try:
            AiSettings.model_validate(after["ai"])
        except Exception as exc:  # noqa: BLE001
            raise MigrationError(f"internal error: the [ai] table does not validate ({exc}); nothing changed") from exc
    return Plan(text, new_text, notes, ai_block)


def backup_path(config: Path, today: date | None = None) -> Path:
    stamp = (today or date.today()).strftime("%Y%m%d")
    base = config.with_name(f"{config.name}.bak-ai-{stamp}")
    candidate, n = base, 1
    while candidate.exists():
        n += 1
        candidate = config.with_name(f"{base.name}-{n}")
    return candidate


def _ui_port(config: Path) -> int | None:
    """The UI port MailForge listens on: ``private/ui_port``, else ``[ui] port``."""
    from .paths import private_file

    try:
        value = int(private_file("ui_port").read_text(encoding="utf-8").strip())
        if 0 < value < 65536:
            return value
    except (OSError, ValueError):
        pass
    try:
        value = int((tomllib.loads(config.read_text(encoding="utf-8")).get("ui") or {}).get("port") or 0)
    except (OSError, ValueError, tomllib.TOMLDecodeError, AttributeError):
        return None
    return value if 0 < value < 65536 else None


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def mailforge_running(config: Path | None = None) -> str | None:
    """A sentence saying why MailForge looks to be running, or None. The service
    rewrites ``config.toml`` itself (Settings pages), so migrating under it could
    lose one of the two edits."""
    try:
        res = subprocess.run(  # fixed argv, no shell
            ["systemctl", "--user", "is-active", "mailforge"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if res.stdout.strip() == "active":
            return "the mailforge service is active"
    except (OSError, subprocess.SubprocessError):
        pass  # no systemd here: the port check below still applies
    port = _ui_port(config) if config is not None else None
    if port and _listening(port):
        return f"something is listening on the UI port {port}"
    return None


def _fsync_dir(directory: Path) -> None:
    """Make a rename or a new file in ``directory`` durable (best effort)."""
    import os

    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def run_migrate(
    config: Path,
    *,
    dry_run: bool,
    force: bool = False,
    echo: Callable[[str], None] = print,
    today: date | None = None,
) -> int:
    """The ``mailforge migrate`` command. Returns the exit code."""
    if config.is_symlink():  # edit the file the link points at, never replace the link
        config = config.resolve()
    if not config.is_file():
        echo(f"No config file at {config}; nothing to migrate.")
        return 0
    raw = config.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        echo("config.toml is not UTF-8; nothing changed.")
        return 1
    try:
        plan = plan_migration(text)
    except MigrationError as exc:
        echo(str(exc))
        return 1
    echo(f"Config: {config}")
    for note in plan.notes:
        echo(note.line())
        log.debug("migrate: %s %s %s", note.action, note.key, note.detail)
    if not plan.changed:
        echo("Nothing to change: the file is already current.")
        return 0
    if plan.ai_block:
        echo("\nWould add to the end of the file:\n" + plan.ai_block.rstrip())
    if dry_run:
        echo("\nDry run: nothing was written.")
        return 0
    why = None if force else mailforge_running(config)
    if why:
        echo(f"Not migrating: {why}. Stop MailForge first (systemctl --user stop mailforge), "
             "or run with --force if you are sure. The config was NOT changed.")
        return 1
    bak = backup_path(config, today)
    try:
        Settings._write_text(bak, text, newline="")  # 0600, atomic
        if bak.read_bytes() != raw:
            raise OSError("the backup does not match the original")
        _fsync_dir(bak.parent)
    except OSError as exc:
        echo(f"Could not write the backup ({exc}); the config was NOT changed.")
        return 1
    if config.read_bytes() != raw:
        echo("The config changed while migrate was working (another editor or MailForge itself); "
             f"the config was NOT changed. The backup is {bak}. Run migrate again.")
        return 1
    try:
        Settings._write_text(config, plan.new_text, newline="")
        _fsync_dir(config.parent)
    except OSError as exc:
        echo(f"Could not write the config ({exc}); the config was NOT changed. The backup is {bak}.")
        return 1
    echo(f"\nBackup: {bak}\nWritten: {config}")
    return 0
