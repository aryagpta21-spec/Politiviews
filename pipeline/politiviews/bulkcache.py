"""Download GovInfo's bill status files only when they changed, and reprocess only the bills that changed.

GovInfo publishes one zip per Congress and bill type (BILLSTATUS-119-hr.zip and so on, about 230 MB in all). Two
things make "only when necessary" work:

1. Downloads are conditional. Each zip has a Last-Modified time and an ETag; we keep them in manifest.json next to
   the zips and send them back (If-Modified-Since / If-None-Match). GovInfo answers 304 Not Modified when the file
   hasn't been rebuilt, and nothing is downloaded. (GovInfo rebuilds every zip most nights, even 2017's, so a fresh
   timestamp alone doesn't mean anything changed.)
2. Processing is by content. A zip lists a checksum (CRC-32) for every bill file inside it, readable without
   unpacking anything. The checksums of the bills we last processed are kept in the database (table
   bulk_processed), so the nightly job scans only bills whose checksum changed or that are new. Everything is
   rescanned when the people being tracked or the matching rules (actions.py, topics.py) change.

The zips themselves are kept between runs by the caller (on AWS, in the jobs' S3 bucket; see infra/jobs/run.py).
"""
import hashlib
import json
import os
import zipfile
from pathlib import Path

CONGRESSES = (115, 116, 117, 118, 119)
TYPES = ("hr", "s", "hjres", "sjres")
MANIFEST = "manifest.json"
HERE = Path(__file__).resolve().parent

TABLE = """create table if not exists bulk_processed (
  file text primary key,
  members jsonb not null,
  rules text not null,
  processed_at timestamptz not null default now()
)"""


def zip_name(c, t):
    return f"BILLSTATUS-{c}-{t}.zip"


def _load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def download(bulk_dir, session, congresses=CONGRESSES, types=TYPES, log=print):
    """Fetch each zip unless GovInfo says it is unchanged. Returns {"downloaded": [...], "unchanged": [...]}."""
    bulk = Path(bulk_dir)
    bulk.mkdir(parents=True, exist_ok=True)
    man = _load(bulk / MANIFEST, {})
    got = {"downloaded": [], "unchanged": []}
    for c in congresses:
        for t in types:
            name = zip_name(c, t)
            path, prev = bulk / name, man.get(name, {})
            headers = {}
            if path.exists() and _readable(path):
                if prev.get("etag"):
                    headers["If-None-Match"] = prev["etag"]
                if prev.get("last_modified"):
                    headers["If-Modified-Since"] = prev["last_modified"]
            url = f"https://www.govinfo.gov/bulkdata/BILLSTATUS/{c}/{t}/{name}"
            r = session.get(url, headers=headers, timeout=600)
            if r.status_code == 304:
                got["unchanged"].append(name)
                continue
            r.raise_for_status()
            tmp = path.with_suffix(".part")
            tmp.write_bytes(r.content)
            if not _readable(tmp):
                tmp.unlink()
                raise RuntimeError(f"{name}: the download isn't a readable zip")
            os.replace(tmp, path)
            man[name] = {"etag": r.headers.get("ETag"), "last_modified": r.headers.get("Last-Modified")}
            got["downloaded"].append(name)
            log(f"  downloaded {c} {t}: {len(r.content) // 1_000_000} MB")
    (bulk / MANIFEST).write_text(json.dumps(man, indent=1, sort_keys=True))
    if got["unchanged"]:
        log(f"  unchanged since the last download (not downloaded): {len(got['unchanged'])} files")
    return got


def _readable(path):
    try:
        with zipfile.ZipFile(path) as z:
            return z.testzip() is None if path.suffix == ".part" else bool(z.infolist())
    except (OSError, zipfile.BadZipFile):
        return False


def members(zpath):
    """{bill file name: CRC-32} for every bill in the zip, read from its directory (nothing is unpacked)."""
    with zipfile.ZipFile(zpath) as z:
        return {i.filename: i.CRC for i in z.infolist() if i.filename.endswith(".xml")}


def content_id(m):
    return hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest()[:16]


def rules_id(people_config):
    """Changes when the people tracked or the code that turns bills into entries changes."""
    h = hashlib.sha256(json.dumps(people_config, sort_keys=True, default=str).encode())
    for f in ("actions.py", "topics.py"):
        p = HERE / f
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def plan(con, bulk_dir, rules, full=False):
    """Work out what to scan. Returns (only, current, note):
    only     {zip name: set of bill files to scan} (a zip absent from it needs nothing), or None to scan everything
    current  {zip name: {bill file: CRC}} to record with mark() once the scan is stored
    note     one line for the log"""
    with con.cursor() as cur:
        cur.execute(TABLE)
        cur.execute("select file, members, rules from bulk_processed")
        done = {r["file"]: r for r in cur.fetchall()}
    con.commit()
    current = {p.name: members(p) for p in sorted(Path(bulk_dir).glob("BILLSTATUS-*-*.zip"))}
    if full:
        return None, current, f"bills: full rescan requested ({sum(map(len, current.values()))} bills)"
    only, whole, changed = {}, 0, 0
    for name, m in current.items():
        prev = done.get(name)
        if prev is None or prev["rules"] != rules:
            only[name] = set(m)
            whole += 1
        else:
            seen = prev["members"]
            diff = {f for f, crc in m.items() if seen.get(f) != crc}
            if diff:
                only[name] = diff
                changed += len(diff)
    if not only:
        return only, current, "bills: no bill changed since the last run; bill scan skipped"
    parts = []
    if changed:
        parts.append(f"{changed} changed or new bills")
    if whole:
        parts.append(f"{whole} files in full (new, or the people or matching rules changed)")
    return only, current, "bills: scanning " + " and ".join(parts)


def mark(con, current, rules):
    """Record what was processed. Call after the entries from the scan are committed."""
    with con.cursor() as cur:
        cur.execute(TABLE)
        for name, m in current.items():
            cur.execute("""insert into bulk_processed(file, members, rules) values (%s, %s::jsonb, %s)
                           on conflict (file) do update set members=excluded.members, rules=excluded.rules,
                           processed_at=now()""", (name, json.dumps(m), rules))
    con.commit()
