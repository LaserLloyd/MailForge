"""Snapshots: checked, private, rotated, taken before an upgrade, and restorable."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from mailforge import backup as B
from mailforge.db.store import open_store


def _db(tmp_path):
    return tmp_path / "data" / "agent.db"


@pytest.fixture
def store(tmp_path):
    _db(tmp_path).parent.mkdir()
    with open_store(_db(tmp_path)) as s:
        s.set_triage_meta("mark", "one")
        yield s


def _mark(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT value FROM triage_meta WHERE key='mark'").fetchone()[0]
    finally:
        c.close()


def test_a_snapshot_of_a_database_in_use_is_complete_single_file_and_private(store, tmp_path):
    snap = B.create(_db(tmp_path))
    assert _mark(snap.path) == "one"
    assert sorted(p.name for p in snap.path.parent.iterdir()) == [snap.path.name]  # no -wal, no partial
    if os.name == "posix":
        assert snap.path.stat().st_mode & 0o777 == 0o600 and snap.path.parent.stat().st_mode & 0o777 == 0o700


def test_old_daily_snapshots_rotate_and_other_files_are_left_alone(store, tmp_path):
    d = B.folder(_db(tmp_path))
    mine = d / "my-own-copy.db"
    mine.write_text("x", encoding="utf-8")
    for i in range(12):
        at = datetime.now(timezone.utc) - timedelta(days=20 - i)
        (d / f"mailforge-daily-{at:%Y%m%dT%H%M%S}Z.db").write_text("old", encoding="utf-8")
    B.create(_db(tmp_path), "daily")
    daily = [s for s in B.list_snapshots(_db(tmp_path)) if s.kind == "daily"]
    assert len(daily) == B.KEEP["daily"] and mine.exists()
    assert not B.daily_due(_db(tmp_path))
    assert B.daily_due(_db(tmp_path), datetime.now(timezone.utc) + timedelta(days=1))


def test_one_snapshot_before_a_new_version_and_none_after(store, tmp_path):
    assert B.before_upgrade(_db(tmp_path), "2.0").kind == "upgrade"  # an older version kept no record
    store.set_triage_meta("app_version", "2.0")
    assert B.before_upgrade(_db(tmp_path), "2.0") is None
    assert B.before_upgrade(_db(tmp_path), "2.1") is not None
    assert B.before_upgrade(tmp_path / "none.db", "2.1") is None


def test_restore_refuses_while_the_database_is_open_then_sets_the_old_one_aside(tmp_path):
    _db(tmp_path).parent.mkdir()
    s = open_store(_db(tmp_path))
    s.set_triage_meta("mark", "one")
    snap = B.create(_db(tmp_path))
    s.set_triage_meta("mark", "two")
    with pytest.raises(B.BackupError, match="running"):
        B.restore(_db(tmp_path), snap.path)
    assert s.triage_meta("mark") == "two"
    s.close()
    aside = B.restore(_db(tmp_path), snap.path)
    assert _mark(_db(tmp_path)) == "one" and _mark(aside) == "two"
    with open_store(_db(tmp_path)) as again:
        assert again.triage_meta("mark") == "one"


def test_a_damaged_database_can_be_replaced_and_a_damaged_snapshot_is_refused(tmp_path):
    _db(tmp_path).parent.mkdir()
    with open_store(_db(tmp_path)) as s:
        s.set_triage_meta("mark", "one")
        snap = B.create(_db(tmp_path))
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database at all" * 100)
    with pytest.raises(B.BackupError):
        B.restore(_db(tmp_path), bad)
    assert _mark(_db(tmp_path)) == "one"
    _db(tmp_path).write_bytes(b"garbage" * 1000)
    aside = B.restore(_db(tmp_path), snap.path)
    assert _mark(_db(tmp_path)) == "one" and aside.read_bytes().startswith(b"garbage")


def test_a_failed_copy_leaves_no_file_and_no_false_backup(store, tmp_path, monkeypatch):
    def refuse(_p):
        raise B.BackupError("failed the integrity check")

    monkeypatch.setattr(B, "verify", refuse)
    with pytest.raises(B.BackupError):
        B.create(_db(tmp_path))
    assert list(B.folder(_db(tmp_path)).iterdir()) == []


def test_an_empty_or_foreign_database_is_not_a_backup(tmp_path):
    p = tmp_path / "other.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE t(x)")
    c.commit()
    c.close()
    with pytest.raises(B.BackupError, match="not a MailForge"):
        B.verify(p)
