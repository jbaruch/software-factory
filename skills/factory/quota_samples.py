"""Factory-owned schema v1 for optional, host-local quota observations.

The launcher reads and replaces one record per native pool and window. The
record holds the current reset, observation time, remaining percentage and
last measured burn. A record is evidence for a forecast, never admission.
Incompatible versions supply no prior reading. Only Factory writes this file.
"""

from contextlib import closing
import math
from pathlib import Path
import sqlite3
import sys


MIN_INTERVAL = 5 * 60
MAX_INTERVAL = 2 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_samples (
    pool TEXT NOT NULL,
    window TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    reset_at REAL NOT NULL,
    observed_at REAL NOT NULL,
    remaining_pct REAL NOT NULL,
    burn_pph REAL,
    PRIMARY KEY (pool, window)
)
"""


def usable_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def observe(db, pool, name, reset, at, remaining):
    previous = db.execute(
        "SELECT schema_version, reset_at, observed_at, remaining_pct, burn_pph "
        "FROM quota_samples WHERE pool = ? AND window = ?", (pool, name),
    ).fetchone()
    burn = None
    if previous is not None:
        schema, prior_reset, prior_at, prior_remaining, prior_burn = previous
        if schema != 1:
            return None
        if (not all(usable_number(n) for n in (prior_reset, prior_at, prior_remaining))
                or not 0 <= prior_remaining <= 100 or prior_at >= prior_reset):
            raise ValueError("unexpected quota sample")
        elapsed = at - prior_at
        if elapsed < 0:
            return None
        if elapsed == 0:
            return prior_burn if (reset, remaining) == (prior_reset, prior_remaining) else None
        if reset == prior_reset and remaining <= prior_remaining and elapsed <= MAX_INTERVAL:
            if elapsed < MIN_INTERVAL:
                return prior_burn
            if remaining == prior_remaining:
                # Preserve the anchor across rounded readings without claiming zero burn.
                return None
            burn = (prior_remaining - remaining) * 3600 / elapsed
    db.execute(
        "INSERT OR REPLACE INTO quota_samples VALUES (?, ?, 1, ?, ?, ?, ?)",
        (pool, name, reset, at, remaining, burn),
    )
    return burn


def add_measured_burn(pools, path: Path):
    observations = [
        (evidence.get("shared_pool", pool), window, evidence["observed_at"])
        for pool, evidence in pools.items() if "observed_at" in evidence
        for window in evidence.get("windows", [])
        if "reset_at" in window and window["reset_at"].timestamp() > evidence["observed_at"]
    ]
    if not observations:
        return
    estimated = []
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(SCHEMA)
            for pool, window, at in observations:
                burn = observe(db, pool, window["name"], window["reset_at"].timestamp(), at, window["remaining_pct"])
                if usable_number(burn) and burn > 0:
                    estimated.append((window, burn))
    except (OSError, sqlite3.Error, ValueError):
        print(f"Quota history unavailable at {path}. Check its access if it persists; using live quota only.",
              file=sys.stderr)
        return
    for window, burn in estimated:
        window["burn_pph"] = burn
