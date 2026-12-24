"""Plain-language "What it does" summaries for actions, written by AI from official text only, cached so each record
is summarized once.

Where the text comes from, in order:
  1. the Congressional Research Service summary of the bill (GovInfo bill status files);
  2. the bill's own text (GovInfo, introduced version), when Congress's researchers haven't summarized it yet;
  3. the executive order, memorandum or proclamation itself (GovInfo copy of the Federal Register).
The AI sees only that text, and every summary is labeled with its basis and marked as not yet reviewed by a person.
The daily job calls ensure_summaries() with the database as its cache, so nothing is summarized twice.
"""
import datetime as dt
import html as H
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import requests

API = "https://api.anthropic.com/v1/messages"     # always the public API, never a proxy from the environment
MODEL = os.environ.get("PV_SUMMARY_MODEL", "claude-haiku-5-5")
PRICE = {"in": 1.0 / 1e6, "out": 5.0 / 1e6}        # rough USD per token, for the budget stop only; check current pricing
CACHE = Path(os.environ.get("PV_SUMMARY_CACHE", "~/.config/politiviews/summaries.jsonl")).expanduser()
MAX_SOURCE = 6000                                   # characters of official text sent per record

PROMPT = """You write one-line explanations for a nonpartisan civic website. Below is official text about a {kind}.

Write what it does in plain language for a general reader:
- One or two sentences, at most 45 words.
- Describe only what the text says it does: who it affects and what changes. No opinions, no predictions, no
  judgments about whether it is good or bad, and no claims about its effects that the text does not state.
- Do not repeat persuasive or loaded wording from the text (for example "invasion", "radical", "common-sense",
  "historic"). Use neutral words instead. If you must mention how the document justifies itself, attribute it and put
  its words in quotation marks (for example: citing what it calls an "invasion").
- Start with a verb, for example "Requires", "Bans", "Creates", "Directs", "Raises". Do not start with "This bill".
- If the text is too thin to explain what it does, reply exactly: NOT ENOUGH INFORMATION

Title: {title}
Official text ({basis}):
\"\"\"{text}\"\"\"

Reply with the explanation only."""

TYPES = {"house-bill": "hr", "senate-bill": "s", "house-joint-resolution": "hjres", "senate-joint-resolution": "sjres"}
LABEL_TYPES = {"h.r.": "hr", "s.": "s", "h.j.res.": "hjres", "s.j.res.": "sjres"}
TEXT_PATH = {"hr": ("hr", "ih"), "s": ("s", "is"), "hjres": ("hjres", "ih"), "sjres": ("sjres", "is")}


def clean(t):
    t = re.sub(r"\[\[Page \d+\]\]", " ", t or "")
    return re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", t))).strip()


# ---------- official text ----------
def crs_index(bulk_dir, want=None):
    """(congress, type, number) -> (title, full CRS summary text) for every bill with a summary.
    want: a set of (congress, type, number) to read only those bills (much faster); None reads all."""
    idx = {}
    names = None if want is None else {f"BILLSTATUS-{c}{t}{n}.xml" for c, t, n in want}
    for zpath in Path(bulk_dir).glob("BILLSTATUS-*-*.zip"):
        congress, typ = re.match(r"BILLSTATUS-(\d+)-(\w+)\.zip", zpath.name).groups()
        if want is not None and not any(c == int(congress) and t == typ for c, t, _ in want):
            continue
        z = zipfile.ZipFile(zpath)
        for name in z.namelist():
            if not name.endswith(".xml") or (names is not None and name not in names):
                continue
            data = z.read(name)
            b = ET.fromstring(data).find("bill")
            if b is None or not (b.findtext("number") or "").isdigit():
                continue
            sums = sorted(b.findall("summaries/summary"), key=lambda s: s.findtext("actionDate") or "")
            text = clean(sums[-1].findtext("text")) if sums else ""
            idx[(int(congress), typ, int(b.findtext("number")))] = (b.findtext("title") or "", text)
    return idx


def bill_key(x):
    for u in (x.get("bill_url"), x.get("url")):
        m = re.search(r"congress\.gov/bill/(\d+)\w*-congress/([\w-]+)/(\d+)", u or "")
        if m and m.group(2) in TYPES:
            return int(m.group(1)), TYPES[m.group(2)], int(m.group(3))
    m = re.search(r"\b(H\.\s?R\.|S\.\s?J\.\s?Res\.|H\.\s?J\.\s?Res\.|S\.)\s?(\d+)\b", x.get("text", ""))
    y = re.search(r"(\d{4})$", x.get("date", "") or "")
    if m and y and x.get("kind") in ("Discharge petition", "Tie-breaking vote"):
        return (int(y.group(1)) - 1789) // 2 + 1, LABEL_TYPES[m.group(1).replace(" ", "").lower()], int(m.group(2))
    return None


def fr_location(x):
    u = x.get("url", "")
    m = re.search(r"federalregister\.gov/documents/(\d{4})/(\d{2})/(\d{2})/([\w-]+)/", u)
    if m:
        return f"FR-{m.group(1)}-{m.group(2)}-{m.group(3)}", m.group(4)
    m = re.search(r"govinfo\.gov/app/details/(FR-\d{4}-\d{2}-\d{2})/([\w-]+)", u)
    if m:
        return m.group(1), m.group(2)
    m = re.search(r"govinfo\.gov/app/details/(DCPD-\d+)", u)        # Compilation of Presidential Documents
    return (m.group(1), m.group(1)) if m and x.get("status") != "Proposed" else None


def source_for(x, crs, session):
    """(record id, basis label, title, text) or None. Text is official text only."""
    if x.get("sub") or x.get("kind") == "Amendment":
        return None                         # votes already have a summary; amendments quote their official purpose
    k = bill_key(x)
    if k:
        title, summary = crs.get(k, ("", ""))
        if len(summary) > 120:
            return f"bill:{k[0]}-{k[1]}-{k[2]}", "the official Congressional Research Service summary", title, summary
        folder, ver = TEXT_PATH.get(k[1], (None, None))
        if folder:
            pkg = f"BILLS-{k[0]}{folder}{k[2]}{ver}"
            try:
                r = session.get(f"https://www.govinfo.gov/content/pkg/{pkg}/html/{pkg}.htm", timeout=60)
                if r.ok and len(r.text) > 500:
                    return f"bill:{k[0]}-{k[1]}-{k[2]}", "the bill's text as introduced", title, clean(r.text)
            except requests.RequestException:
                pass
        return None
    loc = fr_location(x)
    if loc:
        try:
            r = session.get(f"https://www.govinfo.gov/content/pkg/{loc[0]}/html/{loc[1]}.htm", timeout=60)
            if r.ok:
                kind = (x.get("kind") or "order").lower()
                return f"fr:{loc[1]}", f"the text of the {kind}", re.sub(r"^[^“]*“|”.*$", "", x.get("text", "")), clean(r.text)
        except requests.RequestException:
            pass
    return None


# ---------- cache (a local file; the daily job uses the database instead) ----------
def load_cache():
    out = {}
    if CACHE.exists():
        for line in CACHE.open(encoding="utf-8"):
            try:
                r = json.loads(line)
                out[r["id"]] = r
            except (ValueError, KeyError):
                continue
    return out


def save(rec):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with CACHE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------- the one AI step ----------
def ask(session, key, kind, title, basis, text):
    body = {"model": MODEL, "max_tokens": 300,
            "messages": [{"role": "user", "content": PROMPT.format(kind=kind, title=title, basis=basis,
                                                                   text=text[:MAX_SOURCE])}]}
    for attempt in range(4):
        r = session.post(API, json=body, timeout=90,
                         headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if r.status_code in (429, 500, 529):
            time.sleep(2 ** attempt * 3)
            continue
        if not r.ok:
            raise RuntimeError(f"API error {r.status_code}: {r.text[:300]}")
        j = r.json()
        out = "".join(c.get("text", "") for c in j.get("content", []) if c.get("type") == "text").strip()
        u = j.get("usage", {})
        return out, u.get("input_tokens", 0) * PRICE["in"] + u.get("output_tokens", 0) * PRICE["out"]
    raise RuntimeError("API busy; try again later")


def acceptable(s):
    return bool(s) and s != "NOT ENOUGH INFORMATION" and len(s.split()) <= 60 and not s.lower().startswith("this bill")


def record_id(x):
    """The cache key for an entry, worked out without downloading anything."""
    if x.get("sub") or x.get("kind") == "Amendment":
        return None
    k = bill_key(x)
    if k:
        return f"bill:{k[0]}-{k[1]}-{k[2]}"
    loc = fr_location(x)
    return f"fr:{loc[1]}" if loc else None


def ensure_summaries(entries, crs, key, budget=3.0, log=print, session=None, workers=6, cache=None, saver=None, on_spend=None):
    """Make sure each entry has a summary: reuse the cache, otherwise write one (until the budget is spent).
    Each record is summarized once, however many people or topics it appears under."""
    from concurrent.futures import ThreadPoolExecutor
    import threading
    session = session or requests.Session()
    cache = load_cache() if cache is None else cache
    saver = saver or save
    todo = {}
    for x in entries:
        rid = record_id(x)
        if rid and rid not in cache and rid not in todo:
            todo[rid] = x
    lock, state = threading.Lock(), {"spent": 0.0, "made": 0, "stopped": False}

    def work(item):
        rid, x = item
        with lock:
            if state["spent"] >= budget:
                state["stopped"] = True
                return
        src = source_for(x, crs, session)
        if not src:
            return
        _, basis, title, text = src
        kind = "bill" if rid.startswith("bill:") else (x.get("kind") or "presidential document").lower()
        s, cost = ask(session, key, kind, title, basis, text)
        rec = {"id": rid, "summary": s if acceptable(s) else "", "basis": basis, "model": MODEL,
               "made": dt.date.today().isoformat()}
        with lock:
            state["spent"] += cost
            state["made"] += 1
            saver(rec)
            if on_spend:
                on_spend(cost)
            cache[rid] = rec

    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(work, todo.items()))
    if state["stopped"]:
        log(f"budget of ${budget:.2f} reached; the rest will be written on the next run")
    reused = 0
    for x in entries:
        rec = cache.get(record_id(x) or "")
        if rec and rec["summary"]:
            x["ai_explain"], x["ai_basis"] = rec["summary"], rec["basis"]
            reused += 1
    log(f"{state['made']} new summaries (about ${state['spent']:.2f}); {reused} entries now have one")
    return state["made"], state["spent"]
