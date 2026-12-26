"""S8: what each mail needs (rules first, a model only for the unsure rest), the
row line, the daily caps, batching and the Draft ready chip. Fakes only."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakeai import FakeAI, describe  # noqa: E402
from _triage_data import MAILS, build_store  # noqa: E402

from mailforge.config import AiSettings, Settings  # noqa: E402
from mailforge.db.store import open_store  # noqa: E402
from mailforge.triage import needs as N  # noqa: E402
from mailforge.triage import needs_ai  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# scrub-check: begin-allow  (synthetic sample senders)
EN_JA = [
    # key, from, name, subject, body, days, attachments, seen
    ("bill_jp", "billing@power.example.jp", "電力会社", "請求書 12月分",
     "ご請求金額: 12,000円\nお支払い期限: 2026-12-20", 1, ["請求書.pdf"], 0),
    ("ask_jp", "taro.tanaka@gmail.com", "田中", "来週の打ち合わせ",
     "田中です。来週の打ち合わせの日程をご確認いただけますでしょうか。", 0, [], 0),
    ("ask_en", "pat.jones@gmail.com", "Pat", "Contract",
     "Hello Pat,\nCan you confirm the start date before Friday?", 0, [], 0),
    ("note_en", "pat.jones@gmail.com", "Pat", "Photos",
     "Here are the photos from the weekend. Enjoy.", 0, [], 0),
    ("sale_jp", "news@mall.example.jp", "モール", "【セール】今週末限定",
     "全品20%オフ", 2, [], 0),
    ("code", "no-reply@bank.example", "Bank", "Your verification code",
     "Your sign-in code is 123456", 0, [], 0),
    ("mystery", "someone@company.example", "Someone", "Following up",
     "Checking in about the thing we discussed.", 0, [], 0),
]
# scrub-check: end-allow


def settings(**features):
    s = Settings(imap_accounts=[])
    s.ai = AiSettings(backend="local", features=dict(features) or {})
    s.ai.local.base_url = "http://127.0.0.1:1/v1"
    s.ai.local.model = "m"
    return s


def label_of(store, mid):
    r = store.conn.execute("SELECT needs, needs_source, needs_conf FROM messages WHERE id=?", (mid,)).fetchone()
    return r["needs"], r["needs_source"], r["needs_conf"]


# ------------------------------------------------------------------ rules


def test_needs_rules_table(tmp_path):
    store, ids = build_store(tmp_path / "n.db", MAILS + EN_JA)
    want = {
        # English fixtures
        "invoice": "pay", "receipt_coffee": "file", "tax_form": "file", "newsletter": "junk",
        "friend": "reply",  # "Lunch on Friday?" from a person
        "vendor_noword": "file", "ask_en": "reply", "note_en": "fyi", "code": "fyi",
        # Japanese fixtures
        "order_jp": "file", "bill_jp": "pay", "ask_jp": "reply", "sale_jp": "junk",
    }
    for key, label in want.items():
        got, source, _conf = label_of(store, ids[key])
        assert (got, source) == (label, "rule"), key
    # mail the rules know nothing about is a low-confidence FYI: a model may be asked
    label, _src, conf = label_of(store, ids["mystery"])
    assert label == "fyi" and conf < N.SURE
    assert label_of(store, ids["invoice"])[2] >= N.SURE
    store.close()


def test_rule_needs_unit_cases():
    assert N.rule_needs({"spam": 0.9}).label == "junk"
    assert N.rule_needs({"invoice": 0.85, "newsletter": 0.6}).label == "pay"
    g = N.rule_needs({"personal": 0.7}, subject="Quick question?")
    assert (g.label, g.unsure) == ("reply", False)
    g = N.rule_needs({"personal": 0.7}, subject="Photos", text="> can you reply?\nHere they are.")
    assert g.label == "fyi" and g.unsure  # a quoted question is not a question to the reader
    assert N.rule_needs({}).unsure


def test_every_mail_has_one_label_and_the_row_line_is_never_empty(tmp_path):
    store, ids = build_store(tmp_path / "l.db", MAILS + EN_JA)
    rows = store.list_received(limit=100, include_spam=True)
    facts = store.facts_for([int(r["id"]) for r in rows])
    assert rows
    for r in rows:
        label, *_ = N.effective(r, [])
        assert label in N.NEEDS
        tags = [t["tag"] for t in store.tags_for([int(r["id"])])[int(r["id"])]]
        assert N.row_line(r, label, facts.get(int(r["id"])), tags).strip()
    store.close()


def test_row_line_is_a_fact_or_the_first_sentence(tmp_path):
    store, ids = build_store(tmp_path / "f.db", MAILS + EN_JA)

    def line(key):
        row = next(r for r in store.list_received(limit=100, include_spam=True) if int(r["id"]) == ids[key])
        mid = ids[key]
        tags = [t["tag"] for t in store.tags_for([mid])[mid]]
        label = N.effective(row, [])[0]
        return N.row_line(row, label, store.facts_for([mid]).get(mid), tags)

    inv = line("invoice")
    assert "300" in inv and "due 15 Jan" in inv and inv.startswith("Invoice")
    assert "grab lunch" in line("friend")
    assert "Can you confirm the start date before Friday?" == line("ask_en")  # greeting line skipped
    assert line("ask_jp").startswith("田中です。") or "日程" in line("ask_jp")
    for key in ids:
        assert line(key)
    store.close()


def test_first_sentence_helpers():
    assert N.first_sentence("Hi Sam,\n\nYour parcel left the depot. More to follow.") == "Your parcel left the depot."
    assert N.first_sentence("> quoted\nSee https://x.example.test/a now") == "See now"
    assert N.clean_line("a\x00b  c " + "x" * 300, 20) == "a b c xxxxxxxxxxxxxx"[:20]
    assert N.fact_line("pay", {"amount": "12,000", "currency": "JPY", "due_date": "2026-12-20", "vendor": ""},
                       ["invoice"]) == "Invoice 12,000 JPY, due 20 Dec"
    assert N.fact_line("file", {"amount": "$12.50", "currency": "USD", "vendor": "Example Coffee"},
                       ["receipt"]) == "Receipt from Example Coffee: $12.50"
    assert N.fact_line("fyi", {}, []) == ""


# ------------------------------------------------------------------ sources


def test_user_needs_beats_agent_and_model(tmp_path):
    store, ids = build_store(tmp_path / "s.db")
    mid = ids["friend"]
    assert store.set_needs(mid, "reply", 0.6, "model", "m")
    assert label_of(store, mid)[:2] == ("reply", "model")
    assert not store.set_needs(mid, "fyi", 0.9, "rule", "r")  # a rule never replaces a model
    assert store.set_needs(mid, "pay", 0.7, "agent:triager", "a")  # an agent replaces a model
    assert not store.set_needs(mid, "junk", 0.79, "model", "m")
    assert store.set_needs(mid, "file", 1.0, "user", "set by you")
    assert not store.set_needs(mid, "junk", 0.7, "agent:triager", "a")
    assert not store.set_needs(mid, "junk", 0.79, "model", "m")
    assert N.refresh_rule_needs(store, mid) is not None  # re-running the rules...
    assert label_of(store, mid)[:2] == ("file", "user")  # ...leaves his choice alone
    # a re-tag by the rules (new rules version) also leaves it
    store.apply_rule_tags(mid)
    assert label_of(store, mid)[:2] == ("file", "user")
    with pytest.raises(ValueError):
        store.set_needs(mid, "nonsense", 1.0, "user")
    store.close()


def test_model_confidence_is_capped(tmp_path):
    store, ids = build_store(tmp_path / "c.db")
    store.set_needs(ids["friend"], "reply", 0.99, "model", "m")
    assert label_of(store, ids["friend"])[2] == N.MODEL_MAX_CONFIDENCE
    store.close()


def test_needs_never_hides_from_new(tmp_path):
    store, ids = build_store(tmp_path / "h.db", MAILS + EN_JA)
    mid = ids["note_en"]
    for label in N.NEEDS:
        store.set_needs(mid, label, 1.0, "user")
        shown = {int(r["id"]) for r in store.list_received(limit=100, triage_state="new")}
        assert mid in shown, label
    # junk by rule stays in New too, and the New count includes it
    assert ids["newsletter"] in {int(r["id"]) for r in store.list_received(limit=100, triage_state="new")}
    counts = store.needs_counts("new")
    assert counts["junk"] >= 1 and sum(counts[k] for k in N.NEEDS) == store.state_counts()["new"]
    # the filter narrows to one label and nothing else
    pay = store.list_received(limit=100, triage_state="new", needs="pay")
    assert {int(r["id"]) for r in pay} == {ids["invoice"], ids["bill_jp"]}
    store.close()


# ------------------------------------------------------------------ the model passes


def _answer(label="pay", conf=0.9):
    def respond(body):
        d = describe(body)
        if d["task"] == "summary":
            return {"items": [{"id": i, "summary": f"Summary of {i} see https://x.example.test/a"} for i in d["ids"]]}
        return {"items": [{"id": i, "label": label, "confidence": conf, "reason": "fake"} for i in d["ids"]]}

    return respond


def _unsure_store(tmp_path, n=3):
    """Two sure mails (an invoice, a newsletter) and ``n`` unsure ones."""
    mails = [m for m in MAILS if m[0] in {"invoice", "newsletter"}]
    for i in range(n):
        mails.append((f"odd{i}", f"odd{i}@company.example", f"Odd {i}", f"Following up {i}",
                      f"Checking in about thing {i}.", 0, [], 0))
    return build_store(tmp_path / "ai.db", mails)


def test_model_needs_only_for_unsure(tmp_path):
    store, ids = _unsure_store(tmp_path, 3)
    with FakeAI() as ai:
        ai.answer_with(_answer("reply", 0.7))
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_needs_pass(store, s))
        asked = [i for r in ai.requests for i in describe(r["body"])["ids"]]
        assert res.status == "done" and res.requests == 1 and len(ai.requests) == 1
        assert sorted(asked) == sorted(v for k, v in ids.items() if k.startswith("odd"))
        assert ids["invoice"] not in asked and ids["newsletter"] not in asked  # sure by rule: never sent
        for k, v in ids.items():
            if k.startswith("odd"):
                assert label_of(store, v)[:2] == ("reply", "model")
        # never re-ask for mail already labelled: nothing left, no request
        again = run(needs_ai.run_needs_pass(store, s))
        assert again.status == "idle" and len(ai.requests) == 1
    store.close()


def test_batching_and_the_daily_cap(tmp_path):
    store, ids = _unsure_store(tmp_path, 20)
    with FakeAI() as ai:
        ai.answer_with(_answer("fyi", 0.3))  # too unsure to relabel: the rule label stays
        s = settings(needs_daily_cap=2)
        s.ai.local.base_url = ai.url + "/v1"
        first = run(needs_ai.run_needs_pass(store, s))
        second = run(needs_ai.run_needs_pass(store, s))
        third = run(needs_ai.run_needs_pass(store, s))
        sizes = [len(describe(r["body"])["ids"]) for r in ai.requests]
        assert (first.status, second.status, third.status) == ("done", "done", "cap")
        assert sizes == [needs_ai.BATCH, needs_ai.BATCH]  # eight mails per request, two requests, then stop
        assert store.ai_calls_today("needs") == 2
        assert needs_ai.cap_notices(store, s)  # the inbox says so, quietly
        assert len(ai.requests) == 2
        # the rules still label every mail: nothing is blocked
        assert all(label_of(store, v)[0] in N.NEEDS for v in ids.values())
        # tomorrow the count starts again
        assert store.ai_calls_today("needs", (datetime.now() + timedelta(days=1)).date().isoformat()) == 0
    store.close()


def test_cap_zero_means_no_request_and_default_is_100(tmp_path):
    assert settings().ai.features.needs_daily_cap == 100 and settings().ai.features.summaries_daily_cap == 100
    store, _ = _unsure_store(tmp_path, 2)
    with FakeAI() as ai:
        ai.answer_with(_answer())
        s = settings(needs_daily_cap=0)
        s.ai.local.base_url = ai.url + "/v1"
        assert run(needs_ai.run_needs_pass(store, s)).status == "cap" and not ai.requests
    store.close()


def test_a_mail_is_asked_at_most_twice(tmp_path):
    store, ids = _unsure_store(tmp_path, 1)
    with FakeAI() as ai:
        ai.answer_with(lambda body: {"items": []})  # an empty answer is "invalid" for this schema? no: valid, nothing said
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        for _ in range(5):
            run(needs_ai.run_needs_pass(store, s))
        assert len(ai.requests) == N.MAX_ASKS
    store.close()


def test_withheld_mail_is_never_sent(tmp_path):
    store, ids = _unsure_store(tmp_path, 3)
    bad = {
        ids["odd0"]: "quarantined=1",
        ids["odd1"]: "screening_status='POTENTIAL_SPAM'",
        ids["odd2"]: "screening_status='POTENTIAL_ISSUE'",
    }
    for mid, sql in bad.items():
        store.conn.execute(f"UPDATE messages SET {sql} WHERE id=?", (mid,))
    store.conn.commit()
    with FakeAI() as ai:
        ai.answer_with(_answer())
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_needs_pass(store, s))
        assert res.status == "idle" and not ai.requests
        # even a caller that hands the prompt builder everything loses the held ones
        from mailforge.ai.prompt_rules import build_messages
        from mailforge.ai.tasks import get_task

        items = needs_ai._items(store, [store.conn.execute(
            "SELECT m.* FROM messages m WHERE m.id=?", (m,)).fetchone() for m in bad])
        assert build_messages(get_task("needs"), {"items": items}, remote=True) is None
        # and a caller that forgets to say what the mail is gets nothing out either (fail closed)
        bare = [{k: v for k, v in it.items() if k != "screening_status"} for it in items]
        assert build_messages(get_task("needs"), {"items": bare}, remote=True) is None
    store.close()


def test_no_backend_no_request_and_rules_label_everything(tmp_path):
    store, ids = _unsure_store(tmp_path, 2)
    s = Settings(imap_accounts=[])
    s.ai = AiSettings(backend="none")
    assert run(needs_ai.run_needs_pass(store, s)).status == "off"
    assert run(needs_ai.run_summary_pass(store, s)).status == "off"
    assert N.backfill_rule_needs(store) == 0  # on_ingested already labelled them
    store.close()


def test_summaries_off_by_default_and_capped_when_on(tmp_path):
    store, ids = _unsure_store(tmp_path, 12)
    with FakeAI() as ai:
        ai.answer_with(_answer())
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        assert run(needs_ai.run_summary_pass(store, s)).status == "off" and not ai.requests
        s2 = settings(summaries=True, summaries_daily_cap=1)
        s2.ai.local.base_url = ai.url + "/v1"
        assert run(needs_ai.run_summary_pass(store, s2)).status == "done"
        assert run(needs_ai.run_summary_pass(store, s2)).status == "cap"
        assert len(ai.requests) == 1 and len(describe(ai.requests[0]["body"])["ids"]) == 1
        # the summary is plain text: no link, capped; and it shows on the row
        done = store.conn.execute("SELECT id, summary FROM messages WHERE summary IS NOT NULL").fetchall()
        assert len(done) == 1 and all("http" not in r["summary"] and len(r["summary"]) <= 140 for r in done)
        row = store.list_received(limit=50, include_spam=True)
        got = next(r for r in row if int(r["id"]) == int(done[0]["id"]))
        assert N.row_line(got, "fyi", None).startswith("Summary of")
        # junk and mail with a fact line are never summarised
        left = {int(r["id"]) for r in store.summary_candidates(50)}
        assert ids["invoice"] not in left and ids["newsletter"] not in left
    store.close()


def test_plan_limit_stops_without_counting(tmp_path):
    store, ids = _unsure_store(tmp_path, 2)
    from mailforge.ai import registry

    registry.reset_plan_pauses()
    with FakeAI() as ai:
        ai.push("/v1/chat/completions", 402, {"error": "plan limit"})
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_needs_pass(store, s))
        assert res.status == "busy" and store.ai_calls_today("needs") == 0
        assert store.needs_candidates(8)  # nothing was spent: the mail is still waiting
    registry.reset_plan_pauses()
    store.close()


# ------------------------------------------------------------------ the database


def test_columns_migrate_idempotently_on_an_older_database(tmp_path):
    path = tmp_path / "old.db"
    store, ids = build_store(path)
    store.conn.execute("DROP INDEX IF EXISTS msg_needs")
    for col in ("needs", "needs_source", "needs_conf", "needs_reason", "needs_asks", "summary", "summary_asks"):
        store.conn.execute(f"ALTER TABLE messages DROP COLUMN {col}")
    store.conn.commit()
    store.close()
    raw = sqlite3.connect(path)
    cols = {r[1] for r in raw.execute("PRAGMA table_info(messages)")}
    assert "needs" not in cols and "summary" not in cols
    before = raw.execute("SELECT COUNT(*), MAX(id) FROM messages").fetchone()
    raw.close()
    for _ in range(3):  # open twice more: the migration is idempotent
        again = open_store(path)
        cols = {r["name"] for r in again.conn.execute("PRAGMA table_info(messages)")}
        assert {"needs", "needs_source", "needs_conf", "needs_reason", "needs_asks", "summary", "summary_asks"} <= cols
        assert tuple(again.conn.execute("SELECT COUNT(*), MAX(id) FROM messages").fetchone()) == tuple(before)
        again.close()
    again = open_store(path)
    assert N.backfill_rule_needs(again) == before[0]  # old mail gets its label, locally
    assert again.conn.execute("SELECT COUNT(*) FROM messages WHERE needs IS NULL").fetchone()[0] == 0
    again.close()


# ------------------------------------------------------------------ Draft ready


def _with_draft(store, mid, state):
    row = store.conn.execute("SELECT thread_id, from_addr, subject FROM messages WHERE id=?", (mid,)).fetchone()
    now = datetime.now(timezone.utc).isoformat()
    cur = store.conn.execute(
        "INSERT INTO drafts(message_id,thread_id,recipient,subject,body,state,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (mid, row["thread_id"], row["from_addr"], "Re: " + str(row["subject"]), "Sure.", state, now, now))
    store.conn.commit()
    return int(cur.lastrowid)


def test_draft_ready_target_and_counts(tmp_path):
    from mailforge.ui.pages import mail as mail_page

    store, ids = build_store(tmp_path / "d.db", MAILS + EN_JA)
    _with_draft(store, ids["ask_en"], "DRAFT")
    _with_draft(store, ids["ask_jp"], "SENT")
    _with_draft(store, ids["friend"], "BLOCKED")
    assert mail_page.draft_open_target(store, ids["ask_en"]) == f"/mail/{ids['ask_en']}?draft=open"
    assert mail_page.draft_open_target(store, ids["ask_jp"]) is None
    assert mail_page.draft_open_target(store, ids["friend"]) is None
    assert mail_page.draft_open_target(store, ids["invoice"]) is None
    assert store.needs_counts("new")["ready"] == 1
    ready = store.list_received(limit=50, triage_state="new", draft_ready_only=True)
    assert [int(r["id"]) for r in ready] == [ids["ask_en"]]
    store.close()


# ------------------------------------------------------------------ the page (own process)


def test_simulated_needs_page_tests_pass_in_their_own_process(tmp_path):
    here = Path(__file__).resolve().parent / "_sim_needs.py"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "sim"), str(here)],
        capture_output=True, text=True, timeout=300, cwd=str(here.parent),
    )
    assert out.returncode == 0, out.stdout[-3000:] + out.stderr[-1000:]
    assert " passed" in out.stdout and "failed" not in out.stdout


def test_backfill_all_labels_every_old_mail_in_one_go(tmp_path):
    """A big old mailbox must not wait minutes for its labels (filters and counts read the
    stored label): one call walks every batch."""
    store, _ids = build_store(tmp_path / "big.db")
    for i in range(30):
        store.conn.execute(
            "INSERT INTO messages(account_id,folder,uid,message_id,thread_id,from_addr,subject,received_at,"
            "sanitized_text) SELECT account_id,folder,1000+?,'<bulk'||?||'@x>','tb'||?,from_addr,'Bulk '||?,"
            "received_at,'text' FROM messages LIMIT 1", (i, i, i, i))
    store.conn.execute("UPDATE messages SET needs=NULL, needs_source=NULL")
    store.conn.commit()
    total = store.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert total > 30
    assert N.backfill_all(store, batch=7) == total
    assert store.conn.execute("SELECT COUNT(*) FROM messages WHERE needs IS NULL").fetchone()[0] == 0
    assert N.backfill_all(store, batch=7) == 0


# ------------------------------------------------------------------ arrival cap, candidate paging, unscreened

class _Res:
    def __init__(self, data=None):
        self.ok, self.reason, self.calls, self.data, self.model, self.backend = True, "ok", 1, data or {}, "m", "hosted"


class _HostedChain:
    """A stand-in for a hosted chain: records which mails it was asked about."""

    class primary:  # noqa: N801
        level = "hosted"

    def __init__(self):
        self.asked = []

    async def run_task(self, name, payload):
        ids = [int(i["id"]) for i in payload["items"]]
        self.asked.append(ids)
        return _Res({"items": [{"id": i, "label": "reply", "confidence": 0.7, "reason": "x"} for i in ids]})


def test_withheld_mail_cannot_starve_the_pass(tmp_path):
    mails = [("old_ok", "ok@company.example", "Ok", "Following up", "Checking in.", 5, [], 0)]
    mails += [(f"held{i}", f"h{i}@company.example", "H", f"Held {i}", "Checking in.", 0, [], 0) for i in range(30)]
    store, ids = build_store(tmp_path / "starve.db", mails)
    for i in range(30):
        store.conn.execute("UPDATE messages SET screening_status='POTENTIAL_SPAM' WHERE id=?", (ids[f"held{i}"],))
    store.conn.commit()
    assert [int(r["id"]) for r in store.needs_candidates(8)] == [ids["old_ok"]]
    store.close()


def test_hosted_needs_pass_never_sends_unscreened_mail(tmp_path):
    store, ids = _unsure_store(tmp_path, 3)
    for k in ("odd1", "odd2"):
        store.conn.execute("UPDATE messages SET screening_status='UNSCREENED' WHERE id=?", (ids[k],))
    store.conn.commit()  # odd0 stays CONTENT (screened), odd1 and odd2 are unscreened
    chain = _HostedChain()
    res = run(needs_ai.run_needs_pass(store, settings(), chain))
    assert res.status == "done" and chain.asked == [[ids["odd0"]]]
    assert run(needs_ai.run_needs_pass(store, settings(), chain)).status == "idle"  # the other two keep waiting
    # a model server of your own may read unscreened mail
    with FakeAI() as ai:
        ai.answer_with(_answer("reply", 0.7))
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        run(needs_ai.run_needs_pass(store, s))
        assert sorted(describe(ai.requests[0]["body"])["ids"]) == sorted([ids["odd1"], ids["odd2"]])
    store.close()


def test_docstring_names_the_real_rule():
    doc = needs_ai.__doc__
    assert "UNSCREENED" in doc and "CONTENT" in doc and "hosted" in doc


class _Bridge:
    def __init__(self, category="FYI"):
        self.calls = []
        self.category = category

    def is_up(self):
        return True

    async def embed(self, texts):
        return []

    async def chat_structured(self, messages, schema, schema_name="", **kw):
        self.calls.append(schema_name)
        if schema_name == "plan_decision":
            return {"should_draft": True, "reason": "x"}
        if schema_name == "classification":
            return {"category": self.category, "priority": 1, "rationale": "x"}
        return {"subject": "Re: x", "body": "Hello."}


def _arrival_store(tmp_path, n, backend="hosted", cap=300):
    from mailforge.db.store import register_sites

    register_sites(["main"])
    mails = [(f"arr{i}", f"a{i}@company.example", "A", f"Arrival {i}", "Checking in.", 0, [], 0) for i in range(n)]
    store, ids = build_store(tmp_path / "arr.db", mails)
    s = Settings(imap_accounts=[])
    s.ai = AiSettings(backend=backend, features={"arrival_daily_cap": cap, "auto_drafts": True, "hosted_unscreened": True})
    s.ai.local.base_url = "http://127.0.0.1:1/v1"
    s.ai.local.model = "m"
    return store, ids, s


def _graph(store, s, bridge):
    from mailforge.agent.graph import AgentGraph

    return AgentGraph(store, s, bridge)


def test_arrival_cap_default_is_300():
    assert settings().ai.features.arrival_daily_cap == 300


def test_arrival_cap_zero_means_no_model_call_and_mail_still_lands(tmp_path):
    store, ids, s = _arrival_store(tmp_path, 3, cap=0)
    bridge = _Bridge()
    g = _graph(store, s, bridge)
    for mid in ids.values():
        run(g.process_message(mid))
    assert bridge.calls == [] and store.ai_calls_today("arrival") == 0
    for mid in ids.values():
        assert label_of(store, mid)[0] in N.NEEDS  # labelled by rules
        assert store.conn.execute("SELECT triage_state FROM messages WHERE id=?", (mid,)).fetchone()[0] == "new"
        d = store.latest_draft_for_message(mid)
        assert d["state"] == "DEFERRED_NO_LLM"  # parked, no draft text
        assert not d["body"]
    assert any("new-mail handling" in n for n in needs_ai.cap_notices(store, s))
    # the once-a-minute resume does not pile up rows or calls while the cap holds
    for mid in ids.values():
        run(g.process_message(mid))
    assert bridge.calls == []
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 3
    # startup queue: deferred mail is not queued again
    assert store.unprocessed_message_ids() == []
    store.close()


def test_arrival_cap_n_counts_exactly_n_calls(tmp_path):
    store, ids, s = _arrival_store(tmp_path, 4, cap=3)
    bridge = _Bridge()
    g = _graph(store, s, bridge)
    for mid in ids.values():
        run(g.process_message(mid))
    assert len(bridge.calls) == 3 and store.ai_calls_today("arrival") == 3
    assert bridge.calls == ["plan_decision", "classification", "plan_decision"]
    assert any("new-mail handling" in n for n in needs_ai.cap_notices(store, s))
    store.close()


def test_arrival_cap_also_covers_the_draft_call(tmp_path):
    store, ids, s = _arrival_store(tmp_path, 1, cap=2)
    bridge = _Bridge("RESPOND")
    run(_graph(store, s, bridge).process_message(next(iter(ids.values()))))
    assert bridge.calls == ["plan_decision", "classification"] and store.ai_calls_today("arrival") == 2
    store.close()


def test_local_backend_is_never_counted_or_capped(tmp_path):
    store, ids, s = _arrival_store(tmp_path, 2, backend="local", cap=0)
    bridge = _Bridge()
    g = _graph(store, s, bridge)
    for mid in ids.values():
        run(g.process_message(mid))
    assert len(bridge.calls) == 4 and store.ai_calls_today("arrival") == 0
    assert not any("new-mail handling" in n for n in needs_ai.cap_notices(store, s))
    store.close()


# ------------------------------------------------------------------ one mail per prompt
def _trigger_store(tmp_path, n=3):
    store, ids = _unsure_store(tmp_path, n)
    store.conn.execute("UPDATE messages SET sanitized_text=? WHERE id=?",
                       ("TRIGGERWORD " * 20, ids["odd0"]))
    store.conn.commit()
    return store, ids


def test_m5_junk_from_a_batch_is_asked_again_alone(tmp_path):
    store, ids = _trigger_store(tmp_path, 3)

    def respond(body):
        d = describe(body)
        text = str(body["messages"][-1]["content"])
        if "TRIGGERWORD" in text:
            return {"items": [{"id": i, "label": "junk", "confidence": 0.8,
                               "reason": "batch says junk"} for i in d["ids"]]}
        return {"items": [{"id": i, "label": "fyi", "confidence": 0.2,
                           "reason": "unsure"} for i in d["ids"]]}

    with FakeAI() as ai:
        ai.answer_with(respond)
        s = settings()
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_needs_pass(store, s))
        assert res.status == "done"
        assert label_of(store, ids["odd0"])[:2] == ("junk", "model")
        for key in ("odd1", "odd2"):
            assert label_of(store, ids[key])[:2] == ("fyi", "rule"), key
        # the batch came first, then one request per mail whose junk came from it
        first = describe(ai.requests[0]["body"])["ids"]
        assert len(first) == 3
        later = [describe(r["body"])["ids"] for r in ai.requests[1:]]
        assert later == [[ids[k]] for k in ("odd0", "odd1", "odd2")]
        assert res.requests == len(ai.requests) == 4
        assert store.ai_calls_today("needs") == 4
    store.close()


def test_m5_junk_at_the_daily_cap_keeps_the_rule_label(tmp_path):
    store, ids = _trigger_store(tmp_path, 2)

    def respond(body):
        d = describe(body)
        return {"items": [{"id": i, "label": "junk", "confidence": 0.8, "reason": "x"}
                          for i in d["ids"]]}

    with FakeAI() as ai:
        ai.answer_with(respond)
        s = settings(needs_daily_cap=1)
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_needs_pass(store, s))
        assert res.status == "done" and len(ai.requests) == 1
        assert store.ai_calls_today("needs") == 1
        for key in ("odd0", "odd1"):
            assert label_of(store, ids[key])[:2] == ("fyi", "rule"), key
    store.close()


def test_m5_summary_asks_about_one_mail_at_a_time(tmp_path):
    store, ids = _trigger_store(tmp_path, 3)

    def respond(body):
        d = describe(body)
        if d["task"] == "summary":
            # even a model that names every id cannot label other mails' summaries
            return {"items": [{"id": i, "summary": f"Summary of {i}"}
                              for i in ids.values()]}
        return {"items": [{"id": i, "label": "fyi", "confidence": 0.2, "reason": "x"}
                          for i in d["ids"]]}

    with FakeAI() as ai:
        ai.answer_with(respond)
        s = settings(summaries=True)
        s.ai.local.base_url = ai.url + "/v1"
        res = run(needs_ai.run_summary_pass(store, s))
        assert res.status == "done" and len(ai.requests) == 1
        asked = describe(ai.requests[0]["body"])["ids"]
        assert len(asked) == 1
        done = {int(r["id"]) for r in store.conn.execute(
            "SELECT id FROM messages WHERE summary IS NOT NULL")}
        assert done <= set(asked)
        others = [v for k, v in ids.items() if k.startswith("odd") and v not in asked]
        assert others and all(v not in done for v in others)
    store.close()
