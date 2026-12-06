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
