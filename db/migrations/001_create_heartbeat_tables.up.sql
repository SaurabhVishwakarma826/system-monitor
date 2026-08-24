-- 001_create_heartbeat_tables.up.sql
--
-- Additive only. Creates two new tables and one tracking table.
-- Touches nothing that already exists in this database.
--
-- Apply:  psql "$DSN" -v ON_ERROR_STOP=1 -f 001_create_heartbeat_tables.up.sql

BEGIN;

-- Migration bookkeeping. Prefixed hb_ so it cannot collide with any
-- migration table the existing Flask API may already own.
CREATE TABLE IF NOT EXISTS hb_schema_migrations (
  version     TEXT PRIMARY KEY,
  applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Current state, one row per site. The watchdog owns alert_state,
-- last_alert_at and state_since. The ingest service owns last_seen_at
-- and payload, and must never write the alert columns.
CREATE TABLE IF NOT EXISTS site_heartbeat (
  site_id       TEXT PRIMARY KEY,
  last_seen_at  TIMESTAMPTZ NOT NULL,
  payload       JSONB,
  alert_state   TEXT NOT NULL DEFAULT 'OK',
  last_alert_at TIMESTAMPTZ,
  state_since   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Append-only forensics log. ~1440 rows/site/day at a 60s beat.
-- Pruning is done by hb-watchdog (HB_PRUNE_ENABLED / HB_HISTORY_RETENTION_DAYS);
-- see DEPLOYMENT.md > Operations for the alternatives.
CREATE TABLE IF NOT EXISTS site_heartbeat_history (
  id           BIGSERIAL PRIMARY KEY,
  site_id      TEXT NOT NULL,
  received_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  payload      JSONB
);

-- Named explicitly (rather than letting Postgres autogenerate) so the
-- rollback can drop it deterministically.
CREATE INDEX IF NOT EXISTS site_heartbeat_history_site_received_idx
  ON site_heartbeat_history (site_id, received_at DESC);

INSERT INTO hb_schema_migrations (version) VALUES ('001')
  ON CONFLICT (version) DO NOTHING;

COMMIT;
