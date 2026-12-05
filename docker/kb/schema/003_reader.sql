-- Schema v3: read-only role for AI tools.
-- kb_reader has no password, so it can log in only over the container's local socket
-- (docker exec), never over the network. Every session is read-only with a statement timeout.
-- Apply by hand to an existing volume:
--   docker exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -f /docker-entrypoint-initdb.d/003_reader.sql
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_migration WHERE version = 3) THEN
    RAISE NOTICE 'schema v3 already applied';
    RETURN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kb_reader') THEN
    CREATE ROLE kb_reader LOGIN;
  END IF;
  ALTER ROLE kb_reader SET default_transaction_read_only = on;
  ALTER ROLE kb_reader SET statement_timeout = '20s';
  GRANT CONNECT ON DATABASE kb TO kb_reader;
  GRANT USAGE ON SCHEMA public TO kb_reader;
  GRANT SELECT ON ALL TABLES IN SCHEMA public TO kb_reader;
  ALTER DEFAULT PRIVILEGES FOR ROLE kb IN SCHEMA public GRANT SELECT ON TABLES TO kb_reader;
  INSERT INTO schema_migration (version, description) VALUES (3, 'read-only role kb_reader for AI tools');
END $$;
