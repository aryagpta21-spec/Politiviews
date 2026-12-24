"""Turn a built PolitiViews page (data inside it) into a page that loads its data from the read API.

  python -m politiviews.api_page site/index.html public/index.html

The four data lines (var C=, var DATA=, var STANCES=, var GLOSS_AUTO=) are removed. The app script and every
inline script after it are kept but not run at load time. A small loader fetches /api/people and each
/api/person/{id}, sets the same globals the page used to carry, then runs those scripts in their original order.
DATA is set before STANCES, because the add-on files merge extra quotes when DATA is set and resolve position
groups when STANCES is set. If the API can't be reached, the page says so and offers a retry.

The Claude-hosted copy keeps the data inside the page: artifacts can't call outside addresses.
"""
import json
import re
import sys

DATA_LINES = ("var C=", "var DATA=", "var STANCES=", "var GLOSS_AUTO=")
MARK = "pv-deferred"

LOADER = """<script id="pv-loader">
(function(){
 var done=false;
 function get(u){return fetch(u,{credentials:'same-origin'}).then(function(r){if(!r.ok)throw new Error(u+' answered '+r.status);return r.json()})}
 function run(){if(done)return;done=true;
  [].forEach.call(document.querySelectorAll('script[type="text/x-pv-deferred"]'),function(s){
   var n=document.createElement('script');n.text=s.textContent;s.parentNode.replaceChild(n,s)})}
 function fail(err){
  if(window.console)console.error('PolitiViews: could not load the record',err);
  var b=document.getElementById('pv-loadfail');
  if(!b){b=document.createElement('div');b.id='pv-loadfail';b.setAttribute('role','alert');
   b.style.cssText='position:sticky;top:0;z-index:50;margin:0;padding:12px 16px;background:#FFF4E5;color:#5C3B00;border-bottom:1px solid #F0C98A;font:500 15px/1.4 system-ui,sans-serif;text-align:center';
   document.body.insertBefore(b,document.body.firstChild)}
  b.innerHTML='The record didn\\u2019t load. Check your connection, then <button type="button" style="font:inherit;font-weight:600;text-decoration:underline;background:none;border:0;color:inherit;cursor:pointer;padding:0">try again</button>.';
  b.querySelector('button').onclick=function(){b.textContent='Loading\\u2026';load()}}
 function load(){
  get('/api/people').then(function(idx){
   return Promise.all(idx.people.map(function(p){return get('/api/person/'+encodeURIComponent(p.id)).then(function(d){return [p.id,d]})}))
    .then(function(rows){var D={};rows.forEach(function(r){D[r[0]]=r[1]});
     window.C=idx.people;window.GLOSS_AUTO=idx.glossary||[];
     window.DATA=D;window.STANCES=idx.stances||{};
     var b=document.getElementById('pv-loadfail');if(b)b.parentNode.removeChild(b);
     run()})
  }).catch(fail)}
 load();
})();
</script>
"""


def to_api_page(html: str) -> str:
    if MARK in html:
        raise ValueError("This page already loads its data from the API.")
    lines = html.split("\n")
    found = {p: 0 for p in DATA_LINES}
    for i, line in enumerate(lines):
        for p in DATA_LINES:
            if line.startswith(p):
                found[p] += 1
                lines[i] = f"/* {p[4:-1]}: loaded from /api */"
    missing = [p for p, n in found.items() if n != 1]
    if missing:
        raise ValueError(f"Expected each data line exactly once; problem with: {', '.join(missing)}")
    html = "\n".join(lines)

    # The app is the inline script that held the data. It and every inline script after it run after the data arrives.
    app = html.find("/* DATA: loaded from /api */")
    start = html.rfind("<script>", 0, app)
    if start < 0:
        raise ValueError("Couldn't find the app script.")
    head, tail = html[:start], html[start:]
    tail, n = re.subn(r"<script>", '<script type="text/x-pv-deferred">', tail)
    if n < 1:
        raise ValueError("No inline scripts to defer.")
    body_end = tail.rfind("</body>")
    if body_end < 0:
        tail = tail + LOADER
    else:
        tail = tail[:body_end] + LOADER + tail[body_end:]
    return head + f"<!-- {MARK}: data loads from /api -->\n" + tail


EDIT_MARK = "pv-edit-config"
EDIT_KEYS = ("region", "identityPoolId", "guestRoleArn", "userPoolId", "clientId", "flagUrl", "editorUrl")
EDIT_OPTIONAL = ("adminUrl",)


def add_edit(html: str, cfg: dict) -> str:
    """Turn on flags and editor tools: put the settings and pv-aws.js in the page's <head>.
    The settings are IDs and addresses only, no secrets (see infra/politiviews_infra/editing.py)."""
    if EDIT_MARK in html:
        raise ValueError("This page already has the editing settings.")
    missing = [k for k in EDIT_KEYS if not str(cfg.get(k, "")).strip()]
    if missing:
        raise ValueError("Editing settings missing: " + ", ".join(missing))
    data = json.dumps({k: cfg[k] for k in EDIT_KEYS + EDIT_OPTIONAL if cfg.get(k)}, separators=(",", ":")).replace("</", "<\\/")
    tag = f'<script id="{EDIT_MARK}">window.PV_EDIT={data};</script>\n<script src="/pv-aws.js"></script>\n'
    i = html.find("</head>")
    if i < 0:
        raise ValueError("The page has no </head>.")
    return html[:i] + tag + html[i:]


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--edit":
        cfg, page = json.load(open(sys.argv[2], encoding="utf-8")), sys.argv[3]
        html = open(page, encoding="utf-8").read()
        open(page, "w", encoding="utf-8").write(add_edit(html, cfg))
        print(f"{page}: flags and editor tools turned on")
        return
    if len(sys.argv) != 3:
        raise SystemExit("usage: python -m politiviews.api_page IN.html OUT.html | --edit CONFIG.json PAGE.html")
    src, dst = sys.argv[1], sys.argv[2]
    html = open(src, encoding="utf-8").read()
    out = to_api_page(html)
    open(dst, "w", encoding="utf-8").write(out)
    print(f"{src} ({len(html):,} bytes) -> {dst} ({len(out):,} bytes)")


if __name__ == "__main__":
    main()
