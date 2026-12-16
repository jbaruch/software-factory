"""Project each native quota window to its reset, and score how much spare quota a subscription would waste.

Every window states its remaining percentage, its reset and its period, so the average burn since the window
started follows from one reading. Tracked readings add the recent rate, which catches a burst the period average
hides; the projection uses the higher of the two. A window's spare rate is how many more points per hour it could
spend and still reach zero exactly at its reset: positive quota will expire unused, negative quota runs out first.

This module owns `~/.local/state/software-factory/quota-history-v1.sqlite3`, schema version 1:

- `readings(schema_version, pool, window, reset_at, observed_at, remaining_pct)`: one row per refill reading of
  a window. `pool` is the shared native pool; instants are Unix seconds.
- `launches(schema_version, pool, launched_at)`: one row per worker Factory launched on the pool.

Only `track` and `note_launch` read or write it. Each `track` deletes readings whose period has reset and launches
older than the recent span. Readers use only version 1 rows; any other version is no usable prior state. The store
holds no task data or credentials. A missing or unreadable store yields no recent rate or launch cost and never
blocks a dispatch; the period projection does not depend on it.
"""

from contextlib import closing
from pathlib import Path
import sqlite3

SCHEMA_VERSION = 1
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS readings (
        schema_version INTEGER NOT NULL, pool TEXT NOT NULL, window TEXT NOT NULL, reset_at REAL NOT NULL,
        observed_at REAL NOT NULL, remaining_pct REAL NOT NULL, PRIMARY KEY (pool, window, reset_at, observed_at))""",
    """CREATE TABLE IF NOT EXISTS launches (
        schema_version INTEGER NOT NULL, pool TEXT NOT NULL, launched_at REAL NOT NULL)""",
)
# Native percentages move in whole points. One point of the used share may be rounding, so the average leaves it
# out, and no rate is measured over less than an hour, where one rounding step shifts it by at most a point per hour.
ROUNDING_POINTS = 1
MIN_SPAN_HOURS = 1
# The recent rate compares with the oldest reading of the last six hours: long enough to smooth rounding, short
# enough to reflect the work running now rather than earlier in a weekly window.
RECENT_HOURS = 6
# A pool's cost per launch is the points it lost over the recent span divided by Factory's launches on it. Fewer
# than three launches leave the share dominated by interactive use or one unusual worker, and a loss under one point
# is rounding, so neither measures anything.
MIN_LAUNCHES = 3


def project(remaining, reset, period_hours, now, recent=None):
    """Return the deterministic burn-down of one window."""
    hours_to_reset = max(0.0, (reset - now).total_seconds() / 3600)
    used = max(0.0, 100 - remaining - ROUNDING_POINTS)
    average = used / max(period_hours - hours_to_reset, MIN_SPAN_HOURS)
    burn = max(average, recent or 0.0)
    item = {
        "remaining_pct": remaining,
        "reset_at": reset.isoformat(),
        "period_hours": period_hours,
        "hours_to_reset": round(hours_to_reset, 2),
        "average_burn_pph": round(average, 2),
        "burn_pph": round(burn, 2),
        "hours_to_empty": round(remaining / burn, 2) if burn > 0 else None,
        "projected_remaining_at_reset_pct": round(max(0.0, remaining - burn * hours_to_reset), 1),
        "exhausts_before_reset": burn > 0 and remaining / burn < hours_to_reset,
    }
    if recent is not None:
        item["recent_burn_pph"] = round(recent, 2)
    return item


def spare_pph(remaining, hours_to_reset, burn, committed=0.0):
    """Points per hour the window could still spend before its reset, after `committed` points already assigned.

    A window resetting within the hour counts as an hour away: no launch spends its quota faster than that.
    """
    return (remaining - committed) / max(hours_to_reset, MIN_SPAN_HOURS) - burn


def track(path: Path, readings, now):
    """Record this refill's readings. Return the recent burn rate and the measured cost per launch, each keyed by
    (pool, window), where the history allows.

    `readings` holds `(pool, window, reset, remaining_pct)` tuples with timezone-aware resets. A rate needs an
    earlier reading of the same period between one and six hours old whose remaining percentage is not below the
    current one; a launch cost also needs at least three launches on the pool since that reading. Raises OSError or
    sqlite3.Error when the store is unusable.
    """
    at = now.timestamp()
    rates, costs = {}, {}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for table in SCHEMA:
            db.execute(table)
        db.execute("DELETE FROM readings WHERE schema_version = ? AND reset_at <= ?", (SCHEMA_VERSION, at))
        db.execute("DELETE FROM launches WHERE schema_version = ? AND launched_at < ?",
                   (SCHEMA_VERSION, at - RECENT_HOURS * 3600))
        for pool, window, reset, remaining in readings:
            key = (pool, window, reset.timestamp())
            earlier = db.execute(
                "SELECT observed_at, remaining_pct FROM readings WHERE schema_version = ? AND pool = ? "
                "AND window = ? AND reset_at = ? AND observed_at BETWEEN ? AND ? ORDER BY observed_at LIMIT 1",
                (SCHEMA_VERSION, *key, at - RECENT_HOURS * 3600, at - MIN_SPAN_HOURS * 3600),
            ).fetchone()
            if earlier is not None and earlier[1] >= remaining:
                rates[(pool, window)] = (earlier[1] - remaining) * 3600 / (at - earlier[0])
                launched, = db.execute(
                    "SELECT COUNT(*) FROM launches WHERE schema_version = ? AND pool = ? AND launched_at >= ?",
                    (SCHEMA_VERSION, pool, earlier[0]),
                ).fetchone()
                if launched >= MIN_LAUNCHES and earlier[1] - remaining >= ROUNDING_POINTS:
                    costs[(pool, window)] = (earlier[1] - remaining) / launched
            db.execute("INSERT OR IGNORE INTO readings VALUES (?, ?, ?, ?, ?, ?)",
                       (SCHEMA_VERSION, *key, at, remaining))
    return rates, costs


def note_launch(path: Path, pool, now):
    """Record one worker launch on the shared pool. Raises OSError or sqlite3.Error when the store is unusable."""
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        for table in SCHEMA:
            db.execute(table)
        db.execute("INSERT INTO launches VALUES (?, ?, ?)", (SCHEMA_VERSION, pool, now.timestamp()))
