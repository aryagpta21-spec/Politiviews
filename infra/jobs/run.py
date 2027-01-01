"""Run a PolitiViews job on AWS Fargate (the container downloads this repository and runs this file).

  python infra/jobs/run.py daily     apply db/ (schema, people, topics), run the nightly update, refresh the sites
                                     (extra arguments go to politiviews.daily, e.g. --full-scan)
  python infra/jobs/run.py weekly    collect Said quotes, then refresh the sites
  python infra/jobs/run.py setup     fill an empty database from db/ and the data snapshot in site/template.html
  python infra/jobs/run.py refresh   clear the sites' CloudFront caches and load every API answer once
  python infra/jobs/run.py test-alert   fail on purpose (checks the failure email)

Settings (from the task definition):
  DB_SECRET            Aurora admin login, JSON from Secrets Manager (host, port, username, password, dbname)
  PV_ANTHROPIC_PARAM   SSM SecureString with the Claude API key (optional)
  PV_SITES_PATH        SSM path where each site stack wrote distribution-id and url
  PV_API_DB_USER       the read API's database login (IAM, read-only)
  PV_CACHE_BUCKET      S3 bucket that keeps the GovInfo bill files between nightly runs (optional)

A job exits with an error (so the failure email goes out) if any step fails, including a site whose API doesn't
answer after the refresh. When a job changed nothing visitors would see, the caches are kept and only checked.
For local tests, DATABASE_URL can be set instead of DB_SECRET.
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PIPELINE = ROOT / "pipeline"


def log(msg):
    print(f"[job] {msg}", flush=True)


def database_url():
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    s = json.loads(os.environ["DB_SECRET"])
    user, pw = urllib.parse.quote(s["username"], safe=""), urllib.parse.quote(s["password"], safe="")
    return f"postgresql://{user}:{pw}@{s['host']}:{s.get('port', 5432)}/{s.get('dbname', 'politiviews')}?sslmode=require&connect_timeout=60"


def connect(url, attempts=6):
    import psycopg
    for i in range(attempts):   # a paused Aurora takes a few seconds to resume
        try:
            return psycopg.connect(url, autocommit=True)
        except psycopg.OperationalError as e:
            if i == attempts - 1:
                raise
            log(f"database not ready yet ({str(e).splitlines()[0][:80]}); retrying...")
            time.sleep(10)


def has_tables(url):
    with connect(url) as con:
        return con.execute("select to_regclass('public.people') is not null").fetchone()[0]


API_GRANTS = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname = '{u}') then create role {u} login; end if;
end $$;
grant rds_iam to {u};
grant connect on database {db} to {u};
grant usage on schema public to {u};
grant select on all tables in schema public to {u};
alter default privileges in schema public grant select on tables to {u};
"""

# The tables have row-level security on; without a policy the read API would see no rows at all.
API_POLICIES = """do $$ declare t text; begin
  for t in select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where n.nspname = 'public' and c.relkind in ('r', 'p') and c.relrowsecurity loop
    if not exists (select 1 from pg_policies where schemaname = 'public' and tablename = t and policyname = '{u}_read') then
      execute format('create policy %I on public.%I for select to {u} using (true)', '{u}_read', t);
    end if;
  end loop;
end $$;
"""


# The admin page may change position groups (and which entries support them) and settings, and nothing else.
ADMIN_TABLES = ("stance_groups", "stance_members", "settings", "entry_positions")
SETTINGS_TABLE = """create table if not exists settings (
  key        text primary key,
  value      jsonb not null,
  updated_at timestamptz not null default now(),
  updated_by text
)"""      # the same as politiviews.settings.TABLE; created here so the admin page works before the next nightly run
ADMIN_WRITES = """grant insert, update, delete on {tables} to {u};
grant usage on all sequences in schema public to {u};
do $$ declare t text; begin
  foreach t in array array[{names}] loop
    if to_regclass('public.' || t) is not null and not exists (select 1 from pg_policies where schemaname = 'public'
       and tablename = t and policyname = '{u}_write') then
      execute format('create policy %I on public.%I for all to {u} using (true) with check (true)', '{u}_write', t);
    end if;
  end loop;
end $$;
"""


def ensure_api_user(url):
    """The read API and the admin page log in with IAM (no passwords). Safe to run every time."""
    user = os.environ.get("PV_API_DB_USER", "pv_api")
    admin = os.environ.get("PV_ADMIN_DB_USER", "pv_admin")
    with connect(url) as con:
        db = con.execute("select current_database()").fetchone()[0]
        con.execute(SETTINGS_TABLE)
        for u in (user, admin):
            con.execute(API_GRANTS.format(u=u, db=f'"{db}"'))
            con.execute(API_POLICIES.replace("{u}", u))
        # Only tables that exist: a new one (added by a pull request) is created by the job itself, and the grant
        # at the end of the job covers it.
        have = [t for t in ADMIN_TABLES if con.execute("select to_regclass(%s) is not null", (f"public.{t}",)).fetchone()[0]]
        if "stance_groups" in have:
            con.execute(ADMIN_WRITES.format(u=admin, tables=", ".join(have), names=", ".join(f"'{t}'" for t in have)))
    log(f"read API login '{user}' can read every table; admin login '{admin}' can also change position groups and settings")


def env_for_pipeline(url):
    env = dict(os.environ, DATABASE_URL=url)
    env.pop("DB_SECRET", None)
    name = os.environ.get("PV_ANTHROPIC_PARAM")
    if name and not env.get("ANTHROPIC_API_KEY"):
        try:
            import boto3
            env["ANTHROPIC_API_KEY"] = boto3.client("ssm").get_parameter(
                Name=name, WithDecryption=True)["Parameter"]["Value"]
        except Exception as e:  # missing key: the pipeline runs without AI summaries, as on GitHub without the secret
            log(f"no Claude API key ({type(e).__name__}); running without new AI summaries")
    return env


def run_pipeline(args, url):
    log("running: python -m " + " ".join(args))
    subprocess.run([sys.executable, "-m", *args], cwd=PIPELINE, env=env_for_pipeline(url), check=True)


BULK = PIPELINE.parent / "data" / "billstatus"
CACHE_PREFIX = "billstatus/"


def cache_get():
    """Bring last run's bill files back from S3, so unchanged ones aren't downloaded again. Returns what was there."""
    bucket = os.environ.get("PV_CACHE_BUCKET")
    if not bucket:
        return {}
    import boto3
    s3, have = boto3.client("s3"), {}
    BULK.mkdir(parents=True, exist_ok=True)
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=CACHE_PREFIX):
        for o in page.get("Contents", []):
            name = o["Key"][len(CACHE_PREFIX):]
            if name and "/" not in name:
                s3.download_file(bucket, o["Key"], str(BULK / name))
                have[name] = o["Size"]
    import hashlib
    (BULK / ".sent.json").write_text(json.dumps(
        {n: hashlib.md5((BULK / n).read_bytes()).hexdigest() for n in have}))
    log(f"bill files from the cache: {len(have)} ({sum(have.values()) // 1_000_000} MB)")
    return have


def cache_put(before):
    """Save new or changed bill files for the next run (runs even if the job failed, so downloads aren't wasted)."""
    bucket = os.environ.get("PV_CACHE_BUCKET")
    if not bucket or not BULK.exists():
        return
    import hashlib
    import boto3
    s3, sent = boto3.client("s3"), 0
    stamp = BULK / ".sent.json"
    try:
        prev = json.loads(stamp.read_text())
    except (OSError, ValueError):
        prev = {}
    for f in sorted(BULK.iterdir()):
        if f.name.startswith(".") or not f.is_file() or f.suffix == ".part":
            continue
        h = hashlib.md5(f.read_bytes()).hexdigest()
        if before.get(f.name) == f.stat().st_size and prev.get(f.name) == h:
            continue
        s3.upload_file(str(f), bucket, CACHE_PREFIX + f.name)
        prev[f.name], sent = h, sent + 1
    stamp.write_text(json.dumps(prev))
    log(f"bill files saved to the cache: {sent} new or changed")


SAID_CACHE = PIPELINE.parent / "data" / "said_cache"
SAID_KEY = "said_cache.tar.gz"


def said_cache_get():
    """Bring back the weekly job's downloaded documents (transcripts, releases, posts), so only new ones are fetched."""
    bucket = os.environ.get("PV_CACHE_BUCKET")
    if not bucket:
        return
    import tarfile
    import boto3
    tmp = Path("/tmp") / SAID_KEY
    try:
        boto3.client("s3").download_file(bucket, SAID_KEY, str(tmp))
    except Exception:
        log("no saved Said downloads yet; this run downloads everything")
        return
    SAID_CACHE.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tmp) as t:
        t.extractall(SAID_CACHE.parent, filter="data")
    log(f"Said downloads from the cache: {sum(1 for _ in SAID_CACHE.rglob('*') if _.is_file())} files")


def said_cache_put():
    bucket = os.environ.get("PV_CACHE_BUCKET")
    if not bucket or not SAID_CACHE.exists():
        return
    import tarfile
    import boto3
    tmp = Path("/tmp") / SAID_KEY
    with tarfile.open(tmp, "w:gz") as t:
        t.add(SAID_CACHE, arcname=SAID_CACHE.name)
    boto3.client("s3").upload_file(str(tmp), bucket, SAID_KEY)
    log(f"Said downloads saved to the cache ({tmp.stat().st_size // 1_000_000} MB)")


def site_fingerprint(url):
    """Hash of what the read API serves (politiviews.export_site.fingerprint), or None if it can't be worked out."""
    try:
        r = subprocess.run([sys.executable, "-m", "politiviews.export_site", "--fingerprint"], cwd=PIPELINE,
                           env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True, timeout=600)
        return r.stdout.strip().splitlines()[-1] if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def sites():
    """{env: {"distribution-id": ..., "url": ...}} from SSM, as written by the site stacks."""
    import boto3
    path = os.environ.get("PV_SITES_PATH", "/politiviews/sites")
    out, token = {}, None
    ssm = boto3.client("ssm")
    while True:
        kw = {"Path": path, "Recursive": True, **({"NextToken": token} if token else {})}
        r = ssm.get_parameters_by_path(**kw)
        for p in r["Parameters"]:
            env, key = p["Name"][len(path):].strip("/").split("/", 1)
            out.setdefault(env, {})[key] = p["Value"]
        token = r.get("NextToken")
        if not token:
            return out


def get(url, timeout=90):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "politiviews-refresh"}),
                                timeout=timeout) as r:
        return r.status, r.read()


def refresh(clear=True):
    """Clear each site's CloudFront cache, then load every API answer once so visitors get them from the cache.
    With clear=False the caches are kept and the answers are only checked. Raises if a site's API doesn't answer."""
    import boto3
    cf = boto3.client("cloudfront")
    found = sites()
    if not found:
        log("no sites registered yet; nothing to refresh")
        return
    failed = []
    for env, s in sorted(found.items()):
        dist, base = s.get("distribution-id"), s.get("url", "").rstrip("/")
        if not dist or not base:
            continue
        if clear:
            inv = cf.create_invalidation(DistributionId=dist, InvalidationBatch={
                "Paths": {"Quantity": 1, "Items": ["/*"]}, "CallerReference": f"pv-{env}-{time.time()}"})
            cf.get_waiter("invalidation_completed").wait(DistributionId=dist, Id=inv["Invalidation"]["Id"],
                                                         WaiterConfig={"Delay": 10, "MaxAttempts": 60})
        done = "cache cleared" if clear else "cache kept (no new data)"
        try:
            code, body = get(f"{base}/api/people")
            ids = [p["id"] for p in json.loads(body)["people"]]
            bad = []
            for pid in ids:
                c, _ = get(f"{base}/api/person/{urllib.parse.quote(pid)}")
                if c != 200:
                    bad.append(f"{pid}:{c}")
            log(f"{env}: {done}; {len(ids)} people loaded" + (f"; problems: {bad}" if bad else ""))
            if bad or not ids:
                failed.append(env)
        except Exception as e:
            log(f"{env}: {done}, but the API didn't answer ({type(e).__name__}: {e})")
            failed.append(env)
    if failed:
        raise SystemExit(f"The read API isn't answering on: {', '.join(failed)}. See infra/README.md, troubleshooting.")


def main():
    job = sys.argv[1] if len(sys.argv) > 1 else ""
    url = database_url()
    if job == "setup":
        if has_tables(url):
            raise SystemExit("The database already has tables; setup only fills an empty one.")
        run_pipeline(["politiviews.seed"], url)
        run_pipeline(["politiviews.import_site", str(ROOT / "site" / "template.html")], url)
        run_pipeline(["politiviews.import_extras"], url)
        ensure_api_user(url)
        refresh()
    elif job in ("daily", "weekly"):
        if not has_tables(url):
            raise SystemExit("The database is empty. Run setup first (infra/run-job.sh setup).")
        ensure_api_user(url)
        before = site_fingerprint(url)
        if job == "daily":
            run_pipeline(["politiviews.seed"], url)     # db/seed.json changes merged since last night
            run_pipeline(["politiviews.import_extras"], url)    # db/extras: imported once, then skipped
            cached = cache_get()
            try:
                run_pipeline(["politiviews.daily", "--download", *sys.argv[2:]], url)
            finally:
                cache_put(cached)
        else:
            said_cache_get()
            try:
                run_pipeline(["politiviews.said", *sys.argv[2:]], url)
            finally:
                said_cache_put()
        ensure_api_user(url)        # new tables get read access too
        after = site_fingerprint(url)
        changed = before is None or after is None or before != after
        log("visitors will see new data; clearing the caches" if changed else
            "nothing visitors see changed; keeping the caches")
        refresh(clear=changed)
    elif job == "test-alert":
        raise SystemExit("This job failed on purpose, to test the failure email. Nothing is wrong.")
    elif job == "refresh":
        ensure_api_user(url)
        refresh()
    else:
        raise SystemExit("usage: run.py daily|weekly|setup|refresh|test-alert")
    log("finished")


if __name__ == "__main__":
    main()
