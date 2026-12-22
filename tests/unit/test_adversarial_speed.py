"""Hostile text must cost time in proportion to its size.

Every pattern that reads mail (or a model's answer about mail) runs here on the texts that
made earlier versions quadratic: minutes to hours, against a fraction of a second now. In a
child process, because a running regex cannot be interrupted. Ingest keeps 200,000
characters of a body; ``MAILFORGE_HOSTILE_CHARS=1000000 pytest -s`` measures 1 MB.
"""

from __future__ import annotations

import os
import subprocess
import sys

SCRIPT = r'''
import sys, time
from mailforge.drafting import notes
from mailforge.llm import bridge, frames, structured
from mailforge.security import guardrails, logging_filter, presidio, prompt_guard, secrets_scan, inbound_screening
from mailforge.security import _link_hosts
from mailforge.triage import needs, tags

def rep(unit, n=N): return unit * (n // len(unit))
ATOMS = ["<", "< ", "<" + " " * 200, "```", "```\n", "a-", "a.", "a@", "a@a.", "1", "1 ", " ", "\n", "\n>", "eyJ-", "eyJa.",
         "-----BEGIN ", "ignore ", "ignora ", "</UNTRUSTED", "<|", "[", "https://", "a://", "rue a ", "12 a ", "無視", "x_"]
whole = {
    "prompt_guard": prompt_guard._heuristic_score, "secrets": secrets_scan._heuristic_scan,
    "pii": presidio.detect_pii, "guardrails": guardrails._heuristic_scan, "log_redact": logging_filter.redact,
    "note_redact": notes.redact, "own_words": notes.own_words, "defang": frames.defang,
    "chat_tokens": frames.defang_chat_tokens, "coerce": structured.coerce_dict, "link_hosts": _link_hosts,
    "tags": lambda t: tags.tag_message(subject=t, text="receipt " + t, from_addr="a@b.example"),
    "needs": lambda t: (needs.first_sentence(t), needs.asks_something(t, t), needs.clean_line(t)),
    "screening": lambda t: inbound_screening.assess_inbound(mode="content_only", from_addr="a@b.example", subject=t, text=t, from_name=t),
}
extra = {
    "think": (bridge._strip_think, [rep("<think>"), rep("<think>") + "</think>"]),
    "private_key": (secrets_scan._heuristic_scan, ["-----BEGIN" + " " * N]),
    "invoice_subject": (whole["tags"], [rep("invoice ")]),
    "classroom": (whole["screening"], [rep("class invitation:")]),
}
worst = {}
for name, (fn, texts) in {**{k: (f, [rep(a) for a in ATOMS] + [a + " " * N for a in ("<", "```", "ignore", "password")])
                              for k, f in whole.items()}, **extra}.items():
    for t in texts:
        t0 = time.process_time(); fn(t); dt = time.process_time() - t0
        if dt > worst.get(name, (0, ""))[0]:
            worst[name] = (dt, t[:12])
        if dt > LIMIT:
            print("TOO SLOW", name, ascii(t[:12]), round(dt, 1)); sys.exit(1)
for k, (dt, a) in sorted(worst.items(), key=lambda kv: -kv[1][0]):
    print(f"{k:16s} {dt:6.2f} s  {ascii(a)}")
'''


def test_hostile_text_is_scanned_in_linear_time():
    size = int(os.environ.get("MAILFORGE_HOSTILE_CHARS", "200000"))
    limit = max(8, size // 50_000)  # CPU seconds for one text: the mildest quadratic one took over a minute
    done = subprocess.run([sys.executable, "-c", f"N, LIMIT = {size}, {limit}\n{SCRIPT}"], capture_output=True, text=True, timeout=1800 if size > 200_000 else 540)
    print(done.stdout)
    assert done.returncode == 0, done.stdout + done.stderr[-2000:]
