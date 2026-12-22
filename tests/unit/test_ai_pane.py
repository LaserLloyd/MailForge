"""The AI settings pane (S7b), below the page: what a choice writes, what may be saved,
what the disclosure says, and that "No AI" makes no model call at all. Fakes only."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakeai import FakeAI, anthropic_answer, openai_answer  # noqa: E402

from mailforge.ai import choice as ch  # noqa: E402
from mailforge.ai import health  # noqa: E402
from mailforge.ai.registry import BackendChain, resolve  # noqa: E402
from mailforge.config import AiSettings, Settings  # noqa: E402
from mailforge.llm.bridge import LMStudioBridge  # noqa: E402
from mailforge.ui import settings_kit as kit  # noqa: E402
from mailforge.ui.pages.settings import ai as pane  # noqa: E402


def run(coro):
    return asyncio.run(coro)


NEEDS_OK = {"items": [{"id": 1, "label": "pay", "confidence": 0.8, "reason": "invoice"}]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp_path))
    cfg = tmp_path / "config" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[llm]\nprimary = "local"\n', encoding="utf-8")
    cfg.chmod(0o600)
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    monkeypatch.setattr("mailforge.llm.providers.resolve_api_key", lambda _c: "")
    monkeypatch.setattr("mailforge.llm.providers.resolve_platform_key", lambda _e="": "")
    health.reset()
    return cfg


# ----------------------------------------------------------------- hosted Save needs Test + disclosure
def test_hosted_save_requires_test(home):
    s = Settings()
    c = ch.Choice(level="hosted", hosted="custom-anthropic", hosted_url="http://127.0.0.1:9", hosted_model="m")
    cand = ch.candidate(s, c)
    fp = ch.fingerprint(cand, "k1")
    gate = ch.Gate()
    assert "Run Test first" in ch.may_save(cand, fp, gate)  # nothing done yet
    gate.tested = fp
    assert "Confirm what is sent" in ch.may_save(cand, fp, gate)  # tested, not confirmed
    gate.confirmed = fp
    assert ch.may_save(cand, fp, gate) == ""
    # any change after the test makes it a different choice: the test must be run again
    other = ch.candidate(s, ch.Choice(level="hosted", hosted="custom-anthropic", hosted_url="http://127.0.0.1:9",
                                      hosted_model="m2"))
    assert "Run Test first" in ch.may_save(other, ch.fingerprint(other, "k1"), gate)
    assert "Run Test first" in ch.may_save(cand, ch.fingerprint(cand, "k2"), gate)  # a new key too
    # the levels that keep text on this machine are never gated
    for level in ("none", "local"):
        cand = ch.candidate(s, ch.Choice(level=level, local_url="http://localhost:1234/v1"))
        assert ch.may_save(cand, ch.fingerprint(cand), ch.Gate()) == ""
    # platform is gated like hosted
    plat = ch.candidate(s, ch.Choice(level="platform", platform_url="http://127.0.0.1:9", platform_model="agent"))
    assert ch.may_save(plat, ch.fingerprint(plat), ch.Gate()) != ""


def test_a_passed_test_through_the_fake_unlocks_exactly_that_choice(home):
    with FakeAI() as fake:
        fake.push("/v1/messages", 200, anthropic_answer(NEEDS_OK))
        s = Settings()
        cand = ch.candidate(s, ch.Choice(level="hosted", hosted="custom-anthropic", hosted_url=fake.url,
                                         hosted_model="claude-x"))
        backend = ch.backend_for(cand, "typed-key")
        ok, text = pane.test_summary(run(backend.test()))
        assert ok and "answered with valid JSON" in text
        assert fake.requests[0]["headers"]["x-api-key"] == "typed-key"
        assert "example.test" in json.dumps(fake.requests[0]["body"])  # the made-up mail, nothing real
        # a refused key is said in words and passes nothing
        fake.push("/v1/messages", 401, {"error": "no"})
        ok, text = pane.test_summary(run(backend.test()))
        assert not ok and "refused the key" in text
        fake.push("/v1/messages", 402, {"error": "no"})
        ok, text = pane.test_summary(run(backend.test()))
        assert not ok and text.startswith("Plan limit reached")


def test_candidate_refuses_what_cannot_work(home):
    s = Settings()
    with pytest.raises(ValueError, match="https"):
        ch.candidate(s, ch.Choice(level="hosted", hosted="custom", hosted_url="http://example.com/v1", hosted_model="m"))
    with pytest.raises(ValueError, match="model"):
        ch.candidate(s, ch.Choice(level="hosted", hosted="custom", hosted_url="https://example.com/v1"))
    with pytest.raises(ValueError, match="address"):
        ch.candidate(s, ch.Choice(level="hosted", hosted="custom", hosted_model="m"))
    with pytest.raises(ValueError, match="local server"):
        ch.candidate(s, ch.Choice(level="local", local_url="not a url"))
    with pytest.raises(ValueError, match="address"):
        ch.candidate(s, ch.Choice(level="platform", platform_model="m"))
    # a preset fills what is left empty
    cand = ch.candidate(s, ch.Choice(level="hosted", hosted="minimax"))
    assert cand.hosted.preset == "minimax" and cand.hosted.extra_body == {"reasoning_split": True}


# ----------------------------------------------------------------- disclosure
def test_disclosure_lists_fields(home):
    s = Settings()
    cand = ch.candidate(s, ch.Choice(level="hosted", hosted="anthropic", hosted_model="claude-x", price_in=3.0,
                                     price_out=15.0))
    d = ch.disclosure_lines(ch.backend_for(cand, "k"))
    assert d["remote"] and d["host"] == "api.anthropic.com"
    text = " | ".join(d["fields"])
    for needle in ("sender name and address (up to", "subject (up to", "the first 700 characters of the message text",
                   "attachment file names (up to", "your style notes", "your own sent replies", "reference notes"):
        assert needle in text, needle
    assert "never sent" in d["never"] and "Quarantined" in d["never"]
    assert d["per100"] is not None and 0 < d["per100"] < 5  # priced per 100 mails from the entered prices
    unpriced = ch.disclosure_lines(ch.backend_for(ch.candidate(s, ch.Choice(level="hosted", hosted="minimax")), "k"))
    assert unpriced["per100"] is None
    plat = ch.candidate(s, ch.Choice(level="platform", platform_url="https://platform.example.com/v1", platform_model="a"))
    pd = ch.disclosure_lines(ch.backend_for(plat, "k"))
    assert any("memory" in n for n in pd["notes"])  # the platform may keep the text
    loc = ch.disclosure_lines(ch.backend_for(ch.candidate(s, ch.Choice(level="local", local_url="http://localhost:1234/v1"))))
    assert not loc["remote"] and loc["per100"] is None


# ----------------------------------------------------------------- persistence across reload
@pytest.mark.parametrize("level,kw", [
    ("none", {}),
    ("local", {"local_url": "http://models.example.test:1234/v1", "local_model": "qwen"}),
    ("hosted", {"hosted": "deepseek", "fallback": "local"}),
    ("hosted", {"hosted": "anthropic", "hosted_model": "claude-x"}),
    ("platform", {"platform_url": "https://platform.example.com/v1", "platform_model": "agent-1"}),
])
def test_switching_levels_persists_across_reload(home, level, kw):
    s = Settings()
    ch.apply(s, ch.candidate(s, ch.Choice(level=level, **kw)))
    s.save(home)
    again = Settings()  # a restart: the page and the bridge both read this
    assert again.ai is not None and again.ai.backend == level
    assert pane.status_line(again.ai)[1]
    b = LMStudioBridge.from_settings(again)
    assert b.ai_disabled == (level == "none")
    if level == "hosted" and kw.get("hosted") == "deepseek":
        assert again.ai.fallback == "local" and again.llm.primary == "api" and again.llm.api_preset == "deepseek"
    if level == "local":
        assert again.llm.lm_studio_host == "models.example.test:1234" and again.llm.chat_model == "qwen"
    assert again.tagging.model_route == "local"  # saving a level never moves the owner's tagging route
    # and the page's own choice of what to show agrees
    assert ch.hosted_choice_of(again.ai) == kw.get("hosted", ch.hosted_choice_of(again.ai))


def test_a_failed_save_puts_everything_back(home, monkeypatch):
    s = Settings()
    before = s.model_dump(mode="json")

    snap = ch.snapshot(s)
    cand = ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek"))
    def boom(self, *a, **k):
        raise OSError("disk is full")

    monkeypatch.setattr(Settings, "save", boom)
    with pytest.raises(kit.SaveError, match="disk is full"):
        kit.persist(s, lambda: ch.apply(s, cand), lambda: ch.restore(s, snap))
    assert s.model_dump(mode="json") == before


def test_feature_switch_keeps_the_older_keys_in_step(home):
    s = Settings()
    ch.apply(s, ch.candidate(s, ch.Choice(level="local", local_url="http://localhost:1234/v1")))
    cur = s.ai.model_copy(deep=True)
    cur.features.tags, cur.features.translation = True, False
    ch.apply(s, cur)
    assert s.tagging.model_enabled is True and s.translation.enabled is False
    s.save(home)
    again = Settings()
    assert again.ai.features.tags and not again.ai.features.translation and not again.translation.enabled


def test_security_values_are_untouched_by_a_save(home):
    s = Settings()
    before = s.security.model_dump(mode="json")
    ch.apply(s, ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek")))
    s.save(home)
    assert Settings().security.model_dump(mode="json") == before


# ----------------------------------------------------------------- secret handling
def test_the_key_is_never_in_the_settings_file_or_the_status_line(home):
    s = Settings()
    cand = ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek", key="typed-key-for-test-only"))
    ch.apply(s, cand)
    s.save(home)
    assert "typed-key-for-test-only" not in home.read_text(encoding="utf-8")
    assert "typed-key-for-test-only" not in " ".join(pane.status_line(s.ai))
    be = ch.backend_for(cand, "typed-key-for-test-only")
    assert "typed-key-for-test-only" not in repr(be) and "typed-key-for-test-only" not in repr(be.disclosure())
    # the fingerprint does not carry it either
    assert "typed-key-for-test-only" not in ch.fingerprint(cand, "typed-key-for-test-only")


def test_platform_key_comes_from_the_environment_then_the_keyring(monkeypatch):
    from mailforge.llm import providers

    monkeypatch.setenv("S7B_PLATFORM_KEY", "env-key")
    assert providers.resolve_platform_key("S7B_PLATFORM_KEY") == "env-key"
    monkeypatch.delenv("S7B_PLATFORM_KEY")
    seen = {}

    class _S:
        def get_secret_value(self):
            return " ring-key "

    import mailforge.secrets as sec

    monkeypatch.setattr(sec, "get_secret", lambda kind, acct, **_kw: (seen.update(k=(kind, acct)) or _S()))
    assert providers.resolve_platform_key("S7B_PLATFORM_KEY") == "ring-key" and seen["k"] == ("llm", "platform")


# ----------------------------------------------------------------- No AI makes no model call
def test_none_makes_no_model_call(home):
    with FakeAI() as fake:
        s = Settings()
        s.llm.lm_studio_host = fake.url.removeprefix("http://")
        ch.apply(s, ch.candidate(s, ch.Choice(level="none")))
        b = LMStudioBridge.from_settings(s)
        assert b.ai_disabled
        msgs = [{"role": "user", "content": "hi"}]
        assert run(b.chat(msgs)) == ""
        assert run(b.chat_structured(msgs, {"type": "object"})) == {}
        assert run(b.embed(["text"])) == []
        assert run(b.list_models()) == []
        assert b.probe() is None and b.is_up() is False and run(b.is_up_async()) is False
        chain = resolve(s)
        for name in ("tag", "needs", "summary", "draft", "learn"):
            assert run(chain.run_task(name, {"items": []})).data is None
        assert fake.requests == [], "No AI must not reach any server, not even to probe it"


def test_the_bridge_follows_a_saved_choice_live(home):
    with FakeAI() as fake:
        fake.push("/v1/chat/completions", 200, openai_answer({"ok": 1}))
        s = Settings()
        s.llm.lm_studio_host = fake.url.removeprefix("http://")
        b = LMStudioBridge.from_settings(s)
        ch.apply(s, ch.candidate(s, ch.Choice(level="none")))
        b.apply_settings(s)
        assert run(b.chat([{"role": "user", "content": "x"}])) == "" and fake.requests == []
        ch.apply(s, ch.candidate(s, ch.Choice(level="local", local_url=fake.url + "/v1", local_model="m1")))
        b.apply_settings(s)
        assert not b.ai_disabled and b.model_id == "m1" and b.ai_level == "local"
        assert run(b.chat([{"role": "user", "content": "x"}]))
        assert fake.requests and fake.requests[0]["body"]["model"] == "m1"
        ch.apply(s, ch.candidate(s, ch.Choice(level="hosted", hosted="custom", hosted_url="http://127.0.0.1:9/v1",
                                              hosted_model="h")))
        b.apply_settings(s)
        assert b.primary == "api" and b.cloud_model == "h" and b.ai_url == "http://127.0.0.1:9/v1"


# ----------------------------------------------------------------- the inbox degrades quietly
def test_a_failing_backend_marks_ai_unavailable_and_recovery_clears_it(home):
    with FakeAI() as fake:
        health.reset()
        chain = BackendChain(
            __import__("mailforge.ai.openai_compat", fromlist=["x"]).OpenAICompatBackend(
                level="local", remote=False, base_url=fake.url + "/v1", model="m"))
        payload = {"items": [{"id": 1, "from": "a <a@example.test>", "subject": "s", "attachments": [],
                              "screening_status": "CONTENT", "excerpt": "hello"}]}
        fake.push("/v1/chat/completions", 500, {"error": "down"})
        assert run(chain.run_task("needs", payload)).data is None
        assert health.unavailable()
        fake.push("/v1/chat/completions", 200, openai_answer(NEEDS_OK))
        assert run(chain.run_task("needs", payload)).ok
        assert not health.unavailable()
    health.reset()


def test_tcp_reachable_is_only_a_connect():
    with FakeAI() as fake:
        assert health.tcp_reachable(fake.url) is True
        assert fake.requests == []  # nothing was asked of it
    health.reset()
    assert health.tcp_reachable("http://127.0.0.1:9") is False
    health.reset()


def test_status_line_says_where_text_goes(home):
    none = AiSettings(backend="none")
    assert pane.status_line(none)[0] == "info" and "no mail text is sent" in pane.status_line(none)[1]
    loc = AiSettings(backend="local")
    assert pane.status_line(loc)[0] == "ok" and "stays on your network" in pane.status_line(loc)[1]
    host = AiSettings(backend="hosted", fallback="local")
    host.hosted.preset, host.hosted.model = "minimax", "m"
    state, text = pane.status_line(host)
    assert state == "warn" and "api.minimax.io" in text and "never held or quarantined" in text and "local model" in text
    plat = AiSettings(backend="platform")
    plat.platform.base_url = "https://p.example.com/v1"
    assert "sessions and memory" in pane.status_line(plat)[1]


def test_a_visit_to_a_level_without_fallback_keeps_the_stored_fallback(home):
    s = Settings()
    ch.apply(s, ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek", fallback="local")))
    for level in ("local", "none"):
        ch.apply(s, ch.candidate(s, ch.Choice(level=level, fallback=s.ai.fallback, local_url="http://m.example.test:1/v1",
                                              local_model="q")))
        assert s.ai.fallback == "local", level
    ch.apply(s, ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek", fallback=s.ai.fallback)))
    assert s.ai.fallback == "local"
    ch.apply(s, ch.candidate(s, ch.Choice(level="hosted", hosted="deepseek", fallback="none")))
    assert s.ai.fallback == "none"  # a remote level still honours an explicit "none"


@pytest.mark.parametrize("route", ["local", "api"])
def test_saving_a_level_never_changes_the_tagging_route(home, route):
    s = Settings()
    s.tagging.model_route = route
    for kw in ({"level": "hosted", "hosted": "deepseek"}, {"level": "none"},
               {"level": "local", "local_url": "http://m.example.test:1/v1", "local_model": "q"},
               {"level": "platform", "platform_url": "https://p.example.com/v1", "platform_model": "a"}):
        ch.apply(s, ch.candidate(s, ch.Choice(**kw)))
        assert s.tagging.model_route == route, kw["level"]
