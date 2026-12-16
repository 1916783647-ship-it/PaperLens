"""Single-server durable analysis state and stage journal."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def digest(value):
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


class Store:
    def __init__(self, root):
        directory = Path(root) / "analyses"
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "state.sqlite3"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS records (owner TEXT, kind TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(owner,kind,id))"
            )

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=20)
        try:
            with db:
                yield db
        finally:
            db.close()

    def put(self, owner, kind, key, value, *, new=False):
        with self.db() as db:
            db.execute(
                ("INSERT" if new else "INSERT OR REPLACE") + " INTO records VALUES (?,?,?,?)",
                (owner, kind, key, encode(value)),
            )

    def get(self, owner, kind, key, default=None):
        with self.db() as db:
            row = db.execute(
                "SELECT data FROM records WHERE owner=? AND kind=? AND id=?", (owner, kind, key)
            ).fetchone()
        return json.loads(row[0]) if row else default

    def rows(self, owner, kind):
        with self.db() as db:
            rows = db.execute(
                "SELECT id,data FROM records WHERE owner=? AND kind=? ORDER BY rowid", (owner, kind)
            ).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def reserve(self, owner, key, previous, event):
        # Compare and write in one transaction before the model transport sees a request.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT data FROM records WHERE owner=? AND kind='calls' AND id=?", (owner, key)
            ).fetchone()
            if (json.loads(row[0]) if row else None) != previous:
                return False
            db.execute(
                "INSERT OR REPLACE INTO records VALUES (?,'calls',?,?)", (owner, key, encode(event))
            )
            return True
