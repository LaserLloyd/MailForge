"""S9a: the editor in the reader and the Send confirm.

The page-level tests are in ``_sim_s9a.py`` (own process, like test_needs.py);
this file holds the pure rules and the guards that must survive the merge.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from mailforge.config import IMAPAccount, Settings, SMTPAccount
from mailforge.ui import presend
from mailforge.ui.interrupt import ApprovalRecord
from mailforge.ui.pages import compose, detail
from mailforge.ui.pages import mail as mail_page

from _triage_data import MAILS, build_store
from test_needs import EN_JA, _with_draft

SRC = Path(__file__).resolve().parents[2] / "src" / "mailforge" / "ui"


def _settings(**sec) -> Settings:
    s = Settings(
        imap_accounts=[IMAPAccount(name="main", host="imap.example", username="me@example.com",
                                   site_id="main")],
        smtp=SMTPAccount(host="smtp.example", username="me@example.com"),
    )
    for k, v in sec.items():
        setattr(s.security, k, v)
    return s


@pytest.fixture
def mail(tmp_path):
    store, ids = build_store(tmp_path / "m.db", MAILS + EN_JA)
    mid = ids["ask_en"]
    did = _with_draft(store, mid, "DRAFT")
    yield store, mid, did
    store.close()


def _approval(draft, recipient=None):
    return ApprovalRecord(draft_id=int(draft["id"]), approved_by="ui-user",
                          approved_at="2026-12-07T00:00:00+00:00", response_type="edit",
                          recipient=recipient or draft["recipient"], flags={})


# --- the confirm's content ----------------------------------------------------
def test_confirm_info_lists_recipient_subject_and_first_lines(mail):
    store, mid, did = mail
    body = "\n".join(f"line {i}" for i in range(20))
    info = presend.make_confirm_info(store, recipients="a@x.example", subject="Hi", body=body)
    assert info.recipients == ("a@x.example",) and info.subject == "Hi"
    assert info.preview.startswith("line 0\nline 1") and "line 19" not in info.preview
    assert info.preview.endswith("...")


def test_first_time_marks_only_unknown_recipients(mail):
    store, mid, did = mail
    sender = store.get_message(mid)["from_addr"]
    info = presend.make_confirm_info(
        store, recipients=f"{sender}, stranger@new.example", subject="s", body="b",
        participants=[sender])
    assert info.first_time == frozenset({"stranger@new.example"})
    # an address we really sent to is known
    store.conn.execute(
        "INSERT INTO sent_messages(site_id,origin,from_addr,to_addrs,subject,body,outcome,"
        "created_at) VALUES('main','ui_compose','a@x.test','old@friend.example','s','b','SENT',"
        "'2026-11-01T00:00:00+00:00')")
    store.conn.commit()
    assert "old@friend.example" not in presend.make_confirm_info(
        store, recipients="old@friend.example", subject="s", body="b").first_time


def test_agent_first_time_needs_tick_but_human_or_known_does_not(mail):
    store, mid, did = mail
    kw = dict(subject="s", body="b")
    agent_new = presend.make_confirm_info(store, recipients="n@new.example", author="agent:mailreader", **kw)
    agent_known = presend.make_confirm_info(store, recipients="n@new.example", author="agent:mailreader",
                                            participants=["n@new.example"], **kw)
    human_new = presend.make_confirm_info(store, recipients="n@new.example", author=None, **kw)
    assert agent_new.agent == "mailreader" and agent_new.needs_read_tick
    assert not agent_known.needs_read_tick and not human_new.needs_read_tick
    ok = [presend.Check("x", "x", True)]
    assert not presend.send_enabled(agent_new, ok, ack=False, read_tick=False)
    assert not presend.send_enabled(agent_new, ok, ack=True, read_tick=False)
    assert presend.send_enabled(agent_new, ok, ack=False, read_tick=True)
    warn = [presend.Check("w", "w", False, "d")]
    assert not presend.send_enabled(agent_new, warn, ack=False, read_tick=True)
    assert presend.send_enabled(agent_new, warn, ack=True, read_tick=True)
    hard = [presend.Check("h", "h", False, "d", overridable=False)]
    assert not presend.send_enabled(agent_new, hard, ack=True, read_tick=True)


# --- the text sent is the text confirmed --------------------------------------
def test_send_body_hash_matches_confirm(mail, monkeypatch):
    store, mid, did = mail
    calls = []
    monkeypatch.setattr(detail, "_do_send", lambda *a, **k: calls.append(a[3]) or 3)
    draft = store.get_draft(did)
    info = presend.make_confirm_info(store, recipients=draft["recipient"], subject="s", body="Shown text")
    assert info.body_hash == presend.body_digest("Shown text")
    with pytest.raises(PermissionError, match="changed after you confirmed"):
        detail.approve_and_transmit(store, _settings(), draft, "Shown text, swapped", draft["recipient"],
                                    {}, [], info.body_hash)
    assert calls == [] and store.get_draft(did)["state"] == "DRAFT"  # nothing approved either
    detail.approve_and_transmit(store, _settings(), draft, "Shown text", draft["recipient"], {}, [],
                                info.body_hash)
    assert calls == ["Shown text"]


def test_compose_send_body_hash_matches_confirm(tmp_path, monkeypatch):
    from mailforge.db.store import open_store

    calls = []
    monkeypatch.setattr(compose, "_do_send", lambda *a, **k: calls.append(a[5]) or 1)
    with open_store(tmp_path / "c.db") as store:
        did = compose.save_for_send(store, _settings(), None, "me@example.com", "c@new.test", "Hi", "Shown")
        with pytest.raises(PermissionError):
            compose.send_manual(store, _settings(), did, "me@example.com", "c@new.test", "Hi",
                                "Swapped", None, {}, [], presend.body_digest("Shown"))
        assert calls == []
        compose.send_manual(store, _settings(), did, "me@example.com", "c@new.test", "Hi",
                            "Shown", None, {}, [], presend.body_digest("Shown"))
        assert calls == ["Shown"]


# --- guards that must survive the merge ---------------------------------------
def test_existing_send_guards_kept(mail, monkeypatch):
    store, mid, did = mail
    draft = store.get_draft(did)
    body = "Fine."
    # approval record
    with pytest.raises(PermissionError, match="no explicit human-approval record"):
        detail._do_send(store, _settings(), draft, body, None)  # type: ignore[arg-type]
    # config invariants
    with pytest.raises(PermissionError, match="not required"):
        detail._do_send(store, _settings(require_human_approval=False) if False else _FakeNoApproval(),
                        draft, body, _approval(draft))
    with pytest.raises(PermissionError, match="autosend"):
        detail._do_send(store, _FakeAutosend(), draft, body, _approval(draft))
    # recipient binding
    with pytest.raises(PermissionError, match="recipient changed"):
        detail._do_send(store, _settings(), draft, body, _approval(draft, "someone@else.example"))
    # empty body
    with pytest.raises(RuntimeError, match="empty"):
        detail._do_send(store, _settings(), draft, "  ", _approval(draft))
    # quarantine
    store.conn.execute("UPDATE messages SET quarantined=1 WHERE id=?", (mid,))
    store.conn.commit()
    with pytest.raises(PermissionError, match="quarantined"):
        detail._do_send(store, _settings(), draft, body, _approval(draft))
    # the pre-send checks stay hard on the merged editor's path
    ev = presend.evaluate(store, _settings(), recipients=draft["recipient"], subject="s", body=body,
                          source_message_id=mid, draft_state="DRAFT", sender_ok=True)
    by = {c.id: c for c in ev.checks}
    assert by["source_readable"].blocking
    # an agent can never send: the key is gone from the configuration
    from mailforge.config import REMOVED_AGENT_KEYS
    assert "agent_send_enabled" in REMOVED_AGENT_KEYS


class _Sec:
    def __init__(self, approval, autosend):
        self.require_human_approval = approval
        self.autosend_allowed = autosend


class _FakeNoApproval:
    security = _Sec(False, False)


class _FakeAutosend:
    security = _Sec(True, True)


def test_the_only_way_to_transmit_from_the_editor_is_the_confirm():
    """The merged editor's Send... button opens the confirm; the transmit is only
    reachable as the confirm's callback, and the reader holds no send code."""
    tree = ast.parse((SRC / "pages" / "detail.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_approve_and_send")
    calls = [ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert "presend.confirm" in calls
    # approve_and_transmit is only named inside the nested _transmit callback
    outer = [n for n in fn.body if not (isinstance(n, ast.AsyncFunctionDef) and n.name == "_transmit")]
    names = {ast.unparse(x) for stmt in outer for x in ast.walk(stmt) if isinstance(x, ast.Attribute)}
    assert "detail.approve_and_transmit" not in names
    assert not any("approve_and_transmit" in ast.unparse(s) for s in outer)
    reader = (SRC / "pages" / "mail.py").read_text(encoding="utf-8")
    for forbidden in ("_do_send", "send_email", "transmit_and_record", "approve_and_transmit"):
        assert forbidden not in reader
    assert "detail_page.render(" in reader and "embedded=True" in reader
    # and the confirm's Send now is the only button wired to the transmit
    dlg = (SRC / "presend.py").read_text(encoding="utf-8")
    assert dlg.count("run_send(lambda: transmit(soft)") == 1


def test_old_wording_and_em_dash_gone():
    theme = (SRC / "theme.py").read_text(encoding="utf-8")
    assert "human approval: nothing sends without you" in theme
    assert "human approval — nothing sends" not in theme
    for f in ("pages/detail.py", "presend.py"):
        # no em dash in a string the editor or the confirm shows
        tree = ast.parse((SRC / f).read_text(encoding="utf-8"))
        doc_strings = {id(n.body[0].value) for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
                       and n.body and isinstance(n.body[0], ast.Expr)
                       and isinstance(n.body[0].value, ast.Constant)}
        bad = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and "—" in n.value and id(n) not in doc_strings]
        assert bad == [], bad


def test_reply_draft_belongs_to_the_mail_and_is_the_owners(mail):
    store, mid, did = mail
    store.update_draft_state(did, "SENT", expect_states=None)
    msg = store.get_message(mid)
    new = mail_page.start_reply_draft(store, _settings(), msg)
    row = store.get_draft(new)
    assert new != did and row["message_id"] == mid and row["recipient"] == msg["from_addr"]
    assert row["state"] == "DRAFT" and not row["author"] and row["subject"].lower().startswith("re:")
    assert mail_page.start_reply_draft(store, _settings(), msg) == new  # no second draft
    store.conn.execute("UPDATE messages SET quarantined=1 WHERE id=?", (mid,))
    store.update_draft_state(new, "REJECTED", expect_states=None)
    assert mail_page.start_reply_draft(store, _settings(), store.get_message(mid)) is None


def test_simulated_s9a_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_s9a.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp",
         str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout
