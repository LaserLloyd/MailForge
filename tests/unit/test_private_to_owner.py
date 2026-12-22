"""Mail private to the owner: trap addresses planted in a contact-form mail, in the visitor's own
follow-up and around them must not come out of any agent route, digest, search or model request,
in any spelling; and the owner still sees everything."""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
from email.message import EmailMessage
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from _agentkit import USERS, _registry_and_limits, agent, settings  # noqa: F401 (fixture)
from _apikit import api_client, bearer
from fakes.imap_fake import FakeImap, make_self_signed, raw_mail
from mailforge import bridge_cli as bc
from mailforge import privacy
from mailforge.agents.capabilities import Capability
from mailforge.agents.limits import LIMITER
from mailforge.agents.ops import OPS
from mailforge.api import registry
from mailforge.config import AiSettings, PrivateRule
from mailforge.db.store import open_store
from mailforge.mail import imap_listener as L
from mailforge.mail.sync_state import SyncRegistry

# scrub-check: begin-allow  (invented addresses)
VISITOR = "visitor.trap@reader-mail.example"
SECOND = "zweite.falle@anders.example"
FORM = "forms@example.test"
OWNER = USERS["sales"][1]
RULE = PrivateRule(name="Contact form", from_addr=FORM, subject="[Site] Feedback*")

FORMS_OF_IT = {
    "plain": VISITOR,
    "upper": VISITOR.upper(),
    "url": quote(VISITOR, safe=""),
    "entity": VISITOR.replace("@", "&#64;"),
    "all entities": "".join(f"&#{ord(c)};" for c in VISITOR),
    "json escapes": "".join(f"\\u{ord(c):04x}" for c in VISITOR),
    "full width": VISITOR.replace("@", "＠").replace(".", "．"),
    "zero width": VISITOR.replace("@", "​@​"),
    "words": VISITOR.replace("@", " at ").replace(".", " dot "),
    "brackets": VISITOR.replace("@", " [at] ").replace(".", "[dot]"),
    "spaced": " ".join(VISITOR),
    "quoted printable": VISITOR.replace("@", "=40"),
    "base64": base64.b64encode(f"Email: {VISITOR}\n".encode()).decode(),
    "base64url inside": "x" + base64.urlsafe_b64encode(f">>{VISITOR}<<".encode()).decode(),
    "hex": VISITOR.encode().hex(),
    "mailto": f"<a href='mailto:{quote(VISITOR)}'>write</a>",
}


@pytest.mark.parametrize("how", list(FORMS_OF_IT))
def test_the_detector_reads_every_spelling_and_leaves_other_text_alone(how):
    text = f"Some words before {FORMS_OF_IT[how]} and after"
    assert privacy.holds(text, [VISITOR]), how
    assert privacy.mask({"a": [text]}, [VISITOR]) == {"a": [privacy.WITHHELD]}
    assert not privacy.holds("meet me at the dot at noon, someone@else.example", [VISITOR])


def _form_mail(n: int, who: str, *, html_part: str | None = None) -> bytes:
    m = EmailMessage()
    m["From"] = f"Site <{FORM}>"
    m["To"] = f"alias@example.test, {OWNER}"
    m["Reply-To"] = f"A Visitor <{who}>"
    m["Subject"] = f"[Site] Feedback from A. Visitor #{n}"
    m["Message-ID"] = f"<form{n}@example.test>"
    m.set_content(f"Name: A. Visitor\nEmail: {who}\n\nHello, could you please tell me the price? Invoice, "
                  "amount due: $5.00\nSent by the form of example.test, help@example.test")
    if html_part:
        m.add_alternative(html_part, subtype="html")
    m.add_attachment(who.encode(), maintype="text", subtype="plain", filename=f"{who}.txt")
    return bytes(m)


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    return make_self_signed(tmp_path_factory.mktemp("tls"))


@pytest.fixture
def world(cert, tmp_path, monkeypatch):
    """The real listener on a fake server, one agent holding every capability."""
    monkeypatch.setattr(L, "tls_context", lambda: ssl.create_default_context(cafile=str(cert[0])))
    monkeypatch.setattr(privacy, "_known", {})
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    s = settings(private_rules=[RULE])
    s.ai = AiSettings(backend="none")
    with FakeImap({OWNER: "pw"}, certfile=cert[0], keyfile=cert[1]) as imap, open_store(data / "p.db") as store:
        acct = s.imap_accounts[0]
        acct.host, acct.port = "127.0.0.1", imap.port
        seen: list[int] = []
        lst = L.IMAPListener(acct, store, seen.append, sync=SyncRegistry(), settings=s)

        def collect(*raw: bytes) -> None:
            for r in raw:
                imap.add_message("INBOX", r)
            with L.open_mailbox("127.0.0.1", imap.port) as mb:
                mb.login(OWNER, "pw")
                mb.folder.set("INBOX")
                lst._checked_ingest(mb, "INBOX", initial=store.mailbox_cursor(lst._account_id, "INBOX") is None)

        for name in ("support", "shop"):
            site, user = USERS[name]
            store.upsert_account(name, "imap", "imap.example", 993, user, site)
        key = agent(store, "bot", {m: [c.value for c in Capability] for m in USERS})
        yield SimpleNamespace(store=store, s=s, key=key, collect=collect, imap=imap)


def _row(store, subject_like):
    return store.conn.execute("SELECT * FROM messages WHERE subject LIKE ?", (subject_like,)).fetchone()


def _plant(w):
    w.collect(
        _form_mail(1, VISITOR, html_part=f"<p>Email: {FORMS_OF_IT['all entities']}</p>"),
        _form_mail(2, SECOND),
        raw_mail(subject="Re: your answer", sender=f"A Visitor <{VISITOR}>", to=OWNER,
                 body="Thanks! Could you call me?", msgid="<follow@example.test>"),
        raw_mail(subject="Fwd: a question", sender="Colleague <col@example.test>", to=OWNER,
                 body=f"See what {FORMS_OF_IT['words']} wrote.", msgid="<fwd@example.test>"),
        raw_mail(subject="Lunch", sender="Sam <sam@friend.example>", to=OWNER,
                 body="Hi,\n\nCould you come on Friday?\n\nSam", msgid="<lunch@example.test>"),
    )
    st = w.store
    # The most open case: screening has cleared every mail for agents and models.
    st.conn.execute("UPDATE messages SET screening_status='CONTENT', quarantined=0")
    form = int(_row(st, "[Site] Feedback%#1")["id"])
    # what is around them: a reply the owner began, a sent mail, an agent's old note, a trashed one
    st.create_draft(message_id=form, thread_id="x", recipient=VISITOR, subject="Re: feedback",
                    body=f"> {VISITOR} wrote", state="PENDING", sender_addr=OWNER)
    st.create_manual_draft(OWNER, VISITOR, "Hello again", "text", site_id="main")
    rid = st.begin_send_record(OWNER, VISITOR, "Re: feedback", f"Hello {VISITOR}", site_id="main")
    st.finish_send_record(rid, "SENT")
    st.add_agent_note("main", "old-seat", f"Visitor {VISITOR}", f"wrote from {FORMS_OF_IT['base64']}", kind="request")
    st.upsert_classification(form, category="RESPOND", priority=5, rationale=f"asks, {VISITOR}", injection_risk=0,
                             model_used="t")
    second = int(_row(st, "[Site] Feedback%#2")["id"])
    st.set_messages_trashed([second], True)
    return form, rid


def _leaks(text: str) -> bool:
    return privacy.holds(text, [VISITOR, SECOND]) or "A. Visitor" in text or "tell me the price" in text


# ------------------------------------------------------------------ what is stored
def test_the_mail_is_private_from_its_first_moment_and_the_owner_keeps_all_of_it(world):
    form, _rid = _plant(world)
    st = world.store
    row = st.get_message(form)
    assert row["owner_private"] == 1 and row["private_rule"] == "Contact form"
    assert VISITOR in row["sanitized_text"] and row["from_addr"] == FORM  # the owner's copy is whole
    assert privacy.people(st) == {VISITOR, SECOND}  # not the form, not the owner, not his aliases
    assert _row(st, "Re: your answer")["owner_private"] == 1  # the visitor's own mail
    assert _row(st, "Fwd: a question")["owner_private"] == 1  # somebody quoting the visitor
    assert _row(st, "Lunch")["owner_private"] == 0
    assert "reply_to_domain" not in (row["header_meta"] or "")


def test_a_failing_check_keeps_the_mail_private(world, monkeypatch):
    monkeypatch.setattr(privacy, "decide", lambda *a, **k: 1 / 0)
    world.collect(raw_mail(subject="Lunch", sender="Sam <sam@friend.example>", to=OWNER, body="Hi",
                           msgid="<lunch@example.test>"))
    assert _row(world.store, "Lunch")["owner_private"] == 1


# ------------------------------------------------------------------ every agent route
def test_no_api_route_gives_the_visitor_away(world):
    form, rid = _plant(world)
    st = world.store
    client = api_client(st, world.s)
    messages = [int(r["id"]) for r in st.conn.execute("SELECT id FROM messages")]
    drafts = [int(r["id"]) for r in st.conn.execute("SELECT id FROM drafts")]
    atts = [int(r["id"]) for r in st.conn.execute("SELECT id FROM attachments")]
    assert atts and len(drafts) == 2
    words = [VISITOR, "visitor.trap", "reader-mail", "from:reader-mail.example", '"A. Visitor"', "price", "feedback",
             "subject:Feedback", "to:reader-mail", "Lunch"]
    bodies: list[tuple[str, str]] = []

    def go(method: str, path: str, **kw) -> None:
        for mailbox in ({"mailbox": "sales"}, {}):
            params = {**kw.get("params", {}), **mailbox}
            LIMITER.reset()  # an answer of "too many requests" would prove nothing
            r = client.request(method, path, params=params, headers=bearer(world.key),
                               **({"json": kw["json"]} if "json" in kw else {}))
            assert r.status_code < 500 and r.status_code != 429, (method, path, r.text)
            text = r.text
            for asked_for in params.values():  # an answer may repeat the question it was asked
                text = text.replace(json.dumps(asked_for)[1:-1], "")
            bodies.append((f"{method} {path} {params}", text + json.dumps(dict(r.headers))))

    LIMITER.reset()
    listed = client.get("/api/v1/messages", params={"mailbox": "sales", "view": "inbox"},
                        headers=bearer(world.key)).json()["data"]["messages"]
    asked = set()
    reads = [r for r in registry.ROUTES if r.method == "GET"]
    writes = [r for r in registry.ROUTES if r.method != "GET"]
    for spec in reads + writes + reads:  # reads first: a write may take mail out of the lists
        if spec.method == "DELETE" or spec.op in {"undo", "guidance-refresh"}:
            continue
        asked.add(spec.op)
        targets = [spec.path]
        for name, _k in spec.path_params:
            pool = {"message": messages, "draft": drafts}.get(spec.target, [rid])
            if spec.op == "attachment" and name == "n":
                pool = atts
            targets = [t.replace("{%s}" % name, str(i)) for t in targets for i in pool]
        extra = [{}]
        names = {q[0] for q in spec.query}
        if "view" in names:
            extra += [{"view": v} for v in bc._LIST_VIEWS]
            extra += [{"query": w} for w in words]
        if "q" in names:
            extra = [{"q": w} for w in words]
        if "kind" in names and spec.op == "outbox":
            extra = [{"kind": "staged"}, {"kind": "sent"}]
        if "year" in names:
            extra = [{"year": 2026}, {"year": 2027}]
        for t in targets:
            for params in extra:
                kw = {"params": {k: v for k, v in params.items()}}
                if spec.method != "GET":
                    kw["json"] = {"body": "ok", "subject": "ok", "title": "t", "seen": True, "state": "later",
                                  "add": ["receipt"], "label": "POTENTIAL_ISSUE"}
                    kw["json"] = {k: v for k, v in kw["json"].items() if k in {b[0] for b in spec.body}}
                go(spec.method, t, **kw)
    assert {"list", "get", "search", "daily-brief", "weekly-summary", "outbox", "sent", "drafts", "draft",
            "attachments", "attachment", "trash-queue", "notes", "export-taxes", "activity"} <= asked
    leaked = [where for where, text in bodies if _leaks(text)]
    assert not leaked, leaked[:8]
    # not because everything is refused: the ordinary mail is there, and the private one is listed as such
    assert any(m["subject"] == "Lunch" for m in listed)
    mine = next(m for m in listed if m["id"] == form)
    assert mine["private"] is True and mine["private_rule"] == "Contact form" and mine["needs"]
    assert not (mine["from_addr"] or mine["from_name"] or mine["to_addrs"])


def test_a_search_cannot_even_tell_that_the_visitor_wrote(world):
    _plant(world)
    client = api_client(world.store, world.s)
    for path, name in (("/api/v1/search", "q"), ("/api/v1/messages", "query")):
        for word in (VISITOR, "visitor.trap", "Feedback"):
            got = client.get(path, params={"mailbox": "sales", name: word}, headers=bearer(world.key)).json()
            assert got["data"]["messages"] == [], (path, word)


def test_agents_may_sort_the_mail_but_not_read_answer_or_download_it(world):
    form, _rid = _plant(world)
    client = api_client(world.store, world.s)
    h = bearer(world.key)
    att = world.store.list_attachments(form)[0]["id"]
    for method, path in (("GET", f"/messages/{form}/attachments"), ("GET", f"/messages/{form}/attachments/{att}"),
                         ("POST", f"/messages/{form}/reply-draft"), ("POST", f"/messages/{form}/draft-proposal")):
        r = client.request(method, "/api/v1" + path, headers=h, **({"json": {}} if method == "POST" else {}))
        assert r.status_code == 403 and r.json()["error"]["code"] == "private_to_owner", (path, r.text)
    r = client.post(f"/api/v1/messages/{form}/state", json={"state": "done"}, headers=h)
    assert r.status_code == 200 and world.store.get_message(form)["triage_state"] == "done"


def test_the_digest_counts_the_messages_and_names_nobody(world):
    _plant(world)
    client = api_client(world.store, world.s)
    brief = client.get("/api/v1/brief/daily", params={"site": "main"}, headers=bearer(world.key)).json()["data"]
    assert brief["private"]["Contact form"] == {"new": 1, "open": 1}  # the other one is in Trash
    assert not _leaks(json.dumps(brief, ensure_ascii=False))


def test_every_message_op_has_been_judged():
    """A new op is refused on private mail until somebody decides otherwise."""
    reading = {n for n, o in OPS.items() if o.message_ids and not o.write}
    assert reading & privacy.AGENT_OPS == {"get"}


# ------------------------------------------------------------------ models
def test_no_model_candidate_pass_or_request_carries_the_visitor(world):
    from mailforge.triage import model_tagger
    from mailforge.translate import may_translate

    form, _rid = _plant(world)
    st = world.store
    private = {int(r["id"]) for r in st.conn.execute("SELECT id FROM messages WHERE owner_private=1")}
    st.conn.execute("UPDATE messages SET needs='fyi', needs_source='rule', needs_conf=0.1")
    for i in private:
        st.conn.execute("INSERT OR IGNORE INTO tag_queue(message_id,updated_at) VALUES(?,'x')", (i,))
    picked = {int(r["id"]) for r in (*st.needs_candidates(50), *st.summary_candidates(50))}
    picked |= {int(r["id"]) for r in model_tagger.candidates(st, 50)} | set(st.unprocessed_message_ids())
    picked |= {int(r["id"]) for r in st.translation_candidates(statuses=["CONTENT", "UNSCREENED"], since_iso="2000-01-01")}
    assert not picked & private and picked  # the ordinary mail is still offered
    assert not st.message_needs_processing(form)
    assert not may_translate(st.get_message(form), world.s, on_request=True)


def test_the_agent_graph_and_a_revision_never_reach_a_model(world):
    from mailforge.agent.graph import AgentGraph
    from mailforge.agent.revisions import revise_draft

    form, _rid = _plant(world)

    class Trap:
        ai_disabled = False

        def __getattr__(self, name):
            raise AssertionError(f"a model was asked ({name})")

    assert asyncio.run(AgentGraph(world.store, world.s, Trap()).process_message(form)) is None
    did = world.store.latest_draft_for_message(form)["id"]
    with pytest.raises(ValueError, match="private to the owner"):
        asyncio.run(revise_draft(world.store, world.s, Trap(), did, "shorter", site_id="main"))


@pytest.mark.parametrize("how", ["plain", "words", "base64", "entity"])
def test_the_last_net_stops_a_request_nobody_thought_of(world, how):
    """Even code that forgets every check cannot post the address to a model server."""
    from _fakeai import FakeAI
    from mailforge.ai._http import HttpBackend
    from mailforge.llm.bridge import LMStudioBridge

    _plant(world)
    text = f"Please answer {FORMS_OF_IT[how]} politely."
    with FakeAI() as ai:
        world.s.ai = AiSettings(backend="local")
        world.s.ai.local.base_url = ai.url + "/v1"
        world.s.llm.lm_studio_host = ai.url.removeprefix("http://")
        bridge = LMStudioBridge.from_settings(world.s)
        bridge.ai_disabled = False
        assert asyncio.run(bridge.chat([{"role": "user", "content": text}])) == ""
        assert asyncio.run(bridge.embed([text])) == []
        backend = HttpBackend.__new__(HttpBackend)
        backend.timeout = 5
        with pytest.raises(privacy.OutgoingBlocked):
            asyncio.run(backend._post_json(ai.url + "/v1/chat/completions", {"messages": [{"content": text}]}, {}))
        assert not [r for r in ai.requests if "messages" in str(r) or "input" in str(r)]


# ------------------------------------------------------------------ rules
def test_a_new_rule_marks_stored_mail_and_the_people_in_it(world):
    world.s.private_rules = []
    _plant(world)
    st = world.store
    assert st.conn.execute("SELECT COUNT(*) FROM messages WHERE owner_private=1").fetchone()[0] == 0
    world.s.private_rules = [RULE]
    privacy.apply_rules(st, world.s)
    assert {r["subject"] for r in st.conn.execute("SELECT subject FROM messages WHERE owner_private=0")} == {"Lunch"}
    assert privacy.apply_rules(st, world.s) == 0
    assert VISITOR in privacy.people(st) and SECOND in privacy.people(st)
    assert _row(st, "Re: your answer")["owner_private"] == 1 and _row(st, "Lunch")["owner_private"] == 0


def test_rule_conditions():
    m = lambda rule, **k: privacy.rule_matches(rule, **{  # noqa: E731
        "mailbox": "sales", "from_addr": FORM, "subject": "[Site] Feedback #1", "headers": {}, **k})
    assert m(RULE) and m(RULE, subject="[SITE]  feedback x") and not m(RULE, from_addr="other@example.test")
    assert not m(RULE, subject="Feedback") and not m(RULE.model_copy(update={"enabled": False}))
    assert not m(RULE.model_copy(update={"mailbox": "shop"}))
    head = PrivateRule(name="H", from_addr="*@example.test", header="X-Form-Id: contact*")
    assert m(head, headers={"x-form-id": ("contact-main",)}) and not m(head, headers={"x-form-id": ("other",)})
    assert m(head, headers=None)  # stored mail has no headers left: in doubt, private
    for bad in ({}, {"from_addr": "*"}, {"header": "X-Form-Id"}):
        with pytest.raises(ValueError):
            PrivateRule(name="x", **bad)
# scrub-check: end-allow


