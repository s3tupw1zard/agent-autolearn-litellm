"""Small private cache shared by recall subprocesses and CLI memory writes."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from config import ConfigError


_MAX_SNAPSHOTS = 32


class RecallCache:
    def __init__(self, home: Path):
        self.path = home / ".recall" / "snapshots.sqlite3"

    @contextmanager
    def _connect(self):
        directory = self.path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = directory.lstat().st_mode
        if not stat.S_ISDIR(mode) or mode & 0o077:
            raise OSError("recall cache directory must be private")
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        mode = self.path.lstat().st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise OSError("recall cache file must be private")
        with closing(sqlite3.connect(self.path, timeout=0.2)) as db, db:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("CREATE TABLE IF NOT EXISTS generation (id INTEGER PRIMARY KEY, value INTEGER)")
            db.execute("INSERT OR IGNORE INTO generation VALUES (1, 0)")
            db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
                key TEXT PRIMARY KEY, fetched REAL, expires REAL, payload TEXT
            )""")
            yield db

    def read(self, key: str, now: float):
        with self._connect() as db:
            db.execute("DELETE FROM snapshots WHERE expires <= ? OR fetched > ?", (now, now))
            generation, = db.execute("SELECT value FROM generation").fetchone()
            row = db.execute(
                "SELECT fetched, payload FROM snapshots WHERE key = ?", (key,),
            ).fetchone()
            return generation, row

    def store(self, key: str, generation: int, now: float, expires: float, payload: str):
        with self._connect() as db:
            current, = db.execute("SELECT value FROM generation").fetchone()
            if current != generation:
                return False
            db.execute("REPLACE INTO snapshots VALUES (?, ?, ?, ?)", (key, now, expires, payload))
            db.execute(
                "DELETE FROM snapshots WHERE key IN (SELECT key FROM snapshots "
                "ORDER BY fetched DESC, key LIMIT -1 OFFSET ?)", (_MAX_SNAPSHOTS,),
            )
            return True

    def invalidate(self):
        # Uncached writers (including on a fresh install) need no cache files.
        if not self.path.exists():
            return
        try:
            with self._connect() as db:
                db.execute("UPDATE generation SET value = value + 1")
                db.execute("DELETE FROM snapshots")
        except (OSError, sqlite3.Error):
            raise ConfigError("memory recall cache invalidation failed") from None
