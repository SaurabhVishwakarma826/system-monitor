-- 001_create_heartbeat_tables.down.sql
--
-- Rollback for 001. Drops ONLY the objects 001 created.
-- Destroys all heartbeat history. Nothing else in the database is touched.
--
-- Apply:  psql "$DSN" -v ON_ERROR_STOP=1 -f 001_create_heartbeat_tables.down.sql

BEGIN;

DROP INDEX IF EXISTS site_heartbeat_history_site_received_idx;
DROP TABLE IF EXISTS site_heartbeat_history;
DROP TABLE IF EXISTS site_heartbeat;

DELETE FROM hb_schema_migrations WHERE version = '001';

-- Drop the bookkeeping table ONLY if no other hb_ migration is recorded.
-- Dropping it unconditionally would erase the record of migrations this
-- rollback is not responsible for.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM hb_schema_migrations) THEN
    DROP TABLE hb_schema_migrations;
  END IF;
END $$;

COMMIT;
