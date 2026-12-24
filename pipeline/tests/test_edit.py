"""Flag and editor functions (flags, editor tools, /api/site) against a stand-in DynamoDB and S3 (moto), and the page
settings. Skipped if moto isn't installed."""
import json
import sys
from pathlib import Path

import pytest

moto = pytest.importorskip("moto")
import boto3  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "edit"))


@pytest.fixture
def eh(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(k, "testing")
    with moto.mock_aws():
        ddb = boto3.client("dynamodb")
        ddb.create_table(TableName="t", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                               {"AttributeName": "sk", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}])
        boto3.client("s3").create_bucket(Bucket="media")
        monkeypatch.setenv("PV_TABLE", "t")
        monkeypatch.setenv("PV_MEDIA_BUCKET", "media")
        monkeypatch.delenv("PV_DISTRIBUTION_ID", raising=False)
        import edit_handlers
        edit_handlers._ddb = edit_handlers._s3 = edit_handlers._cf = None
        edit_handlers._site_cache["value"] = None
        monkeypatch.setattr(edit_handlers, "FLAGS_PER_IDENTITY", 3)
        monkeypatch.setattr(edit_handlers, "FLAGS_PER_DAY", 5)
        yield edit_handlers


def ev(method, path, body=None, who="us-east-1:guest-1"):
    return {"rawPath": path, "requestContext": {"http": {"method": method},
            "authorizer": {"iam": {"cognitoIdentity": {"identityId": who}}}},
            "body": json.dumps(body) if body is not None else None}


FLAG = {"entry": "e42", "candidate": "Someone", "type": "did", "claim": "Wrote a bill", "reason": "Wrong status",
        "source": "https://www.congress.gov/bill/119th-congress/house-bill/1", "details": "It passed."}


def test_flags_are_checked_and_limited(eh):
    assert eh.flag_handler(ev("POST", "/flag", FLAG))["statusCode"] == 201
    assert eh.flag_handler(ev("POST", "/flag", {**FLAG, "reason": "I disagree"}))["statusCode"] == 400
    assert eh.flag_handler(ev("POST", "/flag", {**FLAG, "source": "javascript:alert(1)"}))["statusCode"] == 400
    assert eh.flag_handler(ev("POST", "/flag", {**FLAG, "entry": "<script>"}))["statusCode"] == 400
    assert eh.flag_handler(ev("GET", "/flag"))["statusCode"] == 404
    eh.flag_handler(ev("POST", "/flag", FLAG))
    eh.flag_handler(ev("POST", "/flag", FLAG))
    r = eh.flag_handler(ev("POST", "/flag", FLAG))                 # 4th from the same visitor today
    assert r["statusCode"] == 429
    for i in range(3):                                             # site-wide cap: 5 a day
        eh.flag_handler(ev("POST", "/flag", FLAG, who=f"us-east-1:other-{i}"))
    assert eh.flag_handler(ev("POST", "/flag", FLAG, who="us-east-1:new"))["statusCode"] == 429


def test_editor_flow_and_site_answer(eh):
    eh.flag_handler(ev("POST", "/flag", FLAG))
    flags = json.loads(eh.editor_handler(ev("GET", "/flags", who="ed"))["body"])["flags"]
    assert len(flags) == 1 and flags[0]["reason"] == "Wrong status" and "identity" not in flags[0]
    assert eh.editor_handler(ev("POST", "/flags/resolve", {"id": flags[0]["id"]}, "ed"))["statusCode"] == 400  # initials
    assert eh.editor_handler(ev("POST", "/flags/resolve", {"id": flags[0]["id"], "initials": "ab"}, "ed"))["statusCode"] == 200
    assert eh.editor_handler(ev("POST", "/flags/resolve", {"id": "nope", "initials": "AB"}, "ed"))["statusCode"] == 404

    r = json.loads(eh.editor_handler(ev("POST", "/review", {"entry": "e42", "on": True, "initials": "AB"}, "ed"))["body"])
    assert r["review"]["initials"] == "AB"
    up = json.loads(eh.editor_handler(ev("POST", "/photo/upload", {"person": "aoc", "contentType": "image/jpeg"}, "ed"))["body"])
    assert up["key"].startswith("photos/aoc-") and up["fields"]["Content-Type"] == "image/jpeg"
    assert eh.editor_handler(ev("POST", "/photo/upload", {"person": "aoc", "contentType": "text/html"}, "ed"))["statusCode"] == 400
    assert eh.editor_handler(ev("POST", "/photo", {"person": "aoc", "key": "photos/other-0123456789ab.jpg",
                                                    "initials": "AB"}, "ed"))["statusCode"] == 400
    assert eh.editor_handler(ev("POST", "/photo", {"person": "aoc", "key": up["key"], "initials": "AB"}, "ed"))["statusCode"] == 200

    site = eh.site_handler(ev("GET", "/api/site"))
    body = json.loads(site["body"])
    assert body["reviews"]["e42"]["initials"] == "AB"
    assert body["photos"]["aoc"]["url"] == "/media/" + up["key"]
    assert "s-maxage" in site["headers"]["cache-control"]

    eh.editor_handler(ev("POST", "/review", {"entry": "e42", "on": False, "initials": "AB"}, "ed"))
    eh.editor_handler(ev("POST", "/photo/remove", {"person": "aoc", "initials": "AB"}, "ed"))
    body = json.loads(eh.site_handler(ev("GET", "/api/site"))["body"])
    assert body["reviews"] == {} and body["photos"] == {}
    audit = json.loads(eh.editor_handler(ev("GET", "/audit", who="ed"))["body"])["audit"]
    assert [a["action"] for a in audit][::-1] == ["resolve flag", "approve", "set photo", "undo approval", "remove photo"]


def test_page_gets_edit_settings():
    from politiviews.api_page import add_edit
    cfg = {"region": "us-east-1", "identityPoolId": "us-east-1:x", "guestRoleArn": "arn:aws:iam::1:role/g",
           "userPoolId": "us-east-1_A", "clientId": "c", "flagUrl": "https://f.on.aws/", "editorUrl": "https://e.on.aws/</script>"}
    out = add_edit("<html><head><title>PolitiViews</title></head><body></body></html>", cfg)
    assert out.index("pv-edit-config") < out.index("</head>") and '<script src="/pv-aws.js">' in out
    assert "e.on.aws/</script>" not in out                        # can't close the script tag early
    with pytest.raises(ValueError):
        add_edit(out, cfg)
    with pytest.raises(ValueError):
        add_edit("<head></head>", {**cfg, "clientId": ""})


def hit(ua="Mozilla/5.0 (Macintosh) Safari/605", ip="203.0.113.9:4431"):
    return {"rawPath": "/api/hit", "requestContext": {"http": {"method": "GET"}},
            "headers": {"user-agent": ua, "cloudfront-viewer-address": ip}}


def test_visits_are_counted_without_storing_who(eh):
    for _ in range(3):
        assert eh.hit_handler(hit())["statusCode"] == 204                    # same visitor, 3 page loads
    eh.hit_handler(hit(ip="198.51.100.7:1000"))                               # a second visitor
    eh.hit_handler(hit(ua="Googlebot/2.1"))                                   # robots aren't counted
    eh.hit_handler(hit(ua=""))
    days = json.loads(eh.admin_handler(ev("GET", "/stats", who="admin") | {"queryStringParameters": {"days": "7"}})["body"])["days"]
    assert len(days) == 7 and days[-1]["views"] == 4 and days[-1]["visitors"] == 2 and days[0]["views"] == 0
    seen = boto3.resource("dynamodb").Table("t").scan()["Items"]
    assert not any("203.0.113.9" in json.dumps(i, default=str) for i in seen)  # only hashes, which expire
    assert all("ttl" in i for i in seen if i["pk"].startswith(("SEEN#", "SALT")))


def test_admin_routes(eh, monkeypatch):
    calls = []

    def fake_db(op, **kw):
        calls.append((op, kw))
        if op == "save_group" and "party" in str(kw):
            return {"ok": False, "error": "Title: label names a party or ideology."}
        return {"ok": True, "result": {"id": 7, "month_usd": 1.5} if op != "stances" else {"groups": []}}
    monkeypatch.setattr(eh, "_db", fake_db)
    assert json.loads(eh.admin_handler(ev("GET", "/me", who="a"))["body"]) == {"admin": True}
    assert json.loads(eh.admin_handler(ev("GET", "/spend", who="a"))["body"])["month_usd"] == 1.5
    r = eh.admin_handler(ev("POST", "/stances/save", {"group": {"title": "Cap interest rates", "topic_key": "economy"}}, "a"))
    assert r["statusCode"] == 400                                              # initials required
    r = eh.admin_handler(ev("POST", "/stances/save", {"initials": "ab", "group": {"title": "Cap interest rates"}}, "a"))
    assert r["statusCode"] == 200 and calls[-1] == ("save_group", {"reviewer": "AB", "group": {"title": "Cap interest rates"}})
    r = eh.admin_handler(ev("POST", "/stances/save", {"initials": "ab", "group": {"title": "The party plan"}}, "a"))
    assert r["statusCode"] == 400 and "party" in json.loads(r["body"])["error"]
    eh.admin_handler(ev("POST", "/stances/member", {"initials": "ab", "group_id": 7, "person_id": "aoc", "entry_ids": [1]}, "a"))
    assert calls[-1][0] == "set_member" and calls[-1][1]["entry_ids"] == [1]
    audit = json.loads(eh.editor_handler(ev("GET", "/audit", who="ed"))["body"])["audit"]
    assert [a["action"] for a in audit][:2] == ["stance group: set member", "stance group: save group"]
    assert eh.admin_handler(ev("POST", "/nope", {}, "a"))["statusCode"] == 404


def test_site_settings_change_the_flag_limits(eh, monkeypatch):
    saved = []
    monkeypatch.setattr(eh, "_db", lambda op, **kw: saved.append((op, kw)) or
                        {"ok": True, "result": {"settings": [{"key": "monthly_budget_usd", "value": 10.0}]}})
    r = eh.admin_handler(ev("POST", "/settings", {"initials": "ab", "site": {"flags_per_visitor": 0}}, "a"))
    assert r["statusCode"] == 400                                        # below the minimum
    r = eh.admin_handler(ev("POST", "/settings", {"initials": "ab", "site": {"flags_per_visitor": 1},
                                                  "jobs": {"monthly_budget_usd": 15}}, "a"))
    assert r["statusCode"] == 200 and saved[-1] == ("save_settings", {"values": {"monthly_budget_usd": 15}, "reviewer": "AB"})
    got = json.loads(eh.admin_handler(ev("GET", "/settings", who="a"))["body"])
    assert {s["key"]: s["value"] for s in got["site"]}["flags_per_visitor"] == 1 and got["site"][0]["updated_by"] == "AB"
    eh._site_cache["value"] = None
    assert eh.flag_handler(ev("POST", "/flag", FLAG))["statusCode"] == 201
    assert eh.flag_handler(ev("POST", "/flag", FLAG))["statusCode"] == 429   # the new limit of 1 applies


def test_job_settings_validation():
    from politiviews import settings
    assert settings.validate("monthly_budget_usd", "12.5") == 12.5
    assert settings.validate("summary_model", " claude-haiku-5-5 ") == "claude-haiku-5-5"
    for k, v in (("monthly_budget_usd", "-1"), ("monthly_budget_usd", "lots"), ("monthly_budget_usd", 500),
                 ("stance_model", "gpt-9"), ("stance_model", "claude-x; drop table"), ("nope", 1)):
        with pytest.raises(ValueError):
            settings.validate(k, v)
