"""Preview the API version of the site locally: serves a folder of site files plus /api/* from handler.py.

  (cd pipeline && python -m politiviews.api_page ../site/template.html /tmp/site/index.html)
  cp site/*.js site/*.jpg /tmp/site/
  DATABASE_URL=postgresql://... python infra/api/local_server.py 8000 /tmp/site
  then open http://127.0.0.1:8000/

Set PV_FAIL_API=1 to see what visitors get when the API is down.
"""
import http.server
import os
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "pipeline"))
import handler  # noqa: E402

PORT, ROOT = int(sys.argv[1]), sys.argv[2]
FAIL = os.environ.get("PV_FAIL_API") == "1"


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=ROOT, **k)

    def log_message(self, *a):
        pass

    def _api(self, method):
        path = urllib.parse.urlparse(self.path).path
        if FAIL:
            self.send_response(503)
            self.end_headers()
            return
        r = handler.handler({"rawPath": path, "requestContext": {"http": {"method": method}}})
        body = r["body"].encode()
        self.send_response(r["statusCode"])
        for k, v in r["headers"].items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path.startswith("/api/"):
            return self._api("GET")
        return super().do_GET()

    def do_POST(self):
        return self._api("POST")


http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
