"""More kinds of 'done' entries, built in code from official records (no AI).

Sources and what each adds:
  GovInfo BILLSTATUS bulk  bills a member wrote and how far each got; amendments they offered that got a floor
                           result; bills they co-wrote that became law; laws the President signed; vetoes.
  Federal Register API     presidential proclamations, memoranda and executive orders (ceremonial ones skipped).
  Senate.gov               the Vice President's tie-breaking votes (with each roll call's official title).
  House Clerk              discharge petitions a member filed or signed.

Every entry's sentence is filled in from fields in the official record, never paraphrased by AI, and links to
that record. Topics come from fixed rules (official policy area + title words), the same for everyone.

Usage:
  python -m politiviews.actions --bulk DIR --download --out actions.json   # fetch latest records, build entries

To add a person: add their site id, name and Bioguide ID to PEOPLE (plus "vp" or "president" dates if relevant).
Not covered here: pardons (justice.gov), amicus briefs (supremecourt.gov), community project funding requests
(appropriations committees).
"""
import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import requests

S = requests.Session()
S.headers["User-Agent"] = "PolitiViews research pipeline (nonpartisan civic project)"

# site id -> who they are and when they held each office (dates inclusive, ISO)
PEOPLE = {
    "d":        {"name": "Kamala Harris", "bioguide": "H001075", "vp": ("2021-01-20", "2025-01-20")},
    "jeffries": {"name": "Hakeem Jeffries", "bioguide": "J000294"},
    "aoc":      {"name": "Alexandria Ocasio-Cortez", "bioguide": "O000172"},
    "schumer":  {"name": "Chuck Schumer", "bioguide": "S000148"},
    "mjohnson": {"name": "Mike Johnson", "bioguide": "J000299"},
    "t000250":  {"name": "John Thune", "bioguide": "T000250"},
    "vance":    {"name": "JD Vance", "bioguide": "V000137", "vp": ("2025-01-20", "2029-01-20")},
    "rubio":    {"name": "Marco Rubio", "bioguide": "R000595"},
    "booker":   {"name": "Cory Booker", "bioguide": "B001288"},
    "r":        {"name": "Donald Trump", "president": [("2017-01-20", "2021-01-20"), ("2025-01-20", "2029-01-20")],
                 "fr_slug": "donald-trump"},
}
BIO2SITE = {p["bioguide"]: k for k, p in PEOPLE.items() if p.get("bioguide")}


def configure(people):
    """Replace the built-in list with the active people from the database (same shape as PEOPLE)."""
    PEOPLE.clear()
    PEOPLE.update(people)
    BIO2SITE.clear()
    BIO2SITE.update({p["bioguide"]: k for k, p in PEOPLE.items() if p.get("bioguide")})


def president_on(date):
    """Which tracked person was President on this date (or None)."""
    for k, p in PEOPLE.items():
        if p.get("president") and within(date, p["president"]):
            return k
    return None

# ---------- topics: official policy area first, then title words (fixed, same for everyone) ----------
TOPICS = {
    "immigration": {"areas": {"Immigration"},
                    "words": r"immigra\w*|migrant\w*|border|deport\w*|visa|visas|daca|dreamers?|citizenship|undocumented|"
                             r"alien|aliens|sanctuary|ice|customs and border|h-?[12]b|green card|naturaliz\w*|temporary protected status|tps"},
    "asylum":      {"areas": set(), "words": r"asylum|refugee\w*|remain in mexico|credible fear|parole"},
    "economy":     {"areas": {"Taxation", "Economics and Public Finance", "Finance and Financial Sector",
                              "Labor and Employment", "Commerce", "Foreign Trade and International Finance"},
                    "words": r"tax|taxes|taxpayer\w*|inflation|tariff\w*|wages?|minimum wage|jobs|workers?|small business\w*|"
                             r"reconciliation|economy|economic|prices|cost of living|credit card|banking|banks?|federal reserve"},
    "health":      {"areas": {"Health"},
                    "words": r"health|medicare|medicaid|drug pric\w*|prescription|insulin|affordable care act|"
                             r"vaccin\w*|hospital\w*|opioid\w*|fentanyl|mental health"},
    "democracy":   {"areas": set(),
                    "words": r"elections|federal election|election (?:security|integrity|day|officials?|administration|interference|fraud)|voting|voters?|ballots?|campaign finance|ethics|corruption|insider trading|"
                             r"stock trading|supreme court|judges?|judicial|impeach\w*|oversight|inspectors? general|"
                             r"term limits|epstein|january 6|filibuster|district judge|circuit judge|attorney general"},
    "foreign":     {"areas": {"International Affairs"},
                    "words": r"ukrain\w*|russia\w*|china|chinese|taiwan|iran\w*|north korea|nato|venezuela\w*|cuba|"
                             r"military|armed forces|defense|national security|war powers|sanctions?|"
                             r"secretary of defense|secretary of state|ambassador|foreign"},
    "israel":      {"areas": set(), "words": r"israel\w*|gaza|hamas|palestin\w*|west bank|hezbollah|antisemit\w*|iron dome"},
    "abortion":    {"areas": set(), "words": r"abortion\w*|pro-life|unborn|reproductive|planned parenthood|mifepristone|"
                                             r"ivf|in vitro|contracepti\w*|born-alive|pregnan\w*"},
    "education":   {"areas": {"Education"}, "words": r"schools?|student loans?|student debt|college\w*|universit\w*|teachers?|tuition|"
                                                       r"pell grants?|head start|education\w*"},
    "energy":      {"areas": {"Energy", "Environmental Protection"},
                    "words": r"climate|energy|oil|natural gas|drilling|fracking|solar|wind energy|electric vehicles?|emissions|"
                             r"epa|pipelines?|nuclear power|clean air|clean water|carbon"},
    "crime":       {"areas": {"Crime and Law Enforcement"},
                    "words": r"crime\w*|police|policing|law enforcement|sentencing|prisons?|criminal justice|national guard"},
    "drugs":       {"areas": set(), "words": r"fentanyl|opioids?|marijuana|cannabis|drug traffick\w*|cartels?|overdoses?|"
                                             r"addiction|controlled substances?|narcotics?"},
    "guns":        {"areas": set(), "words": r"firearms?|guns?|gun violence|background checks?|second amendment|"
                                             r"assault weapons?|concealed carry|bump stocks?|red flag"},
    "trade":       {"areas": {"Foreign Trade and International Finance"},
                    "words": r"tariffs?|trade agreements?|trade deficit|imports?|exports?|free trade|customs duties"},
    "spending":    {"areas": set(), "words": r"appropriations|continuing appropriations|shutdowns?|debt limit|debt ceiling|"
                                             r"rescissions?|budget|government funding|sequestration|federal workforce|doge"},
    "housing":     {"areas": {"Housing and Community Development"},
                    "words": r"housing|homeless\w*|rent|renters?|mortgages?|homebuyers?|home ownership|hud"},
    "social":      {"areas": set(), "words": r"social security|retirement|pensions?|seniors|older americans"},
    "family":      {"areas": {"Families"}, "words": r"child care|childcare|paid leave|family leave|child tax credit|"
                                                     r"parents?|adoption|foster care|maternal"},
    "veterans":    {"areas": set(), "words": r"veterans?|gi bill|service members?|military families|department of veterans affairs"},
    "infrastructure": {"areas": {"Transportation and Public Works", "Water Resources Development"},
                    "words": r"infrastructure|highways?|bridges?|transit|rail\w*|airports?|broadband|water systems?|amtrak|"
                             r"transportation"},
    "agriculture": {"areas": {"Agriculture and Food"},
                    "words": r"farms?|farmers?|agricultur\w*|crops?|ranch\w*|snap|food stamps?|usda|food assistance"},
    "tech":        {"areas": {"Science, Technology, Communications"},
                    "words": r"artificial intelligence|ai|social media|tiktok|data privacy|online privacy|cyber\w*|"
                             r"crypto\w*|digital assets?|stablecoins?|semiconductors?|chips"},
    "speech":      {"areas": set(), "words": r"free speech|first amendment|censorship|press freedom|journalists?|"
                                             r"disinformation|misinformation|freedom of speech"},
    "civil":       {"areas": {"Civil Rights and Liberties, Minority Issues"},
                    "words": r"civil rights|racial|racism|discriminat\w*|voting rights|diversity|affirmative action|"
                             r"hate crimes?|dei"},
    "lgbtq":       {"areas": set(), "words": r"lgbt\w*|transgender|gender identity|sexual orientation|same-sex|"
                                             r"marriage equality|equality act|gender-affirming"},
}
for t in TOPICS.values():
    t["re"] = re.compile(r"(?<![\w-])(" + t["words"] + r")(?![\w-])", re.I)
SMALL_SUBJECT_LIST = 15      # subjects only count for narrow bills; giant bills list every subject under the sun


def match_topics(title, area=None, subjects=()):
    """Topics an official record belongs to. Same rule for everyone."""
    out = []
    for key, t in TOPICS.items():
        if area and area in t["areas"]:
            out.append(key)
        elif t["re"].search(title or ""):
            out.append(key)
        elif subjects and len(subjects) <= SMALL_SUBJECT_LIST and any(t["re"].search(s) for s in subjects) \
                and key in ("israel", "abortion", "asylum"):
            out.append(key)
    return out


CEREMONIAL = re.compile(r"\b(day|week|month|anniversary|honoring|in honor|death of|thanksgiving|memorial|remembrance|"
                        r"commemorat\w*|observance|national \w+ (day|week|month)|loyalty day|flag)\b", re.I)
SKIP_BILLS = re.compile(r"post office|to designate the facility|congressional gold medal|commemorative coin|coin redesign|"
                        r"smithsonian|citizen regent|reappointment|memorial act|"
                        r"^to (designate|name|rename|redesignate)\b|"
                        r"to rename|to name the|national \w+ (day|week|month)|expressing support for the designation",
                        re.I)


GENERIC_PURPOSE = re.compile(r"^(to )?(improve the bill|make (a )?technical|in the nature of a substitute|provide for "
                             r"a study|strike the last word|change the enactment date)", re.I)


def dedupe(xs):
    seen, out = set(), []
    for e in xs:
        k = (e.get("who"), e["kind"], e["url"])
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def nice(d):
    try:
        return dt.date.fromisoformat(d[:10]).strftime("%B %-d, %Y")
    except Exception:
        return d or "Date unknown"


def within(d, spans):
    return any(a <= d[:10] < b for a, b in spans)


def ordinal(n):
    n = int(n)
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


BILL_PATH = {"hr": "house-bill", "s": "senate-bill", "hjres": "house-joint-resolution", "sjres": "senate-joint-resolution",
             "hres": "house-resolution", "sres": "senate-resolution"}
BILL_LABEL = {"hr": "H.R.", "s": "S.", "hjres": "H.J.Res.", "sjres": "S.J.Res.", "hres": "H.Res.", "sres": "S.Res."}


def bill_url(congress, typ, num):
    return f"https://www.congress.gov/bill/{ordinal(congress)}-congress/{BILL_PATH[typ]}/{num}"


def entry(kind, text, date, status, record, url, topics, extra=None):
    e = {"tags": [], "kind": kind, "text": text, "date": nice(date), "iso": date[:10], "status": status,
         "record": record, "url": url, "_topics": topics}
    if extra:
        e.update(extra)
    return e


# ---------- 1-3, 6: bill status bulk files ----------
def best_title(b):
    """The name people know a bill by: its display title, unless that is a generic 'A bill to...' line;
    then its popular title, then a short title for the whole bill (never one for a portion of it)."""
    items = [((_t(i, "titleType") or ""), _t(i, "title")) for i in b.findall("titles/item")]
    generic = re.compile(r"^(an act|a bill|a joint resolution|a resolution|to |providing |making )", re.I)
    display = _t(b, "title")
    if display and not generic.match(display):
        return display
    for want in ("Popular Title", "Short Title(s) as Enacted", "Short Titles as Enacted", "Short Title(s) as Passed",
                 "Short Title(s) as Reported", "Short Title(s) as Introduced"):
        for typ, t in items:
            if typ.startswith(want) and "portions" not in typ and t:
                return t
    return display


def _t(el, path):
    return (el.findtext(path) or "").strip() if el is not None else ""


def bill_outcome(actions, laws):
    """(status, sentence, date) from the official action list, most advanced step first."""
    texts = [(a.findtext("actionDate") or "", (a.findtext("text") or "").strip()) for a in actions]
    law = laws[0] if laws else None
    if law:
        d = max((d for d, t in texts if re.search(r"became public law|signed by president", t, re.I)), default="")
        return "Became law", f"It became law{(' on ' + nice(d)) if d else ''} (Public Law {law}).", d
    veto = [d for d, t in texts if re.match(r"vetoed by president", t, re.I)]
    if veto:
        return "Vetoed", f"Congress passed it, and the President vetoed it on {nice(max(veto))}.", max(veto)
    to_pres = [d for d, t in texts if re.search(r"presented to president", t, re.I)]
    if to_pres:
        return "Passed Congress", f"It passed both chambers and was sent to the President on {nice(max(to_pres))}.", max(to_pres)
    passed = {}
    for d, t in texts:
        m = re.match(r"(?:passed/agreed to in|passed|agreed to in)\s+(?:the\s+)?(house|senate)\b", t, re.I)
        if m and not re.search(r"motion to (proceed|table|reconsider)|failed", t, re.I):
            passed.setdefault(m.group(1).title(), d)
    if len(passed) == 2:
        d = max(passed.values())
        return "Passed Congress", f"It passed the House and the Senate (last on {nice(d)}).", d
    if passed:
        ch, d = next(iter(passed.items()))
        other = "Senate" if ch == "House" else "House"
        return f"Passed {ch}", f"It passed the {ch} on {nice(d)} but has not passed the {other}.", d
    rep = [d for d, t in texts if re.search(r"reported (by|with|without)|ordered to be reported", t, re.I)]
    if rep:
        return "Reported by committee", f"A committee approved it on {nice(min(rep))}; it has not had a floor vote.", min(rep)
    return "Introduced", "It was referred to committee and has not advanced further.", ""


def amendment_result(amd):
    for a in amd.findall("actions/actions/item"):
        t = (a.findtext("text") or "").strip()
        m = re.search(r"amendment[^.]*?\b(agreed to|not agreed to|failed|adopted|withdrawn|ruled out of order|fell)\b"
                      r"(?:[^.]*?(\d+\s*-\s*\d+))?", t, re.I)
        if m and m.group(1).lower() != "withdrawn":
            res = m.group(1).lower()
            word = "adopted" if res in ("agreed to", "adopted") else "rejected" if res in ("not agreed to", "failed") \
                else res
            tally = m.group(2).replace(" ", "").replace("-", "–") if m.group(2) else ""
            return word, a.findtext("actionDate") or "", tally
    return None


def scan_billstatus(bulk_dir, log=print, only=None):
    """only: {zip name: set of bill files} to scan just those (see bulkcache.plan); None scans everything."""
    out = []
    for zpath in sorted(Path(bulk_dir).glob("BILLSTATUS-*-*.zip")):
        if only is not None and not only.get(zpath.name):
            continue
        want = None if only is None else only[zpath.name]
        congress, typ = re.match(r"BILLSTATUS-(\d+)-(\w+)\.zip", zpath.name).groups()
        z = zipfile.ZipFile(zpath)
        n0 = len(out)
        for name in z.namelist():
            if not name.endswith(".xml") or (want is not None and name not in want):
                continue
            try:
                b = ET.fromstring(z.read(name)).find("bill")
            except ET.ParseError:
                continue
            num = _t(b, "number")
            title = best_title(b).rstrip(".").rstrip()
            area = _t(b, "policyArea/name") or None
            subjects = [x.text for x in b.findall("subjects/legislativeSubjects/item/name") if x.text]
            laws = [_t(l, "number") for l in b.findall("laws/item")]
            actions = b.findall("actions/item")
            label = f"{BILL_LABEL[typ]} {num}"
            url = bill_url(congress, typ, num)
            topics = match_topics(title, area, subjects)
            record = f"{label} ({ordinal(congress)} Congress), Congress.gov"
            sponsor = _t(b, "sponsors/item/bioguideId")
            trivial = bool(SKIP_BILLS.search(title)) or area == "Commemorations"
            status, outcome, odate = bill_outcome(actions, laws)
            # (1) bills they wrote
            if sponsor in BIO2SITE and topics and not trivial:
                cos = _t(b, "cosponsors/count") or "0"
                cos_txt = f" It has {cos} cosponsor{'s' if cos != '1' else ''}." if cos not in ("", "0") else ""
                out.append(entry("Wrote a bill", f"Wrote {label}, “{title}.” {outcome}{cos_txt}",
                                 _t(b, "introducedDate"), status, record, url, topics,
                                 {"who": BIO2SITE[sponsor], "outcome_date": odate}))
            # (1b) bills they co-wrote that became law
            if laws and topics and not trivial:
                for c in b.findall("cosponsors/item"):
                    bio = _t(c, "bioguideId")
                    if bio in BIO2SITE and bio != sponsor:
                        out.append(entry("Cosponsored a bill", f"Cosponsored {label}, “{title}.” {outcome}",
                                         _t(c, "sponsorshipDate") or _t(b, "introducedDate"), "Became law", record, url,
                                         topics, {"who": BIO2SITE[bio]}))
            # (6) laws the President signed, and vetoes
            if topics and not trivial:
                for a in actions:
                    t, d = (a.findtext("text") or "").strip(), a.findtext("actionDate") or ""
                    pres = president_on(d) if re.match(r"(signed|vetoed) by president", t, re.I) else None
                    if pres and re.match(r"signed by president", t, re.I):
                        out.append(entry("Signed into law", f"Signed {label}, “{title},” into law"
                                         + (f" (Public Law {laws[0]})." if laws else "."), d, "Signed into law",
                                         record, url, topics, {"who": pres}))
                    elif pres:
                        out.append(entry("Veto", f"Vetoed {label}, “{title}.”", d, "Vetoed", record, url, topics,
                                         {"who": pres}))
            # (2) amendments they offered that got a floor result
            for amd in b.findall("amendments/amendment"):
                bio = _t(amd, "sponsors/item/bioguideId")
                if bio not in BIO2SITE:
                    continue
                purpose = _t(amd, "purpose") or _t(amd, "description")
                res = amendment_result(amd)
                if not purpose or not res:
                    continue
                atopics = match_topics(purpose)
                if not atopics or GENERIC_PURPOSE.search(purpose):
                    continue
                word, adate, tally = res
                atype, anum = _t(amd, "type"), _t(amd, "number")
                apath = "senate-amendment" if atype.upper() == "SAMDT" else "house-amendment"
                purpose = re.sub(r"^(an? )?amendment (numbered \d+ printed in [^,]*?(?:report|rept\.?) [\d-]+ )?(sought )?(?=to )", "",
                                 purpose, flags=re.I).strip().rstrip(".")
                purpose = purpose[0].upper() + purpose[1:]
                out.append(entry("Amendment", f"Offered an amendment to {label} ({title.rstrip('.')}). Its official purpose: “{purpose}.” "
                                 f"It was {word}{(' ' + tally) if tally else ''} on {nice(adate)}.",
                                 adate or _t(amd, "submittedDate"), "Amendment " + word, f"{atype.upper().replace('AMDT', ' Amdt.')} {anum} "
                                 f"({ordinal(congress)} Congress), Congress.gov",
                                 f"https://www.congress.gov/amendment/{ordinal(congress)}-congress/{apath}/{anum}", atopics,
                                 {"who": BIO2SITE[bio]}))
        log(f"  {zpath.name}: {len(out) - n0} entries")
    return dedupe(out)


# ---------- 7: Federal Register (proclamations, memoranda, executive orders) ----------
def federal_register(slug, who, spans, log=print):
    out = []
    for kind, label in (("proclamation", "Proclamation"), ("memorandum", "Memorandum"), ("executive_order", "Executive order")):
        url = "https://www.federalregister.gov/api/v1/documents.json"
        params = {"conditions[president][]": slug, "conditions[presidential_document_type][]": kind, "per_page": 1000,
                  "fields[]": ["title", "proclamation_number", "executive_order_number", "signing_date", "html_url",
                               "document_number", "publication_date"], "order": "newest"}
        n = 0
        while url:
            r = S.get(url, params=params, timeout=60)
            r.raise_for_status()
            j = r.json()
            for d in j.get("results", []):
                title, sd = d.get("title") or "", d.get("signing_date") or d.get("publication_date") or ""
                if not within(sd, spans) or CEREMONIAL.search(title):
                    continue
                topics = match_topics(title)
                if not topics:
                    continue
                if kind == "proclamation":
                    text = f"Issued Proclamation {d.get('proclamation_number')}, “{title}.”"
                elif kind == "executive_order":
                    text = f"Signed Executive Order {d.get('executive_order_number')}, “{title}.”"
                else:
                    text = f"Issued a presidential memorandum, “{title}.”"
                out.append(entry(label, text, sd, "Signed", f"{label}, Federal Register", d["html_url"], topics,
                                 {"who": who, "eo": d.get("executive_order_number")}))
                n += 1
            url, params = j.get("next_page_url"), None
            time.sleep(0.3)
        log(f"  Federal Register {kind}: {n} entries")
    return out


# ---------- 9: Vice-presidential tie-breaking votes ----------
def tie_breakers(bill_titles=None, log=print):
    s = S.get("https://www.senate.gov/legislative/TieVotes.htm", timeout=60).text
    out = []
    blocks = re.split(r"<section_title>", s)
    for blk in blocks[1:]:
        head = html.unescape(re.sub(r"<[^>]+>", " ", blk.split("</section_title>")[0]))
        who = next((k for k, p in PEOPLE.items() if p.get("vp") and p["name"] in head), None)
        if not who:
            continue
        for row in re.findall(r"<tr>(.*?)</tr>", blk, re.S):
            cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                     for c in re.findall(r"<column_\d>(.*?)</column_\d>", row, re.S)]
            link = re.search(r'href="(https://www\.senate\.gov/legislative/LIS/roll_call_votes/[^"]+)"', row)
            if len(cells) < 4 or not link or cells[0] == "Date":
                continue
            date = dt.datetime.strptime(cells[0].replace("Sept", "Sep"), "%b %d, %Y").date().isoformat()
            subject, rc, result = cells[1].rstrip(" ,"), cells[2], cells[3]
            detail, doc, nominee = "", "", ""
            try:   # the roll call's official title says who a nomination was for and what a motion was about
                x = ET.fromstring(S.get(link.group(1).replace(".htm", ".xml"), timeout=60).content)
                doc = (x.findtext("document/document_title") or "").strip().rstrip(".")
                vdt = re.sub(r"\s+", " ", x.findtext("vote_document_text") or "").strip()
                if ", to be " in vdt:
                    nominee = vdt.rstrip(". ")
                detail = " ".join(filter(None, [x.findtext("vote_title"), x.findtext("vote_document_text"), doc]))
                time.sleep(0.3)
            except Exception:
                pass
            topics = match_topics(subject + " " + detail)
            if not topics:
                continue
            subject = re.sub(r"\s+,", ",", subject)
            first = subject.split()[0]
            what = subject[0].lower() + subject[1:] if first in ("Motion", "Point", "Budget", "Nomination", "Passage",
                                                                  "Confirmation", "Joint", "Concurrent") else subject
            if nominee:
                low = subject.lower()
                step = ("ending debate on" if "cloture" in low else "discharging from committee" if "discharge" in low
                        else "")
                what = (step + " " if step else "") + "the nomination of " + nominee
                doc = ""
            bm = re.search(r"\b(H\.\s?R\.|S\.\s?J\.\s?Res\.|H\.\s?J\.\s?Res\.|S\.)\s?(\d+)", subject)
            if bm and bill_titles and not nominee:
                typ = re.sub(r"[^a-z]", "", bm.group(1).lower())
                cong = int(re.search(r"vote_?(\d{3})", link.group(1)).group(1))
                short = bill_titles.get((cong, typ, int(bm.group(2))), "").rstrip(". ")
                if short and not short.lower().startswith(("a bill", "a joint", "an act")):
                    doc = short
            if doc and doc.lower() not in what.lower():
                what += f" (“{doc}”)"
            res = result.replace("-", "–")
            out.append(entry("Tie-breaking vote", f"As Vice President, cast the tie-breaking vote on {what}. Result: {res}.",
                             date, "Tie-breaking vote", f"Senate roll call {rc.replace('No. ', '')}, Senate.gov",
                             link.group(1), topics, {"who": who}))
    log(f"  tie-breaking votes: {len(out)} entries")
    return out


# ---------- 4: discharge petitions ----------
def discharge_petitions(bill_titles, congresses=(116, 117, 118, 119), log=print):
    out, base = [], "https://clerk.house.gov"
    for c in congresses:
        ids, page = [], 1
        while True:
            s = S.get(f"{base}/DischargePetition/DischargePetitions", params={"Page": page, "CongressNum": c}, timeout=60).text
            new = [i for i in dict.fromkeys(re.findall(r'DischargePetition/(\d{10})\b', s)) if i not in ids]
            if not new:
                break
            ids += new
            page += 1
        for pid in ids:
            s = S.get(f"{base}/DischargePetition/{pid}", timeout=60).text
            text = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s)))
            mover = re.search(r"I, ([^,]+), move to discharge", text)
            mbill = re.search(r"consideration of the (?:bill|joint resolution|resolution) \(([HS]\. ?(?:J\. ?)?(?:R|Res)\.? ?\d+)\)", text)
            no = re.search(r"Discharge Petition No\. ?(\d+)", text)
            pdate = re.search(r"Petition Date: ([A-Z][a-z]+ \d+)\w*, (\d{4})", text)
            signers = set(re.findall(r'href="/Members/([A-Z]\d{6})"', s))
            mine = [BIO2SITE[b] for b in signers if b in BIO2SITE]
            if not mine or not mbill:
                continue
            raw = mbill.group(1).replace(" ", "").replace(".", "").lower()        # hr185, hjres72
            typ, num = re.match(r"([a-z]+?)(\d+)$", raw).groups()
            typ = {"hjres": "hjres", "hr": "hr", "sjres": "sjres", "s": "s"}.get(typ, typ)
            title = bill_titles.get((c, typ, int(num)), "").rstrip(".").rstrip()
            topics = match_topics(title)
            if not topics:
                continue
            label = f"{BILL_LABEL.get(typ, typ.upper())} {num}"
            date = dt.datetime.strptime(f"{pdate.group(1)} {pdate.group(2)}", "%B %d %Y").date().isoformat() if pdate else ""
            for who in mine:
                filed = mover and PEOPLE[who]["name"].split()[-1] in mover.group(1)
                verb = "Filed" if filed else "Signed"
                out.append(entry("Discharge petition",
                                 f"{verb} Discharge Petition No. {no.group(1) if no else ''} to force a House vote on {label}, "
                                 f"“{title}.” {len(signers)} members have signed; 218 are needed.",
                                 date, f"{verb} petition", f"Discharge Petition No. {no.group(1) if no else ''} "
                                 f"({ordinal(c)} Congress), Office of the Clerk", f"{base}/DischargePetition/{pid}",
                                 topics, {"who": who}))
            time.sleep(0.3)
        log(f"  discharge petitions, {c}th Congress: {len(ids)} petitions checked")
    return out


def bill_title_index(bulk_dir):
    """(congress, type, number) -> title. Kept per zip in titles.json and rebuilt only for zips whose bills changed."""
    from . import bulkcache
    cache_path = Path(bulk_dir) / "titles.json"
    try:
        cache = json.loads(cache_path.read_text())
    except (OSError, ValueError):
        cache = {}
    idx, fresh = {}, {}
    for zpath in sorted(Path(bulk_dir).glob("BILLSTATUS-*-*.zip")):
        congress, typ = re.match(r"BILLSTATUS-(\d+)-(\w+)\.zip", zpath.name).groups()
        cid = bulkcache.content_id(bulkcache.members(zpath))
        hit = cache.get(zpath.name)
        if hit and hit.get("id") == cid:
            titles = hit["titles"]
        else:
            titles = {}
            z = zipfile.ZipFile(zpath)
            for name in z.namelist():
                if name.endswith(".xml"):
                    try:
                        b = ET.fromstring(z.read(name)).find("bill")
                    except ET.ParseError:
                        continue
                    if b is not None and _t(b, "number").isdigit():
                        titles[_t(b, "number")] = best_title(b)
        fresh[zpath.name] = {"id": cid, "titles": titles}
        for num, title in titles.items():
            idx[(int(congress), typ, int(num))] = title
    try:
        cache_path.write_text(json.dumps(fresh))
    except OSError:
        pass
    return idx


def download_bulk(bulk_dir, congresses=(115, 116, 117, 118, 119), types=("hr", "s", "hjres", "sjres"), log=print):
    """Fetch the GovInfo bill status files (about 230 MB for 2017 onward), skipping any that haven't changed since
    the last download. Safe to rerun. See bulkcache.py."""
    from . import bulkcache
    return bulkcache.download(bulk_dir, S, congresses, types, log=log)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bulk", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--skip", default="", help="comma list: bills,fedreg,ties,discharge")
    ap.add_argument("--download", action="store_true", help="fetch the latest bill status files first")
    a = ap.parse_args(argv)
    if a.download:
        download_bulk(a.bulk)
    skip = set(filter(None, a.skip.split(",")))
    allx = []
    if "bills" not in skip:
        allx += scan_billstatus(a.bulk)
    if "fedreg" not in skip:
        for k, p in PEOPLE.items():
            if p.get("fr_slug") and p.get("president"):
                allx += federal_register(p["fr_slug"], k, p["president"])
    if "ties" not in skip:
        allx += tie_breakers(bill_title_index(a.bulk))
    if "discharge" not in skip:
        allx += discharge_petitions(bill_title_index(a.bulk))
    json.dump(allx, open(a.out, "w"), ensure_ascii=False, indent=0)
    print(len(allx), "entries written to", a.out)


if __name__ == "__main__":
    sys.exit(main())
