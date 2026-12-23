"""Embeddings may have a server of their own (``llm.embedding_base_url``), and every
call says how urgent it is: 1 for the person at the page, 3 for the rest."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from _fakesf import FakeStudioForge
from typer.testing import CliRunner

from mailforge import cli, config, translate
from mailforge.config import LLMSettings, Settings
from mailforge.db.store import open_store
from mailforge.llm.bridge import LMStudioBridge, embedding_url, held_back
from mailforge.rag.retriever import retrieve
from mailforge.ui.pages import assistant

MSG = [{"role": "user", "content": "x"}]
HELD = {"error": {"code": "priority_hold", "studioforge": {"retry_after_s": 7}}}
TRANSLATED = '{"source_language": "German", "is_english": false, "subject": "Hi", "body": "Hello"}'


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("STUDIOFORGE_API_KEY", "EMBED_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MAILFORGE_LLM_API_KEY", "chat-server-key")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


class Server(FakeStudioForge):
    def __init__(self, model, value=0.5, up=200):
        super().__init__()
        self.route("GET", "/v1/models", up, {"data": [{"id": model}]})
        self.route("POST", "/v1/chat/completions", 200,
                   {"choices": [{"message": {"content": TRANSLATED}}]})
        self.answer(value)

    def answer(self, value):
        lookup = type(self._srv).lookup

        def dynamic(method, path):
            if path == "/v1/embeddings":
                n = len(self.requests[-1]["body"]["input"])
                return 200, {"data": [{"index": i, "embedding": [value] + [0.1] * 767}
                                      for i in range(n)]}, {}
            return lookup(self._srv, method, path)
        self._srv.lookup = dynamic

    def paths(self):
        return [r["path"] for r in self.requests]


def _settings(chat, embed=None, **llm):
    if embed is not None:
        llm["embedding_base_url"] = embed.url + "/v1"
    return Settings(llm=LLMSettings(lm_studio_host=chat.url, chat_model="chat",
                                    embedding_model="small-embedder", **llm))


# --------------------------------------------------------------- where it goes
def test_without_the_setting_nothing_moves():
    with Server("chat") as chat:
        bridge = LMStudioBridge.from_settings(_settings(chat))
        assert not bridge.has_own_embed_server and bridge.embed_up()
        assert len(asyncio.run(bridge.embed(["a"]))) == 1
    req = chat.requests[-1]
    assert req["path"] == "/v1/embeddings"
    assert req["headers"]["Authorization"] == "Bearer chat-server-key"


def test_embeddings_go_to_their_own_server_and_chat_stays(monkeypatch):
    with Server("chat") as chat, Server("small-embedder") as own:
        bridge = LMStudioBridge.from_settings(_settings(chat, own))
        assert bridge.embed_up() and len(asyncio.run(bridge.embed(["a", "b"]))) == 2
        assert asyncio.run(bridge.chat(MSG))
        assert asyncio.run(bridge.model_id_notes()) == []      # each id asked of its server
    assert "/v1/embeddings" not in chat.paths() and "/v1/chat/completions" not in own.paths()
    assert own.requests[1]["body"] == {"model": "small-embedder", "input": ["a", "b"]}
    assert all("Authorization" not in r["headers"] for r in own.requests), "never the other key"


def test_its_own_key_comes_from_its_own_variable(monkeypatch):
    monkeypatch.setenv("EMBED_KEY", "small-key")
    with Server("chat") as chat, Server("small-embedder") as own:
        bridge = LMStudioBridge.from_settings(_settings(chat, own, embedding_key_env="EMBED_KEY"))
        asyncio.run(bridge.embed(["a"]))
    assert own.requests[-1]["headers"]["Authorization"] == "Bearer small-key"


def test_a_saved_setting_counts_without_a_restart():
    with Server("chat") as chat, Server("small-embedder") as own:
        bridge = LMStudioBridge.from_settings(_settings(chat))
        new = _settings(chat, own)
        new.llm.embedding_model = "other-embedder"
        bridge.apply_settings(new)
        asyncio.run(bridge.embed(["a"]))
        assert own.requests[-1]["body"]["model"] == "other-embedder"
    assert own.paths() == ["/v1/embeddings"]


def test_document_search_does_not_need_the_chat_server(tmp_path):
    class Store:
        vec_enabled = True

        def knn_chunks(self, vector, **kw):
            return [{"text": "found"}]
    with Server("chat", up=500) as chat, Server("small-embedder") as own:
        bridge = LMStudioBridge.from_settings(_settings(chat, own))
        assert asyncio.run(retrieve(Store(), bridge, "q")) == ["found"]


@pytest.mark.parametrize("url, used", [
    ("", ""), ("http://127.0.0.1:81/v1/", "http://127.0.0.1:81/v1"),
    ("http://127.0.0.1:81", "http://127.0.0.1:81/v1"), ("https://box.lan/v1", "https://box.lan/v1"),
    ("http://127.0.0.1:81?x=1", None), ("https://api.example.com/v1", None), ("http://api.example.com/v1", None), ("box:81", None)])
def test_only_this_machine_or_the_own_network(url, used):
    if used is None:
        with pytest.raises(ValueError):
            embedding_url(url)
        with Server("chat") as chat:
            bridge = LMStudioBridge(chat.url, "chat", "e", embed_base_url=url)
            assert not bridge.embed_up() and asyncio.run(bridge.embed(["mail text"])) == []
        assert chat.requests == [], "off, not sent to the chat server instead"
    else:
        assert embedding_url(url) == used


# ---------------------------------------------------------------- the index
def test_reindex_replaces_every_vector_and_says_so(monkeypatch, tmp_path):
    docs = {}
    for name in ("one.md", "two.md"):
        (tmp_path / name).write_text(f"# {name}\n\nOpening hours are nine to five.\n", encoding="utf-8")
    with Server("chat", value=0.9) as chat, Server("small-embedder", value=0.2) as own:
        settings = _settings(chat)
        monkeypatch.setattr(type(settings), "resolved_db_path", lambda self: tmp_path / "a.db")
        with open_store(tmp_path / "a.db", init=True) as store:
            for name in ("one.md", "two.md"):
                docs[name] = store.create_reference_document(
                    "main", name, str(tmp_path / name), "text/markdown", 10)
        monkeypatch.setattr(config, "load_settings", lambda *a, **k: settings)
        run = CliRunner().invoke(cli.app, ["references-refresh", "--reindex"])
        assert run.exit_code == 0, run.output

        settings = _settings(chat, own)                         # the switch
        before = len(own.requests)
        assert CliRunner().invoke(cli.app, ["references-refresh"]).exit_code == 0
        assert len(own.requests) == before, "an unchanged document is not indexed by itself"
        run = CliRunner().invoke(cli.app, ["references-refresh", "--reindex"])
        assert run.exit_code == 0 and "two.md: 1 pieces with small-embedder" in run.output
        assert own.paths().count("/v1/embeddings") == 2

        own._srv.lookup = lambda m, p: (500, {}, {})            # and a server that is away
        run = CliRunner().invoke(cli.app, ["references-refresh", "--reindex"])
        assert run.exit_code == 1 and "nothing was changed" in run.output
    with open_store(tmp_path / "a.db") as store:
        assert {d["status"] for d in store.list_reference_documents()} == {"READY"}


# ----------------------------------------------------------------- how urgent
def _mail(store, uid=1, text="請問什麼時候可以送到東京,謝謝你們的幫忙。" * 3):
    account = store.upsert_account("sales", "imap", "imap.example", 993, "s@example.test", "main")
    return store.insert_message(
        account_id=account, folder="INBOX", uid=uid, message_id=f"<m{uid}@x>", thread_id=f"t{uid}",
        from_addr="a@example.test", from_name="A", to_addrs="s@example.test", cc_addrs="",
        subject="Papers" if uid > 1 else "你好你好你好", received_at="2026-12-24T00:00:00+00:00", raw_html=b"",
        sanitized_text=text, has_attachments=0,
        link_count=0, quarantined=0, screening_status="CONTENT")


@pytest.mark.parametrize("clicked, tier", [(True, 1), (False, 3)])
def test_a_translation_somebody_clicked_goes_first(tmp_path, clicked, tier):
    with Server("chat") as chat, open_store(tmp_path / "a.db") as store:
        settings = _settings(chat)
        bridge = LMStudioBridge.from_settings(settings)
        mid = _mail(store)
        assert asyncio.run(translate.translate_message(
            store, bridge, settings, mid, on_request=clicked)) == "done"
    assert [r["body"]["priority"] for r in chat.requests if r["body"]] == [tier]


@pytest.mark.parametrize("status", [503, 507])
def test_a_translation_that_was_held_back_is_not_a_failed_try(tmp_path, status):
    with Server("chat") as chat, open_store(tmp_path / "a.db") as store:
        settings = _settings(chat)
        bridge = LMStudioBridge.from_settings(settings)
        mid = _mail(store)
        chat.route("POST", "/v1/chat/completions", status, HELD)
        for _ in range(4):
            assert asyncio.run(translate.translate_message(store, bridge, settings, mid)) \
                == "busy"
        assert store.get_translation(mid) is None
        assert len([r for r in chat.requests if r["body"]]) == 4, "one knock a pass"
        chat.route("POST", "/v1/chat/completions", 200, {"choices": [{"message": {"content": "??"}}]})
        assert asyncio.run(translate.translate_message(store, bridge, settings, mid)) == "failed"


def test_a_busy_server_is_left_alone_for_a_while(tmp_path, monkeypatch, caplog):
    from datetime import datetime, timedelta, timezone
    clock = [datetime(2026, 12, 24, 1, tzinfo=timezone.utc)]

    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    monkeypatch.setattr(translate, "datetime", Now)
    with Server("chat") as chat, open_store(tmp_path / "a.db") as store:
        settings = _settings(chat)
        settings.translation.enabled = True
        bridge = LMStudioBridge.from_settings(settings)
        _mail(store)
        chat.route("POST", "/v1/chat/completions", 503, HELD)
        for i in range(3 * 60 * 7):                    # seven hours of passes, 20 s apart
            if i % 180 == 5:                           # English mail needs no model: says nothing
                _mail(store, uid=100 + i, text="Hello, here are the papers you asked for. " * 3)
            asyncio.run(translate.run_pass(store, bridge, settings))
            clock[0] += timedelta(seconds=20)
        knocks = len([r for r in chat.requests if r["body"]])
        assert knocks == 42 and caplog.text.count("too busy to translate") == 1
        chat.route("POST", "/v1/chat/completions", 200, {"choices": [{"message": {"content": TRANSLATED}}]})
        clock[0] += timedelta(minutes=10)
        assert asyncio.run(translate.run_pass(store, bridge, settings)) == 1


@pytest.mark.parametrize("hosted_status, outcome, stored", [(400, "failed", True), (402, "busy", False)])
def test_a_busy_fallback_counts_only_when_the_hosted_model_is_out_too(
        tmp_path, hosted_status, outcome, stored):
    """A hosted model that refuses the first answer format is asked in the second one."""
    with Server("chat") as chat, Server("hosted") as hosted, open_store(tmp_path / "a.db") as store:
        settings = _settings(chat)
        bridge = LMStudioBridge.from_settings(settings)
        bridge.configure_cloud(base_url=hosted.url + "/v1", model="h", key="hk", extra_body={},
                               primary="api", fallback_to_local=True)
        hosted.route("POST", "/v1/chat/completions", hosted_status, {})
        chat.route("POST", "/v1/chat/completions", 503, HELD)
        mid = _mail(store)
        assert asyncio.run(translate.translate_message(store, bridge, settings, mid)) == outcome
        assert (store.get_translation(mid) is not None) is stored
    assert len(hosted.requests) == (2 if stored else 1)


def test_the_check_command_names_a_refused_address(monkeypatch):
    with Server("chat") as chat:
        settings = _settings(chat, embedding_base_url="https://api.example.com/v1")
        settings.llm.embedding_model = "chat"
        monkeypatch.setattr(config, "load_settings", lambda *a, **k: settings)
        run = CliRunner().invoke(cli.app, ["llm-check"])
        assert run.exit_code == 1 and "Embeddings are off" in run.output
        run = CliRunner().invoke(cli.app, ["references-refresh", "--reindex"])
        assert run.exit_code == 1 and "nothing was changed" in run.output


def test_the_references_page_asks_the_embedding_server(tmp_path):
    from mailforge.ui.pages.references import _index_document
    (tmp_path / "one.md").write_text("Opening hours are nine to five.", encoding="utf-8")
    with Server("chat", up=500) as chat, Server("small-embedder") as own, \
            open_store(tmp_path / "a.db", init=True) as store:
        doc = store.create_reference_document("main", "one.md", str(tmp_path / "one.md"), "text/markdown", 1)
        asyncio.run(_index_document(store, LMStudioBridge.from_settings(_settings(chat, own)), doc))
        assert store.get_reference_document(doc)["status"] == "READY"


def test_the_hold_of_one_call_does_not_stick():
    async def go(bridge, chat):
        chat.route("POST", "/v1/chat/completions", 503, HELD)
        await bridge.chat(MSG)
        first = held_back()
        chat.route("POST", "/v1/chat/completions", 200, {"choices": [{"message": {"content": "ok"}}]})
        await bridge.chat(MSG)
        return first, held_back()
    with Server("chat") as chat:
        assert asyncio.run(go(LMStudioBridge.from_settings(_settings(chat)), chat)) == (True, False)


def test_the_assistant_page_is_a_person_waiting():
    assert "priority=PRIORITY_PERSON" in Path(assistant.__file__).read_text(encoding="utf-8")
