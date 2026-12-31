"""PolitiViews: readers' flags and editor tools, stored in DynamoDB.

Three Lambda entry points (see infra/politiviews_infra/editing.py):

  hit_handler     GET /api/hit, behind CloudFront, never cached: counts page views and daily visitors (no cookies).
  admin_handler   The #admin page, on its own function URL; only the Cognito admin role can call it. Reads the
                  visitor counts here, and asks the admin database function (infra/api/admin_db.py) for AI spending
                  and position groups.
  site_handler    GET /api/site, behind CloudFront and cached like the read API. Everyone sees photos and
                  approvals ("human-verified") from here. Doesn't touch Aurora.
  flag_handler    POST /flag on its own function URL. Signed (AWS_IAM) with a Cognito *guest* identity, so any
                  visitor can send a flag. Each identity may send FLAGS_PER_IDENTITY a day, and the whole site
                  FLAGS_PER_DAY a day, so a script can't flood the inbox or the bill.
  editor_handler  The review tools, on its own function URL. Only the Cognito *editor* role can call it (editors are
                  invited; nobody can sign themselves up). Every change is written to an audit log, and the cached
                  /api/site answer is cleared so readers see it within a minute or two.

Table layout (one table, pk + sk):
  FLAG / <time>#<id>           a reader's flag            REVIEW / <entry key>    an approval
  PHOTO / <person id>          a portrait                  AUDIT / <time>#<id>     who changed what, kept for good
  LIMIT#<day> / <identity>|ALL a day's flag count (expires after two days)
  STATS / <day>                page views and visitors     SALT / <day>, SEEN#<day> / <hash>  visitor counting (expire)
"""
import base64
import datetime as dt
import json
import os
import re
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

REASONS = ("Quote is wrong or not theirs", "Missing or misleading context", "Wrong date or source", "Wrong status",
           "Seems one-sided", "Something else")
FLAGS_PER_IDENTITY = int(os.environ.get("PV_FLAGS_PER_IDENTITY", "20"))   # defaults; the Admin page's Settings
FLAGS_PER_DAY = int(os.environ.get("PV_FLAGS_PER_DAY", "500"))            # tab overrides them for this site
SITE_SETTINGS = {"flags_per_visitor": (1, 200, "Flags one visitor can send a day"),
                 "flags_per_day": (10, 10000, "Flags the whole site accepts a day")}
_site_cache = {"at": 0.0, "value": None}
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
PHOTO_MAX = 5 * 1024 * 1024
ENTRY_KEY = re.compile(r"^(e\d{1,12}|[a-z0-9_-]{1,40}\|[a-z0-9_-]{1,40}\|[sd]\d{1,4})$")
PERSON = re.compile(r"^[a-z0-9_-]{1,40}$")
CACHE_OK = "public, max-age=60, s-maxage=31536000"

_ddb = _s3 = _cf = None


def table():
    global _ddb
    if _ddb is None:
        _ddb = boto3.resource("dynamodb")
    return _ddb.Table(os.environ["PV_TABLE"])


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def stamp():
    """Sort key: time to the microsecond, so items written in the same second keep their order."""
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def reply(status, body, cache="no-store"):
    return {"statusCode": status, "headers": {"content-type": "application/json; charset=utf-8", "cache-control": cache,
                                              "x-content-type-options": "nosniff"},
            "body": json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)}


def bad(msg, status=400):
    return reply(status, {"error": msg})


def method_path(event):
    http = event.get("requestContext", {}).get("http", {})
    return http.get("method", "GET").upper(), event.get("rawPath") or "/"


def body_of(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    if len(raw) > 20_000:
        raise ValueError("too large")
    data = json.loads(raw or "{}")
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def identity(event):
    """Who signed the request. Editors (Cognito enhanced flow) come with their Cognito identity; guests (basic flow)
    with the role session, which pv-aws.js names after their Cognito identity (userId = ROLEID:g-<identity>)."""
    iam = event.get("requestContext", {}).get("authorizer", {}).get("iam", {}) or {}
    cog = iam.get("cognitoIdentity") or {}
    return cog.get("identityId") or iam.get("userId") or "unknown"


def text(v, limit):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v or "")).strip()[:limit]


def items(pk):
    out, kw = [], {"KeyConditionExpression": Key("pk").eq(pk)}
    while True:
        r = table().query(**kw)
        out += r.get("Items", [])
        if not r.get("LastEvaluatedKey"):
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


# ---------------------------------------------------------------- public: GET /api/site
def site_handler(event, context=None):
    method, path = method_path(event)
    if method not in ("GET", "HEAD") or path.rstrip("/") != "/api/site":
        return bad("not found", 404)
    try:
        photos = {i["sk"]: {"url": "/media/" + i["key"], "credit": i.get("credit", "")} for i in items("PHOTO")}
        reviews = {i["sk"]: {"initials": i.get("initials", ""), "at": i.get("at", "")} for i in items("REVIEW")}
    except ClientError as e:
        print("site read failed:", e)
        return bad("temporarily unavailable", 503)
    return reply(200, {"photos": photos, "reviews": reviews, "built": now()}, cache=CACHE_OK)


# ---------------------------------------------------------------- guests: POST /flag
def _count(day, who, limit):
    try:
        table().update_item(
            Key={"pk": f"LIMIT#{day}", "sk": who},
            UpdateExpression="ADD n :one SET #t = if_not_exists(#t, :ttl)",
            ConditionExpression="attribute_not_exists(n) OR n < :max",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":one": 1, ":max": limit, ":ttl": int(time.time()) + 2 * 86400})
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def site_settings(fresh=False):
    """This site's flag limits: the Settings item in the table over the defaults. Cached for a minute."""
    if not fresh and _site_cache["value"] is not None and time.time() - _site_cache["at"] < 60:
        return _site_cache["value"]
    v = {"flags_per_visitor": FLAGS_PER_IDENTITY, "flags_per_day": FLAGS_PER_DAY}
    item = table().get_item(Key={"pk": "SETTINGS", "sk": "site"}).get("Item") or {}
    for k, (lo, hi, _) in SITE_SETTINGS.items():
        if k in item:
            v[k] = max(lo, min(hi, int(item[k])))
    meta = {"updated_at": item.get("updated_at"), "updated_by": item.get("updated_by")}
    _site_cache.update(at=time.time(), value=(v, meta))
    return v, meta


def flag_handler(event, context=None):
    method, path = method_path(event)
    if method != "POST" or path.rstrip("/") != "/flag":
        return bad("not found", 404)
    try:
        b = body_of(event)
    except ValueError:
        return bad("The flag couldn't be read.")
    entry, reason = text(b.get("entry"), 80), text(b.get("reason"), 80)
    source = text(b.get("source"), 600)
    if not ENTRY_KEY.match(entry) or reason not in REASONS or not re.match(r"^https?://", source):
        return bad("The flag is missing something.")
    who, day = identity(event), dt.date.today().isoformat()
    limits, _ = site_settings()
    if not _count(day, who, limits["flags_per_visitor"]):
        return bad("You've sent a lot of flags today. Please try again tomorrow.", 429)
    if not _count(day, "ALL", limits["flags_per_day"]):
        return bad("We've had a lot of flags today. Please try again tomorrow.", 429)
    at = now()
    table().put_item(Item={
        "pk": "FLAG", "sk": f"{stamp()}#{uuid.uuid4().hex[:6]}", "entry": entry, "reason": reason,
        "candidate": text(b.get("candidate"), 120), "type": "did" if b.get("type") == "did" else "said",
        "claim": text(b.get("claim"), 400), "source": source, "details": text(b.get("details"), 1000),
        "at": at, "status": "new", "identity": who})
    return reply(201, {"ok": True})


# ---------------------------------------------------------------- editors
def _audit(event, action, target, initials, extra=None):
    at = now()
    table().put_item(Item={"pk": "AUDIT", "sk": f"{stamp()}#{uuid.uuid4().hex[:6]}", "action": action, "target": target,
                           "initials": initials, "by": identity(event), "at": at, **(extra or {})})


def _refresh_site():
    """Clear the cached /api/site answer so readers see the change."""
    global _cf
    dist = os.environ.get("PV_DISTRIBUTION_ID")
    if not dist:
        return
    _cf = _cf or boto3.client("cloudfront")
    try:
        _cf.create_invalidation(DistributionId=dist, InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/api/site"]}, "CallerReference": f"pv-edit-{time.time()}"})
    except ClientError as e:      # the change is saved either way; the cache catches up on the next deploy
        print("cache refresh failed:", e)


def _initials(b):
    ini = re.sub(r"[^A-Za-z.]", "", str(b.get("initials") or ""))[:4].upper()
    if not ini:
        raise ValueError("Enter your initials first.")
    return ini


def editor_handler(event, context=None):
    global _s3
    method, path = method_path(event)
    path = path.rstrip("/") or "/"
    try:
        if method == "GET" and path == "/flags":
            flags = sorted(items("FLAG"), key=lambda i: i["sk"], reverse=True)[:500]
            return reply(200, {"flags": [{k: v for k, v in f.items() if k not in ("pk", "identity")} | {"id": f["sk"]}
                                         for f in flags]})
        if method == "GET" and path == "/audit":
            log = sorted(items("AUDIT"), key=lambda i: i["sk"], reverse=True)[:200]
            return reply(200, {"audit": [{k: v for k, v in a.items() if k not in ("pk", "by")} for a in log]})
        if method != "POST":
            return bad("not found", 404)
        b = body_of(event)

        if path == "/flags/resolve":
            fid, ini = text(b.get("id"), 80), _initials(b)
            try:
                table().update_item(Key={"pk": "FLAG", "sk": fid}, ConditionExpression="attribute_exists(sk)",
                                    UpdateExpression="SET #s = :r, resolved_at = :at, resolved_by = :ini",
                                    ExpressionAttributeNames={"#s": "status"},
                                    ExpressionAttributeValues={":r": "resolved", ":at": now(), ":ini": ini})
            except ClientError as e:
                if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    return bad("That flag doesn't exist.", 404)
                raise
            _audit(event, "resolve flag", fid, ini)
            return reply(200, {"ok": True})

        if path == "/review":
            entry, ini = text(b.get("entry"), 80), _initials(b)
            if not ENTRY_KEY.match(entry):
                return bad("Unknown entry.")
            if b.get("on", True):
                rec = {"initials": ini, "at": now()}
                table().put_item(Item={"pk": "REVIEW", "sk": entry, **rec, "by": identity(event)})
            else:
                rec = None
                table().delete_item(Key={"pk": "REVIEW", "sk": entry})
            _audit(event, "approve" if rec else "undo approval", entry, ini)
            _refresh_site()
            return reply(200, {"ok": True, "review": rec})

        if path == "/photo/upload":
            person, ctype = text(b.get("person"), 40), text(b.get("contentType"), 40)
            if not PERSON.match(person) or ctype not in PHOTO_TYPES:
                return bad("Use a JPG, PNG or WebP photo.")
            key = f"photos/{person}-{uuid.uuid4().hex[:12]}.{PHOTO_TYPES[ctype]}"
            _s3 = _s3 or boto3.client("s3", config=boto3.session.Config(signature_version="s3v4"))
            post = _s3.generate_presigned_post(
                os.environ["PV_MEDIA_BUCKET"], key, ExpiresIn=300,
                Fields={"Content-Type": ctype, "Cache-Control": "public, max-age=31536000, immutable"},
                Conditions=[{"Content-Type": ctype}, ["content-length-range", 1, PHOTO_MAX],
                            {"Cache-Control": "public, max-age=31536000, immutable"}])
            return reply(200, {"key": key, "url": post["url"], "fields": post["fields"]})

        if path == "/photo":
            person, key, ini = text(b.get("person"), 40), text(b.get("key"), 120), _initials(b)
            if not PERSON.match(person) or not re.match(rf"^photos/{re.escape(person)}-[0-9a-f]{{12}}\.(jpg|png|webp)$", key):
                return bad("That photo upload isn't valid.")
            credit = text(b.get("credit"), 200) or "Official portrait"
            table().put_item(Item={"pk": "PHOTO", "sk": person, "key": key, "credit": credit, "at": now(),
                                   "by": identity(event)})
            _audit(event, "set photo", person, ini, {"key": key, "credit": credit})
            _refresh_site()
            return reply(200, {"ok": True, "photo": {"url": "/media/" + key, "credit": credit}})

        if path == "/photo/remove":
            person, ini = text(b.get("person"), 40), _initials(b)
            if not PERSON.match(person):
                return bad("Unknown person.")
            table().delete_item(Key={"pk": "PHOTO", "sk": person})
            _audit(event, "remove photo", person, ini)
            _refresh_site()
            return reply(200, {"ok": True})
    except ValueError as e:
        return bad(str(e) if str(e).startswith("Enter") else "The request couldn't be read.")
    return bad("not found", 404)


# ---------------------------------------------------------------- visitors: GET /api/hit
BOTS = re.compile(r"bot|crawl|spider|slurp|preview|monitor|headless|curl|wget|python|httpclient|lighthouse", re.I)


def _salt(day):
    """A random value for the day, created by the first visit and gone two days later. Visitors are counted by a hash
    of it with their address and browser, so nothing that identifies anyone is ever stored."""
    t = table()
    item = t.get_item(Key={"pk": "SALT", "sk": day}).get("Item")
    if item:
        return item["salt"]
    salt = uuid.uuid4().hex
    try:
        t.put_item(Item={"pk": "SALT", "sk": day, "salt": salt, "ttl": int(time.time()) + 2 * 86400},
                   ConditionExpression="attribute_not_exists(sk)")
        return salt
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return t.get_item(Key={"pk": "SALT", "sk": day}, ConsistentRead=True)["Item"]["salt"]


def hit_handler(event, context=None):
    """Counts a page view, and a visitor once per day. No cookies; the page calls this once per page load."""
    import hashlib
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    ua = headers.get("user-agent", "")
    done = {"statusCode": 204, "headers": {"cache-control": "no-store"}, "body": ""}
    if not ua or BOTS.search(ua):
        return done
    ip = headers.get("cloudfront-viewer-address", "").rsplit(":", 1)[0]
    day = dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        t = table()
        who = hashlib.sha256(f"{_salt(day)}|{ip}|{ua}".encode()).hexdigest()[:24]
        new = True
        try:
            t.put_item(Item={"pk": f"SEEN#{day}", "sk": who, "ttl": int(time.time()) + 2 * 86400},
                       ConditionExpression="attribute_not_exists(sk)")
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            new = False
        names = {"#v": "views", **({"#u": "visitors"} if new else {})}       # "views" is a DynamoDB reserved word
        t.update_item(Key={"pk": "STATS", "sk": day},
                      UpdateExpression="ADD #v :one" + (", #u :one" if new else ""),
                      ExpressionAttributeNames=names, ExpressionAttributeValues={":one": 1})
    except ClientError as e:
        print("hit not counted:", e)
    return done


# ---------------------------------------------------------------- admins
_lambda = None


def _db(op, **kw):
    """Ask the admin database function (in the private network, next to Aurora)."""
    global _lambda
    _lambda = _lambda or boto3.client("lambda")
    r = _lambda.invoke(FunctionName=os.environ["PV_ADMIN_DB_FN"], Payload=json.dumps({"op": op, **kw}).encode())
    out = json.loads(r["Payload"].read() or b"{}")
    if r.get("FunctionError") or not isinstance(out, dict):
        print("admin database function failed:", out)
        raise RuntimeError("database")
    return out


def _refresh_api():
    """Position groups are part of /api/people: clear the read API's cached answers."""
    global _cf
    dist = os.environ.get("PV_DISTRIBUTION_ID")
    if not dist:
        return
    _cf = _cf or boto3.client("cloudfront")
    try:
        _cf.create_invalidation(DistributionId=dist, InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/api/*"]}, "CallerReference": f"pv-admin-{time.time()}"})
    except ClientError as e:
        print("cache refresh failed:", e)


def admin_handler(event, context=None):
    method, path = method_path(event)
    path = path.rstrip("/") or "/"
    q = event.get("queryStringParameters") or {}
    try:
        if method == "GET" and path == "/me":
            return reply(200, {"admin": True})
        if method == "GET" and path == "/stats":
            days = max(1, min(int(q.get("days") or 30), 400))
            start = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=days - 1)).isoformat()
            rows = table().query(KeyConditionExpression=Key("pk").eq("STATS") & Key("sk").gte(start)).get("Items", [])
            have = {r["sk"]: r for r in rows}
            out = []
            for i in range(days):
                d = (dt.date.fromisoformat(start) + dt.timedelta(days=i)).isoformat()
                r = have.get(d, {})
                out.append({"day": d, "views": int(r.get("views", 0)), "visitors": int(r.get("visitors", 0))})
            return reply(200, {"days": out})
        if method == "GET" and path == "/settings":
            r = _db("settings")
            limits, meta = site_settings(fresh=True)
            site = [{"key": k, "value": limits[k], "min": lo, "max": hi, "description": d, **meta}
                    for k, (lo, hi, d) in SITE_SETTINGS.items()]
            return reply(200, {"jobs": r["result"]["settings"] if r.get("ok") else [], "site": site,
                               "jobs_error": None if r.get("ok") else r.get("error")})
        if method == "POST" and path == "/settings":
            b = body_of(event)
            ini = _initials(b)
            site = b.get("site") or {}
            clean = {}
            for k, v in site.items():
                if k not in SITE_SETTINGS:
                    return bad(f"Unknown setting: {k}")
                lo, hi, d = SITE_SETTINGS[k]
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    return bad(f"{d}: enter a whole number.")
                if not lo <= n <= hi:
                    return bad(f"{d}: choose between {lo} and {hi}.")
                clean[k] = n
            if b.get("jobs"):
                r = _db("save_settings", values=b["jobs"], reviewer=ini)
                if not r.get("ok"):
                    return bad(r.get("error", "failed"))
            if clean:
                names = {f"#{k}": k for k in clean}
                vals = {f":{k}": v for k, v in clean.items()}
                table().update_item(
                    Key={"pk": "SETTINGS", "sk": "site"},
                    UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in clean) + ", updated_at = :at, updated_by = :by",
                    ExpressionAttributeNames=names, ExpressionAttributeValues={**vals, ":at": now(), ":by": ini})
                _site_cache["value"] = None
            _audit(event, "change settings", "settings", ini,
                   {"detail": json.dumps({"jobs": b.get("jobs") or {}, "site": clean}, default=str)[:1500]})
            return reply(200, {"ok": True})
        db_reads = {"/spend": ("spend", {}), "/stances": ("stances", {"topic": q.get("topic")}),
                    "/entries": ("entries", {"topic": q.get("topic"), "person": q.get("person")})}
        if method == "GET" and path in db_reads:
            op, kw = db_reads[path]
            r = _db(op, **kw)
            return reply(200, r["result"]) if r.get("ok") else bad(r.get("error", "failed"))
        writes = {"/stances/save": "save_group", "/stances/delete": "delete_group",
                  "/stances/approve": "approve_positions", "/stances/rewrite": "rewrite_positions",
                  "/stances/member": "set_member", "/stances/member/remove": "remove_member"}
        if method == "POST" and path in writes:
            b = body_of(event)
            ini = _initials(b)
            kw = {k: b.get(k) for k in ("group", "id", "group_id", "person_id", "entry_ids", "topic") if k in b}
            r = _db(writes[path], reviewer=ini, **kw)
            if not r.get("ok"):
                return bad(r.get("error", "failed"))
            target = str((b.get("group") or {}).get("id") or b.get("id") or b.get("group_id") or b.get("topic")
                         or r["result"].get("id"))
            _audit(event, f"stance group: {writes[path].replace('_', ' ')}", target, ini,
                   {"detail": json.dumps(kw, default=str)[:1500]})
            _refresh_api()
            return reply(200, r["result"])
    except ValueError as e:
        return bad(str(e) if str(e).startswith("Enter") else "The request couldn't be read.")
    except RuntimeError:
        return bad("The database didn't answer. If it was asleep, try again in a few seconds.", 503)
    return bad("not found", 404)
