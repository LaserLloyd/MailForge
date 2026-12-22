"""Mail private to the owner: trap addresses planted in a contact-form mail, in the visitor's own
follow-up and around them must not come out of any agent route, digest, search or model request,
in any spelling; and the owner still sees everything."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import ssl
import unicodedata
from email.message import EmailMessage
from types import SimpleNamespace
from urllib.parse import quote, unquote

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
    "japanese": f"返信は{VISITOR}までお願いします",
    "japanese after": f"宛先：{VISITOR}です",
    "curly quotes": f"\u201c{VISITOR}\u201d",
    "guillemets": f"\u00ab{VISITOR}\u00bb",
    "dashes": f"\u2014{VISITOR}\u2014",
    "arrow": f"\u2192{VISITOR}",
    "emoji": f"\U0001f4e7{VISITOR}",
    "glued sentence": f"{VISITOR}.Thanks",
    "plus tag": VISITOR.replace("@", "+form@"),
    "wrapped base64": base64.encodebytes(f"{'x' * 60} Email: {VISITOR} {'y' * 60}".encode()).decode(),
    "utf-16 base64": base64.b64encode(f"Email: {VISITOR}".encode("utf-16")).decode(),
    "binary file": base64.b64encode(bytes(range(32)) * 20 + VISITOR.encode() + b"\x00\x01").decode(),
    "bracketed base64": base64.b64encode(f"{VISITOR.replace('@', '（at）')} まで".encode()).decode(),
    "mailto": f"<a href='mailto:{quote(VISITOR)}'>write</a>",
}


@pytest.mark.parametrize("how", list(FORMS_OF_IT))
def test_the_detector_reads_every_spelling_and_leaves_other_text_alone(how):
    text = f"Some words before {FORMS_OF_IT[how]} and after"
    assert privacy.holds(text, [VISITOR]), how
    assert privacy.mask({"a": [text]}, [VISITOR]) == {"a": [privacy.WITHHELD]}
    assert not privacy.holds("meet me at the dot at noon, someone@else.example", [VISITOR])
    for other in (f"my{VISITOR}", VISITOR.replace("reader", "x-reader"), "trap@reader-mail.example"):
        assert not privacy.holds(other, [VISITOR]), other  # another person's address


REAL = "visitor.trap@example.com"


@pytest.mark.parametrize("tail", [".It is urgent", ".My number is 5", ".so", "Phone: 1", "-Tokyo", "--Tel 5", ".", ",", "まで"])
def test_a_real_domain_with_a_sentence_stuck_to_it(world, tail):
    """Many words are real domain endings (.it, .my, .so): the text after an address must hide nothing."""
    assert privacy.holds(f"Please answer {REAL}{tail}", [REAL], wide=True)
    world.collect(raw_mail(subject="[Site] Feedback 9", sender=f"Site <{FORM}>", to=OWNER,
                           body=f"Hello\nEmail: {REAL}{tail if tail[0] in '.,-' else ' ' + tail}", msgid="<f9@example.test>"),
                  raw_mail(subject="Later", sender=f"V <{REAL}>", to=OWNER, body="Hi", msgid="<l@example.test>"))
    assert _row(world.store, "Later")["owner_private"] == 1


@pytest.mark.parametrize("front", ["+", "1.", "Contact.", "Mail us.", "{{name}}", "$", "%", "^", "}", "me+"])
def test_nothing_stuck_to_the_front_gets_past_the_two_nets(front):
    text = f"x {front}{REAL} y"
    assert privacy.mask(text, [REAL]) == privacy.WITHHELD, front
    assert not privacy.holds(f"x{REAL}", [REAL], wide=True)  # another person: xvisitor.trap@


@pytest.mark.parametrize("text", ["visitor.trap @ example . com", "visitor.trap\u3010at\u3011example.com",
                                  "visitor.trap\u3010@\u3011example\u3010dot\u3011com", "visitor.trap\uff08at\uff09example.com",
                                  "visitor.trap@example. com"])
def test_written_out_spellings_of_japanese_and_careful_people(text):
    assert privacy.holds(f"please write to {text} soon", [REAL])


@pytest.mark.parametrize("data", [
    ("a,b\n" * 40_000 + "visitor.trap at example.com\n").encode(),
    b"\x1b$B$3\x1b(Bvisitor.trap@example.com\x1b$B$^\x1b(B",
    b"x " * 150 + "visitor.trap@example.com".encode("utf-16-le"),
    ("a,b\n" * 40_000 + "visitor.trap=40example.com\n").encode(),
    ("a,b\n" * 40_000 + "visitor.trap@\n example.com\n").encode(),
    b"%PDF" + bytes(4_100_000),  # too large to vouch for
    "宛先 visitor.trap＠example.com まで".encode(), "宛先 visitor.trap＠example.com まで".encode("cp932"),
    "宛先 visitor.trap【at】example.com まで".encode(), "write visitor.trap at example.com now".encode("utf-16"),
    b"write visitor.trap@example.comPhone 1", "宛先は visitor.trap＠example.com までお願いします".encode("utf-16"),
    "宛先は visitor.trap＠example.com まで".encode("euc_jp"), "宛先は visitor.trap＠example.com まで".encode("iso2022_jp"), b"\x89PNG\x00\x01\x02" * 90 + b" visitor.trap@example.com ",
], ids=["large csv", "iso-2022-jp", "late utf-16", "large qp", "large folded", "huge",
        "full width", "full width sjis", "brackets", "small utf-16", "glued", "japanese utf-16", "euc-jp", "iso-2022-jp wide", "in a picture"])
def test_a_file_is_handed_out_only_after_it_was_read(data):
    assert privacy.file_holds(data, [REAL])


def test_an_ordinary_file_is_handed_out():
    import os

    import time

    t = time.thread_time()
    for data in (os.urandom(3_900_000), b"a,b\n" * 50_000, b"%PDF-1.4 " + os.urandom(3_000)):
        assert not privacy.file_holds(data, [REAL])
    assert time.thread_time() - t < 10


def test_the_beginning_of_an_owners_address_typed_into_a_form_hides_nothing(world):
    short = OWNER[:-2]  # "sales@example.te" for "sales@example.test"
    world.collect(raw_mail(subject="Before", sender="Sam <sam@friend.example>", to=OWNER, body="Hi", msgid="<b@example.test>"),
                  _form_mail(1, short),
                  raw_mail(subject="After", sender="Sam <sam@friend.example>", to=OWNER, body="Hi", msgid="<a@example.test>"))
    assert short not in privacy.people(world.store)
    assert [_row(world.store, s)["owner_private"] for s in ("Before", "After")] == [0, 0]
    privacy.remember(world.store, {short}, "as if it had been learned")
    assert privacy.mask(f"To: {OWNER}", privacy.people(world.store)) == f"To: {OWNER}"


def test_people_merely_named_in_the_message_are_left_alone_and_a_mistake_can_be_undone(world):
    boss = "boss@client.example"
    text = f"Name: V\nEmail: {VISITOR}\n\nPlease ask {boss} or anna@bank.example."
    world.collect(raw_mail(subject="Contract", sender=f"B <{boss}>", to=OWNER, body="x", msgid="<k@c.example>"),
                  raw_mail(subject="[Site] Feedback 1", sender=f"Site <{FORM}>", to=OWNER, body=text, msgid="<f1@example.test>"),
                  raw_mail(subject="Offer", sender=f"B <{boss}>", to=OWNER, body="x", msgid="<o@c.example>"))
    st = world.store
    assert privacy.people(st) == {VISITOR}
    assert [_row(st, s)["owner_private"] for s in ("Contract", "Offer")] == [0, 0]
    # typed into the email field itself: hidden, until the owner says otherwise
    world.collect(raw_mail(subject="[Site] Feedback 2", sender=f"Site <{FORM}>", to=OWNER, body=f"Email: {boss}",
                           msgid="<f2@example.test>"))
    assert [_row(st, s)["owner_private"] for s in ("Contract", "Offer")] == [1, 1]
    assert privacy.forget_person(st, boss.upper()) == 2
    assert [_row(st, s)["owner_private"] for s in ("Contract", "Offer", "[Site] Feedback 2")] == [0, 0, 1]
    with pytest.raises(ValueError):
        privacy.forget_person(st, boss)


def test_an_owner_whose_name_ends_like_a_visitors_is_never_withheld(monkeypatch):
    monkeypatch.setattr(privacy, "_owner", {"sam.trap@example.com"})
    assert privacy.mask("to sam.trap@example.com", ["trap@example.com"]) == "to sam.trap@example.com"
    assert privacy.mask("to jo.trap@example.com", ["trap@example.com"]) == privacy.WITHHELD


def test_a_private_person_joining_a_public_thread_does_not_hide_it(world):
    ref = [("References", "<list1@list.example>")]
    world.collect(raw_mail(subject="List start", sender="A <a@list.example>", to=OWNER, body="x", msgid="<list1@list.example>"),
                  _form_mail(1, VISITOR),
                  raw_mail(subject="Joined", sender=f"V <{VISITOR}>", to=OWNER, body="x", msgid="<j@x.example>", extra_headers=ref),
                  raw_mail(subject="List goes on", sender="B <b@list.example>", to=OWNER, body="x", msgid="<g@x.example>",
                           extra_headers=ref))
    assert [_row(world.store, s)["owner_private"] for s in ("List start", "Joined", "List goes on")] == [0, 1, 0]


def test_wrapped_base64_is_read_to_its_last_letter():
    for n in range(40, 100):
        text = base64.encodebytes((" " + "x " * n + REAL).encode()).decode()
        assert privacy.holds(text, [REAL]), n


def test_marking_does_not_take_a_neighbours_address(world):
    assert not privacy.holds("info@shop.com", ["info@shop.co"]) and privacy.holds("info@shop.com", ["info@shop.co"], wide=True)


@pytest.mark.parametrize("words", ["{v}.It is done", "Contact.{v}", "{v}Phone"])
def test_an_old_note_with_text_stuck_to_the_address_is_withheld(world, words):
    st = world.store
    st.add_agent_note("main", "bot", words.format(v=REAL), "x", kind="observation")
    world.collect(_form_mail(1, REAL))
    got = api_client(st, world.s).get("/api/v1/notes", params={"mailbox": "sales"}, headers=bearer(world.key))
    assert got.status_code == 200 and "visitor.trap" not in got.text


def test_a_form_full_of_addresses_is_quick_and_still_finds_the_visitor(world):
    import time

    st = world.store
    acc = st.upsert_account("sales", "imap", "127.0.0.1", 993, OWNER, "main")
    for i in range(300):
        st.insert_message(account_id=acc, folder="Old", uid=i + 1, message_id=f"<o{i}@x>", thread_id=f"o{i}",
                          from_addr=f"p{i}@list.example", from_name="", to_addrs=OWNER, cc_addrs="", subject="s",
                          received_at="2026-12-01T00:00:00+00:00", raw_html=None, has_attachments=0, link_count=0,
                          sanitized_text="".join(f"user{k}@list.example some text here\n" for k in range(300)))
    flood = "\n".join(f"user{k}@list.example" for k in range(1000))
    t = time.thread_time()
    world.collect(raw_mail(subject="[Site] Feedback 9", sender=f"Site <{FORM}>", to=OWNER,
                           body=f"{flood}\nEmail: {REAL}\n{flood}", msgid="<f9@example.test>"))
    assert time.thread_time() - t < 20
    known = privacy.people(st)
    assert REAL in known and len(known) <= 2 * privacy._LEARN


def test_an_international_domain_with_text_after_it():
    assert privacy.holds("宛先 v@b\u00fccher.deまで", ["v@b\u00fccher.de"])
    assert privacy.holds("v+x@example.comPhone", ["v@example.com"]) and not privacy.holds("dv@example.comPhone", ["v@example.com"])


def test_an_owner_on_a_three_label_domain_stays_himself():
    for own in ("me@firm.co.jp", "me@mail.firm.co.uk"):
        found = privacy.addresses_in(f"Sent to {own}. Email: v@reader.co.jp, thanks")
        kept = privacy._strangers(found, {own}, {own.split("@")[1]})
        assert {own, "v@reader.co.jp"} <= found and "v@reader.co.jp" in kept
        assert not [a for a in kept if a.startswith("me@")]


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


def _plant(w, *, note=True):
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
    if note:
        st.add_agent_note("main", "old-seat", f"Visitor {VISITOR}", f"wrote from {FORMS_OF_IT['base64']}", kind="request")
    st.upsert_classification(form, category="RESPOND", priority=5, rationale=f"asks, {VISITOR}", injection_risk=0,
                             model_used="t")
    second = int(_row(st, "[Site] Feedback%#2")["id"])
    st.set_messages_trashed([second], True)
    return form, rid


def _leaks(text: str) -> bool:
    """Deliberately NOT the product's own detector: plain searches for the traps' unusual words."""
    marks = ("visitor.trap", "reader-mail", "zweite.falle", "anders.example", "a. visitor", "tell me the price",
             "visitor dot trap", "visitor [dot] trap", "visitor[dot]trap", VISITOR.encode().hex())
    seen = [text, unquote(text), html.unescape(text), text.encode().decode("unicode_escape", "ignore"),
            unicodedata.normalize("NFKC", text).replace("\u200b", "")]
    for run in re.findall(r"[A-Za-z0-9+/]{16,}", text):
        for k in range(4):
            part = run[k:][: len(run[k:]) // 4 * 4]
            seen.append(base64.b64decode(part).decode("latin-1").replace("\x00", ""))
    return any(m in t.lower() for t in seen for m in marks)


# ------------------------------------------------------------------ what is stored
def test_the_mail_is_private_from_its_first_moment_and_the_owner_keeps_all_of_it(world):
    form, _rid = _plant(world)
    st = world.store
    row = st.get_message(form)
    assert row["owner_private"] == 1 and row["private_rule"] == "Contact form"
    assert VISITOR in row["sanitized_text"] and row["from_addr"] == FORM  # the owner's copy is whole
    known = privacy.people(st)
    assert {VISITOR, SECOND} <= known
    # besides those two only their glued variants: not the form, not the owner, not his aliases
    assert all(a.startswith((VISITOR, SECOND)) for a in known), known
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
@pytest.mark.parametrize("net", [True, False], ids=["as shipped", "without the last net"])
def test_no_api_route_gives_the_visitor_away(world, monkeypatch, net):
    """Twice: once as shipped, once with the final mask switched off, so that every route has to
    hold by its own check (then without the old free-text note, which only the net can catch)."""
    if not net:
        monkeypatch.setattr(privacy, "mask", lambda value, _known: value)
    form, rid = _plant(world, note=net)
    st = world.store
    client = api_client(st, world.s)
    messages = [int(r["id"]) for r in st.conn.execute("SELECT id FROM messages")]
    drafts = [int(r["id"]) for r in st.conn.execute("SELECT id FROM drafts")]
    atts = [int(r["id"]) for r in st.conn.execute("SELECT id FROM attachments")]
    assert atts and len(drafts) == 2
    words = [VISITOR, "visitor.trap", "reader-mail", "from:reader-mail.example", '"A. Visitor"', "price", "feedback",
             "subject:Feedback", "to:reader-mail", "Lunch"]
    bodies: list[tuple[str, str]] = []
    codes: dict[str, set[int]] = {}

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
            codes.setdefault(spec.op, set()).add(r.status_code)
            bodies.append((f"{method} {path} {params}", text + json.dumps(dict(r.headers))))

    LIMITER.reset()
    listed = client.get("/api/v1/messages", params={"mailbox": "sales", "view": "inbox"},
                        headers=bearer(world.key)).json()["data"]["messages"]
    asked = set()
    reads = [r for r in registry.ROUTES if r.method == "GET"]
    writes = [r for r in registry.ROUTES if r.method != "GET"]
    for spec in reads + writes + reads:  # reads first: a write may take mail out of the lists
        if spec.op == "guidance-refresh":  # rebuilds a handbook from the website; no mail in it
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
    # a route that only ever refuses proves nothing: the readers did answer
    for op in ("list", "get", "search", "daily-brief", "weekly-summary", "outbox", "drafts", "trash-queue", "notes",
               "status", "activity", "export-taxes", "attachments"):
        assert 200 in codes[op], (op, codes[op])
    leaked = [where for where, text in bodies if _leaks(text)]
    assert not leaked, leaked[:8]
    # not because everything is refused: the ordinary mail is there, and the private one is listed as such
    assert any(m["subject"] == "Lunch" for m in listed)
    mine = next(m for m in listed if m["id"] == form)
    assert mine["private"] is True and mine["private_rule"] == "Contact form" and mine["needs"]
    assert not (mine["from_addr"] or mine["from_name"] or mine["to_addrs"])


def test_a_guess_is_neither_confirmed_nor_denied(world):
    """The same questions about a right and a wrong address must read alike."""
    _plant(world)
    client, h = api_client(world.store, world.s), bearer(world.key)
    lunch = int(_row(world.store, "Lunch")["id"])

    def ask(addr: str) -> list:
        LIMITER.reset()
        out = [client.get("/api/v1/search", params={"mailbox": "sales", "q": addr}, headers=h),
               client.get("/api/v1/search", params={"mailbox": "sales", "q": f"from:{addr}"}, headers=h),
               client.get("/api/v1/messages", params={"mailbox": "sales", "query": addr}, headers=h),
               client.get("/api/v1/style", params={"mailbox": "sales", "recipient": addr}, headers=h),
               client.post("/api/v1/drafts", params={"mailbox": "sales"}, headers=h,
                           json={"to": addr, "subject": "Hello", "body": "Dear you, hello."}),
               client.post("/api/v1/notes", params={"mailbox": "sales"}, headers=h,
                           json={"title": addr, "body": "x", "kind": "request"}),
               client.post(f"/api/v1/messages/{lunch}/tags", headers=h, json={"add": [addr]})]
        assert out[4].status_code == 200, out[4].text
        did = out[4].json()["data"]["draft_id"]
        out += [client.get(f"/api/v1/drafts/{did}", headers=h),
                client.patch(f"/api/v1/drafts/{did}", headers=h, json={"body": "Dear you, again."}),
                client.get("/api/v1/drafts", params={"mailbox": "sales"}, headers=h),
                client.get("/api/v1/notes", params={"mailbox": "sales"}, headers=h),
                client.get("/api/v1/status", params={"mailbox": "sales"}, headers=h),
                client.get("/api/v1/brief/daily", params={"mailbox": "sales"}, headers=h),
                client.delete(f"/api/v1/drafts/{did}", headers=h)]
        return [(r.status_code, re.sub(r'"[a-z_]*(?:id|at|sha256|path)": ?(?:"[^"]*"|\d+)|\d+', "", r.text.replace(addr, "X")))
                for r in out]

    guess = "nobody.known@reader-mail-two.example"
    right, wrong = ask(VISITOR), ask(guess)
    assert len(right) == len(wrong) == 14
    for n, (a, b) in enumerate(zip(right, wrong)):
        if n in (9, 10, 11, 12):  # lists: the second round shows what the first one wrote as well
            assert a[0] == b[0] == 200 and "X" in a[1] and "X" in b[1], n
            continue
        assert a == b, n


def test_what_an_agent_wrote_before_the_person_was_private_is_withheld(world):
    st = world.store
    st.add_agent_note("main", "bot", f"Wrote {VISITOR}", "x", kind="observation")
    _plant(world, note=False)
    got = api_client(st, world.s).get("/api/v1/notes", params={"mailbox": "sales"}, headers=bearer(world.key))
    assert got.status_code == 200 and not _leaks(got.text) and privacy.WITHHELD in got.text


def test_a_busy_database_loses_neither_the_person_nor_the_sweep(world, monkeypatch):
    import sqlite3

    world.collect(raw_mail(subject="Earlier", sender=f"V <{VISITOR}>", to=OWNER, body="Hi", msgid="<e@example.test>"))
    real, calls = privacy.mark, []

    def busy(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        real(*a, **k)

    monkeypatch.setattr(privacy, "mark", busy)
    with pytest.raises(sqlite3.OperationalError):
        privacy.remember(world.store, {VISITOR}, "t")
    assert not privacy.people(world.store)
    privacy.remember(world.store, {VISITOR}, "t")
    assert _row(world.store, "Earlier")["owner_private"] == 1


def test_a_person_added_by_another_listener_meanwhile_is_noticed(world, monkeypatch):
    real = privacy.decide

    def slow(*a, **k):
        out = real(*a, **k)
        privacy.remember(world.store, {VISITOR}, "the other mailbox")
        return out

    monkeypatch.setattr(privacy, "decide", slow)
    world.collect(raw_mail(subject="Race", sender=f"V <{VISITOR}>", to=OWNER, body="Hi", msgid="<e@example.test>"))
    assert _row(world.store, "Race")["owner_private"] == 1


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


def test_every_request_to_a_model_goes_through_the_net():
    """Any function that posts to a model server calls check_outgoing first."""
    import ast
    from pathlib import Path

    src = Path(privacy.__file__).parent
    posts = 0
    for path in src.rglob("*.py"):
        if "static" in path.parts or path.name == "app.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in (n for n in tree.body for n in ast.walk(n) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            posting = [c for c in calls if isinstance(c.func, ast.Attribute) and (
                c.func.attr == "post" or (c.func.attr == "stream" and c.args and getattr(c.args[0], "value", "") == "POST"))]
            if not posting or fn.name == "_request_batch":  # nested in embed(), which checks
                continue
            posts += 1
            assert any(getattr(c.func, "id", "") == "check_outgoing" for c in calls), f"{path.name}:{fn.name}"
    assert posts >= 4


# ------------------------------------------------------------------ awkward mail
@pytest.mark.parametrize("line", [
    "Email={v}", "*{v}*", "_{v}_", "https://site.example/r?email={v}&x=1", "{v}.Thanks", "{v}--", "<b>Email</b>:{v}",
    '"visitor.trap"@reader-mail.example', "visitor.trap+form@reader-mail.example",
])
def test_the_visitor_is_learned_from_untidy_text_without_a_reply_to(world, line):
    world.collect(raw_mail(subject="[Site] Feedback 9", sender=f"Site <{FORM}>", to=OWNER,
                           body="Hello\n" + line.format(v=VISITOR), msgid="<f9@example.test>"),
                  raw_mail(subject="Later", sender=f"V <{VISITOR}>", to=OWNER, body="Hi again", msgid="<l@example.test>"))
    assert _row(world.store, "Later")["owner_private"] == 1


@pytest.mark.parametrize("extra", [[], [("Reply-To", "noreply@formservice.example")]], ids=["no reply-to", "robot reply-to"])
@pytest.mark.parametrize("layout", [
    "Your email: {v}", "Email:\n{v}", "E-Mail\n{v}", "From: A Visitor <{v}>", "お客様のメールアドレス：{v}",
    "A Visitor ({v}) wrote:\nHello", "Email: {v}", "Email address = {v}",
])
def test_every_form_layout_teaches_the_visitor_past_the_mail_systems_own_headers(world, layout, extra):
    path = [("Return-Path", "<bounces+77@mailer.example.net>"), ("Sender", "relay@mailer.example.net"), *extra]
    world.collect(raw_mail(subject="[Site] Feedback 9", sender=f"Site <{FORM}>", to=OWNER, extra_headers=path,
                           body="Name: V\n" + layout.format(v=VISITOR) + "\n\nHello there", msgid="<f9@example.test>"),
                  raw_mail(subject="Later", sender=f"V <{VISITOR}>", to=OWNER, body="Hi", msgid="<l@example.test>"))
    assert _row(world.store, "Later")["owner_private"] == 1


def test_mail_the_visitor_wrote_before_the_form_becomes_private_at_once(world):
    world.collect(raw_mail(subject="Earlier", sender=f"V <{VISITOR}>", to=OWNER, body="Hi", msgid="<e@example.test>"))
    assert _row(world.store, "Earlier")["owner_private"] == 0
    world.collect(_form_mail(1, VISITOR))
    assert _row(world.store, "Earlier")["owner_private"] == 1


def test_a_partner_who_answers_in_the_thread_keeps_his_other_mail_public(world):
    world.collect(raw_mail(subject="Old invoice", sender="P <pat@partner.example>", to=OWNER, body="x", msgid="<o@p.example>"),
                  _form_mail(1, VISITOR),
                  raw_mail(subject="Re: forwarded", sender="P <pat@partner.example>", to=OWNER, body="Looks fine.",
                           msgid="<a@p.example>", extra_headers=[("References", "<form1@example.test>")]),
                  raw_mail(subject="Next", sender="P <pat@partner.example>", to=OWNER, body="x", msgid="<n@p.example>"))
    got = {k: _row(world.store, k)["owner_private"] for k in ("Old invoice", "Re: forwarded", "Next")}
    assert got == {"Old invoice": 0, "Re: forwarded": 1, "Next": 0}


def test_a_hostile_form_entry_cannot_hide_the_owners_mail(world):
    world.collect(_form_mail(1, "s@example.te"), _form_mail(2, OWNER), _form_mail(3, "alias@example.test"),
                  raw_mail(subject="Lunch", sender="Sam <sam@friend.example>", to=OWNER, body="Hi", msgid="<l@example.test>"))
    assert _row(world.store, "Lunch")["owner_private"] == 0


def test_a_visitor_in_the_display_name_reply_to_thread_or_attachment_name_is_noticed(world):
    world.collect(_form_mail(1, VISITOR),
                  raw_mail(subject="Relay", sender=f'"{VISITOR} via Forms" <bounce@relay.example>', to=OWNER,
                           body="x", msgid="<r1@example.test>"),
                  raw_mail(subject="Reply-To", sender="Desk <desk@relay.example>", to=OWNER, body="x",
                           msgid="<r2@example.test>", extra_headers=[("Reply-To", VISITOR)]),
                  raw_mail(subject="File", sender="Desk <desk@relay.example>", to=OWNER, body="x",
                           msgid="<r3@example.test>", attachments=(f"{VISITOR}.pdf",)),
                  raw_mail(subject="Second address", sender="V <other.box@elsewhere.example>", to=OWNER, body="x",
                           msgid="<r4@example.test>", extra_headers=[("In-Reply-To", "<form1@example.test>"),
                                                                    ("References", "<form1@example.test>")]))
    for subject in ("Relay", "Reply-To", "File", "Second address"):
        assert _row(world.store, subject)["owner_private"] == 1, subject
    # the answer in the thread is private; the person who gave it is not hidden for ever
    assert "other.box@elsewhere.example" not in privacy.people(world.store)


def test_the_detector_is_fast_on_text_made_to_be_slow():
    import time

    t = time.thread_time()
    for text in (base64.b64encode(b"@" * 140_000).decode(), base64.b64encode(b"a@a." * 35_000).decode(),
                 base64.b64encode(b"@" * 5_000_000).decode(), "a@" + "\u00e9." * 10_000, "a@\u00e9.\u00e9 " * 5_000, "\u3042@" * 20_000, " " * 60_000, "a" * 60_000, "@" * 30_000, " at " * 15_000, "<" * 60_000, "a@" + "a." * 30_000,
                 "[ at " * 15_000, "A" * 100_000, base64.b64encode(b"q" * 5_000_000).decode()):
        privacy.holds(text, [VISITOR])
    assert time.thread_time() - t < 12  # CPU time: the machine may be busy


# ------------------------------------------------------------------ rules
def test_a_header_rule_touches_stored_mail_only_when_it_is_added(world):
    head = PrivateRule(name="H", from_addr="*@example.test", header="X-Form-Id: contact*")
    world.s.private_rules = [head]
    world.collect(raw_mail(subject="Colleague", sender="C <col@example.test>", to=OWNER, body="see client@corp.example",
                           msgid="<c@example.test>"))
    assert _row(world.store, "Colleague")["owner_private"] == 0
    assert privacy.apply_rules(world.store, world.s) == 0  # a restart
    assert privacy.apply_rules(world.store, world.s, added=head) == 1


def test_mail_whose_check_failed_is_judged_again_at_the_next_start(world, monkeypatch):
    real = privacy.decide
    monkeypatch.setattr(privacy, "decide", lambda *a, **k: 1 / 0)
    world.collect(_form_mail(1, VISITOR))
    monkeypatch.setattr(privacy, "decide", real)
    privacy.apply_rules(world.store, world.s)
    assert _row(world.store, "%#1")["private_rule"] == "Contact form" and VISITOR in privacy.people(world.store)


def test_a_rule_added_from_a_terminal_holds_for_the_next_mail_and_survives_a_save(tmp_path, monkeypatch):
    import os

    import mailforge.config as cfg

    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    monkeypatch.setattr(cfg, "config_file", lambda: path)
    running = settings(private_rules=[])
    assert privacy.current_rules(running) == []
    other = settings(private_rules=[RULE])
    other.save_private_rules()
    os.utime(path, ns=(1, path.stat().st_mtime_ns + 10**9))
    assert [r.name for r in privacy.current_rules(running)] == ["Contact form"]
    running.save()
    assert "Contact form" in path.read_text(encoding="utf-8")


def test_a_new_rule_marks_stored_mail_and_the_people_in_it(world):
    world.s.private_rules = []
    _plant(world)
    st = world.store
    assert st.conn.execute("SELECT COUNT(*) FROM messages WHERE owner_private=1").fetchone()[0] == 0
    world.s.private_rules = [RULE]
    privacy.apply_rules(st, world.s)
    privacy.scan_rest(st)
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


