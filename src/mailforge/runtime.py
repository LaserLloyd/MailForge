"""Runtime integrator — wires the listener, agent graph, monitor, and UI.

This is the body of ``mailforge serve``. It is the only place that holds
references to every subsystem at once:

    IMAP listeners (one thread per account, own DB connection)
        → work queue (thread-safe)
            → async consumer → AgentGraph.process_message (drafts only)
    AnomalyMonitor (out-of-band thread)
    NiceGUI UI (127.0.0.1) for human approval + send

If LM Studio is down, ingestion continues and drafts land as
DEFERRED_NO_LLM; a resumer re-runs the graph for them once the model returns.
No mail is ever sent here — the send path is behind a human click in the UI.
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import random
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .agent.graph import AgentGraph
from .ai import health
from .audit.monitor import AnomalyMonitor
from .config import load_settings
from .db.store import open_store
from .mail.imap_listener import IMAPListener
from .security.logging_filter import install_redaction

log = logging.getLogger(__name__)
DEFERRED_RETRY_INTERVAL_S = 60
HOSTED_RETRY_S = 600
#: How long one wait for new mail lasts. A thread blocked in ``Queue.get`` for good
#: would keep a stopping service from ending.
QUEUE_WAIT_S = 1.0


def _make_bridge(settings):
    try:
        from .llm.bridge import LMStudioBridge

        return LMStudioBridge.from_settings(settings)
    except Exception as e:  # lmstudio extra not installed
        log.warning("LLM bridge unavailable (%s) — running in DEFERRED mode.", e)
        return None


def _site_cfg(settings, site_id):
    return (getattr(settings, "sites", None) or {}).get(str(site_id or "").lower())


def _site_terms(settings, site_id):
    """Configured topical vocabulary for a site (``content_terms``)."""
    from .security.inbound_screening import terms_pattern

    cfg = _site_cfg(settings, site_id)
    return terms_pattern(getattr(cfg, "content_terms", ()) or ())


def _brand_terms(settings, site_id):
    """Names the site is known by: its display name plus ``brand_terms``."""
    from .security.inbound_screening import brand_pattern

    cfg = _site_cfg(settings, site_id)
    names = [getattr(cfg, "name", "") or "", *(getattr(cfg, "brand_terms", ()) or ())]
    return brand_pattern(names)


def prepare_private_state(start_ui: bool = True) -> None:
    """Make ``<data>/private/`` ready before anything reads a UI secret.

    The UI secrets live there (moved once from the old layout). A failed move or
    an unsafe directory stops the start: running on would leave the secrets where
    other local processes can read them, or open the UI with no PIN because the
    PIN file was not found at its new place.
    """
    from .paths import PrivateDirError, nicegui_storage_dir, private_dir

    try:
        private_dir()
        if start_ui and not os.environ.get("NICEGUI_STORAGE_PATH"):
            # Which browser is signed in is recorded here; read by NiceGUI at import.
            os.environ["NICEGUI_STORAGE_PATH"] = str(nicegui_storage_dir())
    except PrivateDirError as e:
        log.error("MailForge will not start: %s", e)
        raise SystemExit(f"MailForge will not start: {e}") from None


#: Set by run_serve while it runs: starts a listener for a mailbox added after start-up.
_live_add_listener = None


def start_listener_for(account) -> bool:
    """Begin collecting ``account`` now, in the running service. False when no service is
    running here (a test, the CLI) or nothing needed starting: the next start picks it up."""
    hook = _live_add_listener
    return bool(hook(account)) if callable(hook) else False


def ensure_listeners(settings) -> None:
    """Make sure every configured mailbox is being collected: one whose wizard was left after
    the mailbox step (or added in Settings) starts when the owner next reaches the inbox,
    not only at the next restart. Safe to call often; a no-op outside a running service."""
    for acct in list(getattr(settings, "imap_accounts", None) or []):
        try:
            start_listener_for(acct)
        except Exception:  # noqa: BLE001 - the inbox must open even if a listener cannot start
            log.exception("could not start the listener for %s", getattr(acct, "name", "?"))


_service_lock: Any = None


def _only_service(db_path: Path) -> bool:
    """Take the lock that says "this service works on this database" and keep it until the
    process ends. False when another one has it. SQLite's own file lock works everywhere."""
    global _service_lock
    lock = None
    try:
        lock = sqlite3.connect(f"{db_path}.service-lock", timeout=0, isolation_level=None, check_same_thread=False)
        lock.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error:
        if lock is not None:
            lock.close()
        return False
    _service_lock = lock
    return True


def run_serve(start_ui: bool = True, ui_port: int | None = None) -> None:
    from .cli import disable_orjson

    disable_orjson()  # before NiceGUI is imported, by ui.app
    settings = load_settings()
    settings.assert_invariants()
    install_redaction()

    from .security.datadir import DataDirError, ensure_db_folder_private, ensure_private_data_dir

    try:
        ensure_private_data_dir()
        # the folder the agent gate checks too (a db_path elsewhere is checked, not chmodded)
        ensure_db_folder_private(settings.resolved_db_path().parent)
    except DataDirError as e:
        log.error("MailForge will not start: %s", e)
        raise SystemExit(f"MailForge will not start: {e}") from None

    prepare_private_state(start_ui)
    if start_ui:
        from .ui.app import persistent_port, port_problem, ui_host

        problem = port_problem(ui_host(), int(ui_port) if ui_port is not None else persistent_port())
        if problem:
            log.error("MailForge will not start: %s", problem)
            raise SystemExit(f"MailForge will not start: {problem}")

    # Lockout recovery: a RESET_LOGIN file in the data dir is read ONCE, here, before
    # any credential is touched, and deleted (see recovery.consume_reset_sentinel).
    # Filesystem access is the only way to trigger it; no route reads it.
    try:
        from .recovery import consume_reset_sentinel

        consume_reset_sentinel(settings)
    except Exception:  # noqa: BLE001 - recovery must never stop the service starting
        log.exception("RESET_LOGIN handling failed; continuing to start")

    db_path = settings.resolved_db_path()
    from . import __version__, backup

    backup.before_upgrade(db_path, __version__)  # before this version changes the schema
    try:
        store = open_store(db_path)  # graph/UI connection
        store.set_triage_meta("app_version", __version__)
    except (sqlite3.OperationalError, sqlite3.IntegrityError, sqlite3.ProgrammingError):
        raise  # busy, full, no permission, a fault of ours: not damage
    except sqlite3.DatabaseError as e:
        log.error("The mail database is damaged: %s", e)
        raise SystemExit(
            f"MailForge will not start: the mail database is damaged ({e}).\n"
            "Go back to a snapshot: `mailforge backup --list`, then `mailforge restore <snapshot>`, then start again. "
            "The damaged file is set aside, and mail since the snapshot is collected again.") from None
    # The UI is the only sender, and it is not up yet: whatever was being sent was cut off. Not when
    # another MailForge runs on the same database; then only the check by age applies.
    if start_ui and _only_service(db_path):
        cut_off = store.release_interrupted_sends(0)
        if cut_off:
            log.warning("%d draft(s) were being sent when MailForge stopped; they wait for you again and "
                        "nothing was resent", len(cut_off))
    from . import privacy

    privacy.apply_rules(store, settings)  # before the API or a model can read anything
    bridge = _make_bridge(settings)
    graph = AgentGraph(store, settings, bridge)

    work_q: queue.Queue[int] = queue.Queue()
    stop_event = threading.Event()
    deferred_resume_lock = asyncio.Lock()

    # --- start one listener per account (each with its own DB connection) ---
    listeners: list[IMAPListener] = []
    # Demo mode configures fictional mailboxes for Compose but must never open
    # a socket to them; the CLI sets this before calling run_serve().
    accounts_to_listen = [] if os.environ.get("MAILFORGE_NO_LISTENERS") == "1" else list(
        settings.imap_accounts
    )
    def _make_listener(acct) -> IMAPListener:
        return IMAPListener(
            acct,
            open_store(db_path, init=False),
            work_q.put,
            security=settings.security,
            screening_mode=settings.site_screening_mode(acct.site_id),
            # Optional per-site screening vocabulary from config.toml
            # ([sites.<id>].content_terms); absent => packaged defaults.
            site_terms=_site_terms(settings, acct.site_id),
            brand_terms=_brand_terms(settings, acct.site_id),
            category_rules=settings.category_rules,
            # Runs in the listener's own thread: a slow Sent-folder scan used to
            # block ALL listeners (and the UI) from starting.
            bootstrap_allowlist_on_start=True,
            settings=settings,
        )

    for acct in accounts_to_listen:
        listeners.append(_make_listener(acct))
    background_started = False

    def _add_listener(acct) -> bool:
        """Start collecting a mailbox added while the service runs (the first-run wizard).
        False when nothing was started (demo mode, or already listening)."""
        if os.environ.get("MAILFORGE_NO_LISTENERS") == "1":
            return False
        if any(getattr(lst, "account", None) is not None and lst.account.name == acct.name for lst in listeners):
            return False
        lst = _make_listener(acct)
        listeners.append(lst)
        if background_started:
            lst.start()
        return True

    global _live_add_listener
    _live_add_listener = _add_listener

    # The monitor polls from its own thread: give it its own connection so it
    # can never commit or roll back the UI/graph connection's transaction.
    monitor = AnomalyMonitor(open_store(db_path, init=False))

    async def _resume_deferred() -> None:
        # Startup recovery can take longer than the periodic retry interval.
        # Single-flight it so the timer never classifies the same deferred row
        # concurrently with the startup pass.
        async with deferred_resume_lock:
            # is_up() is a blocking HTTP probe (5 s timeout) — keep it off the
            # event loop or the UI freezes every minute while LM Studio is down.
            if bridge is None or not await asyncio.to_thread(bridge.is_up):
                return
            # A hosted service that just failed gets ten minutes, not a call a minute.
            if bridge.use_cloud and health.service_failed(HOSTED_RETRY_S):
                return
            failed = 0
            waiting = list(store.deferred_drafts())
            random.shuffle(waiting)  # a pass may end early: nobody waits behind the same mails each time
            for d in waiting:
                try:
                    await graph.process_message(d["message_id"])
                except Exception as e:
                    log.error("Resume of deferred draft %s failed: %s", d["id"], e)
                failed = failed + 1 if health.service_failed(HOSTED_RETRY_S) else 0
                if bridge.use_cloud and failed >= 3:
                    return  # it is the service, not one mail

    async def _deferred_resumer() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(DEFERRED_RETRY_INTERVAL_S)
            if stop_event.is_set():
                return
            try:  # a model key that could not be read (locked store) is read once it can be
                from .secrets import store_locked

                if bridge is not None and any(store_locked("llm", a) for a in ("api", "platform", "local")):
                    await asyncio.to_thread(bridge.apply_settings, settings)
            except Exception:  # noqa: BLE001
                log.exception("Could not read the model key again")
            try:
                interrupted = store.release_interrupted_sends()
                if interrupted:
                    log.warning("%d draft(s) were being sent when MailForge stopped; they wait for "
                                "you again and nothing was resent", len(interrupted))
            except Exception:  # noqa: BLE001
                log.exception("Could not release drafts whose send was interrupted")
            try:
                await _resume_deferred()
            except Exception:  # noqa: BLE001 — one bad pass must not end the task
                log.exception("Deferred-draft resume pass failed")

    async def _consumer() -> None:
        loop = asyncio.get_running_loop()
        # Standalone robustness: adapt to whatever models this LM Studio serves
        # so the app works on any machine, not just one with the configured ids.
        if bridge is not None:
            try:
                rep = await bridge.resolve_served_models()
                if rep.get("changed"):
                    log.info(
                        "Adapted to served models: chat=%s embed=%s",
                        rep.get("chat"),
                        rep.get("embed"),
                    )
            except Exception as e:
                log.debug("model resolution skipped: %s", e)
            if getattr(bridge, "has_heavy", False):
                log.info("OpenClaw heavy-lift link active: %s", bridge.heavy_base_url)
        try:
            for mid in store.unprocessed_message_ids(limit=200):
                work_q.put(mid)
            await _resume_deferred()
        except Exception:  # noqa: BLE001 — never let startup recovery kill triage
            log.exception("Startup triage recovery failed; continuing with live mail")
        while not stop_event.is_set():
            try:
                mid = await loop.run_in_executor(None, work_q.get, True, QUEUE_WAIT_S)
            except queue.Empty:
                continue
            except Exception:
                break
            if mid is None:
                continue
            try:
                await graph.process_message(mid)
            except Exception as e:
                log.exception("Graph failed for message %s: %s", mid, e)

    async def _retention_sweep() -> None:
        """Permanently delete Trash whose holding period is up (mail/retention).

        Runs off the event loop — a sweep logs into every mailbox it has work
        for, and that must never stall the UI or the listeners.
        """
        from .mail.retention import SWEEP_INTERVAL_S, sweep_isolated

        while not stop_event.is_set():
            try:
                report = await asyncio.to_thread(sweep_isolated, store, settings)
                if report.requested:
                    log.info("Retention sweep: %s", report.summary())
            except Exception as e:  # noqa: BLE001
                log.exception("Retention sweep failed: %s", e)
            try:  # agent read-log rows older than 90 days (writes are kept)
                from .agents.store import prune_reads

                prune_reads(store)
            except Exception as e:  # noqa: BLE001
                log.warning("Agent log pruning failed: %s", e)
            try:  # files of drafts finished more than a week ago
                store.prune_draft_attachments()
            except Exception as e:  # noqa: BLE001
                log.warning("Draft attachment pruning failed: %s", e)
            for _ in range(int(SWEEP_INTERVAL_S)):
                if stop_event.is_set():
                    return
                await asyncio.sleep(1)

    async def _private_scan() -> None:
        """Old mail that names a private person in an unusual spelling (privacy.scan_rest)."""
        def run() -> None:
            own = open_store(db_path, init=False)
            try:
                privacy.scan_rest(own, pause=0.02, stop=stop_event)
            finally:
                own.close()

        while not stop_event.is_set():
            for _ in range(60):
                if stop_event.is_set():
                    return
                await asyncio.sleep(1)
            try:
                await asyncio.to_thread(run)
            except Exception:  # noqa: BLE001 - tried again at the next round
                log.exception("Private-mail scan failed")
            for _ in range(3600):
                if stop_event.is_set():
                    return
                await asyncio.sleep(1)

    async def _daily_snapshot() -> None:
        """One checked copy of the database a day, kept for a week (see backup.py)."""
        while not stop_event.is_set():
            for _ in range(60 if not backup.list_snapshots(db_path) else 600):
                if stop_event.is_set():
                    return
                await asyncio.sleep(1)
            try:
                if backup.daily_due(db_path):
                    await asyncio.to_thread(backup.create, db_path, "daily")
            except Exception as e:  # noqa: BLE001 - tried again at the next round, shown in Settings
                log.error("Daily database snapshot failed: %s", e)

    async def _refresh_bot_knowledge() -> None:
        """Refresh canonical handbooks after core mail processing is online."""
        await asyncio.sleep(8)
        try:
            from .knowledge.sync import refresh_managed_knowledge

            report = await refresh_managed_knowledge(store, bridge)
            log.info("Managed response-bot handbooks refreshed: %s", sorted(report))
        except Exception as e:
            log.warning("Managed handbook refresh deferred: %s", e)

    async def _translator() -> None:
        """Translate recent non-English mail for the person (display-only)."""
        from .translate import run_forever

        await run_forever(store, bridge, settings, stop_event)

    async def _mover() -> None:
        """Run queued folder moves (File, Restore) and, when switched on,
        file new Receipt/Payment mail. Off the event loop; never sends."""
        from .mail.folders import MOVE_POLL_S, move_pass_isolated

        while not stop_event.is_set():
            try:
                if store.due_server_moves() or settings.tagging.auto_file:
                    out = await asyncio.to_thread(move_pass_isolated, store, settings)
                    if out.get("done") or out.get("failed"):
                        log.info("Folder moves: %s", out)
            except Exception as e:  # noqa: BLE001
                log.exception("Folder move pass failed: %s", e)
            for _ in range(int(MOVE_POLL_S)):
                if stop_event.is_set():
                    return
                await asyncio.sleep(1)

    async def _sent_reader() -> None:
        """Mail sent from other programs, read from each mailbox's Sent folder."""
        from .mail.sent_sync import SYNC_EVERY_S, look_now, sync_all

        while not stop_event.is_set():
            look_now.clear()
            if listeners:
                try:
                    new = await asyncio.to_thread(sync_all, store, settings, stop_event)
                    if new:
                        log.info("Sent folders: %d new mail(s)", new)
                except Exception:  # noqa: BLE001 - tried again at the next round
                    log.exception("Reading the Sent folders failed")
            for _ in range(SYNC_EVERY_S):
                if stop_event.is_set():
                    return
                if look_now.is_set():
                    break
                await asyncio.sleep(1)

    async def _tagger() -> None:
        """Model tags for mail the rules left uncertain (idle unless enabled)."""
        from .triage.model_tagger import run_forever as tag_forever

        await tag_forever(store, bridge, settings, stop_event)

    async def _needs() -> None:
        """Labels (what each mail needs) and optional summaries: rules first, a model
        only for the unsure rest, under daily caps."""
        from .triage.needs_ai import run_forever as needs_forever

        await needs_forever(store, settings, stop_event)

    def _start_background() -> None:
        nonlocal background_started
        background_started = True
        for lst in listeners:
            lst.start()
        monitor.start()
        log.info("Listeners + monitor started (%d account(s)).", len(listeners))

    if start_ui:
        from .ui.app import nicegui_app, run_ui

        # Run listeners + consumer inside NiceGUI's event loop.
        nicegui_app.on_startup(_start_background)
        nicegui_app.on_startup(lambda: asyncio.create_task(_consumer()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_deferred_resumer()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_refresh_bot_knowledge()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_retention_sweep()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_daily_snapshot()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_private_scan()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_translator()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_mover()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_sent_reader()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_tagger()))
        nicegui_app.on_startup(lambda: asyncio.create_task(_needs()))

        def _shutdown() -> None:
            stop_event.set()
            for lst in listeners:
                lst.stop()
            monitor.stop()
            work_q.put(None)  # unblock consumer

        nicegui_app.on_shutdown(_shutdown)
        log.info("Starting UI — open the localhost URL printed below to review drafts.")
        run_ui(store, settings, bridge, port=ui_port)
    else:
        # Headless: own event loop.
        _start_background()
        try:
            async def _alone(job) -> None:
                # One helper that dies must not take the mail listeners with it.
                try:
                    await job()
                except Exception:  # noqa: BLE001
                    log.exception("Background job %s stopped", job.__name__)

            async def _headless() -> None:
                await asyncio.gather(*(_alone(job) for job in (
                    _consumer,
                    _deferred_resumer,
                    _refresh_bot_knowledge,
                    _retention_sweep,
                    _daily_snapshot,
                    _private_scan,
                    _translator,
                    _mover,
                    _sent_reader,
                    _tagger,
                    _needs,
                )))

            asyncio.run(_headless())
        except KeyboardInterrupt:
            pass
        finally:
            stop_event.set()
            for lst in listeners:
                lst.stop()
            monitor.stop()
