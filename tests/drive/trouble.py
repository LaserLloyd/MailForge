"""Break things around a running MailForge and look at what a person would see.

    python tests/drive/trouble.py HOME [part ...]      # parts: send keyring imap smtp model disk damage tabs

Needs Playwright with Chromium (``uv pip install playwright``), on top of the test
dependencies. HOME must be a new folder; everything in it is invented. Each line is PASS or FAIL with what
was seen; the exit code is the number of failures. See README.md beside this file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PORT = 23790
BASE = f"http://127.0.0.1:{PORT}"
fails = 0


def say(name: str, good: bool, seen: object = "") -> bool:
    global fails
    fails += not good
    print("PASS" if good else "FAIL", name, "|", str(seen).replace("\n", " ")[:260], flush=True)
    return good


def until(check, seconds: float, step: float = 0.25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = check()
        if got:
            return got
        time.sleep(step)
    return None


class World:
    def __init__(self, home: Path, *, small_disk: str = "") -> None:
        self.home, self.small_disk = home, small_disk
        if home.exists() and any(home.iterdir()) and not (home / "outside.log").exists():
            sys.exit(f"{home} is not empty and not from an earlier run: give a new folder")
        shutil.rmtree(home, ignore_errors=True)
        (home / "trouble").mkdir(parents=True)
        self.env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC"}
        self.log = open(home / "outside.log", "ab")
        self.outside = subprocess.Popen([sys.executable, str(HERE / "outside.py"), str(home)], env=self.env,
                                        stdout=self.log, stderr=self.log)
        assert until(lambda: (home / "outside.json").exists(), 30), "the outside did not start"
        self.service = None

    def start(self, wait: float = 60) -> float:
        argv = [sys.executable, str(HERE / "service.py"), str(self.home), str(PORT)]
        if self.small_disk:  # a file system of its own, too small on purpose
            (self.home / "mf").mkdir(exist_ok=True)
            argv = ["unshare", "-Urm", "sh", "-c",
                    f'mount -t tmpfs -o size={self.small_disk} tmpfs "$1/mf" && exec "$0" "$2" "$1" "$3"',
                    sys.executable, str(self.home), str(HERE / "service.py"), str(PORT)]
        t = time.monotonic()
        self.slog = open(self.home / "service.log", "ab")
        self.service = subprocess.Popen(argv, env=self.env, stdout=self.slog, stderr=self.slog)
        until(self.up, wait)
        return time.monotonic() - t

    def up(self) -> bool:
        if self.service.poll() is not None:
            return True
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=2)
        except urllib.error.HTTPError:
            return True
        except OSError:
            return False
        return True

    def stop(self, sig: int = signal.SIGTERM, wait: float = 90) -> float:
        t = time.monotonic()
        if self.service and self.service.poll() is None:
            self.service.send_signal(sig)
            try:
                self.service.wait(wait)
            except subprocess.TimeoutExpired:
                self.service.kill()
                self.service.wait()
                return float("inf")
        return time.monotonic() - t

    def close(self) -> None:
        self.stop(signal.SIGKILL)
        self.outside.kill()

    def trouble(self, what: str, mood: str = "") -> None:
        (self.home / "trouble" / what).write_text(mood, encoding="utf-8")

    @property
    def data(self) -> Path:
        root = f"/proc/{self.service.pid}/root" if self.small_disk else ""
        return Path(f"{root}{self.home}/mf/data")

    def sql(self, q: str, *a):
        if self.small_disk:  # only the service sees that file system, so ask from inside it
            code = ("import json,sqlite3,sys; c=sqlite3.connect(sys.argv[1],timeout=20); c.row_factory=sqlite3.Row; "
                    "print(json.dumps([dict(r) for r in c.execute(sys.argv[2])]))")
            got = subprocess.run(["nsenter", "-t", str(self.service.pid), "-U", "-m", "--preserve-credentials",
                                  sys.executable, "-c", code, str(self.home / "mf/data/agent.db"), q],
                                 capture_output=True, text=True, timeout=60)
            return json.loads(got.stdout) if got.returncode == 0 else []
        c = sqlite3.connect(self.data / "agent.db", timeout=20)
        c.row_factory = sqlite3.Row
        try:
            rows = c.execute(q, a).fetchall()
            c.commit()
            return rows
        finally:
            c.close()

    def received(self) -> list[dict]:
        p = self.home / "received.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def health(self) -> dict:
        try:
            return json.load(urllib.request.urlopen(BASE + "/healthz", timeout=5))
        except urllib.error.HTTPError as e:
            return json.load(e)

    def new_log(self) -> str:
        text = (self.home / "service.log").read_text(encoding="utf-8", errors="replace")
        got, self._at = text[getattr(self, "_at", 0):], len(text)
        return got

    def signed_in(self, browser):
        key = (self.data / "private/ui_launcher_key").read_text(encoding="utf-8").strip()
        ctx = browser.new_context(viewport={"width": 1280, "height": 850})
        page = ctx.new_page()
        page.goto(f"{BASE}/launch?k={key}")
        page.wait_for_timeout(1500)
        return page


def compose(page, to: str, subject: str, *, send: bool = True) -> None:
    page.goto(BASE + "/compose")
    page.wait_for_timeout(1200)
    page.get_by_label("To", exact=True).fill(to)
    page.get_by_label("Subject", exact=True).fill(subject)
    page.locator("textarea").first.fill("This is an invented message.")
    page.wait_for_timeout(500)
    if send:
        confirm(page)


def confirm(page) -> None:
    page.locator("[data-testid=editor-send]").first.click()
    page.locator("[data-testid=presend-send]").wait_for(timeout=15000)
    page.wait_for_timeout(1200)
    tick = page.locator("[data-testid=presend-ack]")
    if tick.is_visible():
        tick.click()
    page.wait_for_timeout(300)
    page.locator("[data-testid=presend-send]").click()


def shown(page) -> str:
    return page.inner_text("body")


# ------------------------------------------------------------------ the parts
def part_send(w: World, browser) -> None:
    """The service dies, or is stopped, at every point of a send."""
    for sig in (signal.SIGKILL, signal.SIGTERM):
        for stage in ("greeting", "auth", "mail", "rcpt", "data", "text", "accepted"):
            name = f"{sig.name[3:]} at {stage}"
            subject, before = f"Drive {name}", len(w.received())
            page = w.signed_in(browser)
            w.trouble("smtp-stage", stage)
            compose(page, "pat@friend.example", subject)
            if not until(lambda: (w.home / "at-stage").exists(), 20):
                say(name + ": reached", False, shown(page)[-200:])
                continue
            if sig is signal.SIGTERM:  # the server moves on a moment after the stop was asked for
                w.service.send_signal(sig)
                time.sleep(1.5)
                w.trouble("smtp-stage")
            took = w.stop(sig)
            w.trouble("smtp-stage")
            time.sleep(0.5)
            went = [m for m in w.received()[before:] if m["subject"] == subject]
            w.start()
            page.context.close()
            row = w.sql("SELECT s.outcome, d.state, d.id FROM sent_messages s JOIN drafts d ON d.id=s.draft_id "
                        "WHERE s.subject=? ORDER BY s.id DESC", subject)[0]
            time.sleep(3)
            again = [m for m in w.received()[before:] if m["subject"] == subject]
            say(f"{name}: nothing is sent again by itself", len(again) == len(went), (len(went), len(again)))
            honest = {"SENT": len(went) == 1 and row["state"] == "SENT", "FAILED": not went,
                      "UNKNOWN": row["state"] == "DRAFT"}[row["outcome"]]
            say(f"{name}: the record is honest", honest,
                f"mail out: {len(went)}, record {row['outcome']}, draft {row['state']}, stop took {took:.1f} s")
            if row["outcome"] == "UNKNOWN":
                page = w.signed_in(browser)
                page.goto(f"{BASE}/compose?draft_id={row['id']}")
                page.wait_for_timeout(1200)
                page.locator("[data-testid=editor-send]").first.click()
                page.wait_for_timeout(2500)
                text = page.locator("[data-testid=presend-checks]").first.inner_text()
                say(f"{name}: the next Send warns and is locked", "cut off" in text
                    and page.locator("[data-testid=presend-send]").is_disabled(), text[:120])
                page.context.close()


def part_keyring(w: World, browser) -> None:
    """A reboot: nobody has signed in to the desktop yet."""
    w.stop()
    w.trouble("keyring", "locked")
    n = w.sql_offline("SELECT COUNT(*) AS n FROM messages")
    say("starts with the password store locked", w.start() < 25 and w.service.poll() is None)
    page = w.signed_in(browser)
    page.goto(BASE + "/")
    got = until(lambda: "password store is locked" in shown(page), 60)
    say("the inbox says so", bool(got), re.findall(r"[^\n]*password store[^\n]*", shown(page))[:1])
    t = time.monotonic()
    page.goto(BASE + "/settings/keys")
    page.get_by_text("Store locked").first.wait_for(timeout=20000)
    say("Keys opens", time.monotonic() - t < 8, f"{time.monotonic() - t:.1f} s")
    compose(page, "pat@friend.example", "While locked")
    page.wait_for_timeout(9000)
    say("a send while locked is refused in words", not [m for m in w.received() if m["subject"] == "While locked"],
        [x for x in shown(page).splitlines() if "FAILED" in x or "locked" in x.lower()][-2:])
    w.deliver("after-unlock")
    w.trouble("keyring")
    t = time.monotonic()
    ok = until(lambda: w.sql("SELECT 1 FROM messages WHERE subject='after-unlock'"), 100)
    say("collects again by itself after the unlock", bool(ok), f"{time.monotonic() - t:.0f} s, had {n} mails")
    page.context.close()


def part_imap(w: World, browser) -> None:
    page = w.signed_in(browser)
    w.deliver("answered on the phone", mark=".answered")
    for mood, limit in (("away", 60), ("mute", 100), ("garbage", 60), ("slow", 100)):
        w.trouble("imap", mood)
        w.kick_imap()
        page.goto(BASE + "/")
        got = until(lambda: re.search(r"[^\n]*(cannot be reached|reported a problem|still being checked)[^\n]*", shown(page)), limit, 1)
        say(f"mail server {mood}: said on the inbox", bool(got), got and got.group(0))
        t = time.monotonic()
        page.goto(BASE + "/?filter=new")
        page.locator(".bb-row").first.wait_for(timeout=15000)
        say(f"mail server {mood}: stored mail still opens", time.monotonic() - t < 6, f"{time.monotonic() - t:.1f} s")
        w.deliver(f"after-{mood}")
        w.trouble("imap")
        t = time.monotonic()
        ok = until(lambda m=mood: w.sql("SELECT 1 FROM messages WHERE subject=?", f"after-{m}"), 200, 1)
        say(f"mail server {mood}: catches up by itself", bool(ok), f"{time.monotonic() - t:.0f} s")
        gone = until(lambda: not re.search("cannot be reached|reported a problem", shown(page)), 60, 1)
        say(f"mail server {mood}: the notice goes away", bool(gone))
    ok = until(lambda: w.sql("SELECT 1 FROM messages WHERE subject='answered on the phone' AND triage_state='done'"), 320, 2)
    done = w.sql("SELECT COUNT(*) AS n FROM messages WHERE triage_state='done'")[0]["n"]
    say("a mail answered in another program is Done, and only that one", bool(ok) and done == 1, done)
    twice = w.sql("SELECT message_id, COUNT(*) AS n FROM messages WHERE message_id IS NOT NULL GROUP BY 1 HAVING n>1")
    say("no mail was stored twice", not twice, len(twice))
    page.context.close()


def part_smtp(w: World, browser) -> None:
    page = w.signed_in(browser)
    for mood, limit in (("away", 15), ("mute", 45), ("garbage", 15)):
        w.trouble("smtp", mood)
        t = time.monotonic()
        compose(page, "pat@friend.example", f"smtp {mood}")
        got = until(lambda: re.search(r"[^\n]*(FAILED|may or may not)[^\n]*", shown(page)), limit)
        say(f"sending, server {mood}: said on screen", bool(got), f"{time.monotonic() - t:.0f} s: {got and got.group(0)}")
        row = w.sql("SELECT outcome FROM sent_messages WHERE subject=?", f"smtp {mood}")
        say(f"sending, server {mood}: recorded, kept, not sent", bool(row) and row[0]["outcome"] == "FAILED" and not
            [m for m in w.received() if m["subject"] == f"smtp {mood}"], row and row[0]["outcome"])
    w.trouble("smtp")
    did = w.sql("SELECT id FROM drafts WHERE subject='smtp away'")[0]["id"]
    page.goto(f"{BASE}/compose?draft_id={did}")
    page.wait_for_timeout(1200)
    confirm(page)
    ok = until(lambda: [m for m in w.received() if m["subject"] == "smtp away"], 15)
    say("the kept draft goes out once the server is back", bool(ok) and len(ok) == 1)
    page.context.close()


def part_model(w: World, browser) -> None:
    page = w.signed_in(browser)
    for mood in ("away", "garbage", "mute"):
        w.trouble("model", mood)
        w.deliver(f"model-{mood}", "Could you tell me the price?")
        ok = until(lambda m=mood: w.sql("SELECT needs FROM messages WHERE subject=? AND needs IS NOT NULL", f"model-{m}"), 60)
        say(f"model {mood}: mail is still collected and labelled by rule", bool(ok), ok and ok[0]["needs"])
        t = time.monotonic()
        page.goto(BASE + "/")
        page.wait_for_timeout(500)
        say(f"model {mood}: the inbox stays quick", time.monotonic() - t < 6, f"{time.monotonic() - t:.1f} s")
    w.trouble("model")
    page.context.close()


def part_disk(home: Path, browser) -> None:
    w = World(home, small_disk="24m")
    try:
        w.start()
        until(lambda: (w.sql("SELECT COUNT(*) AS n FROM messages") or [{"n": 0}])[0]["n"] > 30, 60)
        time.sleep(3)
        page = w.signed_in(browser)
        fill = w.data / "fill"
        with open(fill, "wb") as fh:
            try:
                while True:
                    fh.write(b"\0" * 65536)
            except OSError:
                pass
        # SQLite's log file has room of its own: use that up too.
        for n in range(8):
            w.deliver(f"filler {n}", "words and more " * 60_000)
        w.deliver("on a full disk", "words and more " * 60_000)
        time.sleep(20)
        compose(page, "pat@friend.example", "Sent when full")
        time.sleep(12)
        out, noted = len(w.received()), len(w.sql("SELECT 1 FROM sent_messages WHERE outcome='SENT'"))
        said = re.search(r"[^\n]*FAILED[^\n]*", shown(page))
        say("disk full: a send is on record, or refused in words", out == noted and bool(out or said),
            f"out {out}, on record {noted}, {said and said.group(0)}")
        page.goto(BASE + "/")
        got = until(lambda: re.search(r"[^\n]*(disk|space)[^\n]*", shown(page)), 90, 1)
        say("disk full: the inbox says so", bool(got), got and got.group(0))
        say("disk full: health is not ok", w.health()["status"] != "ok", w.health())
        fill.unlink()
        ok = until(lambda: w.sql("SELECT 1 FROM messages WHERE subject='on a full disk'"), 120, 1)
        say("space again: the waiting mail arrives by itself", bool(ok))
        say("space again: the database is sound", w.sql("PRAGMA integrity_check") == [{"integrity_check": "ok"}])
        until(lambda: w.health()["status"] == "ok", 60)
        say("space again: health is ok", w.health()["status"] == "ok", w.health())
        page.context.close()
    finally:
        w.close()


def part_damage(w: World, browser) -> None:
    db = w.home / "mf/data/agent.db"
    cli = [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); from mailforge.cli import app; app()",
           str(HERE.parents[1] / "src")]
    env = w.env | {"MAILFORGE_HOME": str(w.home / "mf"), "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}

    def run(*a):
        return subprocess.run([*cli, *a], env=env, capture_output=True, text=True, timeout=120)

    say("mailforge backup", run("backup").returncode == 0)
    w.stop()
    n = w.sql_offline("SELECT COUNT(*) FROM messages")
    raw = bytearray(db.read_bytes())
    for i in range(1, len(raw) // 4096, 2):
        raw[i * 4096:i * 4096 + 200] = b"\xde\xad" * 100
    db.write_bytes(raw)
    for extra in ("-wal", "-shm"):
        Path(f"{db}{extra}").unlink(missing_ok=True)
    w.new_log()
    w.start(20)
    log = w.new_log()
    say("damaged database: the start stops and names the way back", w.service.poll() is not None and "mailforge restore" in log
        and "Traceback" not in log, (w.service.poll(), log[-400:]))
    listed = run("backup", "--list").stdout
    name = re.search(r"mailforge-\w+-\d{8}T\d{6}Z(?:-\d+)?\.db", listed)
    t = time.monotonic()
    r = run("restore", name.group(0) if name else "?", "--yes")
    if r.returncode:
        r = run("restore", str(db.parent / "backups" / name.group(0)))
    say("restore by the documented command", r.returncode == 0, f"{time.monotonic() - t:.1f} s: {(r.stdout + r.stderr)[-200:]}")
    w.start()
    ok = until(lambda: w.sql("SELECT COUNT(*) AS n FROM messages")[0]["n"] >= n, 60)
    say("all mail is back", bool(ok), f"{n} mails; {time.monotonic() - t:.0f} s from the restore to a running service")


def part_tabs(w: World, browser) -> None:
    one, two = w.signed_in(browser), w.signed_in(browser)
    mid = w.sql("SELECT id FROM messages WHERE triage_state='new' AND trashed=0 AND quarantined=0 AND needs='reply' LIMIT 1")[0]["id"]
    for p in (one, two):
        p.goto(f"{BASE}/mail/{mid}")
        p.wait_for_timeout(1500)
    one.locator("[data-act=delete]:not([disabled])").first.click()
    one.wait_for_timeout(800)
    two.locator("[data-act=done]:not([disabled])").first.click()
    two.wait_for_timeout(1500)
    one.get_by_role("button", name="Undo").first.click()
    one.wait_for_timeout(1200)
    row = w.sql("SELECT trashed, triage_state FROM messages WHERE id=?", mid)[0]
    say("two tabs: an Undo never rolls back the other tab's later action", row["triage_state"] == "done",
        (tuple(row), [x for x in shown(one).splitlines() if "ndo" in x][-2:]))
    # the same reply sent from both tabs
    mid = w.sql("SELECT id FROM messages WHERE subject LIKE 'Volunteer slot%'")[0]["id"]
    before = len(w.received())
    for p in (one, two):
        p.goto(f"{BASE}/mail/{mid}")
        p.wait_for_timeout(1200)
    one.locator("[data-testid=reader-reply]").first.click()
    one.wait_for_timeout(2500)
    two.reload()
    two.wait_for_timeout(2500)
    for p in (one, two):
        box = p.locator("[data-testid=reader-editor] textarea:not([readonly])").first
        box.fill("Yes, Saturday at ten works.")
        p.wait_for_timeout(600)
        p.locator("[data-testid=editor-send]").first.click()
    for p in (one, two):
        p.locator("[data-testid=presend-send]").wait_for(timeout=15000)
        p.wait_for_timeout(1500)
        if p.locator("[data-testid=presend-ack]").is_visible():
            p.locator("[data-testid=presend-ack]").click()
        p.wait_for_timeout(300)
    for p in (one, two):
        p.locator("[data-testid=presend-send]").click()
    one.wait_for_timeout(4000)
    say("two tabs: the same reply goes out once", len(w.received()) == before + 1, len(w.received()) - before)
    for p in (one, two):
        p.context.close()


def _extra(w: World) -> None:
    def offline(q):
        c = sqlite3.connect(w.home / "mf/data/agent.db")
        try:
            return c.execute(q).fetchone()[0]
        finally:
            c.close()

    def deliver(subject, body="Hello from outside.", mark=""):
        from email.message import EmailMessage

        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "Sam <sam@friend.example>", "me@example.test", subject
        m["Message-ID"] = f"<{re.sub(r'[^a-z0-9]', '-', subject.lower())}@drive.test>"
        m.set_content(body)
        tmp = w.home / f"deliver/{time.monotonic_ns()}{mark}.tmp"
        tmp.write_bytes(bytes(m))
        tmp.replace(tmp.with_suffix(".eml"))

    def kick():
        """Make the open connection notice: the gate cuts it at the next byte when ``away``."""
        if (w.home / "trouble/imap").read_text(encoding="utf-8").strip() != "away":
            mood = (w.home / "trouble/imap").read_text(encoding="utf-8")
            w.new_log()
            w.trouble("imap", "away")
            deliver(f"wake-{time.monotonic_ns()}")
            assert until(lambda: "connection error" in w.new_log(), 60), "the open connection was not cut"
            w.trouble("imap", mood)
        else:
            deliver(f"wake-{time.monotonic_ns()}")

    w.sql_offline, w.deliver, w.kick_imap = offline, deliver, kick


PARTS = {"send": part_send, "keyring": part_keyring, "imap": part_imap, "smtp": part_smtp, "model": part_model,
         "tabs": part_tabs, "damage": part_damage}
_init = World.__init__


def _with_extra(self, *a, **k):
    _init(self, *a, **k)
    _extra(self)


World.__init__ = _with_extra


def main() -> int:
    home, parts = Path(sys.argv[1]).resolve(), sys.argv[2:] or [*PARTS, "disk"]
    os.umask(0o077)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        if set(parts) - {"disk"}:
            w = World(home)
            try:
                say("first start", w.start() < 60 and w.service.poll() is None)
                until(lambda: w.sql("SELECT COUNT(*) AS n FROM messages")[0]["n"] > 30, 60)
                time.sleep(2)
                for name in parts:
                    if name in PARTS:
                        print("--", name, flush=True)
                        try:
                            PARTS[name](w, browser)
                        except Exception as e:  # noqa: BLE001 - the other parts still say something
                            say(f"{name}: ran to the end", False, f"{type(e).__name__}: {e}")
                            if w.service.poll() is not None:
                                w.start()
            finally:
                w.close()
        if "disk" in parts:
            print("-- disk", flush=True)
            try:
                part_disk(home.with_name(home.name + "-disk"), browser)
            except Exception as e:  # noqa: BLE001
                say("disk: ran to the end", False, f"{type(e).__name__}: {e}")
        browser.close()
    return fails


if __name__ == "__main__":
    sys.exit(main())
