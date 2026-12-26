"""Sending stays human: no capability, op, config key or reachable code lets an
agent send mail (plan section 2.1, checks a, d, e). Routes (b, c, f) arrive
with the HTTP API."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from mailforge import bridge_cli
from mailforge.agents.capabilities import FROZEN, Capability
from mailforge.agents.ops import IMPLICIT, OP_CAPABILITY, OPS

SRC = Path(bridge_cli.__file__).parent
BANNED_WORDS = re.compile(r"send|approve|transmit|release|purge|expunge|grant|key", re.I)

# Names agent-reachable code must never touch (the bridge manifest's list + the
# human send path).
FORBIDDEN_NAMES = {
    "set_message_quarantined", "purge_messages", "record_allowlist", "transmit_and_record",
    "send_email", "get_smtp_secret", "smtp_for_account", "SMTP", "SMTP_SSL", "smtplib",
    "smtp_sender", "set_smtp_secret", "set_imap_secret",
    "outbox", "presend", "interrupt", "send_manual", "keyring", "allow_draft_attachment",
}
REMOVED_FUNCTIONS = ("create_send_authorization", "consume_send_authorization",
                     "agent_sends_last_hour")

#: Ops beyond today's 40 bridge ops (the API's routes need them).
NEW_OPS = {"tag", "state", "file", "move", "notspam", "search", "attachment", "export-taxes",
           "whoami", "undo", "style", "draft-attach", "draft-detach"}


def _agent_files() -> list[Path]:
    files = sorted((SRC / "agents").rglob("*.py"))
    files += [SRC / "bridge_cli.py", SRC / "bridge_client.py",
              *sorted((SRC / "bridge_ops").glob("*.py"))]
    api = SRC / "api"
    if api.is_dir():
        files += sorted(api.rglob("*.py"))
    return files


def _bad_names(tree: ast.AST) -> list[tuple[str, int]]:
    bad: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.Import):
            names = [part for a in node.names for part in a.name.split(".")]
        elif isinstance(node, ast.ImportFrom):
            names = [part for part in (node.module or "").split(".")]
            names += [a.name for a in node.names]
            # MailForge's own credential module (``mailforge.secrets``), reached
            # relatively; the standard library's ``import secrets`` is fine.
            if node.level and ("secrets" in names):
                bad.append(("secrets", node.lineno))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [node.name]
        bad += [(n, getattr(node, "lineno", 0)) for n in names if n in FORBIDDEN_NAMES]
    return bad


def test_capabilities_frozen():
    assert {c.value for c in Capability} == set(FROZEN)
    assert len(FROZEN) == 20
    for c in Capability:
        assert not BANNED_WORDS.search(c.value), c


def test_op_map_covers_every_bridge_op():
    assert set(bridge_cli.OPS) <= set(OP_CAPABILITY), set(bridge_cli.OPS) - set(OP_CAPABILITY)
    assert set(OP_CAPABILITY) - set(bridge_cli.OPS) == NEW_OPS
    for name, cap in OP_CAPABILITY.items():
        assert cap == IMPLICIT or cap in FROZEN, name
        assert OPS[name].handler is not None
    implicit = {n for n, c in OP_CAPABILITY.items() if c == IMPLICIT}
    assert implicit == {"whoami", "activity", "undo"}
    # The plan's explicit map.
    expected = {"mark-read": "change_state", "flag": "mark_spam", "propose": "draft_reply",
                "revise": "draft_reply", "compose": "draft_new", "reply": "draft_reply",
                "outbox": "read_body", "sent": "read_body", "daily-brief": "read_list",
                "weekly-summary": "read_list", "config-summary": "read_settings",
                "activity": IMPLICIT}
    for op in ("policy-save", "guidance-refresh", "guidance-revert", "template-save",
               "template-delete", "reference-save", "reference-delete", "reference-reindex"):
        expected[op] = "knowledge_write"
    for op, cap in expected.items():
        assert OP_CAPABILITY[op] == cap, op


def test_no_send_static():
    # (a) no capability or op names a power agents never get
    for name in OP_CAPABILITY:
        assert not BANNED_WORDS.search(name) or name in {"sent"}, name
    # (d) agent-reachable code cannot touch the send path, quarantine release,
    # purge, credentials or the keyring
    for path in _agent_files():
        bad = _bad_names(ast.parse(path.read_text(encoding="utf-8")))
        assert not bad, f"{path.name} reaches forbidden code: {bad}"
    # (e) only the two human UI pages import the send module
    importers = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and (
                node.module.endswith("mail.outbox") or node.module == "outbox" and node.level
                or (node.module == "mail" and any(a.name == "outbox" for a in node.names))
            ):
                importers.append(path.relative_to(SRC).as_posix())
            elif isinstance(node, ast.Import) and any(
                    a.name.endswith("mail.outbox") for a in node.names):
                importers.append(path.relative_to(SRC).as_posix())
    assert sorted(set(importers)) == ["ui/pages/compose.py", "ui/pages/detail.py"]
    # the token send path is gone, and nothing calls it
    from mailforge.db.store import Store

    for fn in REMOVED_FUNCTIONS:
        assert not hasattr(Store, fn), fn
        for path in SRC.rglob("*.py"):
            assert fn not in path.read_text(encoding="utf-8"), (fn, path)


def test_no_agent_send_config(tmp_path, monkeypatch, caplog):
    from mailforge.config import AgentsSettings, Settings

    for field in AgentsSettings.model_fields:
        assert "send" not in field, field
    assert not any("send" in f and "agent" in f for f in Settings.model_fields)
    caplog.set_level("WARNING", logger="mailforge.config")
    s = Settings(openclaw={"agent_send_enabled": True, "agent_send_per_hour": 5,
                           "agent_compose_per_day": 7})
    assert s.agents.agent_compose_per_day == 7
    assert not hasattr(s.agents, "agent_send_enabled")
    assert "removed agent-send keys" in caplog.text
    dumped = s.to_toml()
    assert "agent_send" not in dumped and "[openclaw]" not in dumped


@pytest.mark.parametrize("cfg", [
    '[openclaw]\nagent_compose_per_day = 3\nagent_send_enabled = false\n'
    'heavy_lift_model = "m"\n',
    '[agents]\nagent_compose_per_day = 3\nheavy_lift_model = "m"\n',
])
def test_old_and_new_config_table_load(tmp_path, cfg):
    """A config file of the old shape ([openclaw]) still loads, as [agents]."""
    from mailforge.config import Settings

    path = tmp_path / "config.toml"
    path.write_text(cfg, encoding="utf-8")

    class FromFile(Settings):
        model_config = {**Settings.model_config, "toml_file": str(path)}

    s = FromFile()
    assert s.agents.agent_compose_per_day == 3
    assert s.agents.heavy_lift_model == "m"
