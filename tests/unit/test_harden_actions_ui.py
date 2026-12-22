"""The web UI's guards: downloads, sign-in links, delete wording, and the page tests."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import HTMLResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import mailforge
from mailforge.db.store import open_store
from mailforge.ui import app as ui_app
from mailforge.ui.pages import mail as mail_page

from _agentkit import _registry_and_limits  # noqa: F401
from _agentkit import inbound, settings


def test_an_opened_attachment_never_runs_on_the_apps_address():
    async def page(_request):
        return HTMLResponse("<script>1</script>", headers={"Content-Disposition": "inline"})

    prefix = ui_app._DOWNLOAD_PREFIX
    app = Starlette(routes=[Route(prefix + "tok/x.html", page), Route("/mail", page)])
    app.add_middleware(ui_app._DownloadHeaders)
    client = TestClient(app)
    r = client.get(prefix + "tok/x.html")
    assert r.headers["content-disposition"] == "attachment"
    assert "sandbox" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in client.get("/mail").headers


def test_nicegui_still_serves_downloads_under_the_guarded_path(tmp_path):
    from nicegui import app as nicegui_app

    f = tmp_path / "a.html"
    f.write_text("x", encoding="utf-8")
    url = nicegui_app.add_static_file(local_file=f, single_use=True)
    try:
        assert url.startswith(ui_app._DOWNLOAD_PREFIX)
    finally:
        nicegui_app.remove_route(url)


@pytest.mark.parametrize("given, same", [("abc", True), ("abd", False), ("é", False), ("\udce9", False)])
def test_a_mangled_sign_in_link_is_refused_not_an_error(given, same):
    assert ui_app._same_secret(given, "abc") is same


def test_a_delete_says_when_the_mail_is_not_held(tmp_path):
    with open_store(tmp_path / "n.db") as store:
        plain, flagged = inbound(store, uid=1), inbound(store, uid=2, status="POTENTIAL_SPAM")
        assert mail_page._purged_soon(store, [plain, flagged]) == 1
        s = settings()
        assert "held for 60 days" in mail_page._delete_notice(s, 1, 0)
        only = mail_page._delete_notice(s, 1, 1)
        assert "15 minutes" in only and "60 days" not in only
        mixed = mail_page._delete_notice(s, 2, 1)
        assert "60 days" in mixed and "15 minutes" in mixed


def test_no_text_is_built_into_a_quoted_props_string():
    """``props('title="..."')`` is parsed: text in it can add event handlers. Set
    ``element._props[...]`` instead. Fixed keys and numbers are the only exceptions."""
    fixed = {"key", "mid", "label", "item.sent_id", "H.frame_sandbox(state[\"links\"])"}
    bad = []
    for path in Path(mailforge.__file__).parent.joinpath("ui").rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"\.props\(\s*f(['\"])(.*?)\1\s*[)\n]", src, re.S):
            for expr in re.findall(r"=\\?[\"']\{(.+?)\}\\?[\"']", m.group(2)):
                if expr not in fixed:
                    bad.append(f"{path.name}: {expr}")
    assert bad == []


def test_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "test_harden_actions_pages.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
        env={**os.environ, "MAILFORGE_PAGE_TESTS": "1"},
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "skipped" not in out.stdout
