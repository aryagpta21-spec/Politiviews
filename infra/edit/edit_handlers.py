"""PolitiViews phase 2: reader flags and editor tools, stored in DynamoDB.

Three Lambda entry points (see infra/politiviews_infra/editing.py):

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
FLAGS_PER_IDENTITY = int(os.environ.get("PV_FLAGS_PER_IDENTITY", "20"))
FLAGS_PER_DAY = int(os.environ.get("PV_FLAGS_PER_DAY", "500"))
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
    if not _count(day, who, FLAGS_PER_IDENTITY):
        return bad("You've sent a lot of flags today. Please try again tomorrow.", 429)
    if not _count(day, "ALL", FLAGS_PER_DAY):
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
