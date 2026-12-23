"""PolitiViews read API: a Lambda function URL that only CloudFront can call.

Routes (GET or HEAD):
  /api/people          people, position groups and glossary terms (everything except each person's record)
  /api/person/{id}     one person's record: summaries, Said and Done entries per topic
  /api/health          answers without touching the database (not cached)

The data comes from the same code that builds the page during the nightly update (politiviews.export_site), so
the API and the built page always agree. CloudFront keeps each answer until the nightly deploy clears its cache,
so the database is only asked once per answer per update.

The database address is read from SSM Parameter Store (the parameter named in PV_DB_PARAM). When DATABASE_URL is
set in the environment, as in local tests, that is used instead.
"""
import datetime as dt
import json
import os
import time

BUILD_TTL = 60          # seconds a warm Lambda reuses one database read for back-to-back requests
CACHE_OK = "public, max-age=300, s-maxage=31536000"   # browsers: 5 minutes; CloudFront: until the next deploy clears it
CACHE_NONE = "no-store"

_db_url = None
_built = {"at": 0.0, "value": None}


def _database_url():
    global _db_url
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    if _db_url is None:
        import boto3
        name = os.environ["PV_DB_PARAM"]
        _db_url = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    return _db_url


def _build():
    if _built["value"] is not None and time.time() - _built["at"] < BUILD_TTL:
        return _built["value"]
    from politiviews import export_site, store
    con = store.connect(_database_url())
    try:
        C, DATA, STANCES = export_site.build(con)
        GLOSS = export_site.load_glossary(con)
    finally:
        con.close()
    value = {"C": C, "DATA": DATA, "STANCES": STANCES, "GLOSS": GLOSS,
             "built": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()}
    _built.update(at=time.time(), value=value)
    return value


def _json(status, body, cache=CACHE_OK, head=False):
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json; charset=utf-8", "cache-control": cache,
                    "x-content-type-options": "nosniff"},
        "body": "" if head else text,
    }


def handler(event, context=None):
    method = (event.get("requestContext", {}).get("http", {}).get("method") or "GET").upper()
    path = (event.get("rawPath") or "/").rstrip("/") or "/"
    head = method == "HEAD"
    if method not in ("GET", "HEAD"):
        return _json(405, {"error": "Only GET is supported."}, CACHE_NONE, head)
    if path == "/api/health":
        return _json(200, {"ok": True}, CACHE_NONE, head)
    if path != "/api/people" and not path.startswith("/api/person/"):
        return _json(404, {"error": "No such address."}, CACHE_NONE, head)
    try:
        b = _build()
    except Exception as e:  # the database is unreachable or not set up yet: never let CloudFront keep this answer
        print(f"database error: {type(e).__name__}: {e}")
        return _json(503, {"error": "The record is temporarily unavailable. Please try again shortly."}, CACHE_NONE, head)
    if path == "/api/people":
        return _json(200, {"people": b["C"], "stances": b["STANCES"], "glossary": b["GLOSS"], "built": b["built"]},
                     head=head)
    pid = path[len("/api/person/"):]
    if pid not in b["DATA"]:
        return _json(404, {"error": "No such person."}, CACHE_NONE, head)
    return _json(200, b["DATA"][pid], head=head)
