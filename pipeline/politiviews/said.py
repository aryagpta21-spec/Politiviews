"""Collect Said quotes for everyone, every topic, in one command.

    python -m politiviews.said                       # all active people, uses the database
    python -m politiviews.said --people r,d --no-ai  # some people, rules only

Steps (each one is cached, so reruns only do new work):
  1. list   - find documents where the person speaks, from the sources set for them in SAID_SOURCES:
              presidential documents (GovInfo), the American Presidency Project, the Congressional Record,
              their office's press releases and transcripts (press), and their own social media posts
              on Truth Social and Bluesky (social.py), the State Department's transcripts of the Secretary
              (transcripts.state_gov), and Sunday-show transcripts for everyone (transcripts.sunday_shows).
  2. fetch  - download only documents not seen before (saved in data/said_cache/).
  3. mine   - quote_miner pulls short passages spoken by the person, sorts them by topic and ranks them.
              Every quote is an exact excerpt of its source.
  4. review - optional AI check (Claude Haiku, needs ANTHROPIC_API_KEY, stays within PV_MONTHLY_BUDGET):
              for each person and topic it reads the top candidates and keeps only the person's own
              stated positions on that topic, dropping jokes, descriptions of opponents and off-topic lines.
              Without a key, the rule-based ranking is used as is.
  5. save   - store as entries (side 'said') in the database.

To add a person: add one line to SAID_SOURCES with their sources. Nothing else changes.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import os
import re
import string
import time
import urllib.request
from pathlib import Path

from . import quote_miner as M
from . import press as P
from . import quote_sources as S
from . import social as SM
from . import transcripts as T

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data" / "said_cache"
UA = {"User-Agent": "PolitiViews research bot (student civic project)"}
API = "https://api.anthropic.com/v1/messages"       # always the real endpoint, never a proxy variable
MODEL = "claude-haiku-5-5"

# Who to collect, and where. Dates are ISO; "end": None means still in office.
SAID_SOURCES = {
    "r": {"name": "Trump", "dcpd": [("2017-01-20", "2021-01-20"), ("2025-01-20", None)],
          "app": None, "truth": ("107780257626128497", "realDonaldTrump"),
          "roles": [("2017-01-20", "2021-01-20", "As President, Trump"),
                    ("2021-01-20", "2025-01-20", "As a former President and candidate, Trump"),
                    ("2025-01-20", None, "As President, Trump")]},
    "d": {"name": "Harris", "app": ("kamala-harris", ["THE VICE PRESIDENT", "VICE PRESIDENT HARRIS", "SENATOR HARRIS",
          "HARRIS", "THE VICE PRESIDENT-ELECT", "VICE PRESIDENT-ELECT HARRIS", "KAMALA HARRIS", "MS. HARRIS"]),
          "crec": "H001075", "crec_years": (2017, 2020),
          "roles": [("2017-01-03", "2020-11-07", "As a senator, Harris"), ("2020-11-07", "2021-01-20", "As Vice President-elect, Harris"),
                    ("2021-01-20", "2024-07-21", "As Vice President, Harris"),
                    ("2024-07-21", "2025-01-20", "As Vice President and the Democratic presidential nominee, Harris"),
                    ("2025-01-20", None, "As former Vice President, Harris")]},
    "vance": {"name": "Vance", "app": ("jd-vance", ["THE VICE PRESIDENT", "VICE PRESIDENT VANCE", "SENATOR VANCE", "VANCE",
              "JD VANCE", "J.D. VANCE"]), "crec": "V000137", "crec_years": (2023, 2024),
              "roles": [("2023-01-03", "2025-01-10", "As a senator, Vance"), ("2025-01-20", None, "As Vice President, Vance")]},
    "schumer": {"name": "Schumer", "crec": "S000148",
                "press": [("senate_rs", "https://www.schumer.senate.gov", ["Schumer", "Chuck Schumer", "Leader Schumer"],
                           "Office of Sen. Chuck Schumer (schumer.senate.gov)", "his office", {"section": "/newsroom/press-releases"})],
                "roles": [("1999-01-03", None, "As a senator, Schumer")]},
    "t000250": {"name": "Thune", "crec": "T000250",
                "press": [("wordpress", "https://www.thune.senate.gov", ["Thune", "John Thune", "Leader Thune"],
                           "Office of Sen. John Thune (thune.senate.gov)", "his office", {"types": ("press_releases", "op_eds")})],
                "roles": [("2005-01-03", None, "As a senator, Thune")]},
    "mjohnson": {"name": "Johnson", "crec": "J000299",
                 "press": [("wordpress", "https://www.speaker.gov", ["Speaker Johnson", "Johnson", "Speaker Mike Johnson"],
                            "Office of the Speaker (speaker.gov)", "the Speaker's office")],
                 "roles": [("2017-01-03", "2023-10-25", "As a House member, Johnson"), ("2023-10-25", None, "As Speaker, Johnson")]},
    "jeffries": {"name": "Jeffries", "crec": "J000294",
                 "press": [("wordpress", "https://jeffries.house.gov", ["Jeffries", "Leader Jeffries", "Hakeem Jeffries"],
                            "Office of Rep. Hakeem Jeffries (jeffries.house.gov)", "his office"),
                           ("house_evo", "https://democraticleader.house.gov", ["Jeffries", "Leader Jeffries", "Hakeem Jeffries"],
                            "Office of the Democratic Leader (democraticleader.house.gov)", "his office")],
                 "roles": [("2013-01-03", "2023-01-03", "As a House member, Jeffries"), ("2023-01-03", None, "As House Democratic Leader, Jeffries")]},
    "aoc": {"name": "Ocasio-Cortez", "crec": "O000172",
            "press": [("house_evo", "https://ocasio-cortez.house.gov", ["Ocasio-Cortez", "AOC"],
                       "Office of Rep. Alexandria Ocasio-Cortez (ocasio-cortez.house.gov)", "her office")],
            "bluesky": ["aoc.bsky.social"],
            "roles": [("2019-01-03", None, "As a House member, Ocasio-Cortez")]},
    "rubio": {"name": "Rubio", "crec": "R000595", "crec_years": (2021, 2024), "state": True,
              "roles": [("2011-01-05", "2025-01-20", "As a senator, Rubio"), ("2025-01-21", None, "As Secretary of State, Rubio")]},
    "booker": {"name": "Booker", "crec": "B001288",
               "press": [("senate_rs", "https://www.booker.senate.gov", ["Booker", "Cory Booker", "Senator Booker"],
                          "Office of Sen. Cory Booker (booker.senate.gov)", "his office", {"section": "/news/press"})],
               "roles": [("2013-10-31", None, "As a senator, Booker")]},
}
# Full names as TV transcripts write them in speaker labels (transcripts.py): every person, no setup needed.
TV_NAMES = {"r": ["Donald Trump"], "d": ["Kamala Harris"], "vance": ["JD Vance", "J.D. Vance"], "schumer": ["Chuck Schumer"],
            "t000250": ["John Thune"], "mjohnson": ["Mike Johnson"], "jeffries": ["Hakeem Jeffries"],
            "aoc": ["Alexandria Ocasio-Cortez"], "rubio": ["Marco Rubio"], "booker": ["Cory Booker"]}
SOCIAL_FROM = os.environ.get("PV_SOCIAL_FROM", str(dt.date.today().year - 2) + "-01-01")   # oldest social media post to collect
PRESS_TRANSCRIPT = re.compile(r"press conference|remarks|joins|interview|transcript|floor|town hall|briefing|stakeout|op-ed|speech|address", re.I)
CREC_FROM = os.environ.get("PV_CREC_FROM", str(dt.date.today().year - 1))   # first year of the Record to index for current members
BAD_TITLE = re.compile(r"Press Secretary|Fact Sheet|Background|Readout|Advisory|Joint Statement|Statement by the White House", re.I)
BAD_QUOTE = re.compile(r"(Speaker Johnson|Leader Jeffries|Congresswoman Ocasio|said Rep\.|\([RD]-[A-Z]{2}|\b[A-Z]{2}-\d{2}\)|^He has |^She has |The Vice President's|Vice President \w+ will|The President will|The President's|\b(?:She|He) said:|^[\"“])")


# ---------------------------------------------------------------- downloading
def get(url, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def cached(url):
    f = CACHE / "docs" / (hashlib.md5(url.encode()).hexdigest() + ".html")
    if f.exists() and f.stat().st_size > 200:
        return f.read_text(encoding="utf-8")
    txt = get(url)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(txt, encoding="utf-8")
    return txt


def fetch_all(urls, workers=8):
    out = {}
    with cf.ThreadPoolExecutor(workers) as ex:
        for u, t in zip(urls, ex.map(lambda u: _safe(cached, u), urls)):
            if t:
                out[u] = t
    return out


def _fetch(url):
    """A page that doesn't change once published, from the download cache; None if it can't be had."""
    return _safe(cached, url)


_SHOWS = {}


def sunday_shows(since, log=print):
    """Sunday-show transcripts, downloaded once per run and shared by everyone."""
    if since not in _SHOWS:
        _SHOWS[since] = _safe(T.sunday_shows, since, _fetch, get, log) or []
    return _SHOWS[since]


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def years(spans):
    now = dt.date.today().year
    ys = set()
    for a, b in spans:
        for y in range(int(a[:4]), int((b or str(now))[:4]) + 1):
            ys.add(y)
    return sorted(ys)


# ---------------------------------------------------------------- listing
def list_dcpd(spans):
    ids = set()
    for y in years(spans):
        ids |= set(re.findall(r"details/(DCPD-\d+)", _safe(get, f"https://www.govinfo.gov/sitemap/DCPD_{y}_sitemap.xml") or ""))
    return [f"https://www.govinfo.gov/content/pkg/{i}/html/{i}.htm" for i in sorted(ids)]


def list_app(slug):
    urls, page = [], 0
    while True:
        h = _safe(get, f"https://www.presidency.ucsb.edu/people/other/{slug}?page={page}") or ""
        found = [(u, html.unescape(re.sub("<[^>]+>", "", t)).strip())
                 for u, t in re.findall(r'<a href="(/documents/[^"]+)"[^>]*>(.*?)</a>', h)]
        found = [x for x in found if "guidebook" not in x[0] and "category-attributes" not in x[0]]
        if not found:
            break
        urls += ["https://www.presidency.ucsb.edu" + u for u, t in found
                 if re.match(r"(Remarks|Statement|Address|Interview|Op-?Ed|Video Remarks|Keynote|Opening)", t)
                 and not BAD_TITLE.search(t)]
        page += 1
    return list(dict.fromkeys(urls))


def crec_windows(people):
    """Years of the Congressional Record each person needs: their own crec_years, or PV_CREC_FROM to today."""
    out = set()
    for pid in people:
        cfg = SAID_SOURCES[pid]
        if cfg.get("crec"):
            a, b = cfg.get("crec_years") or (int(CREC_FROM[:4]), dt.date.today().year)
            out |= set(range(a, b + 1))
    return out


def crec_index(years_needed=None):
    """{bioguide: [granule urls]} for every Congressional Record day in the years needed; days are cached."""
    idx_file = CACHE / "crec_index.json"
    idx = json.loads(idx_file.read_text()) if idx_file.exists() else {"days": {}}
    days = []
    for y in sorted(years_needed or range(int(CREC_FROM[:4]), dt.date.today().year + 1)):
        days += sorted(set(re.findall(r"CREC-\d{4}-\d\d-\d\d", _safe(get, f"https://www.govinfo.gov/sitemap/CREC_{y}_sitemap.xml") or "")))
    todo = [d for d in days if d not in idx["days"]]

    def one(pkg):
        x = _safe(get, f"https://www.govinfo.gov/metadata/pkg/{pkg}/mods.xml")
        if not x:
            return pkg, None
        out = {}
        for g in x.split('<relatedItem type="constituent"')[1:]:
            acc = re.search(r"<accessId>([^<]+)</accessId>", g)
            cls = re.search(r"<granuleClass>([^<]+)</granuleClass>", g)
            if not acc or not cls or cls.group(1) not in ("SENATE", "HOUSE", "EXTENSIONS"):
                continue
            title = re.search(r"<title>([^<]*)</title>", g)
            for m in re.finditer(r'<congMember[^>]*bioGuideId="([A-Z]\d+)"[^>]*role="SPEAKING"[^>]*>.*?<name type="parsed">([^<]+)</name>', g, re.S):
                out.setdefault(m.group(1), []).append([acc.group(1), html.unescape(title.group(1) if title else ""), m.group(2)])
        return pkg, out

    with cf.ThreadPoolExecutor(6) as ex:
        for pkg, out in ex.map(one, todo):
            if out is not None:
                idx["days"][pkg] = out
    idx_file.parent.mkdir(parents=True, exist_ok=True)
    idx_file.write_text(json.dumps(idx))
    return idx


# ---------------------------------------------------------------- parsing into documents
def role_for(cfg, d):
    for a, b, r in cfg["roles"]:
        if d >= dt.date.fromisoformat(a) and (b is None or d < dt.date.fromisoformat(b)):
            return r
    return None


def doc(cfg, url, title, d, paras, src):
    r = role_for(cfg, d)
    if not r or not paras or BAD_TITLE.search(title or ""):
        return None
    ds = d.strftime("%B %-d, %Y")
    return {"url": url, "title": title, "date": d, "ds": ds, "where": title, "src": src,
            "ctx": S.ctx_line(r, title, ds), "paras": paras}


SKIP_DCPD = ("executive order", "proclamation", "memorandum", "notice", "letter", "message to the", "nomination",
             "digest", "acts approved", "checklist", "appendix")


def crec_paras(raw, label):
    """Paragraphs spoken by one member in a Congressional Record article."""
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    text = re.sub(r"\[\[Page [^\]]+\]\]", "", text)
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n|\n {2,}(?=[A-Z])", text)]
    me, out = label.upper(), []
    cur = None
    for p in paras:
        m = re.match(r"^((?:Mr|Ms|Mrs|Miss)\. [A-Z][A-Za-z' -]+?(?: of [A-Z][a-z]+(?: [A-Z][a-z]+)?)?)\. ", p)
        if m:
            cur = m.group(1).upper()
            p = p[m.end():]
        elif re.match(r"^The (PRESIDING OFFICER|SPEAKER|CHAIR|ACTING PRESIDENT)", p):
            cur = None
        if cur and (cur == me or cur.split(" OF ")[0] == me.split(" OF ")[0]) and len(p) > 40:
            out.append(p)
    return out


GENERIC = re.compile(r"^(legislative session|executive session|morning business|business before the senate|\d+(st|nd|rd|th) congress|"
                     r"adjournment|recess|reservation of leader time|.*\(executive calendar\)|.*\(executive session\))$", re.I)


def crec_title(title, acc, d):
    chamber = "Senate" if "-PgS" in acc else "House"
    t = re.sub(r"\s+", " ", title or "").strip()
    base = f"Congressional Record, {chamber}, {d.strftime('%B %-d, %Y')}"
    return base if not t or GENERIC.match(t) else f"{base}: {string.capwords(t.lower())}"


def collect_docs(pid, cfg, log=print):
    docs = []
    if cfg.get("dcpd"):
        urls = list_dcpd(cfg["dcpd"])
        log(f"  {cfg['name']}: {len(urls)} presidential documents listed")
        for u, raw in fetch_all(urls).items():
            r = S.dcpd_parse(raw)
            if r and not r["title"].lower().startswith(SKIP_DCPD):
                pkg = u.split("/pkg/")[1].split("/")[0]
                x = doc(cfg, f"https://www.govinfo.gov/app/details/{pkg}", r["title"], r["date"], r["paras"],
                        "Compilation of Presidential Documents (GovInfo)")
                if x:
                    docs.append(x)
    if cfg.get("app"):
        slug, labels = cfg["app"]
        urls = list_app(slug)
        log(f"  {cfg['name']}: {len(urls)} American Presidency Project documents listed")
        for u, raw in fetch_all(urls).items():
            r = S.app_parse(raw, set(labels))
            if r and r["date"]:
                x = doc(cfg, u, r["title"], r["date"], r["paras"], "The American Presidency Project (UC Santa Barbara)")
                if x:
                    docs.append(x)
    if cfg.get("crec"):
        idx = crec_index(crec_windows([pid]))
        arts = []
        for pkg, members in idx["days"].items():
            for acc, title, label in members.get(cfg["crec"], []):
                arts.append((pkg, acc, title, label))
        log(f"  {cfg['name']}: {len(arts)} Congressional Record articles")
        urls = [f"https://www.govinfo.gov/content/pkg/{p}/html/{a}.htm" for p, a, _, _ in arts]
        got = fetch_all(urls)
        for (pkg, acc, title, label), u in zip(arts, urls):
            if u in got:
                d = dt.date.fromisoformat(pkg[5:15])
                x = doc(cfg, f"https://www.govinfo.gov/app/details/{pkg}/{acc}", crec_title(title, acc, d),
                        d, crec_paras(got[u], label), "Congressional Record (GovInfo)")
                if x:
                    x["ctx"] = f"{role_for(cfg, d)} said this on the {'Senate' if '-PgS' in acc else 'House'} floor on {x['ds']}."
                    docs.append(x)
    for kind, base, aliases, publisher, office, *opts in cfg.get("press", []):
        opts = opts[0] if opts else {}
        try:
            if kind == "wordpress":
                raw = P.wordpress(base, aliases, types=opts.get("types", ("posts",)), log=log)
            elif kind == "senate_rs":
                raw = P.senate_rs(base, aliases, section=opts.get("section", "/news/press"), after=SOCIAL_FROM,
                                  fetch=cached, log=log)
            else:
                raw = P.house_evo(base, aliases, log=log)
        except Exception as e:
            log(f"  {cfg['name']}: {base} failed ({e!r})"); raw = []
        log(f"  {cfg['name']}: {len(raw)} posts with their own words from {base}")
        for r in raw:
            try:
                d = dt.date.fromisoformat((r.get("date") or "")[:10])
            except ValueError:
                continue
            x = doc(cfg, r["url"], r["title"], d, r["paras"], publisher)
            if x and not PRESS_TRANSCRIPT.search(r["title"]):
                x["ctx"] = f"{role_for(cfg, d)} said this in a statement released by {office} on {x['ds']}."
            if x:
                docs.append(x)
    since = dt.date.fromisoformat(SOCIAL_FROM)
    if cfg.get("state"):
        names = TV_NAMES.get(pid, [cfg["name"]])
        got = _safe(T.state_gov, since, names, cfg["name"], _fetch, get, log) or []
        log(f"  {cfg['name']}: {len(got)} State Department transcripts and statements with their own words")
        for r in got:
            x = doc(cfg, r["url"], r["title"], r["date"], r["paras"], "U.S. Department of State (state.gov)")
            if x:
                docs.append(x)
    if pid in TV_NAMES:
        n = 0
        for t in sunday_shows(since, log):
            words = T.own_turns(t["paras"], TV_NAMES[pid])
            x = doc(cfg, t["url"], t["title"], t["date"], words, t["src"]) if words else None
            if x:
                x["ctx"] = f"{role_for(cfg, t['date'])} said this on {t['show']} on {x['ds']}."
                docs.append(x); n += 1
        log(f"  {cfg['name']}: guest in {n} Sunday-show transcripts")
    who = lambda d: role_for(cfg, d)
    if cfg.get("truth"):
        acct, handle = cfg["truth"]
        posts = _safe(SM.truth_posts, acct, handle, SOCIAL_FROM, CACHE / "social", log) or []
        docs += SM.to_docs(posts, "Truth Social", "@" + handle, who, cfg["name"])
    for handle in cfg.get("bluesky", []):
        posts = _safe(SM.bsky_posts, handle, SOCIAL_FROM, CACHE / "social", log) or []
        docs += SM.to_docs(posts, "Bluesky", "@" + handle, who, cfg["name"])
    return docs


# ---------------------------------------------------------------- AI review (optional)
REVIEW = """You help a nonpartisan student website show what a politician has said on a topic.
Below are numbered quotes by {name}, each an exact excerpt from an official transcript, statement or their own social media post, that a keyword search
linked to the topic "{topic}". Choose up to {n} that best show {name}'s OWN position or record on this topic.
Reject a quote if it: is mainly about a different topic; describes or mocks an opponent's views rather than stating
their own; is a joke, greeting, thanks or tribute; is unclear without more context; or repeats another chosen quote.
Prefer specific, substantive statements, and a spread of dates. Do not judge whether the position is right.
Reply with only a JSON list of the chosen numbers, best first, e.g. [3, 0, 7]. Reply [] if none qualify.

{items}"""


def ask(key, prompt):
    body = json.dumps({"model": MODEL, "max_tokens": 200, "thinking": {"type": "disabled"},
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(API, data=body, headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                                          "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    text = "".join(b.get("text", "") for b in data.get("content", []))
    u = data.get("usage", {})
    usd = u.get("input_tokens", 0) / 1e6 * 1.0 + u.get("output_tokens", 0) / 1e6 * 5.0
    return text, usd


def review(name, topic, cands, n, key):
    items = "\n".join(f"[{i}] ({c['d']['ds']}) {c['q']}" for i, c in enumerate(cands))
    text, usd = ask(key, REVIEW.format(name=name, topic=topic, n=n, items=items))
    m = re.search(r"\[[\d,\s]*\]", text)
    picks = [i for i in json.loads(m.group(0)) if 0 <= i < len(cands)] if m else None
    return picks, usd


# ---------------------------------------------------------------- main
TOPIC_LABEL = {"economy": "the economy and cost of living", "immigration": "immigration", "asylum": "asylum and refugees",
               "health": "health care", "democracy": "democracy, elections and courts", "israel": "Israel and Palestine",
               "abortion": "abortion", "foreign": "foreign policy and defense", "education": "education",
               "energy": "energy and climate", "crime": "crime and policing", "drugs": "drugs and marijuana",
               "guns": "gun policy", "trade": "trade and tariffs", "spending": "government spending and shutdowns",
               "housing": "housing", "social": "Social Security and retirement", "family": "families and child care",
               "veterans": "veterans", "infrastructure": "infrastructure and transportation", "agriculture": "agriculture",
               "tech": "technology and AI", "speech": "free speech and media", "civil": "civil rights and race",
               "lgbtq": "LGBTQ policy"}


def run(people, per_topic=10, use_ai=True, budget_left=0.0, existing=None, log=print):
    key = os.environ.get("ANTHROPIC_API_KEY") if use_ai else None
    spent, result = 0.0, {}
    for pid in people:
        cfg = SAID_SOURCES[pid]
        log(f"{cfg['name']}:")
        docs = collect_docs(pid, cfg, log)
        log(f"  {len(docs)} documents with their own words")
        pool = M.mine(docs, per_topic=per_topic * 3 if key else per_topic + 6,
                      existing=(existing or {}).get(pid, []))
        result[pid] = {}
        for topic, cands in pool.items():
            cands = [c for c in cands if not BAD_QUOTE.search(c["q"])]
            chosen, how = cands[:per_topic], "rules"
            if key and cands and spent < budget_left:
                try:
                    picks, usd = review(cfg["name"], TOPIC_LABEL.get(topic, topic), cands[:30], per_topic, key)
                    spent += usd
                    if picks is not None:
                        chosen, how = [cands[i] for i in picks][:per_topic], "ai"
                except Exception as e:
                    log(f"  review failed for {topic}: {e!r}; using rules")
            result[pid][topic] = [{"tags": [], "ctx": c["d"]["ctx"], "text": c["q"], "date": c["d"]["ds"],
                                   "url": c["d"]["url"], "where": c["d"]["where"], "src": c["d"]["src"],
                                   "link": "Read the full source", "picked": how} for c in chosen]
        log(f"  {sum(len(v) for v in result[pid].values())} quotes kept")
    return result, spent


def save_db(con, result):
    from . import store
    n = 0
    with con.cursor() as cur:
        for pid, topics in result.items():
            for topic, items in topics.items():
                for x in items:
                    sid = store.upsert_source(cur, x["url"], "transcript", x["where"], x["src"], store.parse_date(x["date"]))
                    store.link(cur, sid, pid, "speaker")
                    r = store.upsert_entry(cur, pid, topic, "said", x, sid)
                    n += bool(r["inserted"])
    con.commit()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--people", default=",".join(SAID_SOURCES))
    ap.add_argument("--per-topic", type=int, default=10)
    ap.add_argument("--no-ai", action="store_true")
    a = ap.parse_args()
    people = [p for p in a.people.split(",") if p in SAID_SOURCES]
    from . import settings, store
    con = store.connect()
    budget = settings.apply(con)["monthly_budget_usd"]       # Admin page > Settings
    left = budget - store.spent_this_month(con)
    result, spent = run(people, a.per_topic, not a.no_ai, left)
    if spent:
        store.log_spend(con, "said_review", MODEL, spent)
    print({"new_said_entries": save_db(con, result), "ai_usd": round(spent, 2)})


if __name__ == "__main__":
    main()
