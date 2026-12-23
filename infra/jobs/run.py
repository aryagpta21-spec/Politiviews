"""Run a PolitiViews job on AWS Fargate (the container downloads this repository and runs this file).

  python infra/jobs/run.py daily     the nightly update (same as GitHub's daily.yml), then refresh the sites
  python infra/jobs/run.py weekly    collect Said quotes (same as said.yml), then refresh the sites
  python infra/jobs/run.py setup     fill an empty database from db/ and site/template.html (instead of copying)
  python infra/jobs/run.py refresh   clear the sites' CloudFront caches and load every API answer once

Settings (from the task definition):
  DB_SECRET            Aurora admin login, JSON from Secrets Manager (host, port, username, password, dbname)
  PV_ANTHROPIC_PARAM   SSM SecureString with the Claude API key (optional)
  PV_SITES_PATH        SSM path where each site stack wrote distribution-id and url
  PV_API_DB_USER       the read API's database login (IAM, read-only)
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

# Supabase turns on row-level security for its tables; without a policy the read API would see no rows at all.
API_POLICIES = """do $$ declare t text; begin
  for t in select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where n.nspname = 'public' and c.relkind in ('r', 'p') and c.relrowsecurity loop
    if not exists (select 1 from pg_policies where schemaname = 'public' and tablename = t and policyname = '{u}_read') then
      execute format('create policy %I on public.%I for select to {u} using (true)', '{u}_read', t);
    end if;
  end loop;
end $$;
"""


def ensure_api_user(url):
    """The read API logs in as a read-only user with IAM (no password). Safe to run every time."""
    user = os.environ.get("PV_API_DB_USER", "pv_api")
    with connect(url) as con:
        db = con.execute("select current_database()").fetchone()[0]
        con.execute(API_GRANTS.format(u=user, db=f'"{db}"'))
        con.execute(API_POLICIES.replace("{u}", user))
    log(f"read API login '{user}' can read every table")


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


def refresh():
    """Clear each site's CloudFront cache, then load every API answer once so visitors get them from the cache."""
    import boto3
    cf = boto3.client("cloudfront")
    found = sites()
    if not found:
        log("no sites registered yet; nothing to refresh")
        return
    for env, s in sorted(found.items()):
        dist, base = s.get("distribution-id"), s.get("url", "").rstrip("/")
        if not dist or not base:
            continue
        inv = cf.create_invalidation(DistributionId=dist, InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/*"]}, "CallerReference": f"pv-{env}-{time.time()}"})
        cf.get_waiter("invalidation_completed").wait(DistributionId=dist, Id=inv["Invalidation"]["Id"],
                                                     WaiterConfig={"Delay": 10, "MaxAttempts": 60})
        try:
            code, body = get(f"{base}/api/people")
            ids = [p["id"] for p in json.loads(body)["people"]]
            bad = []
            for pid in ids:
                c, _ = get(f"{base}/api/person/{urllib.parse.quote(pid)}")
                if c != 200:
                    bad.append(f"{pid}:{c}")
            log(f"{env}: cache cleared; {len(ids)} people loaded" + (f"; problems: {bad}" if bad else ""))
        except Exception as e:
            log(f"{env}: cache cleared, but the API didn't answer ({type(e).__name__}: {e})")


def main():
    job = sys.argv[1] if len(sys.argv) > 1 else ""
    url = database_url()
    if job == "setup":
        if has_tables(url):
            raise SystemExit("The database already has tables; setup only fills an empty one.")
        run_pipeline(["politiviews.seed"], url)
        run_pipeline(["politiviews.import_site", str(ROOT / "site" / "template.html")], url)
        ensure_api_user(url)
        refresh()
    elif job in ("daily", "weekly"):
        if not has_tables(url):
            raise SystemExit("The database is empty. Copy the data first (infra/run-job.sh copy) or run setup.")
        ensure_api_user(url)
        if job == "daily":
            run_pipeline(["politiviews.daily", "--download"], url)
        else:
            run_pipeline(["politiviews.said"], url)
        ensure_api_user(url)        # new tables get read access too
        refresh()
    elif job == "refresh":
        ensure_api_user(url)
        refresh()
    else:
        raise SystemExit("usage: run.py daily|weekly|setup|refresh")
    log("finished")


if __name__ == "__main__":
    main()
