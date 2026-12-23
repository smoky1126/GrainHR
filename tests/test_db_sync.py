"""Unit tests for automatic Drive-backed SQLite coherence (payroll/core/db_sync.py)."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from payroll.core import db_sync


def _make_sample_db(path, rows):
    """Create a tiny SQLite DB with (id, val, updated_at) rows."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS items (id TEXT PRIMARY KEY, val TEXT, updated_at TEXT)"
        )
        conn.executemany(
            "INSERT OR REPLACE INTO items(id, val, updated_at) VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()


def _sample_watermark(path):
    with closing(sqlite3.connect(str(path))) as conn:
        row = conn.execute("SELECT COALESCE(MAX(updated_at), ''), COUNT(*) FROM items").fetchone()
        return (str(row[0] or ""), int(row[1] or 0), int(row[1] or 0))


def _read_items(path):
    with closing(sqlite3.connect(str(path))) as conn:
        return dict(conn.execute("SELECT id, val FROM items").fetchall())


class TestDBSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sync_dir = self.root / "drive_sync"
        self.backup_dir = self.root / "drive_backups"

    def tearDown(self):
        self.tmp.cleanup()

    def test_push_and_pull_newer_db(self):
        db_a = self.root / "machine_a" / "staff.db"
        db_b = self.root / "machine_b" / "staff.db"

        _make_sample_db(db_b, [("E01", "active", "2026-12-01 10:00:00")])
        _make_sample_db(
            db_a,
            [
                ("E01", "resigned", "2026-12-23 11:00:00"),
                ("E02", "active", "2026-12-23 11:05:00"),
            ],
        )

        # Machine A pushes its newer DB to Drive sync folder
        pushed = db_sync.push_now(
            "staff", db_a, _sample_watermark, updated_by="vm-admin", sync_dir=self.sync_dir
        )
        self.assertTrue(pushed)

        # Machine B automatically pulls because Drive watermark is strictly newer
        pulled = db_sync.pull_if_newer(
            "staff", db_b, _sample_watermark, sync_dir=self.sync_dir, force=True
        )
        self.assertTrue(pulled)
        self.assertEqual(_read_items(db_b), {"E01": "resigned", "E02": "active"})

        # Second pull on already-coherent Machine B is a fast no-op
        pulled_again = db_sync.pull_if_newer(
            "staff", db_b, _sample_watermark, sync_dir=self.sync_dir, force=True
        )
        self.assertFalse(pulled_again)

    def test_stale_machine_cannot_overwrite_newer_remote(self):
        db_vm = self.root / "vm" / "staff.db"
        db_stale = self.root / "stale_pc" / "staff.db"

        _make_sample_db(db_vm, [("E01", "resigned", "2026-12-23 12:00:00")])
        _make_sample_db(db_stale, [("E01", "active_stale", "2026-12-02 09:00:00")])

        self.assertTrue(
            db_sync.push_now("staff", db_vm, _sample_watermark, sync_dir=self.sync_dir)
        )
        # Stale PC tries to push older data -> MUST be blocked!
        self.assertFalse(
            db_sync.push_now("staff", db_stale, _sample_watermark, sync_dir=self.sync_dir)
        )
        self.assertEqual(_read_items(self.sync_dir / "staff_latest.db"), {"E01": "resigned"})

    def test_corrupted_remote_db_rejected_safely(self):
        db_local = self.root / "local" / "roster.db"
        _make_sample_db(db_local, [("S01", "07:00-16:30", "2026-12-20 08:00:00")])

        self.sync_dir.mkdir(parents=True, exist_ok=True)
        (self.sync_dir / "roster_latest.db").write_bytes(b"NOT A VALID SQLITE FILE")
        (self.sync_dir / "roster_latest.json").write_text(
            '{"watermark": "2026-12-23 15:00:00", "revision": 99}',
            encoding="utf-8",
        )

        pulled = db_sync.pull_if_newer(
            "roster", db_local, _sample_watermark, sync_dir=self.sync_dir, force=True
        )
        self.assertFalse(pulled)
        self.assertEqual(_read_items(db_local), {"S01": "07:00-16:30"})

    def test_bootstrap_from_fallback_backup_dir(self):
        # No sync_dir JSON yet — bootstrap directly from newest daily backup!
        _make_sample_db(
            self.backup_dir / "staff_20261221.db",
            [("E01", "resigned", "2026-12-21 18:00:00")],
        )
        db_fresh = self.root / "fresh_pc" / "staff.db"
        _make_sample_db(db_fresh, [("E01", "active", "2026-12-02 10:00:00")])

        pulled = db_sync.pull_if_newer(
            "staff",
            db_fresh,
            _sample_watermark,
            fallback_backup_dir=self.backup_dir,
            fallback_glob="staff_*.db",
            sync_dir=self.sync_dir,
            force=True,
        )
        self.assertTrue(pulled)
        self.assertEqual(_read_items(db_fresh), {"E01": "resigned"})


if __name__ == "__main__":
    unittest.main()
