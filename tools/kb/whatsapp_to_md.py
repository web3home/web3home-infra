#!/usr/bin/env python3
"""whatsapp_to_md.py - export a decrypted Android WhatsApp msgstore.db to Markdown.

One Markdown file per chat per year (large years are split into parts), one
line per message, so the result is readable by people and greppable by tools.
Also writes a JSONL manifest that kb_load.py loads into the kb catalog.

  --dry-run    print counts only; writes nothing, prints no names or numbers
  --max-chats  export only the N largest included chats (for a preview)

Exclusion file (one entry per line, '#' starts a comment):
  +4917612345678       a direct chat, by phone number (spaces/dashes ignored)
  Some group name      a group, by its current name (case-insensitive)
  type:lid             a whole chat category (jid server: lid, bot, broadcast, newsletter)
  min_messages:20      skip chats with fewer exported messages
Excluded chats get no file and no manifest entry; files from earlier runs are removed.

Optional names file (TSV: +number<TAB>display name) replaces numbers with names.

The database is opened read-only. Stdlib only.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict
from zoneinfo import ZoneInfo

PRODUCER = "whatsapp_to_md 1.0"
PART_LIMIT = 700_000  # characters per Markdown file before a year is split
SKIP_SERVERS_DEFAULT = {"broadcast", "newsletter"}  # status updates, channels
TYPE_DELETED = {15}
TYPE_LABEL = {5: "location", 13: "GIF", 16: "live location", 20: "sticker",
              42: "view-once image", 43: "view-once video"}


def digits(s):
    return re.sub(r"\D", "", s or "")


def load_exclusions(path):
    ex = {"numbers": set(), "groups": set(), "servers": set(), "min": 0}
    if not path:
        return ex
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            low = line.casefold()
            if low.startswith("type:"):
                ex["servers"].add(_server_alias(low[5:].strip()))
            elif low.startswith("min_messages:"):
                ex["min"] = int(low.split(":", 1)[1])
            elif re.fullmatch(r"\+?[\d\s\-()]{6,}", line):
                ex["numbers"].add(digits(line))
            else:
                ex["groups"].add(low)
    return ex


def _server_alias(t):
    return {"group": "g.us", "groups": "g.us", "direct": "s.whatsapp.net",
            "status": "broadcast"}.get(t, t)


def load_names(path):
    names = {}
    if path:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                if "\t" in raw and not raw.startswith("#"):
                    num, name = raw.rstrip("\n").split("\t", 1)
                    if digits(num) and name.strip():
                        names[digits(num)] = name.strip()
    return names


def table_exists(c, name):
    return c.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone() is not None


def safe_name(s, limit=80):
    s = re.sub(r"[\x00-\x1f/\\:*?\"<>|]", "_", s).strip(" .")
    return (s[:limit].rstrip(" .") or "unnamed")


def vcard_name(vcard):
    m = re.search(r"^FN[;:](?:[^:\n]*:)?(.+)$", vcard or "", re.M)
    return m.group(1).strip() if m else "contact"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True, help="Markdown output directory (managed by this tool)")
    ap.add_argument("--work", required=True, help="private directory for state and manifest")
    ap.add_argument("--exclude")
    ap.add_argument("--names")
    ap.add_argument("--md-prefix", default="", help="path of --out relative to the Nextcloud user root, stored as md_path")
    ap.add_argument("--owner-from", help="chown written files to the owner of this path")
    ap.add_argument("--tz", default="Europe/Berlin")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-chats", type=int, default=0)
    a = ap.parse_args()

    tz = ZoneInfo(a.tz)
    ex = load_exclusions(a.exclude)
    names = load_names(a.names)
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    jid = {r["_id"]: r for r in c.execute("select _id, user, server, raw_string from jid")}
    lid_to_phone = {}
    if table_exists(c, "jid_map"):
        try:
            for r in c.execute("select lid_row_id, jid_row_id from jid_map"):
                lid_to_phone[r[0]] = r[1]
        except sqlite3.OperationalError:
            pass  # older/newer layout without these columns: lid senders stay unnamed
    system_ids = {r[0] for r in c.execute("select message_row_id from message_system")} if table_exists(c, "message_system") else set()
    media = {r["message_row_id"]: r for r in c.execute(
        "select message_row_id, mime_type, media_name, media_caption, file_path from message_media")}
    quoted = {r["message_row_id"]: r for r in c.execute(
        "select message_row_id, from_me, sender_jid_row_id, text_data, message_type from message_quoted")} if table_exists(c, "message_quoted") else {}
    vcards = defaultdict(list)
    if table_exists(c, "message_vcard"):
        for r in c.execute("select message_row_id, vcard from message_vcard"):
            vcards[r[0]].append(vcard_name(r[1]))
    members = defaultdict(int)
    if table_exists(c, "group_participant_user"):
        for r in c.execute("select group_jid_row_id, count(*) from group_participant_user group by group_jid_row_id"):
            members[r[0]] = r[1]

    def person(jid_row, from_me):
        if from_me:
            return "Me"
        j = jid.get(lid_to_phone.get(jid_row, jid_row))
        if j is None:
            return "unknown"
        if j["server"] == "lid":
            return "unknown (lid)"
        num = digits(j["user"])
        return names.get(num) or f"+{num}"

    def body(m):
        mid, mtype = m["_id"], m["message_type"]
        text = m["text_data"]
        if mid in vcards:
            return "[contact: " + ", ".join(vcards[mid]) + "]"
        md = media.get(mid)
        if md is not None:
            mime = (md["mime_type"] or "").lower()
            cap = text or md["media_caption"]
            if mtype in TYPE_LABEL:
                label = TYPE_LABEL[mtype]
            elif mime.startswith("image/"):
                label = "image"
            elif mime.startswith("video/"):
                label = "video"
            elif mime.startswith("audio/"):
                label = "voice note" if "ogg" in mime or "opus" in mime else "audio"
            elif mime:
                label = "document: " + (md["media_name"] or os.path.basename(md["file_path"] or "") or mime)
            else:
                label = "media"
            return f"[{label}: {cap}]" if cap else f"[{label}]"
        if mtype in TYPE_LABEL:
            return f"[{TYPE_LABEL[mtype]}: {text}]" if text else f"[{TYPE_LABEL[mtype]}]"
        return text

    chats = {}
    for r in c.execute("select _id, jid_row_id, subject from chat"):
        j = jid.get(r["jid_row_id"])
        if j is None:
            continue
        chats[r["_id"]] = {"row": r, "jid": j}

    reasons = defaultdict(int)
    selected = {}
    for cid, ch in chats.items():
        j, subj = ch["jid"], ch["row"]["subject"]
        server = j["server"]
        if server in SKIP_SERVERS_DEFAULT or (j["raw_string"] or "").startswith("status@"):
            reasons["default: status/channel"] += 1
            continue
        if server in ex["servers"]:
            reasons["excluded: type"] += 1
            continue
        if server == "g.us":
            if subj and subj.strip().casefold() in ex["groups"]:
                reasons["excluded: group name"] += 1
                continue
        elif digits(j["user"]) in ex["numbers"]:
            reasons["excluded: number"] += 1
            continue
        selected[cid] = ch

    # messages, grouped per chat
    msgs = defaultdict(list)
    q = ("select _id, chat_row_id, from_me, sender_jid_row_id, timestamp, message_type, text_data "
         "from message where chat_row_id in (%s) order by chat_row_id, timestamp, _id")
    ids = list(selected)
    for i in range(0, len(ids), 900):
        batch = ids[i:i + 900]
        for m in c.execute(q % ",".join("?" * len(batch)), batch):
            if m["_id"] in system_ids or m["message_type"] in TYPE_DELETED or not m["timestamp"]:
                continue
            b = body(m)
            if not b:
                continue
            msgs[m["chat_row_id"]].append((m, b))

    plan = []
    for cid, ch in selected.items():
        n = len(msgs.get(cid, ()))
        if n == 0:
            reasons["empty"] += 1
            continue
        if n < ex["min"]:
            reasons["excluded: min_messages"] += 1
            continue
        plan.append((n, cid, ch))
    plan.sort(key=lambda t: (-t[0], t[2]["jid"]["raw_string"] or ""))
    if a.max_chats:
        plan = plan[:a.max_chats]

    total_msgs = sum(n for n, _, _ in plan)
    print(f"chats in db: {len(chats)}")
    for k in sorted(reasons):
        print(f"  {k}: {reasons[k]}")
    print(f"chats to export: {len(plan)}  messages: {total_msgs}")
    if a.dry_run:
        years = {dt.datetime.fromtimestamp(m['timestamp'] / 1000, tz).year for _, cid, _ in plan for m, _ in msgs[cid]}
        print(f"years covered: {min(years) if years else '-'}..{max(years) if years else '-'}")
        print("dry run: nothing written")
        return

    # titles and folder names (deterministic, collision-safe)
    def title_of(ch):
        j, subj = ch["jid"], ch["row"]["subject"]
        if j["server"] == "g.us":
            return subj or "group " + (j["user"] or "")[-6:]
        num = digits(j["user"])
        return names.get(num) or (f"+{num}" if j["server"] == "s.whatsapp.net" else f"{j['server']} {num[-6:]}")

    by_folder = defaultdict(list)
    for n, cid, ch in plan:
        by_folder[safe_name(title_of(ch))].append(cid)
    folder = {}
    for base, cids in by_folder.items():
        for cid in cids:
            raw = selected[cid]["jid"]["raw_string"] or str(cid)
            folder[cid] = base if len(cids) == 1 else f"{base} [{hashlib.sha256(raw.encode()).hexdigest()[:6]}]"

    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, mode=0o700, exist_ok=True)
    own = None
    if a.owner_from:
        st = os.stat(a.owner_from)
        own = (st.st_uid, st.st_gid)
    now = dt.datetime.now(tz).isoformat(timespec="seconds")
    written, changed = set(), 0
    manifest_lines = []

    stamp = re.compile(r"^exported: .*$", re.M)

    def write(rel, text):
        # rewrite only on real change: the export timestamp alone must not cause sync churn
        nonlocal changed
        path = os.path.join(a.out, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = text.encode("utf-8")
        same = False
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                same = stamp.sub("", f.read()) == stamp.sub("", text)
        if not same:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            changed += 1
        written.add(rel)
        return path

    for n, cid, ch in plan:
        j = ch["jid"]
        title = title_of(ch)
        kind = "group" if j["server"] == "g.us" else "direct"
        by_year = defaultdict(list)
        for m, b in msgs[cid]:
            t = dt.datetime.fromtimestamp(m["timestamp"] / 1000, tz)
            line = f"- [{t:%Y-%m-%d %H:%M}] **{person(m['sender_jid_row_id'], m['from_me']) if kind == 'group' or m['from_me'] else title}:** "
            text = b.replace("\r\n", "\n").replace("\n", "\n  ")
            qd = quoted.get(m["_id"])
            if qd is not None:
                qt = (qd["text_data"] or "[media]").replace("\n", " ")
                qt = qt[:120] + ("…" if len(qt) > 120 else "")
                who = person(qd["sender_jid_row_id"], qd["from_me"]) if kind == "group" or qd["from_me"] else title
                line += f"↪ _{who}: {qt}_\n  "
            by_year[t.year].append((t, line + text))
        first = dt.datetime.fromtimestamp(msgs[cid][0][0]["timestamp"] / 1000, tz)
        last = dt.datetime.fromtimestamp(msgs[cid][-1][0]["timestamp"] / 1000, tz)
        sections, digest = [], hashlib.sha256()
        for year in sorted(by_year):
            lines = by_year[year]
            parts, cur, size = [], [], 0
            for t, ln in lines:  # split large years at day boundaries
                if cur and size + len(ln) > PART_LIMIT and t.date() != cur[-1][0].date():
                    parts.append(cur)
                    cur, size = [], 0
                cur.append((t, ln))
                size += len(ln) + 1
            parts.append(cur)
            for pi, part in enumerate(parts, 1):
                stem = str(year) if len(parts) == 1 else f"{year}_part{pi}"
                head = ["---", "source: whatsapp", f"chat: {json.dumps(title, ensure_ascii=False)}",
                        f"chat_type: {kind}", f"chat_id: {j['raw_string']}", f"year: {year}",
                        f"part: {pi}/{len(parts)}", f"messages: {len(part)}",
                        f"first: {part[0][0].isoformat(timespec='minutes')}",
                        f"last: {part[-1][0].isoformat(timespec='minutes')}",
                        f"exported: {now}", f"producer: {PRODUCER}", "---", "",
                        f"# {title} — {stem.replace('_', ' ')}", ""]
                out, prev = [], None
                for t, ln in part:
                    if prev is not None and t.date() != prev:
                        out.append("")
                    out.append(ln)
                    prev = t.date()
                text = "\n".join(head + out) + "\n"
                rel = f"{folder[cid]}/{stem}.md"
                path = write(rel, text)
                digest.update(stamp.sub("", text).encode())
                sections.append({"section": stem, "md_path": os.path.join(a.md_prefix, rel) if a.md_prefix else rel,
                                 "content_file": path})
        meta = {"chat_type": kind, "server": j["server"], "messages": n,
                "first": first.isoformat(timespec="minutes"), "last": last.isoformat(timespec="minutes"),
                "years": sorted(by_year)}
        if kind == "group" and members.get(j["_id"]):
            meta["group_members"] = members[j["_id"]]
        manifest_lines.append({"source": "whatsapp",
                               "item": {"uri": j["raw_string"], "kind": "chat", "title": title,
                                        "own_date": first.isoformat(), "own_date_source": "content",
                                        "mtime": last.isoformat(), "sha256": digest.hexdigest(), "meta": meta},
                               "derived": [dict(s, kind="text", producer=PRODUCER) for s in sections]})

    readme = (f"# WhatsApp export\n\nGenerated by `{PRODUCER}` from an Android WhatsApp backup; "
              "do not edit by hand, files are rewritten on every export.\n\n"
              "- One folder per chat, one file per year (`YYYY.md`, or `YYYY_partN.md` for large years).\n"
              "- YAML front matter: chat, chat_type (direct/group), chat_id, year, part, message count, first/last, export time.\n"
              "- One message per line: `- [YYYY-MM-DD HH:MM] **Sender:** text`, local time "
              f"({a.tz}). Continuation lines are indented two spaces.\n"
              "- `↪ _Sender: text_` marks the message being replied to (first 120 characters).\n"
              "- Media appear as placeholders: `[image]`, `[video: caption]`, `[voice note]`, `[document: name]`, `[contact: name]`.\n"
              "- System messages, deleted messages, status updates and excluded chats are not exported.\n")
    write("README.md", readme)

    # remove files this tool wrote earlier that are no longer produced
    state_path = os.path.join(a.work, "state-" + hashlib.sha256(os.path.abspath(a.out).encode()).hexdigest()[:8] + ".json")
    old = set(json.load(open(state_path))["files"]) if os.path.exists(state_path) else set()
    removed = 0
    for rel in sorted(old - written):
        p = os.path.join(a.out, rel)
        if os.path.exists(p):
            os.remove(p)
            removed += 1
            d = os.path.dirname(p)
            while d != os.path.abspath(a.out).rstrip("/") and os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
                d = os.path.dirname(d)
    with open(state_path + ".tmp", "w") as f:
        json.dump({"out": os.path.abspath(a.out), "files": sorted(written)}, f)
    os.replace(state_path + ".tmp", state_path)

    man = os.path.join(a.work, "manifest-whatsapp.jsonl")
    with open(man + ".tmp", "w", encoding="utf-8") as f:
        for m in manifest_lines:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    os.replace(man + ".tmp", man)
    os.chmod(man, 0o600)

    if own:
        for root, dirs, files in os.walk(a.out):
            for x in dirs + files:
                os.chown(os.path.join(root, x), *own)
        # also the parents this tool may have created (e.g. Knowledge/), up to --owner-from
        top, d = os.path.abspath(a.owner_from), os.path.abspath(a.out)
        while d.startswith(top + os.sep):
            os.chown(d, *own)
            d = os.path.dirname(d)
    print(f"files: {len(written)} written ({changed} changed), {removed} removed")
    print(f"manifest: {man}")


if __name__ == "__main__":
    sys.exit(main())
