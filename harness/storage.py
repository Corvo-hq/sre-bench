"""Single-host durable coordinator, for use on a local filesystem."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, stamp REAL NOT NULL, run_id TEXT NOT NULL,
    kind TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_run ON events (run_id, seq);
CREATE TRIGGER IF NOT EXISTS events_immutable_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_immutable_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, state TEXT NOT NULL, lane TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leases (
    lane TEXT PRIMARY KEY, run_id TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY, lane TEXT NOT NULL, triggered_at REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    run_id TEXT NOT NULL, channel TEXT NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY(run_id, channel)
);
"""


class Journal:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def append(self, run_id: str, kind: str, **payload):
        with self.transaction() as db:
            self.record(db, run_id, kind, **payload)

    def record(self, db, run_id: str, kind: str, *, event_stamp=None, **payload):
        stamp = self.clock() if event_stamp is None else event_stamp
        db.execute("INSERT INTO events(stamp,run_id,kind,payload) VALUES(?,?,?,?)",
                   (stamp, run_id, kind, json.dumps(payload, sort_keys=True, allow_nan=False)))

    def events(self, run_id: str) -> list[dict]:
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM events WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        return [dict(row) | {"payload": json.loads(row["payload"])} for row in rows]

    def consume(self, run_id: str, channel: str, limit: int):
        with self.transaction() as db:
            row = db.execute("SELECT count FROM attempts WHERE run_id=? AND channel=?", (run_id, channel)).fetchone()
            if row and row["count"] >= limit:
                raise PermissionError("Attempt quota exhausted")
            db.execute("""INSERT INTO attempts VALUES(?,?,1)
                          ON CONFLICT(run_id,channel) DO UPDATE SET count=count+1""", (run_id, channel))
