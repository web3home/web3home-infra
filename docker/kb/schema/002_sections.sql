-- Schema v2: one derived row per section (e.g. one per Markdown file of a chat),
-- a size-safe full-text column, and a migration log.
-- Runs automatically after 001 on a fresh volume; apply by hand to an existing one:
--   docker exec kb-db psql -U kb -d kb -v ON_ERROR_STOP=1 -f /docker-entrypoint-initdb.d/002_sections.sql
CREATE TABLE IF NOT EXISTS schema_migration (
  version     int PRIMARY KEY,
  applied_at  timestamptz NOT NULL DEFAULT now(),
  description text NOT NULL
);
COMMENT ON TABLE schema_migration IS 'Applied schema versions; files in docker/kb/schema are numbered to match.';
INSERT INTO schema_migration (version, description)
  VALUES (1, 'initial catalog: source, item, derived, chunk') ON CONFLICT DO NOTHING;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_migration WHERE version = 2) THEN
    RAISE NOTICE 'schema v2 already applied';
    RETURN;
  END IF;

  ALTER TABLE derived ADD COLUMN section text NOT NULL DEFAULT '';
  ALTER TABLE derived DROP CONSTRAINT derived_item_id_kind_producer_key;
  ALTER TABLE derived ADD CONSTRAINT derived_item_section_key UNIQUE (item_id, kind, producer, section);

  -- tsvector values are limited to 1 MB; index at most the first million characters of a section
  ALTER TABLE derived DROP COLUMN tsv;
  ALTER TABLE derived ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('simple', left(content, 1000000))) STORED;
  CREATE INDEX derived_tsv ON derived USING gin (tsv);

  COMMENT ON COLUMN derived.section IS 'Part of the item this row covers, e.g. a year of a chat; empty for the whole item.';
  COMMENT ON COLUMN derived.tsv IS 'Full-text index (simple config, language-neutral; corpus is multilingual) over the first 1,000,000 characters.';

  INSERT INTO schema_migration (version, description)
    VALUES (2, 'derived.section (one row per section), size-safe tsv');
END $$;
