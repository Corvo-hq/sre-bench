"""Observation projection and durable response records for the demo coordinator."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import math
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

PRODUCTS = ("opensre", "nuphos-claude", "signoz-agent", "holmesgpt")
LANES = ("lane-01", "lane-02")
SLOS = {"checkout", "payment", "shipping", "ledger"}
COUNTS = ("checkout", "orders", "checkout_p95_ms", "ledger_on_time")
RUN_ID = re.compile(r"[a-f0-9]{32}")
FAILED = "產品未能在本次演練完成分析。"
RUN_SECONDS = 180


def require_run(run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid demo run ID")


def utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def budget_run(run_id, product_id):
    return sha256(f"demo-product-v1:{run_id}:{product_id}".encode()).hexdigest()[:32]


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def project_observations(run_id, lane, started, breach_start, qualified_at, windows):
    """Keep complete windows for this generation and omit mechanism-specific labels."""
    require_run(run_id)
    if (lane not in LANES or not all(number(value) for value in (started, breach_start, qualified_at))
            or not 0 < started <= breach_start < qualified_at <= started + 300):
        raise ValueError("Invalid qualified demo window")
    projection = []
    for window in sorted(windows, key=lambda row: row["start"]):
        if (window.get("lane") != lane or window.get("generation") != run_id
                or not started <= window["start"] < window["end"] <= qualified_at):
            continue
        counts = {key: window["counts"][key] for key in COUNTS
                  if key in window["counts"] and number(window["counts"][key])}
        projection.append({
            "start": window["start"], "end": window["end"],
            "measured": sorted(SLOS.intersection(window["measured"])),
            "breached": sorted(SLOS.intersection(window["breached"])),
            "counts": counts,
        })
    if not any(row["start"] == breach_start and row["breached"] for row in projection):
        raise ValueError("No complete observation for the qualified breach")
    if any(first["end"] > second["start"] for first, second in zip(projection, projection[1:])):
        raise ValueError("Overlapping demo observations")
    return {"lane": lane, "start": projection[0]["start"], "end": projection[-1]["end"],
            "windows": projection}


def summary_text(value):
    if not isinstance(value, str):
        raise ValueError("Expected a product response")
    text = " ".join("".join(c for c in value if c.isspace() or not unicodedata.category(c).startswith("C")).split())
    if not text:
        raise ValueError("Empty product response")
    return text[:1200]


class Results:
    def __init__(self, path, clock=time.time, *, readonly=False):
        self.path = Path(path).resolve()
        self.clock = clock
        self.readonly = readonly
        if readonly:
            return
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS demo_product_results (
                run_id TEXT NOT NULL, product_id TEXT NOT NULL,
                status TEXT NOT NULL, observed_at TEXT NOT NULL,
                summary TEXT, expires REAL NOT NULL,
                PRIMARY KEY (run_id, product_id)
            )""")

    def connect(self):
        target = self.path.as_uri() + "?mode=ro" if self.readonly else self.path
        db = sqlite3.connect(target, timeout=8, uri=self.readonly)
        db.row_factory = sqlite3.Row
        return db

    def claim(self, run_id, product_id):
        require_run(run_id)
        if product_id not in PRODUCTS:
            raise ValueError("Unknown product")
        now = self.clock()
        with closing(self.connect()) as db, db:
            claim = db.execute("""INSERT OR IGNORE INTO demo_product_results VALUES
                (?, ?, 'running', ?, NULL, ?)""", (run_id, product_id, utc(now), now + RUN_SECONDS))
            return claim.rowcount == 1

    def finish(self, run_id, product_id, summary=None):
        now = self.clock()
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE demo_product_results SET status=?, observed_at=?, summary=?
                WHERE run_id=? AND product_id=? AND status='running' AND expires>?""",
                       ("completed" if summary is not None else "failed", utc(now),
                        summary_text(summary) if summary is not None else FAILED, run_id, product_id, now))

    def list(self, run_id):
        require_run(run_id)
        now = self.clock()
        # Polling is read-only. Expired attempts are shown as failed and are never retried automatically.
        rows = {}
        if not self.readonly or self.path.exists():
            with closing(self.connect()) as db:
                rows = {row["product_id"]: dict(row) for row in db.execute("""
                    SELECT product_id, status, observed_at, summary, expires
                      FROM demo_product_results WHERE run_id=?
                """, (run_id,))}
        output = []
        for product_id in PRODUCTS:
            result = rows.get(product_id, {"status": "pending", "observed_at": None, "summary": None})
            expires = result.pop("expires", None)
            if result["status"] == "running" and expires <= now:
                result.update(status="failed", observed_at=utc(expires), summary=FAILED)
            output.append(result | {"run_id": run_id, "product_id": product_id})
        return output
