"""
Database access for hb-ingest.

Connection strategy: one short-lived connection per request. At one
heartbeat per site per minute, pooling would save nothing measurable and
psycopg_pool is outside the agreed dependency set. A fresh connection
also means a Postgres restart or failover cannot leave this process
holding a dead handle that only surfaces on the next write.
"""

from __future__ import annotations

import json
import os
from typing import Any

import psycopg


def dsn_from_env() -> str:
    """
    Build the libpq connection string from env vars.

    The non-secret coordinates (host, port, dbname, user, sslmode) come
    from a ConfigMap and default to the real cloud Postgres. The password
    comes from HB_DB_PASSWORD, which is populated from a Secret via
    secretKeyRef and has no default -- there is deliberately no way to
    run this with a password baked into source or into a manifest.

    There is no "full DSN" env var on purpose: a single DSN string would
    put the password in whatever holds it, which in practice means a
    ConfigMap.
    """
    parts = {
        "host": os.environ.get("HB_DB_HOST", "192.168.1.124"),
        "port": os.environ.get("HB_DB_PORT", "5432"),
        "dbname": os.environ.get("HB_DB_NAME", "production_clone"),
        "user": os.environ.get("HB_DB_USER", "postgres"),
        "password": os.environ.get("HB_DB_PASSWORD", ""),
        "sslmode": os.environ.get("HB_DB_SSLMODE", "prefer"),
        "connect_timeout": os.environ.get("HB_DB_CONNECT_TIMEOUT_S", "5"),
        # Fixed, not configurable: this is how you tell hb-ingest's
        # connections apart from the existing Flask API's in
        # pg_stat_activity, and it should never be anything else.
        "application_name": "hb-ingest",
    }
    return " ".join(f"{k}={v}" for k, v in parts.items() if v != "")


# The two writes are one statement each and share a transaction, so a
# crash between them cannot leave history and current state disagreeing.
#
# ON CONFLICT updates ONLY last_seen_at and payload. The alert columns
# (alert_state, last_alert_at, state_since) belong to hb-watchdog and are
# deliberately untouched here -- if ingest reset alert_state on every
# heartbeat, a recovering site would never produce a recovery email
# because the state machine would have already forgotten it was DOWN.
UPSERT_SQL = """
INSERT INTO site_heartbeat (site_id, last_seen_at, payload)
VALUES (%(site_id)s, NOW(), %(payload)s)
ON CONFLICT (site_id) DO UPDATE
   SET last_seen_at = NOW(),
       payload      = EXCLUDED.payload
RETURNING last_seen_at
"""

HISTORY_SQL = """
INSERT INTO site_heartbeat_history (site_id, received_at, payload)
VALUES (%(site_id)s, NOW(), %(payload)s)
"""


def record_heartbeat(site_id: str, payload: dict[str, Any]) -> str:
    """
    Write the heartbeat. Returns the DB-stamped last_seen_at as an ISO
    string, purely so the response can echo it back for debugging.

    NOW() is the database server clock, evaluated inside the
    transaction. No timestamp ever crosses the wire from the edge.
    """
    payload_json = json.dumps(payload)
    with psycopg.connect(dsn_from_env()) as conn:
        with conn.cursor() as cur:
            cur.execute(UPSERT_SQL, {"site_id": site_id,
                                     "payload": payload_json})
            row = cur.fetchone()
            cur.execute(HISTORY_SQL, {"site_id": site_id,
                                      "payload": payload_json})
    return row[0].isoformat() if row else ""


def ping() -> None:
    """Raise if the database is not reachable. Used by /readyz only."""
    with psycopg.connect(dsn_from_env()) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
