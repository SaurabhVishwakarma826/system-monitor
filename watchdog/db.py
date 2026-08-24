"""Database access for hb-watchdog."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import psycopg


def dsn_from_env() -> str:
    """
    Same contract as hb-ingest: non-secret coordinates from a ConfigMap
    (defaulted to the real cloud Postgres), password from a Secret via
    HB_DB_PASSWORD, no full-DSN escape hatch that could smuggle the
    password into a ConfigMap.
    """
    parts = {
        "host": os.environ.get("HB_DB_HOST", "192.168.1.124"),
        "port": os.environ.get("HB_DB_PORT", "5432"),
        "dbname": os.environ.get("HB_DB_NAME", "production_clone"),
        "user": os.environ.get("HB_DB_USER", "postgres"),
        "password": os.environ.get("HB_DB_PASSWORD", ""),
        "sslmode": os.environ.get("HB_DB_SSLMODE", "prefer"),
        "connect_timeout": os.environ.get("HB_DB_CONNECT_TIMEOUT_S", "5"),
        "application_name": "hb-watchdog",
    }
    return " ".join(f"{k}={v}" for k, v in parts.items() if v != "")


@dataclass
class SiteRow:
    site_id: str
    alert_state: str
    # All three are durations in seconds computed by Postgres from its
    # own clock, so nothing here depends on this pod's clock being right.
    age_s: float
    elapsed_in_state_s: float
    since_last_alert_s: float | None
    payload: dict[str, Any] | None
    last_seen_at_iso: str


FETCH_SQL = """
SELECT site_id,
       alert_state,
       EXTRACT(EPOCH FROM (NOW() - last_seen_at))::float8  AS age_s,
       EXTRACT(EPOCH FROM (NOW() - state_since))::float8   AS elapsed_in_state_s,
       EXTRACT(EPOCH FROM (NOW() - last_alert_at))::float8 AS since_last_alert_s,
       payload,
       last_seen_at
FROM site_heartbeat
ORDER BY site_id
"""

SET_STATE_SQL = """
UPDATE site_heartbeat
   SET alert_state = %(state)s,
       state_since = NOW()
 WHERE site_id = %(site_id)s
"""

STAMP_ALERT_SQL = """
UPDATE site_heartbeat
   SET last_alert_at = NOW()
 WHERE site_id = %(site_id)s
"""

PRUNE_SQL = """
DELETE FROM site_heartbeat_history
 WHERE received_at < NOW() - (%(days)s || ' days')::interval
"""


def connect() -> psycopg.Connection:
    # autocommit: every statement this service issues is independently
    # meaningful, and holding a transaction open across an SMTP send
    # (which can block for the full SMTP timeout) would pin a Postgres
    # backend and block VACUUM for no benefit.
    return psycopg.connect(dsn_from_env(), autocommit=True)


def try_advisory_lock(conn: psycopg.Connection, key: int) -> bool:
    """
    Take a session-scoped advisory lock, or return False if another
    watchdog run already holds it.

    This is what makes concurrent runs safe. Without it, two overlapping
    runs could both read alert_state='DOWN' with last_alert_at still
    NULL and both send the same alert. The lock is released
    automatically when the connection closes, including on a crash, so a
    killed watchdog cannot wedge the next run out.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
        row = cur.fetchone()
        return bool(row and row[0])


def fetch_sites(conn: psycopg.Connection) -> list[SiteRow]:
    with conn.cursor() as cur:
        cur.execute(FETCH_SQL)
        rows = cur.fetchall()
    return [
        SiteRow(
            site_id=r[0],
            alert_state=r[1],
            age_s=float(r[2]),
            elapsed_in_state_s=float(r[3]),
            since_last_alert_s=None if r[4] is None else float(r[4]),
            payload=r[5],
            last_seen_at_iso=r[6].isoformat() if r[6] else "",
        )
        for r in rows
    ]


def set_state(conn: psycopg.Connection, site_id: str, state: str) -> None:
    with conn.cursor() as cur:
        cur.execute(SET_STATE_SQL, {"state": state, "site_id": site_id})


def stamp_alert(conn: psycopg.Connection, site_id: str) -> None:
    """
    Called ONLY after a notifier returned successfully. If delivery
    failed we leave last_alert_at alone so the next run retries rather
    than treating the ladder as advanced.
    """
    with conn.cursor() as cur:
        cur.execute(STAMP_ALERT_SQL, {"site_id": site_id})


def prune_history(conn: psycopg.Connection, retention_days: int) -> int:
    with conn.cursor() as cur:
        cur.execute(PRUNE_SQL, {"days": str(retention_days)})
        return cur.rowcount
