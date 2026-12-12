-- Schema v4: network login for the kb-mcp tool server.
-- kb_mcp inherits kb_reader's SELECT grants and is forced read-only with a statement timeout.
-- Its password is NOT set here (public repo); set it from docker/kb-mcp/.env, see that compose file.
-- Apply by hand to an existing volume:
--   docker exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -f /docker-entrypoint-initdb.d/004_mcp_role.sql
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_migration WHERE version = 4) THEN
    RAISE NOTICE 'schema v4 already applied';
    RETURN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kb_mcp') THEN
    CREATE ROLE kb_mcp LOGIN IN ROLE kb_reader;
  END IF;
  ALTER ROLE kb_mcp SET default_transaction_read_only = on;
  ALTER ROLE kb_mcp SET statement_timeout = '20s';
  ALTER ROLE kb_mcp CONNECTION LIMIT 5;
  INSERT INTO schema_migration (version, description) VALUES (4, 'login role kb_mcp for the MCP tool server');
END $$;
