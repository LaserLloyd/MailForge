"""The headless service: Ctrl-C ends it, and one helper that dies does not."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"

SCRIPT = textwrap.dedent("""
    import asyncio, logging, signal, threading, time
    logging.basicConfig(level=logging.ERROR)
    from mailforge import runtime, translate
    from mailforge.triage import model_tagger, needs_ai

    async def broken(*_a, **_k):
        raise RuntimeError("helper died")

    async def idle(*_a, **_k):
        await asyncio.sleep(3600)

    translate.run_forever = broken
    model_tagger.run_forever = needs_ai.run_forever = idle
    runtime._make_bridge = lambda _s: None

    def ctrl_c():
        time.sleep(3)
        print("ALIVE", flush=True)
        signal.raise_signal(signal.SIGINT)

    threading.Thread(target=ctrl_c, daemon=True).start()
    try:
        runtime.run_serve(start_ui=False)
    except KeyboardInterrupt:
        pass
    print("STOPPED", flush=True)
""")


def test_headless_survives_a_dead_helper_and_stops_on_ctrl_c(tmp_path):
    env = {
        **os.environ, "MAILFORGE_HOME": str(tmp_path / "home"), "MAILFORGE_NO_LISTENERS": "1",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "PYTHONPATH": os.environ.get("MAILFORGE_TEST_SRC", str(SRC)),
    }
    start = time.monotonic()
    out = subprocess.run([sys.executable, "-c", SCRIPT], env=env, capture_output=True, text=True,
                         timeout=60)
    assert out.stdout.split() == ["ALIVE", "STOPPED"], out.stderr[-2000:]
    assert "helper died" in out.stderr
    assert time.monotonic() - start < 45
