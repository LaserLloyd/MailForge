"""Review fixes for S7a: the old settings page and the [ai] table agree, the
bridge honours every level, migrate is careful, and the backends fail closed."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _fakeai import FakeAI, openai_answer  # noqa: E402

from mailforge.config import AiSettings, Settings  # noqa: E402


def run(coro):
    return asyncio.run(coro)


HOSTED_CFG = """
[llm]
primary = "api"
api_preset = "minimax"
api_base_url = "https://api.minimax.io/v1"
api_model = "MiniMax-M3.1-Flash"
fallback_to_local = true

[ai]
backend = "hosted"
fallback = "local"

[ai.local]
base_url = "http://127.0.0.1:1234/v1"
model = "loc"

[ai.hosted]
preset = "minimax"
base_url = "https://api.minimax.io/v1"
model = "MiniMax-M3.1-Flash"
key_env = "S7A_NO_SUCH_ENV"
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILFORGE_HOME", str(tmp_path))
    cfg = tmp_path / "config" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(HOSTED_CFG, encoding="utf-8")
    cfg.chmod(0o600)
    monkeypatch.setitem(Settings.model_config, "toml_file", str(cfg))
    return cfg


# 1 ------------------------------------------------------------------------
def test_settings_page_save_keeps_ai_table_in_step(home):
    from mailforge.llm.bridge import LMStudioBridge
    from mailforge.ui.pages.settings.ai import apply_backend_choice

    s = Settings()
    assert s.ai is not None and s.ai.backend == "hosted"
    assert LMStudioBridge.from_settings(s).primary == "api"
    # the owner turns the hosted provider off on the page
    apply_backend_choice(s, primary="local", preset="custom", url="", model="", fallback=False)
    s.save(home)
    again = Settings()  # a restart
    assert again.llm.primary == "local"
    assert again.ai.backend == "local" and again.ai.fallback == "none"
    b = LMStudioBridge.from_settings(again)
    assert b.primary == "local" and not b.use_cloud and b.cloud_base_url == ""
    # and back on: the hosted values reach [ai] too
    apply_backend_choice(again, primary="api", preset="deepseek", url="https://api.deepseek.com/v1",
                         model="deepseek-v4-flash", fallback=True)
    again.save(home)
    third = Settings()
    assert third.ai.backend == "hosted" and third.ai.fallback == "local"
    assert third.ai.hosted.base_url == "https://api.deepseek.com/v1" and third.ai.hosted.model == "deepseek-v4-flash"


# 2 ------------------------------------------------------------------------
NEEDS_REPLY = {"is_english": True, "source_language": "English", "subject": "", "body": ""}


def _llm_pointing_at(hosted_url: str, local_url: str) -> dict:
    return {
        "primary": "api", "api_base_url": hosted_url + "/v1", "api_model": "hm",
        "lm_studio_host": local_url.removeprefix("http://"), "chat_model": "lm",
    }


class _Store:
    def __init__(self):
        self.saved = []

    def get_message(self, _id):
        return {"subject": "Bonjour", "sanitized_text": "Merci beaucoup pour votre commande de hier.",
                "quarantined": 0, "purged_at": None, "screening_status": "CLEAN"}

    def save_translation(self, *a, **k):
        self.saved.append((a, k))


@pytest.mark.parametrize("level", ["none", "platform"])
def test_old_callers_never_reach_the_hosted_route(level, monkeypatch):
    from mailforge.llm.bridge import LMStudioBridge
    from mailforge.translate import translate_message

    monkeypatch.setenv("MAILFORGE_CLOUD_API_KEY", "k-hosted")
    with FakeAI() as hosted, FakeAI() as local:
        ai = {"backend": level, "fallback": "none",
              "local": {"base_url": local.url + "/v1", "model": "lm"}}
        s = Settings(llm=_llm_pointing_at(hosted.url, local.url), ai=ai)
        b = LMStudioBridge.from_settings(s)
        assert not b.use_cloud or b.cloud_base_url != hosted.url + "/v1"
        out = run(b.chat_structured([{"role": "user", "content": "x"}], {"type": "object"}))
        status = run(translate_message(_Store(), b, s, 1, on_request=True))
        assert hosted.requests == [], level
        if level == "none":
            assert out == {} and local.requests == [] and status == "unavailable"
            assert run(b.chat([{"role": "user", "content": "x"}])) == "" and not b.is_up()


def test_platform_level_uses_the_platform_endpoint(monkeypatch):
    from mailforge.llm.bridge import LMStudioBridge

    monkeypatch.setenv("S7A_PLATFORM_KEY", "k-plat")
    with FakeAI() as plat, FakeAI() as hosted, FakeAI() as local:
        plat.push("/v1/chat/completions", 200, openai_answer({"ok": 1}))
        ai = {"backend": "platform", "fallback": "none", "local": {"base_url": local.url + "/v1"},
              "platform": {"base_url": plat.url + "/v1", "model": "pm", "key_env": "S7A_PLATFORM_KEY"}}
        b = LMStudioBridge.from_settings(Settings(llm=_llm_pointing_at(hosted.url, local.url), ai=ai))
        assert b.use_cloud and b.cloud_base_url == plat.url + "/v1" and b.cloud_model == "pm"
        assert run(b.chat([{"role": "user", "content": "x"}])) != ""
        assert len(plat.requests) == 1 and hosted.requests == []
        assert plat.requests[0]["headers"]["Authorization"] == "Bearer k-plat"


# 5 ------------------------------------------------------------------------
def test_unlabelled_mail_is_withheld_from_remote_backends():
    from mailforge.ai import prompt_rules
    from mailforge.ai.openai_compat import OpenAICompatBackend
    from mailforge.ai.tasks import get_task

    bare = {"id": 1, "from": "a@example.test", "subject": "s", "excerpt": "text"}  # no screening_status
    task = get_task("needs")
    assert prompt_rules.build_messages(task, {"items": [bare]}) is None  # fail closed by default
    assert prompt_rules.build_messages(task, {"items": [bare]}, remote=True) is None
    assert prompt_rules.build_messages(task, {"items": [bare]}, remote=False) is not None  # local: as before
    with FakeAI() as srv:
        hosted = OpenAICompatBackend(level="hosted", remote=True, base_url=srv.url + "/v1", model="m", key="k")
        res = run(hosted.run(task, {"items": [bare]}))
        assert res.reason == "nothing_to_send" and srv.requests == []
        # the connection test sends only its own fictional mail, which is labelled
        srv.push("/v1/chat/completions", 200, openai_answer({"items": [{"id": 1, "label": "pay", "confidence": 0.5}]}))
        assert run(hosted.test()).passed and len(srv.requests) == 1
