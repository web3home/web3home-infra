-- Knowledge base catalog, schema v1.
-- Rule: originals (Nextcloud files, chat exports) are the system of record.
-- Everything here is an index or derived data and can be rebuilt from them.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE source (
  id          smallserial PRIMARY KEY,
  name        text UNIQUE NOT NULL,
  root        text,
  description text
);
COMMENT ON TABLE source IS 'Where items come from (nextcloud, openwebui, whatsapp, ...).';
COMMENT ON COLUMN source.root IS 'Base location that item.uri is relative to.';

CREATE TABLE item (
  id              bigserial PRIMARY KEY,
  source_id       smallint NOT NULL REFERENCES source(id),
  uri             text NOT NULL,
  kind            text NOT NULL,
  mime            text,
  size_bytes      bigint,
  sha256          bytea,
  mtime           timestamptz,
  own_date        timestamptz,
  own_date_source text,
  title           text,
  lang            text,
  meta            jsonb NOT NULL DEFAULT '{}',
  first_seen      timestamptz NOT NULL DEFAULT now(),
  last_seen       timestamptz NOT NULL DEFAULT now(),
  deleted_at      timestamptz,
  UNIQUE (source_id, uri)
);
COMMENT ON TABLE item IS 'One row per original: a file, or a logical item such as a chat.';
COMMENT ON COLUMN item.uri IS 'Path relative to source.root, or a stable id for non-file items.';
COMMENT ON COLUMN item.kind IS 'document, photo, video, audio, music, chat, archive, code-tree, other.';
COMMENT ON COLUMN item.sha256 IS 'Content hash; equal hashes mean duplicate copies.';
COMMENT ON COLUMN item.mtime IS 'Filesystem modification time.';
COMMENT ON COLUMN item.own_date IS 'The date the item is about (EXIF capture, document date, first message), not the file time.';
COMMENT ON COLUMN item.own_date_source IS 'How own_date was found: exif, filename, content, filesystem.';
COMMENT ON COLUMN item.meta IS 'Type-specific metadata: EXIF, GPS, ID3, duration, chat participants.';
COMMENT ON COLUMN item.deleted_at IS 'Set when the original disappears. Rows are never hard-deleted by a scan.';
CREATE INDEX item_sha256   ON item (sha256);
CREATE INDEX item_kind_dt  ON item (kind, own_date);
CREATE INDEX item_uri_trgm ON item USING gin (uri gin_trgm_ops);
CREATE INDEX item_meta     ON item USING gin (meta);

CREATE TABLE derived (
  id           bigserial PRIMARY KEY,
  item_id      bigint NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  kind         text NOT NULL,
  producer     text NOT NULL,
  input_sha256 bytea,
  created_at   timestamptz NOT NULL DEFAULT now(),
  md_path      text,
  content      text NOT NULL,
  tsv          tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
  UNIQUE (item_id, kind, producer)
);
COMMENT ON TABLE derived IS 'Text extracted or generated from an item. Always rebuildable from the original.';
COMMENT ON COLUMN derived.kind IS 'text, transcript, caption, summary.';
COMMENT ON COLUMN derived.producer IS 'Tool or model plus version that produced the content.';
COMMENT ON COLUMN derived.input_sha256 IS 'item.sha256 at production time; differs from the current hash means stale.';
COMMENT ON COLUMN derived.md_path IS 'Readable Markdown copy in the Knowledge/ folder, if any.';
COMMENT ON COLUMN derived.tsv IS 'Full-text index, simple config (language-neutral; corpus is multilingual).';
CREATE INDEX derived_tsv ON derived USING gin (tsv);

CREATE TABLE chunk (
  id              bigserial PRIMARY KEY,
  derived_id      bigint NOT NULL REFERENCES derived(id) ON DELETE CASCADE,
  ord             int NOT NULL,
  content         text NOT NULL,
  embedding_model text,
  embedding       vector,
  UNIQUE (derived_id, ord)
);
COMMENT ON TABLE chunk IS 'Retrieval chunks with optional embeddings. Empty in v1; one embedding model at a time, re-embed on change.';

INSERT INTO source (name, root, description) VALUES
  ('nextcloud', 'nextcloud:rexellex/files', 'Files of the Nextcloud user rexellex'),
  ('openwebui', 'openwebui:chat',           'Open WebUI chat history'),
  ('whatsapp',  'whatsapp:msgstore',        'WhatsApp history from an Android backup');
