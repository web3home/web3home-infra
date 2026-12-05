#!/usr/bin/env python3
"""kb_load.py - load a producer manifest (JSONL) into the kb catalog.

Each manifest line: {"source": ..., "item": {...}, "derived": [{kind, section, producer, md_path, content_file}]}
Each item gets a fingerprint (meta._fp) over its fields and derived-row metadata; items whose
fingerprint is unchanged are only marked as seen, changed items get their rows from the same tool
replaced. Derived rows from other producers (captions, summaries) are kept.

Items of the source missing from the manifest are marked deleted (deleted_at), or with --prune
hard-deleted together with their derived rows (used for chat sources, so excluded chats vanish).
--scope limits that to items whose uri starts with a prefix, so one source can be loaded in parts
(e.g. "My Pictures/" from the media scan, documents from another run).

Talks to Postgres through psql (default: docker exec into kb-db); everything runs in one transaction.
"""
import argparse
import hashlib
import json
import secrets
import shlex
import subprocess
import sys

DEFAULT_PSQL = "docker exec -i kb-db psql -U kb -d kb"


def lit(s):
    """Dollar-quoted SQL literal, or NULL."""
    if s is None:
        return "NULL"
    s = str(s)
    while True:
        tag = "$k" + secrets.token_hex(4) + "$"
        if tag not in s:
            return f"{tag}{s}{tag}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--prune", action="store_true", help="hard-delete items of this source that are not in the manifest")
    ap.add_argument("--allow-empty", action="store_true", help="permit an empty manifest (with --prune this empties the source)")
    ap.add_argument("--scope", default="", help="uri prefix this manifest covers (for deletion marking)")
    ap.add_argument("--psql", default=DEFAULT_PSQL, help="psql command reading SQL on stdin")
    ap.add_argument("--sql-out", help="write the SQL to this file instead of running it")
    a = ap.parse_args()

    rows = [json.loads(l) for l in open(a.manifest, encoding="utf-8") if l.strip()]
    sources = {r["source"] for r in rows}
    if len(sources) > 1:
        sys.exit(f"manifest mixes sources: {sorted(sources)}")
    if not rows and not a.allow_empty:
        sys.exit("empty manifest; refusing (use --allow-empty)")
    src = sources.pop() if sources else None
    if src is None:
        sys.exit("empty manifest has no source name; nothing to do")
    psql = shlex.split(a.psql)

    existing = {}
    if not a.sql_out:
        q = ("SELECT i.uri, coalesce(i.meta->>'_fp', '') FROM item i JOIN source s ON s.id = i.source_id "
             f"WHERE s.name = {lit(src)} AND i.deleted_at IS NULL")
        out = subprocess.run(psql + ["-At", "-F", "\x1f", "-R", "\x1e", "-c", q],
                             check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
        for rec in out.split("\x1e"):
            if rec.strip("\n"):
                uri, fp = rec.strip("\n").split("\x1f")
                existing[uri] = fp

    sid = f"(SELECT id FROM source WHERE name = {lit(src)})"
    sql = ["\\set ON_ERROR_STOP on", "BEGIN;",
           f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM source WHERE name = {lit(src)}) THEN "
           f"RAISE EXCEPTION 'unknown source %', {lit(src)}; END IF; END $$;",
           "CREATE TEMP TABLE seen (uri text PRIMARY KEY) ON COMMIT DROP;"]
    for i in range(0, len(rows), 500):
        vals = ",".join(f"({lit(r['item']['uri'])})" for r in rows[i:i + 500])
        sql.append(f"INSERT INTO seen VALUES {vals};")

    changed = 0
    for r in rows:
        it, der = r["item"], r["derived"]
        prods = {d["producer"] for d in der}
        fp = hashlib.sha256(json.dumps(
            {"item": it, "derived": [{k: v for k, v in d.items() if k != "content_file"} for d in der]},
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if existing.get(it["uri"]) == fp:
            continue
        it = dict(it, meta=dict(it.get("meta") or {}, _fp=fp))
        changed += 1
        cols = ["uri", "kind", "mime", "size_bytes", "sha256", "mtime", "own_date", "own_date_source", "title", "lang", "meta"]
        v = [lit(it["uri"]), lit(it["kind"]), lit(it.get("mime")),
             str(int(it["size_bytes"])) if it.get("size_bytes") is not None else "NULL",
             f"decode({lit(it['sha256'])}, 'hex')" if it.get("sha256") else "NULL",
             f"{lit(it.get('mtime'))}::timestamptz", f"{lit(it.get('own_date'))}::timestamptz",
             lit(it.get("own_date_source")), lit(it.get("title")), lit(it.get("lang")),
             f"{lit(json.dumps(it.get('meta') or {}, ensure_ascii=False))}::jsonb"]
        upd = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols[1:])
        sql.append(f"INSERT INTO item (source_id, {', '.join(cols)}) VALUES ({sid}, {', '.join(v)}) "
                   f"ON CONFLICT (source_id, uri) DO UPDATE SET {upd}, last_seen = now(), deleted_at = NULL;")
        iid = f"(SELECT id FROM item WHERE source_id = {sid} AND uri = {lit(it['uri'])})"
        tools = {p.split(" ")[0] for p in prods}
        tool_match = " OR ".join(f"producer LIKE {lit(t + ' %')} OR producer = {lit(t)}" for t in sorted(tools)) or "false"
        sql.append(f"DELETE FROM derived WHERE item_id = {iid} AND ({tool_match});")
        for d in der:
            with open(d["content_file"], encoding="utf-8") as f:
                content = f.read()
            sql.append("INSERT INTO derived (item_id, kind, section, producer, input_sha256, md_path, content) VALUES "
                       f"({iid}, {lit(d['kind'])}, {lit(d.get('section', ''))}, {lit(d['producer'])}, "
                       f"{'decode(' + lit(it['sha256']) + ', ' + chr(39) + 'hex' + chr(39) + ')' if it.get('sha256') else 'NULL'}, "
                       f"{lit(d.get('md_path'))}, {lit(content)});")

    sql.append(f"UPDATE item SET last_seen = now(), deleted_at = NULL FROM seen "
               f"WHERE item.source_id = {sid} AND item.uri = seen.uri;")
    scope = f" AND left(uri, {len(a.scope)}) = {lit(a.scope)}" if a.scope else ""
    if a.prune:
        sql.append(f"DELETE FROM item WHERE source_id = {sid}{scope} AND uri NOT IN (SELECT uri FROM seen);")
    else:
        sql.append(f"UPDATE item SET deleted_at = now() WHERE source_id = {sid}{scope} AND deleted_at IS NULL "
                   f"AND uri NOT IN (SELECT uri FROM seen);")
    sql.append("COMMIT;")
    sql.append(f"SELECT 'items' AS what, count(*) FILTER (WHERE deleted_at IS NULL) AS live, "
               f"count(*) FILTER (WHERE deleted_at IS NOT NULL) AS deleted FROM item WHERE source_id = {sid} "
               f"UNION ALL SELECT 'derived rows', count(*), 0 FROM derived d JOIN item i ON i.id = d.item_id "
               f"WHERE i.source_id = {sid};")
    script = "\n".join(sql) + "\n"

    print(f"source {src}: {len(rows)} items in manifest, {changed} new or changed, "
          f"{len(rows) - changed} unchanged{', prune' if a.prune else ''}")
    if a.sql_out:
        with open(a.sql_out, "w", encoding="utf-8") as f:
            f.write(script)
        print(f"SQL written to {a.sql_out}")
        return
    subprocess.run(psql + ["-q", "-P", "pager=off"], input=script, text=True, check=True)


if __name__ == "__main__":
    main()
