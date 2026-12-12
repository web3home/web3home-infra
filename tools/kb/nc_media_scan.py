#!/usr/bin/env python3
"""nc_media_scan.py - catalog photos and videos in a Nextcloud user's files.

For every photo/video under the --include folders it records, as a kb manifest line:
  size, sha256, file time, EXIF capture time (else a date in the file name, else the
  folder scheme YYYY/MM.DD_Label or YYYY.MM_Place, else file time), GPS, camera,
  dimensions, duration, the folder label, the nearest city (offline, GeoNames cities1000)
  and, with --nc-user, the Nextcloud file id (for links) and the Recognize face clusters
  found in the picture.

Incremental: hash and EXIF are cached by (size, mtime) in --work, so re-runs read only new
or changed files. Nothing is written to the files. Needs exiftool; stdlib only otherwise.

  --dry-run   count files per kind and stop (no hashing, no exiftool)
  --limit N   process only the first N files (sorted by path), for a test
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections import defaultdict
from zoneinfo import ZoneInfo

PRODUCER = "nc_media_scan 1.4"
PHOTO = {"jpg", "jpeg", "jfif", "heic", "heif", "png", "webp", "gif", "tif", "tiff", "dng", "cr2", "nef", "arw", "bmp"}
VIDEO = {"mp4", "mov", "m4v", "3gp", "avi", "mkv", "webm", "mts", "m2ts", "wmv", "mpg", "mpeg"}
TAGS = ["DateTimeOriginal", "CreateDate", "OffsetTimeOriginal", "GPSLatitude", "GPSLongitude",
        "Make", "Model", "ImageWidth", "ImageHeight", "Duration", "MIMEType"]
EXCLUDED_FEATURES = {"PPLH", "PPLQ", "PPLW", "PPLCH"}  # historical, abandoned, destroyed
SECTION = "PPLX"  # city sections: used to locate a point, never shown as the place name
BIG_KM, FAR_KM = 40.0, 60.0


# ---------- dates ----------
def exif_time(v, offset, tz):
    if not v or not isinstance(v, str):
        return None
    m = re.match(r"(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?([+-]\d{2}:?\d{2}|Z)?", v)
    if not m:
        return None
    y, mo, d, h, mi, s = map(int, m.groups()[:6])
    if y < 1990 or mo == 0 or d == 0:
        return None
    off = m.group(7) or offset
    try:
        t = dt.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    if off and off != "Z":
        sign = -1 if off.startswith("-") else 1
        hh, mm = int(off[1:3]), int(off[-2:])
        return t.replace(tzinfo=dt.timezone(sign * dt.timedelta(hours=hh, minutes=mm)))
    if off == "Z":
        return t.replace(tzinfo=dt.timezone.utc)
    return t.replace(tzinfo=tz)


def name_date(fname, tz):
    m = re.search(r"(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?:[-_ T.]?(\d{2})[-_.h]?(\d{2})[-_.m]?(\d{2}))?(?!\d)", fname)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    h, mi, s = (int(m.group(i)) if m.group(i) else 0 for i in (4, 5, 6))
    try:
        return dt.datetime(y, mo, d, h, mi, s, tzinfo=tz)
    except ValueError:
        return None


def folder_info(parts, tz):
    """parts: folders below the include root. Returns (date or None, label or None)."""
    year, date, labels = None, None, []
    for p in parts:
        if re.fullmatch(r"(19|20)\d{2}", p):
            year = int(p)
            continue
        m = re.match(r"((?:19|20)\d{2})\.(\d{2})(?:\.(\d{2}))?[_ ]+(.+)$", p)          # 2010.05_Tashkent
        if m:
            year = int(m.group(1))
            date = _mkdate(year, m.group(2), m.group(3), tz) or date
            labels.append(m.group(4))
            continue
        m = re.match(r"(\d{2})(?:\.(\d{2}))?(?:\s*-\s*\d{2}(?:\.\d{2})?)?[_ ]+(.+)$", p)  # 09.07_Label, 05_Berlin, 08.01-08.15_Trip
        if m and year:
            date = _mkdate(year, m.group(1), m.group(2), tz) or date
            labels.append(m.group(3))
            continue
        labels.append(p.lstrip("!").strip())
    if date is None and year:
        date = dt.datetime(year, 1, 1, tzinfo=tz)
    label = " / ".join(l for l in labels if l) or None
    return date, label


def _mkdate(y, mo, d, tz):
    try:
        return dt.datetime(y, int(mo), int(d) if d else 1, tzinfo=tz)
    except ValueError:
        return None


# ---------- places ----------
class Places:
    def __init__(self, path, home_city, home_cc):
        self.grid = defaultdict(list)
        self.home = (home_city.casefold(), home_cc.upper())
        with open(path, encoding="utf-8") as f:
            for line in f:
                c = line.rstrip("\n").split("\t")
                if len(c) < 15 or c[7] in EXCLUDED_FEATURES:
                    continue
                lat, lon = float(c[4]), float(c[5])
                # lat, lon, name, country, population, admin1, admin2, admin3
                self.grid[(math.floor(lat), math.floor(lon))].append(
                    (lat, lon, c[1], c[8], int(c[14] or 0), c[10], c[11], c[12], c[7] == SECTION))

    @staticmethod
    def km(a, b, c, d):
        p = math.pi / 180
        h = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
        return 12742 * math.asin(math.sqrt(h))

    @staticmethod
    def same_area(a, b):
        if a[3] != b[3]:
            return False
        for i in (7, 6, 5):  # admin3, admin2, admin1
            if a[i] and b[i]:
                return a[i] == b[i]
        return False

    def lookup(self, lat, lon):
        cand = []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for p in self.grid.get((math.floor(lat) + dy, math.floor(lon) + dx), ()):
                    cand.append((self.km(lat, lon, p[0], p[1]), p))
        if not cand:
            return None
        d, p = min(cand, key=lambda x: x[0])
        if d > FAR_KM:
            return {"near": p[2], "country": p[3], "dist_km": round(d)}
        # round a district or suburb up to its city: a much bigger place nearby that lies in the
        # same administrative area (finest admin level both carry), e.g. Berlin-Buch -> Berlin,
        # but Bernau (Brandenburg) stays Bernau and Esslingen stays Esslingen.
        big = [x for x in cand if x[0] <= BIG_KM and not x[1][8] and x[1][4] >= max(100_000, 5 * p[4])
               and self.same_area(p, x[1])]
        if big:
            d, p = max(big, key=lambda x: x[1][4])
        elif p[8]:  # a city section with no parent city found: name the nearest real place instead
            real = [x for x in cand if not x[1][8]]
            if not real:
                return None
            d, p = min(real, key=lambda x: x[0])
        return {"city": p[2], "country": p[3], "dist_km": round(d, 1),
                "home": (p[2].casefold(), p[3]) == self.home}


# ---------- Nextcloud database ----------
def load_fileids(psql, user):
    """path below the user's files/ -> Nextcloud file id, from the user's home storage."""
    u = user.replace("'", "''")
    sql = ("SELECT fc.path, fc.fileid FROM oc_filecache fc JOIN oc_storages s ON s.numeric_id = fc.storage "
           f"WHERE s.id IN ('home::{u}', 'object::user:{u}') AND fc.path LIKE 'files/%'")
    out = subprocess.run(shlex.split(psql) + ["-At", "-F", "\x1f", "-R", "\x1e", "-c", sql],
                         check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    ids = {}
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if "\x1f" in rec:
            path, fid = rec.rsplit("\x1f", 1)
            ids[path[len("files/"):]] = int(fid)
    return ids


def load_faces(psql, user):
    u = user.replace("'", "''")
    sql = ("SELECT fc.path, d.cluster_id, coalesce(c.title, ''), d.x, d.y, d.width, d.height "
           "FROM oc_recognize_face_detections d JOIN oc_filecache fc ON fc.fileid = d.file_id "
           "LEFT JOIN oc_recognize_face_clusters c ON c.id = d.cluster_id "
           f"WHERE d.user_id = '{u}' AND fc.path LIKE 'files/%'")
    out = subprocess.run(shlex.split(psql) + ["-At", "-F", "\x1f", "-R", "\x1e", "-c", sql],
                         check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    faces = defaultdict(list)
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        path, cl, title, x, y, w, h = rec.split("\x1f")
        name = title.strip() or (f"person {cl}" if cl else "unclustered")
        faces[path[len("files/"):]].append({"person": name, "cluster": int(cl) if cl else None,
                                            "box": [round(float(v), 3) for v in (x, y, w, h)]})
    return faces


# ---------- main ----------
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def run_exiftool(paths, exiftool):
    out = {}
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".args", delete=False) as af:
        af.write("\n".join(paths) + "\n")
        argfile = af.name
    try:
        r = subprocess.run([exiftool, "-json", "-n", "-fast2", "-q", "-q", "-charset", "filename=utf8",
                            "-api", "largefilesupport=1", "-api", "QuickTimeUTC=1"]
                           + [f"-{t}" for t in TAGS] + ["-@", argfile], capture_output=True, text=True)
        if r.stdout.strip():
            for rec in json.loads(r.stdout):
                out[rec.pop("SourceFile")] = rec
    finally:
        os.unlink(argfile)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True, help="the user's files directory")
    ap.add_argument("--include", action="append", required=True, help="folder below --root (repeatable)")
    ap.add_argument("--work", required=True, help="private directory for cache and manifest")
    ap.add_argument("--geonames", help="GeoNames cities1000.txt for GPS -> city")
    ap.add_argument("--home", default="Berlin,DE", help="home city,country code")
    ap.add_argument("--nc-user", "--faces-user", dest="nc_user",
                    help="Nextcloud user id: add file ids (for links) and Recognize faces")
    ap.add_argument("--nc-psql", default="docker exec -i nextcloud-pg psql -U nextcloud -d nextcloud")
    ap.add_argument("--exiftool", default="exiftool")
    ap.add_argument("--tz", default="Europe/Berlin")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    tz = ZoneInfo(a.tz)
    root = os.path.abspath(a.root)

    files, skipped = [], defaultdict(int)
    for inc in a.include:
        base = os.path.join(root, inc)
        if not os.path.isdir(base):
            sys.exit(f"not a directory: {base}")
        for dp, dns, fns in os.walk(base):
            dns[:] = sorted(d for d in dns if not d.startswith("."))
            for fn in sorted(fns):
                if fn.startswith("."):
                    continue
                ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
                kind = "photo" if ext in PHOTO else "video" if ext in VIDEO else None
                full = os.path.join(dp, fn)
                if kind is None or os.path.islink(full):
                    skipped[ext or "(none)"] += 1
                    continue
                files.append((os.path.relpath(full, root), kind, inc))
    files.sort()
    if a.limit:
        files = files[:a.limit]
    kinds = defaultdict(int)
    for _, k, _ in files:
        kinds[k] += 1
    print(f"media files: {len(files)} ({', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))}); "
          f"other files skipped: {sum(skipped.values())}")
    if skipped:
        print("  skipped by type: " + ", ".join(f"{e} {n}" for e, n in sorted(skipped.items(), key=lambda x: -x[1])[:10]))
    if a.dry_run:
        print("dry run: nothing read or written")
        return

    os.makedirs(a.work, mode=0o700, exist_ok=True)
    cache_path = os.path.join(a.work, "media-cache.json")
    cache = json.load(open(cache_path)) if os.path.exists(cache_path) else {}
    home_city, home_cc = (a.home.split(",") + ["DE"])[:2]
    places = Places(a.geonames, home_city, home_cc) if a.geonames else None
    faces = load_faces(a.nc_psql, a.nc_user) if a.nc_user else {}
    fileids = load_fileids(a.nc_psql, a.nc_user) if a.nc_user else {}

    todo = []
    for rel, kind, inc in files:
        st = os.stat(os.path.join(root, rel))
        c = cache.get(rel)
        if not c or c["size"] != st.st_size or c["mtime_ns"] != st.st_mtime_ns:
            todo.append((rel, st))
    print(f"new or changed since last scan: {len(todo)}")
    for i in range(0, len(todo), 500):
        batch = todo[i:i + 500]
        ex = run_exiftool([os.path.join(root, r) for r, _ in batch if _.st_size > 0], a.exiftool)
        for rel, st in batch:
            full = os.path.join(root, rel)
            cache[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns,
                          "sha256": sha256_file(full) if st.st_size else None, "exif": ex.get(full, {})}
        with open(cache_path + ".tmp", "w") as f:
            json.dump(cache, f)
        os.replace(cache_path + ".tmp", cache_path)
        print(f"  {min(i + 500, len(todo))}/{len(todo)}", flush=True)
    for rel in set(cache) - {r for r, _, _ in files}:
        if not a.limit:
            del cache[rel]

    stats = defaultdict(int)
    man = os.path.join(a.work, "manifest-nextcloud-media.jsonl")
    with open(man + ".tmp", "w", encoding="utf-8") as out:
        for rel, kind, inc in files:
            c = cache[rel]
            e = c["exif"]
            parts = rel.split(os.sep)
            fdate, label = folder_info(parts[len(inc.split(os.sep)):-1], tz)
            t, src = exif_time(e.get("DateTimeOriginal"), e.get("OffsetTimeOriginal"), tz), "exif"
            if t is None:
                t = exif_time(e.get("CreateDate"), None, tz)
            if t is None:
                t, src = name_date(parts[-1], tz), "filename"
            if t is None and fdate:
                t, src = fdate, "folder"
            if t is None:
                t, src = dt.datetime.fromtimestamp(c["mtime_ns"] / 1e9, tz), "filesystem"
            stats[f"date from {src}"] += 1
            meta = {"collection": inc}
            if label:
                meta["folder_label"] = label
            for k_out, k_in in (("camera_make", "Make"), ("camera_model", "Model"), ("width", "ImageWidth"),
                                ("height", "ImageHeight"), ("duration_s", "Duration")):
                if e.get(k_in) not in (None, "", 0):
                    meta[k_out] = round(e[k_in], 1) if isinstance(e[k_in], float) else e[k_in]
            lat, lon = e.get("GPSLatitude"), e.get("GPSLongitude")
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
                meta["gps"] = [round(lat, 6), round(lon, 6)]
                stats["with GPS"] += 1
                if places:
                    pl = places.lookup(lat, lon)
                    if pl:
                        meta["place"] = pl
            if c["size"] == 0:
                meta["empty"] = True
                stats["empty files"] += 1
            if rel in fileids:
                meta["nc_fileid"] = fileids[rel]
                stats["with file id"] += 1
            fc = faces.get(rel)
            if fc:
                meta["faces"] = fc
                meta["people"] = sorted({f["person"] for f in fc})
                stats["with faces"] += 1
            item = {"uri": rel, "kind": kind, "mime": e.get("MIMEType"), "size_bytes": c["size"],
                    "sha256": c["sha256"], "mtime": dt.datetime.fromtimestamp(c["mtime_ns"] / 1e9, tz).isoformat(),
                    "own_date": t.isoformat(), "own_date_source": src, "title": parts[-1], "meta": meta}
            out.write(json.dumps({"source": "nextcloud", "producer": PRODUCER, "item": item, "derived": []},
                                 ensure_ascii=False) + "\n")
    os.replace(man + ".tmp", man)
    os.chmod(man, 0o600)
    with open(cache_path + ".tmp", "w") as f:
        json.dump(cache, f)
    os.replace(cache_path + ".tmp", cache_path)
    print("  " + ", ".join(f"{k}: {v}" for k, v in sorted(stats.items())))
    print(f"manifest: {man}")


if __name__ == "__main__":
    sys.exit(main())
