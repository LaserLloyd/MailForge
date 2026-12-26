"""Snapshots of the mail database: made by themselves, checked, and easy to put back.

``<data>/backups/`` (0700) holds single-file SQLite copies taken with the online backup API, so
the service keeps running and a half-written page can never be copied:

* ``daily``   one a day while the service runs, the last :data:`KEEP` ``["daily"]`` kept;
* ``upgrade`` one before a new version first opens the database;
* ``manual``  from ``mailforge backup`` or Settings; also written before a restore.

Each copy passes SQLite's own integrity check before it gets its final name; a copy that fails is
deleted and reported, never kept. Files on drafts are in the database and so in a snapshot.
Attachments of received mail are files beside the database and are NOT, and neither are passwords
(they stay in the system keyring): back up the whole data folder with your normal backup for those.
Mail you erase for good stays in older snapshots until they rotate out.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

KEEP = {"daily": 7, "upgrade": 3, "manual": 10}
DAILY_EVERY = timedelta(hours=20)
_NAME = re.compile(r"^mailforge-(daily|upgrade|manual)-(\d{8}T\d{6})Z(?:-\d+)?\.db$")


class BackupError(RuntimeError):
    """A snapshot or a restore did not happen. The message is safe to show."""


@dataclass(frozen=True)
class Snapshot:
    path: Path
    kind: str
    made: datetime
    size: int


def folder(db_path: str | Path) -> Path:
    d = Path(db_path).resolve().parent / "backups"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def list_snapshots(db_path: str | Path) -> list[Snapshot]:
    """Newest first. Files with other names are ignored, and never pruned."""
    out = []
    for p in (Path(db_path).resolve().parent / "backups").glob("mailforge-*.db"):
        m = _NAME.match(p.name)
        if m:
            made = datetime.strptime(m.group(2), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            out.append(Snapshot(p, m.group(1), made, p.stat().st_size))
    return sorted(out, key=lambda s: (s.made, s.path.name), reverse=True)


def verify(path: str | Path) -> None:
    """Raise :class:`BackupError` unless ``path`` is a sound MailForge database."""
    if not Path(path).is_file():
        raise BackupError(f"{path} does not exist")
    try:
        conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            state = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise BackupError(f"{Path(path).name} is not a readable database ({e})") from None
    if state != "ok":
        raise BackupError(f"{Path(path).name} failed the integrity check ({str(state)[:120]})")
    if not {"messages", "accounts", "drafts", "audit_log"} <= tables:
        raise BackupError(f"{Path(path).name} is not a MailForge database")


def _copy(src: Path, dest: Path) -> None:
    """Online copy of ``src`` to a new private file ``dest``, checked."""
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        a = sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            b = sqlite3.connect(dest)
            try:
                a.backup(b, pages=2000)
                b.execute("PRAGMA journal_mode=DELETE")  # one file, no -wal beside it
            finally:
                b.close()
        finally:
            a.close()
        verify(dest)
        with open(dest, "r+b") as fh:  # Windows only syncs a file that is open for writing
            os.fsync(fh.fileno())
    except BaseException as e:
        dest.unlink(missing_ok=True)
        if isinstance(e, (sqlite3.Error, OSError)):
            raise BackupError(f"the copy failed: {e}") from None
        raise


def create(db_path: str | Path, kind: str = "manual") -> Snapshot:
    """Take one snapshot now, then drop the oldest of its kind beyond :data:`KEEP`."""
    if kind not in KEEP:
        raise ValueError(kind)
    src = Path(db_path).resolve()
    if not src.is_file():
        raise BackupError("there is no database to back up yet")
    d = folder(src)
    for stale in d.glob(".partial-*"):  # a crash in the middle of an earlier copy
        if datetime.now().timestamp() - stale.stat().st_mtime > 3600:
            stale.unlink(missing_ok=True)
    made = datetime.now(timezone.utc).replace(microsecond=0)
    stem, n = f"mailforge-{kind}-{made.strftime('%Y%m%dT%H%M%S')}Z", 0
    final = d / f"{stem}.db"
    while final.exists():
        n += 1
        final = d / f"{stem}-{n}.db"
    tmp = d / f".partial-{os.getpid()}-{final.name}"
    _copy(src, tmp)
    os.replace(tmp, final)
    mine = [s for s in list_snapshots(src) if s.kind == kind]
    for old in mine[KEEP[kind]:]:
        old.path.unlink(missing_ok=True)
    log.info("Database snapshot written: %s", final.name)
    return Snapshot(final, kind, made, final.stat().st_size)


def daily_due(db_path: str | Path, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    newest = next((s for s in list_snapshots(db_path) if s.kind == "daily"), None)
    return newest is None or now - newest.made >= DAILY_EVERY


def before_upgrade(db_path: str | Path, version: str) -> Snapshot | None:
    """Snapshot a database another version last used, before this one migrates it. Returns None
    when nothing was needed. A failed copy is logged and does not stop the start: migrations
    only ever add columns and tables."""
    src = Path(db_path).resolve()
    if not src.is_file() or src.stat().st_size == 0:
        return None
    try:
        conn = sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT value FROM triage_meta WHERE key='app_version'").fetchone()
        except sqlite3.OperationalError:
            row = None  # older than triage, or older than this record
        finally:
            conn.close()
        if row and str(row[0]) == version:
            return None
        return create(src, "upgrade")
    except (BackupError, sqlite3.Error, OSError) as e:
        log.error("No snapshot before the upgrade: %s", e)
        return None


def _claim(dst: Path) -> None:
    """Refuse while another process has the database open; fold its -wal in when nobody has.
    Leaving WAL mode needs the only connection, so SQLite itself answers the question."""
    try:
        conn = sqlite3.connect(dst, timeout=1)
        try:
            mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
        finally:
            conn.close()
    except sqlite3.OperationalError as e:
        if "locked" in str(e).lower() or "busy" in str(e).lower():
            raise BackupError("MailForge is running: stop the service first") from None
        return
    except sqlite3.DatabaseError:
        return  # damaged: that is why it is being replaced
    if mode == "wal":
        raise BackupError("MailForge is running: stop the service first")


def restore(db_path: str | Path, source: str | Path) -> Path | None:
    """Put ``source`` in place of the database. The service must be stopped (the caller checks).

    The snapshot is copied and checked first; the present database (with its -wal) is folded into
    one file and set aside as ``agent.db.before-restore-<time>``, never deleted. Returns that path."""
    dst, src = Path(db_path).resolve(), Path(source).resolve()
    if dst == src:
        raise BackupError("that is the database in use")
    verify(src)
    if dst.exists():
        _claim(dst)
    tmp = dst.with_name(f".{dst.name}.restoring")
    tmp.unlink(missing_ok=True)
    _copy(src, tmp)
    aside: Path | None = None
    if dst.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        aside = dst.with_name(f"{dst.name}.before-restore-{stamp}")
        for suffix in ("", "-wal", "-shm"):  # moved together, they still are one database
            part = Path(f"{dst}{suffix}")
            if part.exists():
                os.replace(part, Path(f"{aside}{suffix}"))
    try:
        os.replace(tmp, dst)
    except OSError:
        if aside is not None:  # never leave the place empty: put the old one back
            for suffix in ("", "-wal", "-shm"):
                if Path(f"{aside}{suffix}").exists():
                    os.replace(Path(f"{aside}{suffix}"), Path(f"{dst}{suffix}"))
        raise
    return aside
