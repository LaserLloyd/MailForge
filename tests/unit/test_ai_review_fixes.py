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
    from mailforge.ai import choice as ch
    from mailforge.llm.bridge import LMStudioBridge

    s = Settings()
    assert s.ai is not None and s.ai.backend == "hosted"
    assert LMStudioBridge.from_settings(s).primary == "api"
    # the owner turns the hosted provider off on the page (Local model); what they did not touch is kept
    ch.apply(s, ch.candidate(s, ch.Choice(level="local", local_url="http://localhost:1234/v1", local_model="m")))
    s.save(home)
    again = Settings()  # a restart
    assert again.llm.primary == "local"
    assert again.ai.backend == "local" and again.ai.fallback == "local"
    b = LMStudioBridge.from_settings(again)
    assert b.primary == "local" and not b.use_cloud and b.cloud_base_url == ""
    # and back on: the hosted values reach [ai] and [llm] too
    ch.apply(again, ch.candidate(again, ch.Choice(
        level="hosted", fallback="local", hosted="deepseek", hosted_url="https://api.deepseek.com/v1",
        hosted_model="deepseek-v4-flash")))
    again.save(home)
    third = Settings()
    assert third.ai.backend == "hosted" and third.ai.fallback == "local"
    assert third.ai.hosted.base_url == "https://api.deepseek.com/v1" and third.ai.hosted.model == "deepseek-v4-flash"
    assert third.llm.primary == "api" and third.llm.api_model == "deepseek-v4-flash"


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


# 6 ------------------------------------------------------------------------
NEEDS_OK = {"items": [{"id": 7, "label": "pay", "confidence": 0.9, "reason": "invoice"}]}
MAIL = {"id": 7, "from": "Shop <orders@example.test>", "subject": "Invoice 12", "attachments": [],
        "excerpt": "Please pay 12,000 JPY.", "screening_status": "CONTENT"}


def _oa(base, level="local", key="k"):
    from mailforge.ai.openai_compat import OpenAICompatBackend

    return OpenAICompatBackend(level=level, remote=level != "local", base_url=base + "/v1", model="m1", key=key)


@pytest.fixture
def fresh_pauses():
    from mailforge.ai import registry

    registry.reset_plan_pauses()
    yield
    registry.reset_plan_pauses()


def test_hosted_429_tries_the_local_fallback(fresh_pauses):
    from mailforge.ai.registry import BackendChain

    with FakeAI() as hosted, FakeAI() as local:
        chain = BackendChain(_oa(hosted.url, "hosted"), _oa(local.url, "local", ""))
        hosted.push("/v1/chat/completions", 429, {"error": {"message": "Rate limit reached, slow down"}})
        local.push("/v1/chat/completions", 200, openai_answer(NEEDS_OK))
        res = run(chain.run_task("needs", {"items": [MAIL]}))
        assert res.ok and res.backend.startswith("local:") and len(hosted.requests) == 1
        # a 503 hold from the same hosted server is still waited out, not walked around
        hosted.push("/v1/chat/completions", 503, {"error": "priority_hold"})
        n = len(local.requests)
        assert run(chain.run_task("needs", {"items": [MAIL]})).reason == "busy" and len(local.requests) == n
        # both busy -> the no-AI path (data None)
        hosted.push("/v1/chat/completions", 429, {})
        local.push("/v1/chat/completions", 429, {})
        assert run(chain.run_task("needs", {"items": [MAIL]})).data is None


def test_plan_pause_is_shared_by_every_chain(fresh_pauses):
    from mailforge.ai.registry import BackendChain

    clock = {"t": 100.0}
    with FakeAI() as hosted:
        a = BackendChain(_oa(hosted.url, "hosted"), None, clock=lambda: clock["t"])
        b = BackendChain(_oa(hosted.url, "hosted"), None, clock=lambda: clock["t"])  # another chain object, same endpoint
        hosted.push("/v1/chat/completions", 402, {})
        assert run(a.run_task("needs", {"items": [MAIL]})).reason == "plan_limit"
        res = run(b.run_task("needs", {"items": [MAIL]}))
        assert res.reason == "plan_limit" and len(hosted.requests) == 1  # b never asked
        clock["t"] += 4000
        hosted.push("/v1/chat/completions", 200, openai_answer(NEEDS_OK))
        assert run(b.run_task("needs", {"items": [MAIL]})).ok


@pytest.mark.parametrize("status,body,limit", [
    (429, {"error": {"message": "You exceeded your current quota, check your plan"}}, True),
    (429, {"error": {"message": "insufficient balance"}}, True),
    (429, {"error": {"message": "Your plan window is used up"}}, True),
    (429, {"error": {"message": "Rate limit reached for requests"}}, False),
    (429, {"error": {"message": "Too many requests; see the explanation in the docs"}}, False),
    (402, {}, True),
])
def test_plan_limit_markers_in_429_bodies(status, body, limit):
    from mailforge.ai._http import map_status
    from mailforge.ai.base import BackendBusy, PlanLimitReached

    err = map_status(status, body)
    assert isinstance(err, PlanLimitReached) == limit
    if not limit:
        assert isinstance(err, BackendBusy)


@pytest.mark.parametrize("base_resp,limit", [
    ({"status_code": 1008, "status_msg": "insufficient balance"}, True),
    ({"status_code": 2056, "status_msg": "usage limit exceeded (2056)"}, True),
    ({"status_code": 1999, "status_msg": "your plan quota is spent"}, True),
    ({"status_code": 1002, "status_msg": "rate limit"}, False),
    ({"status_code": 0, "status_msg": "success"}, False),
])
def test_http_200_with_a_provider_error_body_is_a_plan_limit(base_resp, limit):
    with FakeAI() as srv:
        body = {"choices": [{"message": {"content": "{}"}}], "base_resp": base_resp} if base_resp["status_code"] == 0 \
            else {"base_resp": base_resp}
        srv.push("/v1/chat/completions", 200, body)
        res = run(_oa(srv.url, "hosted").run(__import__("mailforge.ai.tasks", fromlist=["x"]).get_task("needs"), {"items": [MAIL]}))
        assert (res.reason == "plan_limit") == limit, res
        t = None
        if limit:
            srv.push("/v1/chat/completions", 200, body)
            t = run(_oa(srv.url, "hosted").test())
            assert t.plan_limit


# 7 ------------------------------------------------------------------------
@pytest.mark.parametrize("url,ok", [
    ("https://api.example.test/v1", True),
    ("http://127.0.0.1:8080/v1", True),
    ("http://localhost:8080/v1", True),
    ("http://[::1]:8080/v1", True),
    ("http://192.0.2.20:1234/v1", False),
    ("http://198.51.100.5/v1", False),
    ("http://box.local/v1", False),
    ("http://api.example.test/v1", False),
    ("ftp://api.example.test/v1", False),
    ("https://user:pw@api.example.test/v1", False),
])
def test_hosted_and_platform_urls_are_https_except_loopback(url, ok):
    from mailforge.ai.registry import resolve
    from mailforge.ai.none import NoneBackend
    from mailforge.llm.bridge import LMStudioBridge

    for ai in (
        AiSettings(backend="hosted", hosted={"base_url": url, "model": "m"}),
        AiSettings(backend="platform", platform={"base_url": url, "model": "m"}),
    ):
        chain = resolve(Settings(ai=ai), key_for=lambda level, a: "k")
        assert (not isinstance(chain.primary, NoneBackend)) == ok, (ai.backend, url)
        if not ok:
            assert "https" in chain.problem or "URL" in chain.problem
        b = LMStudioBridge.from_settings(Settings(ai=ai))
        if not ok:  # the older chat paths never send the key to such an address either
            assert not b.use_cloud and b.cloud_base_url == ""
    # the local backend keeps its own rule: a LAN address over http is fine
    local = resolve(Settings(ai=AiSettings(backend="local", local={"base_url": "http://192.0.2.20:1234/v1"})))
    assert not isinstance(local.primary, NoneBackend)


# 8 ------------------------------------------------------------------------
def test_answer_is_content_only_and_caps_leave_room_for_thinking():
    from mailforge.ai.tasks import TASK_NAMES, get_task

    for name in TASK_NAMES:
        assert get_task(name).max_output_tokens >= 2000, name
    task = get_task("needs")
    with FakeAI() as srv:
        # the JSON sits only in reasoning_content: never taken as the answer
        thinking = {"choices": [{"message": {"content": "", "reasoning_content": '{"items": []}'}}]}
        srv.push("/v1/chat/completions", 200, thinking)
        srv.push("/v1/chat/completions", 200, thinking)
        res = run(_oa(srv.url, "hosted").run(task, {"items": [MAIL]}))
        assert res.data is None and res.reason == "invalid"
        # reasoning_split: the answer stays in content, the thinking elsewhere
        ok = {"choices": [{"message": {"content": '{"items": []}', "reasoning_details": [{"text": "hmm"}]}}]}
        srv.push("/v1/chat/completions", 200, ok)
        assert run(_oa(srv.url, "hosted").run(task, {"items": [MAIL]})).ok
        assert srv.requests[-1]["body"]["max_tokens"] >= 2000


# 10 -----------------------------------------------------------------------
def test_response_size_is_capped():
    from mailforge.ai import _http
    from mailforge.ai.tasks import get_task

    assert _http.MAX_RESPONSE_BYTES == 4 * 1024 * 1024
    with FakeAI() as srv:
        huge = {"choices": [{"message": {"content": "x" * (_http.MAX_RESPONSE_BYTES + 10)}}]}
        srv.push("/v1/chat/completions", 200, huge)
        res = run(_oa(srv.url, "hosted").run(get_task("needs"), {"items": [MAIL]}))
        assert res.data is None and res.reason == "unavailable" and "large" in res.detail
        srv.push("/v1/chat/completions", 200, openai_answer(NEEDS_OK))
        assert run(_oa(srv.url, "hosted").run(get_task("needs"), {"items": [MAIL]})).ok


def test_returned_ids_must_be_ids_that_were_sent():
    from mailforge.ai.tasks import get_task

    two = [dict(MAIL, id=7), dict(MAIL, id=8)]
    answer = {"items": [
        {"id": 7, "label": "pay", "confidence": 0.9, "reason": ""},
        {"id": 999, "label": "junk", "confidence": 0.9, "reason": "invented"},
        {"id": 7, "label": "fyi", "confidence": 0.9, "reason": "duplicate"},
        {"id": 8, "label": "reply", "confidence": 0.9, "reason": ""},
    ]}
    with FakeAI() as srv:
        srv.push("/v1/chat/completions", 200, openai_answer(answer))
        res = run(_oa(srv.url, "hosted").run(get_task("needs"), {"items": two}))
        assert res.ok
        assert [(i["id"], i["label"]) for i in res.data["items"]] == [(7, "pay"), (8, "reply")]
        # nothing the model said refers to a sent mail: no result
        srv.push("/v1/chat/completions", 200, openai_answer({"items": [{"id": 5, "label": "pay", "confidence": 0.9}]}))
        srv.push("/v1/chat/completions", 200, openai_answer({"items": [{"id": 5, "label": "pay", "confidence": 0.9}]}))
        res = run(_oa(srv.url, "hosted").run(get_task("needs"), {"items": two}))
        assert res.data is None and res.reason == "invalid"


def test_unknown_ai_keys_are_logged_not_silently_ignored(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="mailforge.config")
    ai = AiSettings.model_validate({
        "backend": "local", "bakend_typo": 1,
        "hosted": {"model": "m", "modle": "x", "secret_looking": "do-not-print-this-value"},
        "features": {"tagz": True},
    })
    assert ai.backend == "local"  # still read, the unknown keys ignored
    text = caplog.text
    assert "bakend_typo" in text and "modle" in text and "tagz" in text and "secret_looking" in text
    assert "do-not-print-this-value" not in text  # key names only, never values
    caplog.clear()
    AiSettings.model_validate({"backend": "none"})
    assert caplog.text == ""
