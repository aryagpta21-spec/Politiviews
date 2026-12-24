"""Download-only-when-changed and reprocess-only-what-changed (no network or database needed)."""
import io
import json
import sys
import types
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "jobs"))

from politiviews import actions as A  # noqa: E402
from politiviews import bulkcache  # noqa: E402

BILL = """<?xml version="1.0"?><billStatus><bill><number>{n}</number><title>{title}</title>
<type>SJRES</type><congress>119</congress></bill></billStatus>"""


def make_zip(path, bills):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, title in bills.items():
            z.writestr(f"BILLSTATUS-119sjres{n}.xml", BILL.format(n=n, title=title))


class FakeCon:
    """Just enough of a psycopg connection (dict rows) for bulkcache.plan and mark."""
    def __init__(self):
        self.rows = {}

    def cursor(self):
        con = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, args=None):
                self.out = []
                if sql.startswith("select file"):
                    self.out = [dict(file=k, members=v["members"], rules=v["rules"]) for k, v in con.rows.items()]
                elif sql.lstrip().startswith("insert into bulk_processed"):
                    name, members, rules = args
                    con.rows[name] = {"members": json.loads(members), "rules": rules}

            def fetchall(self):
                return self.out
        return Cur()

    def commit(self):
        pass


def test_plan_scans_only_changed_bills(tmp_path):
    z = tmp_path / "BILLSTATUS-119-sjres.zip"
    make_zip(z, {1: "A", 2: "B", 3: "C"})
    con = FakeCon()
    only, cur, note = bulkcache.plan(con, tmp_path, "r1")
    assert only == {z.name: {"BILLSTATUS-119sjres1.xml", "BILLSTATUS-119sjres2.xml", "BILLSTATUS-119sjres3.xml"}}
    assert "in full" in note
    bulkcache.mark(con, cur, "r1")

    only, cur, note = bulkcache.plan(con, tmp_path, "r1")
    assert only == {} and "skipped" in note                       # nothing changed

    make_zip(z, {1: "A", 2: "B changed", 3: "C", 4: "D"})          # one changed, one new
    only, cur, note = bulkcache.plan(con, tmp_path, "r1")
    assert only == {z.name: {"BILLSTATUS-119sjres2.xml", "BILLSTATUS-119sjres4.xml"}}
    assert "2 changed or new bills" in note

    only, _, note = bulkcache.plan(con, tmp_path, "r2")            # people or matching rules changed
    assert len(only[z.name]) == 4 and "in full" in note
    assert bulkcache.plan(con, tmp_path, "r1", full=True)[0] is None


def test_rules_change_with_people():
    assert bulkcache.rules_id({"a": {"name": "A"}}) != bulkcache.rules_id({"a": {"name": "A"}, "b": {"name": "B"}})
    assert bulkcache.rules_id({"a": 1}) == bulkcache.rules_id({"a": 1})


class Resp:
    def __init__(self, code, body=b"", headers=None):
        self.status_code, self.content, self.headers = code, body, headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_download_is_conditional(tmp_path):
    buf = io.BytesIO()
    make_zip(buf, {1: "A"})
    sent = []

    class Session:
        def get(self, url, headers=None, timeout=None):
            sent.append(dict(headers or {}))
            if headers and headers.get("If-None-Match") == '"v1"':
                return Resp(304)
            return Resp(200, buf.getvalue(), {"ETag": '"v1"', "Last-Modified": "Wed, 23 Dec 2026 21:06:27 GMT"})

    got = bulkcache.download(tmp_path, Session(), congresses=(119,), types=("sjres",), log=lambda *a: None)
    assert got["downloaded"] == ["BILLSTATUS-119-sjres.zip"] and sent[0] == {}
    got = bulkcache.download(tmp_path, Session(), congresses=(119,), types=("sjres",), log=lambda *a: None)
    assert got["unchanged"] == ["BILLSTATUS-119-sjres.zip"]
    assert sent[1] == {"If-None-Match": '"v1"', "If-Modified-Since": "Wed, 23 Dec 2026 21:06:27 GMT"}


def test_download_refuses_a_broken_file(tmp_path):
    class Session:
        def get(self, url, headers=None, timeout=None):
            return Resp(200, b"<html>maintenance</html>")
    with pytest.raises(RuntimeError, match="readable zip"):
        bulkcache.download(tmp_path, Session(), congresses=(119,), types=("sjres",), log=lambda *a: None)
    assert not list(tmp_path.glob("*.zip"))


def test_title_index_is_cached_per_file(tmp_path, monkeypatch):
    z = tmp_path / "BILLSTATUS-119-sjres.zip"
    make_zip(z, {1: "First", 2: "Second"})
    assert A.bill_title_index(tmp_path)[(119, "sjres", 2)] == "Second"
    calls = []
    real = A.ET.fromstring
    monkeypatch.setattr(A.ET, "fromstring", lambda d: calls.append(1) or real(d))
    assert A.bill_title_index(tmp_path)[(119, "sjres", 1)] == "First"
    assert calls == []                                             # unchanged: read from titles.json
    make_zip(z, {1: "First", 2: "Second, renamed"})
    assert A.bill_title_index(tmp_path)[(119, "sjres", 2)] == "Second, renamed"


class FakeS3:
    def __init__(self):
        self.objects, self.uploads = {}, []

    def get_paginator(self, name):
        s3 = self

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": k, "Size": len(v)} for k, v in s3.objects.items() if k.startswith(Prefix)]}
        return P()

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def upload_file(self, path, bucket, key):
        self.objects[key] = Path(path).read_bytes()
        self.uploads.append(key)


def test_job_cache_round_trip(tmp_path, monkeypatch):
    import run
    s3 = FakeS3()
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: s3))
    monkeypatch.setattr(run, "BULK", tmp_path / "bulk")
    monkeypatch.setenv("PV_CACHE_BUCKET", "b")
    assert run.cache_get() == {}
    (run.BULK / "a.zip").write_bytes(b"one")
    (run.BULK / "manifest.json").write_text("{}")
    run.cache_put({})
    assert sorted(s3.uploads) == ["billstatus/a.zip", "billstatus/manifest.json"]

    # next run: files come back, and only what changed goes up again
    monkeypatch.setattr(run, "BULK", tmp_path / "bulk2")
    s3.uploads.clear()
    have = run.cache_get()
    assert (run.BULK / "a.zip").read_bytes() == b"one"
    (run.BULK / "manifest.json").write_text('{"changed": 1}')
    run.cache_put(have)
    assert s3.uploads == ["billstatus/manifest.json"]


def test_refresh_fails_when_the_api_is_down(monkeypatch):
    import run
    cf = types.SimpleNamespace(create_invalidation=lambda **k: pytest.fail("cache should be kept"))
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda name: cf))
    monkeypatch.setattr(run, "sites", lambda: {"production": {"distribution-id": "E1", "url": "https://x"}})

    def down(url, timeout=90):
        raise OSError("HTTP Error 503")
    monkeypatch.setattr(run, "get", down)
    with pytest.raises(SystemExit, match="production"):
        run.refresh(clear=False)

    monkeypatch.setattr(run, "get", lambda url, timeout=90: (200, json.dumps({"people": [{"id": "a"}]}).encode()))
    run.refresh(clear=False)                                       # answers fine: no error
