"""The page-to-API conversion and the read API's routing (no database needed)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "api"))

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
