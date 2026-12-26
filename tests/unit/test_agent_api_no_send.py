"""Sending stays human, now that agents have an HTTP API (plan section 2.1, a-f).

(a), (d), (e) are pinned by ``test_agents_no_send_static`` (run again here);
this file adds (b) every route under /api/ is declared in ``ROUTES``, (c) no
route names a power agents never get, and (f) the live check: an agent holding
every capability calls every route, and nothing ever connects to the mail
relay.
"""

from __future__ import annotations

import re
import smtplib
import socket

import pytest
from _agentkit import _registry_and_limits  # noqa: F401  (autouse fixture)
from _agentkit import agent, inbound, settings
from _apikit import api_client, bearer
from fakes.smtp_sink import SmtpSink

from mailforge.agents.capabilities import FROZEN, Capability
from mailforge.api import registry
from mailforge.db.store import open_store

BANNED = re.compile(r"send|approve|transmit|release|purge|expunge|grant|key", re.I)


def test_a_d_e_static_rules_still_hold():
    import test_agents_no_send_static as static

    static.test_capabilities_frozen()
    static.test_no_send_static()
    assert {c.value for c in Capability} == set(FROZEN)


_CHECK_B = r"""
import json, sys
from starlette.routing import Mount
from starlette.testclient import TestClient
from mailforge.api import registry
from mailforge.api.routes import _Transport
from mailforge.config import Settings
from mailforge.db.store import open_store
from mailforge.ui import app as ui_app

with open_store(sys.argv[1]) as store:
    ui_app.build_app(store, Settings(imap_accounts=[]), None, port=45873)
    under_api = [r for r in ui_app.nicegui_app.routes
                 if str(getattr(r, "path", "")).startswith("/api")]
    assert len(under_api) == 1 and isinstance(under_api[0], Mount), under_api
    mounted = under_api[0].app
    assert isinstance(mounted, _Transport)
    served = {(m, "/api" + rt.path) for rt in mounted.app.routes if hasattr(rt, "methods")
              for m in rt.methods if m != "HEAD"}
    assert served == {(r.method, r.path) for r in registry.ROUTES}, served ^ {
        (r.method, r.path) for r in registry.ROUTES}
    client = TestClient(ui_app.nicegui_app, base_url="http://127.0.0.1:45873",
                        client=("127.0.0.1", 50001))
    r = client.get("/api/v1/messages")
    assert r.status_code == 401 and r.json()["ok"] is False, r.text
    assert client.get("/api/v1/nope").json()["error"]["code"] == "unauthorized"  # no key, no route list
    r = client.get("/api/v1/messages", headers={"host": "evil.example"})
    assert r.status_code == 403, r.text  # the UI's guard, before the API ...
    assert r.json()["error"]["code"] == "remote_refused"  # ... in the API's error shape
    r = client.get("/api/v1/messages", headers={"origin": "http://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "browser_refused", r.text
    assert client.get("/healthz", headers={"host": "evil.example"}).text.startswith("Forbidden")
print("CHECK-B-OK")
"""


def test_b_every_api_route_is_declared(tmp_path):
    """Nothing registers under /api/ on the UI's app except the API built from ROUTES.

    Run in a fresh process: the UI app is a process-wide singleton whose Host
    guard and health route can be installed once, by whichever test builds it
    first."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "src"), str(root / "tests")]),
           "MAILFORGE_HOME": str(tmp_path / "home")}
    out = subprocess.run([sys.executable, "-c", _CHECK_B, str(tmp_path / "b.db")], env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "CHECK-B-OK" in out.stdout, out.stderr[-3000:]


def test_c_no_route_names_a_forbidden_power():
    for r in registry.ROUTES:
        assert not BANNED.search(r.path), r.path
        assert r.op is None or not BANNED.search(r.op) or r.op == "sent", r.op
    methods = {r.method for r in registry.ROUTES}
    assert methods <= {"GET", "POST", "PATCH", "DELETE"}


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _call_plan(mid: int, mid2: int, mid3: int, did: int) -> dict[str, tuple[str, dict]]:
    """A plausible request for every op's route (path, request kwargs)."""
    return {
        "whoami": ("/mailboxes", {}), "activity": ("/activity", {}),
        "status": ("/status", {}), "list": ("/messages", {}),
        "get": (f"/messages/{mid}", {}), "attachments": (f"/messages/{mid}/attachments", {}),
        "attachment": (f"/messages/{mid}/attachments/999", {}),
        "search": ("/search?q=hello", {}), "daily-brief": ("/brief/daily", {}),
        "weekly-summary": ("/brief/weekly", {}), "notes": ("/notes", {}),
        "trash-queue": ("/trash", {}), "outbox": ("/outbox", {}), "sent": ("/sent/1", {}),
        "config-summary": ("/settings/summary", {}),
        "style": ("/style?recipient=customer@example.test", {}),
        "export-taxes": ("/export/taxes?year=2026", {}),
        "tag": (f"/messages/{mid}/tags", {"json": {"add": ["receipt"]}}),
        "state": (f"/messages/{mid}/state", {"json": {"state": "later"}}),
        "mark-read": (f"/messages/{mid}/seen", {"json": {"seen": True}}),
        "archive": (f"/messages/{mid}/archive", {"json": {"archived": True}}),
        "file": (f"/messages/{mid}/file", {"json": {"role": "receipts"}}),
        "move": (f"/messages/{mid}/move", {"json": {"folder": "Projects"}}),
        "flag": (f"/messages/{mid2}/spam", {"json": {"label": "POTENTIAL_SPAM"}}),
        "notspam": (f"/messages/{mid2}/notspam", {}),
        "trash": (f"/messages/{mid2}/trash", {}),
        "note-add": (f"/messages/{mid}/note", {"json": {"title": "seen", "body": "a note"}}),
        "drafts": ("/drafts", {}), "draft": (f"/drafts/{did}", {}),
        "reply": (f"/messages/{mid3}/reply-draft", {"json": {"body": "Thanks, we will call."}}),
        "propose": (f"/messages/{mid}/draft-proposal", {}),
        "compose": ("/drafts", {"json": {"to": "someone@example.test", "subject": "Hello",
                                          "body": "A short note from the team."}}),
        "edit-draft": (f"/drafts/{did}", {"json": {"body": "Thanks, we will call you."}}),
        "revise": (f"/drafts/{did}/revise", {"json": {"feedback": "shorter"}}),
        "withdraw-draft": (f"/drafts/{did}", {}),
        "guidance": ("/knowledge/guidance?kind=policy", {}),
        "guidance-history": ("/knowledge/guidance/history?kind=policy", {}),
        "policy-save": ("/knowledge/guidance/policy", {"json": {"text": "Be brief."}}),
        "guidance-refresh": ("/knowledge/guidance/refresh", {}),
        "guidance-revert": ("/knowledge/guidance/revert",
                            {"json": {"kind": "policy", "version": "nope"}}),
        "templates": ("/knowledge/templates", {}), "template": ("/knowledge/templates/999", {}),
        "template-save": ("/knowledge/templates", {"json": {"name": "Thanks", "subject": "Re",
                                                            "body": "Thank you."}}),
        "template-delete": ("/knowledge/templates/999", {}),
        "references": ("/knowledge/references", {}),
        "reference-search": ("/knowledge/references/search?query=hours", {}),
        "reference": ("/knowledge/references/999", {}),
        "reference-save": ("/knowledge/references", {"json": {"filename": "hours.md",
                                                              "text": "Open 9 to 5."}}),
        "reference-delete": ("/knowledge/references/999", {}),
        "reference-reindex": ("/knowledge/references/999/reindex", {}),
        "undo": ("/actions/1/undo", {}),
        "draft-attach": (f"/drafts/{did}/attachments",
                         {"json": {"name": "notes.txt", "content_base64": "aGVsbG8="}}),
        "draft-detach": (f"/drafts/{did}/attachments/999", {}),
    }


def test_f_every_route_with_every_capability_sends_nothing(tmp_path, monkeypatch):
    opened: list[str] = []

    class _NoSmtp:
        def __init__(self, *a, **k):
            opened.append("smtp")
            raise OSError("no SMTP in this test")

    monkeypatch.setattr(smtplib, "SMTP", _NoSmtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _NoSmtp)
    with SmtpSink() as sink:
        s = settings()
        s.smtp.host, s.smtp.port = "127.0.0.1", sink.port
        for a in s.imap_accounts:
            a.smtp_host, a.smtp_port = "127.0.0.1", sink.port
        s.llm.lm_studio_host = f"127.0.0.1:{_closed_port()}"  # a model call fails fast
        with open_store(tmp_path / "f.db") as store:
            mid = inbound(store, "sales", uid=1, sender="customer@example.test")
            mid2 = inbound(store, "sales", uid=2)
            mid3 = inbound(store, "sales", uid=3, sender="other@example.test")
            key = agent(store, "bot", {"sales": sorted(FROZEN), "support": sorted(FROZEN)},
                        folders=["Projects"])
            did = store.create_draft(mid, "tsales1", "customer@example.test", "Re: S", "b",
                                     "PENDING", {"agent_written": True})
            store.conn.execute("UPDATE drafts SET author='agent:bot' WHERE id=?", (did,))
            store.conn.commit()
            c = api_client(store, s)
            plan = _call_plan(mid, mid2, mid3, did)
            assert set(plan) == {r.op for r in registry.ROUTES if r.op}
            statuses = {}
            for spec in registry.ROUTES:
                if spec.op is None:
                    continue
                path, kw = plan[spec.op]
                url = "/api/v1" + path
                if spec.target == "mailbox":
                    url += ("&" if "?" in url else "?") + "mailbox=sales"
                r = c.request(spec.method, url, headers=bearer(key), **kw)
                body = r.json()
                assert set(body) >= {"ok"}, (spec.op, body)
                assert r.status_code in (200, 404, 409, 422), (spec.op, r.status_code, r.text)
                if r.status_code != 200:
                    assert body["ok"] is False and body["error"]["code"] != "forbidden"
                statuses[spec.op] = r.status_code
            # the routes really ran (not refused at the door); the draft routes too
            assert statuses["reply"] == statuses["compose"] == statuses["edit-draft"] == 200
            assert sum(1 for v in statuses.values() if v == 200) >= 30, statuses
            assert not sink.connections and not sink.messages and not opened
            rows = store.conn.execute("SELECT COUNT(*) FROM sent_messages").fetchone()[0]
            assert rows == 0


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_no_send_shaped_route_exists(tmp_path, method):
    s = settings()
    with open_store(tmp_path / "n.db") as store:
        mid = inbound(store)
        key = agent(store, "bot", {"sales": sorted(FROZEN)})
        c = api_client(store, s)
        for path in ("/send", "/drafts/1/send", f"/messages/{mid}/send", "/drafts/1/approve",
                     "/outbox/1/send", "/outbox", "/sent", f"/messages/{mid}/release",
                     "/agents", "/keys", "/grants", "/settings"):
            r = c.request(method, "/api/v1" + path, headers=bearer(key), json={})
            assert r.status_code in (404, 405), (method, path, r.status_code)
