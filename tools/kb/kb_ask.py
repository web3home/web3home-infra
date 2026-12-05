#!/usr/bin/env python3
"""kb_ask.py - ask the local model a question about the knowledge base.

The model gets three read-only tools:
  sql          a SELECT on the catalog, run as role kb_reader in a read-only transaction
  search_text  full-text search over derived text (chats, documents), with snippets
  read_lines   lines of one derived section, optionally only those matching a regex
It loops (call tools, read results) until it answers. The schema it sees is read from the
database's own comments, so the prompt stays correct when the schema grows.

Talks to llama-server and kb-db through `docker exec`; no ports or passwords needed.
  kb_ask.py "Which photos with Manu were taken in Tbilisi?"
  kb_ask.py -v "..."      also print every tool call and a short result preview
"""
import argparse
import datetime as dt
import json
import re
import secrets
import shlex
import subprocess
import sys

DEFAULT_PSQL = "docker exec -i kb-db psql -U kb_reader -d kb"
DEFAULT_LLM = ("docker exec -i llama-server curl -sS --max-time 600 -H Content-Type:application/json "
               "--data-binary @- http://localhost:8000/v1/chat/completions")
MAX_ROWS, MAX_CELL, MAX_RESULT = 50, 300, 8000

CONVENTIONS = """\
Conventions in this catalog:
- item.kind 'photo'/'video' (source nextcloud): uri = path in the Nextcloud files, own_date = capture time.
  meta keys: folder_label (album/event from the folder name), place {city, country, home, dist_km}
  (home=true means Berlin), gps [lat, lon], people (list of names; 'person N' = unnamed face cluster),
  faces, camera_make, camera_model, width, height, duration_s, empty.
  own_date_source 'filesystem' means the date is uncertain.
- item.kind 'chat' (source whatsapp): title = contact or group name, meta {chat_type: direct|group,
  messages, first, last, years}. The text is in derived (one row per year, section = '2019' or
  '2019_part2'); each line is '- [YYYY-MM-DD HH:MM] **Sender:** text' in local time. 'Me' is the owner.
- JSON access: meta->'place'->>'city', meta->'people' ? 'Name', (meta->>'messages')::int.
- Never select derived.content in sql (it is huge); use search_text and read_lines for text.
"""

TOOLS = [
    {"type": "function", "function": {
        "name": "sql",
        "description": "Run one read-only SELECT (or WITH ... SELECT) on the catalog. At most 50 rows are returned; long values are cut.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "search_text",
        "description": "Full-text search over chat and document text. Supports \"exact phrase\", OR, -exclude. Returns derived ids, item titles, sections and snippets, best matches first.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "source": {"type": "string", "description": "optional: whatsapp, nextcloud, ..."},
            "date_from": {"type": "string", "description": "optional YYYY-MM-DD; limits by section year"},
            "date_to": {"type": "string", "description": "optional YYYY-MM-DD"},
            "limit": {"type": "integer", "default": 10}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_lines",
        "description": "Read lines of one derived section. With pattern (case-insensitive regex), return only matching lines with one line of context; otherwise return count lines from start.",
        "parameters": {"type": "object", "properties": {
            "derived_id": {"type": "integer"},
            "pattern": {"type": "string"},
            "start": {"type": "integer", "default": 1},
            "count": {"type": "integer", "default": 80}}, "required": ["derived_id"]}}},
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

    def search_text(self, query, source=None, date_from=None, date_to=None, limit=10):
        limit = max(1, min(int(limit or 10), 25))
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

    def read_lines(self, derived_id, pattern=None, start=1, count=80):
        out = self.run(f"SELECT content FROM derived WHERE id = {int(derived_id)};")
        if not out.strip():
            return "(no such derived row)"
        text = out.split("\n", 1)[1] if "\n" in out else ""
        lines = text.split("\n")
        count = max(1, min(int(count or 80), 200))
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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--model", default="qwen3.8-flash-next-UD")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--psql", default=DEFAULT_PSQL)
    ap.add_argument("--llm", default=DEFAULT_LLM, help="command that reads a chat-completions request on stdin")
    a = ap.parse_args()
    kb = KB(a.psql)

    system = (f"You answer questions about the owner's personal knowledge base (photos, chats, documents). "
              f"Today is {dt.date.today():%Y-%m-%d}. Use the tools to look things up; never guess facts that "
              "are not in tool results. Plan briefly, query, then answer. Cite sources as file paths "
              "(item.uri for files, derived.md_path for chats) and dates. If the data does not answer the "
              "question, say so and say what is missing. Answer in the language of the question.\n\n"
              f"{CONVENTIONS}\nSchema:\n{kb.schema_text()}")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": a.question}]
    tools = {"sql": kb.sql, "search_text": kb.search_text, "read_lines": kb.read_lines}

    for step in range(a.max_steps):
        req = {"model": a.model, "messages": messages, "tools": TOOLS, "temperature": 0.3, "max_tokens": 4096}
        r = subprocess.run(shlex.split(a.llm), input=json.dumps(req), capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"LLM call failed: {r.stderr.strip()[-300:]}")
        try:
            msg = json.loads(r.stdout)["choices"][0]["message"]
        except (ValueError, KeyError, IndexError):
            sys.exit(f"unexpected LLM response: {r.stdout[:300]}")
        calls = msg.get("tool_calls") or []
        if not calls:
            print(msg.get("content") or "(no answer)")
            return
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
                result = tools[name](**args) if name in tools else f"error: unknown tool {name}"
            except Exception as e:  # report tool errors back to the model so it can correct itself
                args, result = locals().get("args", {}), f"error: {e}"
            result = result if len(result) <= MAX_RESULT else result[:MAX_RESULT] + "\n(result cut)"
            if a.verbose:
                print(f"[{step + 1}] {name} {json.dumps(args, ensure_ascii=False)[:300]}", file=sys.stderr)
                print("    " + result[:300].replace("\n", "\n    "), file=sys.stderr)
            messages.append({"role": "tool", "tool_call_id": c.get("id", name), "content": result})
    print("(stopped: too many steps without an answer)")


if __name__ == "__main__":
    sys.exit(main())
