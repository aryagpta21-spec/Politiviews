"""The page-to-API conversion and the read API's routing (no database needed)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "api"))
sys.path.insert(0, str(ROOT / "infra" / "jobs"))

import handler  # noqa: E402
from politiviews.api_page import to_api_page  # noqa: E402

PAGE = """<html><head><script src="said-more.js"></script></head><body>
<script>document.body.classList.add("home")</script>
<div class="page">hello</div>
<script>
/* app */
var C=[{"id":"a"}];
var x=1;
var DATA={"a":{}};
var STANCES={};
function search(q){}
var GLOSS_AUTO=[["VA","Veterans Affairs"]];
</script>
<script>/* cover */</script>
</body></html>"""


def test_api_page_removes_data_and_defers_app():
    out = to_api_page(PAGE)
    for line in ("var C=", "var DATA=", "var STANCES=", "var GLOSS_AUTO="):
        assert "\n" + line not in out
    assert 'document.body.classList.add("home")' in out.split('id="pv-loader"')[0]   # runs right away, as before
    assert out.count('<script type="text/x-pv-deferred">') == 2                       # the app and the script after it
    assert out.index('id="pv-loader"') < out.index("</body>")
    assert "var x=1;" in out and "function search(q){}" in out                       # the rest of the app is untouched
    assert "/api/people" in out and "/api/person/" in out


def test_api_page_refuses_twice_and_missing_lines():
    with pytest.raises(ValueError):
        to_api_page(to_api_page(PAGE))
    with pytest.raises(ValueError):
        to_api_page(PAGE.replace("var STANCES={};\n", ""))


def test_api_page_on_real_template():
    html = (ROOT / "site" / "template.html").read_text(encoding="utf-8")
    out = to_api_page(html)
    assert len(out) < len(html) / 4
    assert "<title>PolitiViews</title>" in out


def _call(path, method="GET"):
    r = handler.handler({"rawPath": path, "requestContext": {"http": {"method": method}}})
    return r["statusCode"], r["headers"]["cache-control"], (json.loads(r["body"]) if r["body"] else None)


@pytest.fixture
def fake_build(monkeypatch):
    built = {"C": [{"id": "a"}], "DATA": {"a": {"topics": {}}}, "STANCES": {"x": []}, "GLOSS": [["VA", "v"]],
             "built": "2026-01-01T00:00:00+00:00"}
    monkeypatch.setattr(handler, "_build", lambda: built)
    return built


def test_routes(fake_build):
    code, cache, body = _call("/api/people")
    assert code == 200 and "s-maxage" in cache
    assert body == {"people": [{"id": "a"}], "stances": {"x": []}, "glossary": [["VA", "v"]],
                    "built": "2026-01-01T00:00:00+00:00"}
    code, cache, body = _call("/api/person/a")
    assert code == 200 and body == {"topics": {}} and "s-maxage" in cache
    code, cache, _ = _call("/api/person/zzz")
    assert code == 404 and cache == "no-store"
    assert _call("/api/nothing")[0] == 404
    assert _call("/api/people", "POST")[0] == 405
    code, cache, body = _call("/api/health")
    assert code == 200 and cache == "no-store" and body == {"ok": True}
    assert _call("/api/people", "HEAD")[2] is None


def test_database_trouble_is_never_cached(monkeypatch):
    def broken():
        raise RuntimeError("no database")
    monkeypatch.setattr(handler, "_build", broken)
    code, cache, body = _call("/api/people")
    assert code == 503 and cache == "no-store" and "unavailable" in body["error"]


def test_iam_conninfo(monkeypatch):
    class FakeRds:
        def generate_db_auth_token(self, **kw):
            assert kw == {"DBHostname": "db.example", "Port": 5432, "DBUsername": "pv_api", "Region": "us-east-1"}
            return "tok/en+="
    fake = type(sys)("boto3")
    fake.client = lambda name, **kw: FakeRds()
    monkeypatch.setitem(sys.modules, "boto3", fake)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for k, v in {"PV_DB_HOST": "db.example", "PV_DB_PORT": "5432", "PV_DB_USER": "pv_api", "PV_DB_NAME": "politiviews",
                 "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    info = handler._conninfo()
    for part in ("host=db.example", "user=pv_api", "dbname=politiviews", "sslmode=require", "connect_timeout=10"):
        assert part in info
    assert "tok/en+=" in info


def test_job_database_url_from_secret(monkeypatch):
    import run
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DB_SECRET", json.dumps({"username": "pvadmin", "password": "p@ss:w/rd#1", "host": "h",
                                                "port": 5432, "dbname": "politiviews"}))
    assert run.database_url() == ("postgresql://pvadmin:p%40ss%3Aw%2Frd%231@h:5432/politiviews"
                                  "?sslmode=require&connect_timeout=60")


def test_job_refuses_unknown(monkeypatch):
    import run
    monkeypatch.setenv("DATABASE_URL", "postgresql://x")
    monkeypatch.setattr(sys, "argv", ["run.py", "nope"])
    with pytest.raises(SystemExit):
        run.main()


def test_quote_cleanup_matches_the_old_page():
    from politiviews.export_site import clean_quote, not_a_quote
    from politiviews.import_extras import grams, similar
    assert clean_quote("Mr. SMITH. We will act. (Applause.) Now.") == "We will act. Now."
    assert not_a_quote("Text of a Letter to the Speaker") and not_a_quote("Fact sheet: Tariffs")
    assert not not_a_quote("We will act.")
    a = grams("We are going to fix our roads, our bridges and our airports this year.")
    b = grams("We are going to fix our roads, our bridges and our airports, believe me.")
    assert similar(a, b) and not similar(a, grams("Taxes should be lower for working families."))
