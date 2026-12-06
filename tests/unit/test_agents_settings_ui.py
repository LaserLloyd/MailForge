"""Settings > Agents: page tests (own process), the owner-session-only rule, and the inbox side."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, settings
from _apikit import api_client, bearer

from mailforge.db.store import open_store

SRC = Path(__file__).resolve().parents[2] / "src" / "mailforge"
HERE = Path(__file__).resolve().parent

#: Functions that change who may do what. They exist for the owner's Settings page and the
#: local command line; nothing an agent can reach may name them.
OWNER_ONLY = {"grant", "revoke_grant", "set_tick", "apply_preset", "add_agent", "set_disabled",
              "set_agent_limit", "issue_key", "rotate_key", "revoke_key", "drop_mailbox_grants",
              "create_agent", "owner_undo", "owner_undo_since"}


def _agent_reachable_files() -> list[Path]:
    files = [SRC / "agents" / n for n in ("gate.py", "ops.py", "undo.py", "limits.py")]
    files += sorted((SRC / "api").rglob("*.py"))
    files += [SRC / "bridge_cli.py", SRC / "bridge_client.py", *sorted((SRC / "bridge_ops").glob("*.py"))]
    return files


def _names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.ImportFrom):
            out.update(a.name for a in n.names)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(n.name)  # a definition counts too: owner functions must not live in agent-reachable files
    return out


def test_grid_change_is_owner_session_only_static():
    """No code an agent reaches (gate, ops, API, bridge) names a function that changes grants,
    keys, limits or agents."""
    for path in _agent_reachable_files():
        hit = _names(ast.parse(path.read_text(encoding="utf-8"))) & OWNER_ONLY
        assert not hit, f"{path.relative_to(SRC)} reaches owner-only functions: {sorted(hit)}"


def test_the_static_check_catches_a_broken_copy():
    bad = ast.parse("from ..agents.store import set_tick\nset_tick(s, 'a', 'm', 'trash', True)\n")
    assert _names(bad) & OWNER_ONLY == {"set_tick"}


def test_grid_change_is_owner_session_only_live(tmp_path):
    """An agent key cannot change grants or keys through the API, and the key does not open the
    Settings pages (they answer only a signed-in browser session)."""
    s = settings()
    with open_store(tmp_path / "o.db") as store:
        key = agent(store, "bot", {"sales": ["read_list", "tag"]})
        c = api_client(store, s)
        before = store.conn.execute("SELECT agent_id,mailbox,capability FROM agent_grants").fetchall()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for path in ("/agents", "/agents/bot", "/agents/bot/grants", "/grants", "/keys",
                         "/agents/bot/keys", "/agents/bot/limits", "/settings/agents"):
                r = c.request(method, "/api/v1" + path, headers=bearer(key),
                              json={"mailbox": "sales", "capability": "trash"})
                assert r.status_code in (404, 405), (method, path, r.status_code)
        assert store.conn.execute("SELECT agent_id,mailbox,capability FROM agent_grants").fetchall() == before
        assert store.conn.execute("SELECT COUNT(*) FROM agent_keys").fetchone()[0] == 1


def test_settings_pages_refuse_a_request_with_only_an_agent_key(tmp_path, monkeypatch):
    """The Settings pages sit behind the sign-in gate, and an agent key does not pass it."""
    from types import SimpleNamespace

    from mailforge.ui import app as ui_app

    with open_store(tmp_path / "p.db") as store:
        key = agent(store, "bot", {"sales": ["read_list", "tag"]})
        req = SimpleNamespace(cookies={}, headers={"authorization": f"Bearer {key}"},
                              url=SimpleNamespace(path="/settings/agents", query=""))
        monkeypatch.setattr(ui_app, "context", SimpleNamespace(client=SimpleNamespace(request=req)))
        monkeypatch.setattr(ui_app, "_STORAGE_SECRET", "x" * 32, raising=False)
        monkeypatch.setattr(ui_app, "_TOKEN_CONSUMED", True, raising=False)
        assert ui_app._gate(None) is False and ui_app._gate(key) is False
    # and the page function checks the gate before it draws anything
    tree = ast.parse((SRC / "ui" / "app.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_settings_page")
    first = fn.body[0]
    assert isinstance(first, ast.If) and "_gate" in ast.dump(first.test)
    assert isinstance(first.body[-1], ast.Return)


def test_simulated_agents_pane_tests_pass_in_their_own_process(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(HERE / "_sim_agents_pane.py")],
        capture_output=True, text=True, timeout=600, cwd=str(HERE),
    )
    assert out.returncode == 0, out.stdout[-4000:] + out.stderr[-1500:]
    assert " passed" in out.stdout and "failed" not in out.stdout


def test_simulated_inbox_agent_tests_pass_in_their_own_process(tmp_path):
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim2"), str(HERE / "_sim_agents_inbox.py")],
        capture_output=True, text=True, timeout=600, cwd=str(HERE),
    )
    assert out.returncode == 0, out.stdout[-4000:] + out.stderr[-1500:]
    assert " passed" in out.stdout and "failed" not in out.stdout


def test_the_agents_pane_has_no_send_path():
    text = (SRC / "ui" / "pages" / "settings" / "agents.py").read_text(encoding="utf-8")
    for word in ("transmit_and_record", "smtplib", "send_message", "outbox", "approve"):
        assert word not in text, word
    assert not re.search(r"Capability\.\w*SEND", text)
