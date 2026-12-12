#!/usr/bin/env python3
"""kbtools.py - read-only access to the kb catalog, shared by kb_ask.py and kb_mcp.py.

KB runs SQL through a psql command (`docker exec -i kb-db psql -U kb_reader -d kb` on the host,
`psql -h kb-db -U kb_mcp -d kb` in a container), always inside a read-only transaction.
"""
import os
import re
import secrets
import shlex
import subprocess

DEFAULT_PSQL = "docker exec -i kb-db psql -U kb_reader -d kb"
# Every tool result stays in the model's context for the rest of the question, and chat text in
# Cyrillic or Georgian costs far more tokens per character than English: keep results small.
MAX_ROWS, MAX_CELL, MAX_RESULT = 40, 300, 5000
CUT_NOTE = "\n(result cut to save context: ask for less - add a pattern, lower count or limit, or select fewer columns)"

CONVENTIONS = """\
Conventions in this catalog:
- item.kind 'photo'/'video' (source nextcloud): uri = path in the Nextcloud files, own_date = capture time.
  meta keys: folder_label (album/event from the folder name), place {city, country, home, dist_km}
  (home=true means Berlin), gps [lat, lon], people (list of names; 'person N' = unnamed face cluster),
  faces, camera_make, camera_model, width, height, duration_s, empty, nc_fileid.
  own_date_source 'filesystem' means the date is uncertain.
- item.kind 'chat' (source whatsapp): title = contact or group name, meta {chat_type: direct|group,
  messages, first, last, years}. The text is in derived (one row per year, section = '2019' or
  '2019_part2'); each line is '- [YYYY-MM-DD HH:MM] **Sender:** text' in local time. 'Me' is the owner.
- JSON access: meta->'place'->>'city', meta->'people' ? 'Name', (meta->>'messages')::int.
- Never select derived.content in sql (it is huge); use search_text and read_lines for text.
- camera_model is the raw EXIF model code; do not translate it into a product name.
"""
NC_URL = os.environ.get("KB_NC_URL", "").rstrip("/")
# Short form of the link rule, added to the sql tool description: clients such as Open WebUI
# always pass tool descriptions to the model, but the model does not always call describe_kb.
LINK_HINT = (f" To link photos/videos, select '{NC_URL}/f/' || (meta->>'nc_fileid') AS link and write "
             "[file name](link) in the answer; never build links any other way." if NC_URL else "")
if NC_URL:
    CONVENTIONS += (f"- Links: meta->>'nc_fileid' is the Nextcloud file id. To link a photo or video, select\n"
                    f"  '{NC_URL}/f/' || (meta->>'nc_fileid') AS link and show it as a Markdown link\n"
                    f"  [file name](link). Never build links any other way; without nc_fileid give the path only.\n")

TOOLS = [
    {"type": "function", "function": {
        "name": "sql",
        "description": "Run one read-only SELECT (or WITH ... SELECT) on the catalog. At most 50 rows are returned; long values are cut." + LINK_HINT,
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "search_text",
        "description": "Full-text search over chat and document text. Supports \"exact phrase\", OR, -exclude. Returns derived ids, item titles, sections and snippets, best matches first.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "source": {"type": "string", "description": "optional: whatsapp, nextcloud, ..."},
            "date_from": {"type": "string", "description": "optional YYYY-MM-DD; limits by section year"},
            "date_to": {"type": "string", "description": "optional YYYY-MM-DD"},
            "limit": {"type": "integer", "default": 8}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_lines",
        "description": "Read lines of one derived section. With pattern (case-insensitive regex), return only matching lines with one line of context; otherwise return count lines from start.",
        "parameters": {"type": "object", "properties": {
            "derived_id": {"type": "integer"},
            "pattern": {"type": "string"},
            "start": {"type": "integer", "default": 1},
            "count": {"type": "integer", "default": 40}}, "required": ["derived_id"]}}},
]


def lit(s):
    while True:
        tag = "$q" + secrets.token_hex(4) + "$"
        if tag not in s:
            return f"{tag}{s}{tag}"


class KB:
    def __init__(self, psql):
        self.psql = shlex.split(psql)

    def run(self, sql):
        r = subprocess.run(self.psql + ["-X", "-q", "-A", "-F", "\t", "-P", "footer=off", "-v", "ON_ERROR_STOP=1"],
                           input=f"BEGIN READ ONLY;\n{sql}\nROLLBACK;\n", capture_output=True, text=True)
        if r.returncode:
            errs = [l for l in r.stderr.splitlines() if l.startswith(("ERROR:", "psql:"))]
            raise RuntimeError((errs[0] if errs else r.stderr.strip()[-200:]) or "query failed")
        return r.stdout

    def sql(self, query):
        q = query.strip().rstrip(";").strip()
        if not re.match(r"(?is)^(select|with)\b", q) or ";" in q:
            return "error: only a single SELECT or WITH ... SELECT statement is allowed"
        out = self.run(f"SELECT * FROM (\n{q}\n) AS _q LIMIT {MAX_ROWS + 1};")
        lines = out.rstrip("\n").split("\n") if out.strip() else []
        cut = len(lines) > MAX_ROWS + 1
        lines = ["\t".join(v if len(v) <= MAX_CELL else v[:MAX_CELL] + "…" for v in l.split("\t"))
                 for l in lines[:MAX_ROWS + 1]]
        res = "\n".join(lines) or "(no rows)"
        return res + ("\n(more rows exist; refine the query)" if cut else "")

    def search_text(self, query, source=None, date_from=None, date_to=None, limit=8):
        limit = max(1, min(int(limit or 8), 15))
        where = [f"d.tsv @@ websearch_to_tsquery('simple', {lit(query)})"]
        if source:
            where.append(f"s.name = {lit(source)}")
        if date_from:
            where.append(f"left(d.section, 4) >= {lit(date_from[:4])}")
        if date_to:
            where.append(f"left(d.section, 4) <= {lit(date_to[:4])}")
        out = self.run(
            "SELECT d.id AS derived_id, s.name AS source, i.title, d.section, d.md_path, "
            f"replace(ts_headline('simple', d.content, websearch_to_tsquery('simple', {lit(query)}), "
            "'MaxFragments=3,MaxWords=18,MinWords=6,FragmentDelimiter= … ,StartSel=«,StopSel=»'), E'\\n', ' ') AS snippet "
            "FROM derived d JOIN item i ON i.id = d.item_id JOIN source s ON s.id = i.source_id "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY ts_rank(d.tsv, websearch_to_tsquery('simple', {lit(query)})) DESC LIMIT {limit};")
        rows = out.strip().split("\n")
        return out.strip() if len(rows) > 1 else "(no matches)"

    def read_lines(self, derived_id, pattern=None, start=1, count=40):
        out = self.run(f"SELECT content FROM derived WHERE id = {int(derived_id)};")
        if not out.strip():
            return "(no such derived row)"
        text = out.split("\n", 1)[1] if "\n" in out else ""
        lines = text.split("\n")
        count = max(1, min(int(count or 40), 100))
        if pattern:
            try:
                rx = re.compile(pattern, re.I)
            except re.error as e:
                return f"error: bad regex: {e}"
            keep = set()
            for n, l in enumerate(lines):
                if rx.search(l):
                    keep.update((n - 1, n, n + 1))
            sel = sorted(k for k in keep if 0 <= k < len(lines))[:count]
            if not sel:
                return "(no matching lines)"
            return "\n".join(f"{k + 1}: {lines[k]}" for k in sel)
        s = max(1, int(start or 1)) - 1
        return "\n".join(f"{k + 1}: {lines[k]}" for k in range(s, min(s + count, len(lines)))) + \
            (f"\n(section has {len(lines)} lines)" if s + count < len(lines) else "")

    def schema_text(self):
        out = self.run(
            "SELECT c.relname, coalesce(obj_description(c.oid, 'pg_class'), ''), "
            "string_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod) || "
            "coalesce(' -- ' || col_description(c.oid, a.attnum), ''), E'\\x1F' ORDER BY a.attnum) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
            "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
            "WHERE c.relkind = 'r' AND c.relname <> 'schema_migration' GROUP BY c.oid, c.relname ORDER BY c.relname;")
        parts = []
        for row in out.strip().split("\n")[1:]:
            name, desc, cols = row.split("\t", 2)
            parts.append(f"table {name}: {desc}\n    " + cols.replace("\x1f", "\n    "))
        stats = self.run("SELECT s.name, i.kind, count(*) FROM item i JOIN source s ON s.id = i.source_id "
                         "WHERE i.deleted_at IS NULL GROUP BY 1, 2 ORDER BY 1, 2;")
        return "\n".join(parts) + "\n\nCurrent contents (source, kind, items):\n" + stats.strip()

    def describe(self):
        """Conventions plus the live schema: what a model needs before querying."""
        return CONVENTIONS + "\nSchema:\n" + self.schema_text()
