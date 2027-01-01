"""Official office websites (press releases, statements, press-conference transcripts) as "Said" sources.

Official office websites: press releases, statements and press-conference transcripts.

Readers by website platform, so a new member needs only their site's address and platform:
  wordpress(base, types)  WordPress sites (speaker.gov, jeffries.house.gov, thune.senate.gov); types names the
                          site's post types, such as press_releases and op_eds
  house_evo(base)         the House-wide member website platform
  senate_rs(base, section) the Senate-wide member website platform (booker.senate.gov, schumer.senate.gov): news
                          lists paged with ?pagenum_rs=N, each item an ArticleBlock with its date Only the person's own words are kept:
paragraphs after a speaker label for them ("SPEAKER JOHNSON:"), paragraphs after a line introducing their
statement or remarks, and text in quotation marks that a paragraph attributes to them. Staff narrative and
anyone else's words are labeled 'other' and can never become their quote.
"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from bs4 import BeautifulSoup

import json
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (PolitiViews, a student civic project; politiviews.org)"}


def get(url, params=None, as_json=False, tries=3):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                t = r.read().decode("utf-8", "replace")
            return json.loads(t) if as_json else t
        except urllib.error.HTTPError as e:
            if e.code in (400, 404) or i == tries - 1:
                raise
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(2 * (i + 1))

END = re.compile(r"^#\s*#\s*#$|^-?\s*###\s*-?$")
LABEL = re.compile(r"^((?:[A-Z][A-Z.'’\-]*\s?){1,6}|Q|Speaker Johnson|Leader Jeffries):\s+")
INTRO = re.compile(r"(the following (statement|remarks|op-ed|floor remarks|floor speech)|op-ed by|remarks as (prepared|delivered)|"
                   r"(remarks|statement|speech|op-ed)[^.]{0,40}\b(below|as follows)|said in part|delivered (these|the following) remarks|"
                   r"wrote:|said:|stated:)", re.I)
THIRD = re.compile(r"\b(the (Congresswoman|Congressman|Speaker|Leader|Vice President|Senator)|Rep\.|Representative|Congresswoman|Congressman)\b")
QUOTE = re.compile(r"[“\"]([^”\"]{25,})[”\"]")
SAID = r"(?:said|says|wrote|stated|added|continued|noted|explained|declared|urged|warned|argued)"
NAME = r"((?:(?:Rep|Sen|Gov|Dr|Mr|Ms|Mrs)\.\s)?(?:[A-Z][\w’'\-]+\.?\s){0,4}[A-Z][\w’'\-]+)"
ATTR = [re.compile(SAID + r"\s+" + NAME), re.compile(NAME + r",?\s+" + SAID)]
PRONOUN = re.compile(r"\b(he|she)\s+" + SAID + r"\b", re.I)
BLOCKS = ["p", "li", "h2", "h3", "h4", "blockquote", "div", "td"]


def paras_of(container):
    out = []
    for br in container.find_all("br"):
        br.replace_with("\n")
    for e in container.find_all(BLOCKS):
        if e.find(BLOCKS):
            continue
        for part in e.get_text("").split("\n"):
            t = re.sub(r"\s+", " ", part).strip()
            if t:
                out.append(t)
    return out or [re.sub(r"\s+", " ", x).strip() for x in container.get_text("").split("\n") if x.strip()]


def own_words(paras, aliases, default=False):
    """The paragraphs (or quoted passages) that are the person's own words."""
    me = re.compile(r"\b(" + "|".join(re.escape(a) for a in aliases) + r")\b", re.I)
    out, cur, last, by_label = [], ("me" if default else None), None, False
    for p in paras:
        if END.match(p):
            cur = "end"; continue
        if cur == "end":
            continue
        m = LABEL.match(p)
        if m and len(m.group(1)) <= 40:
            cur = "me" if me.search(m.group(1)) else "other"; by_label = True
            if cur == "me" and p[m.end():].strip():
                out.append(p[m.end():].strip())
            continue
        if me.search(p) and INTRO.search(p) and len(p) < 600:
            cur = "me"; by_label = False; continue
        if cur == "me" and not by_label and p[:1] not in "“\"" and (me.search(p) or THIRD.search(p)):
            cur = None
        if cur == "me":
            out.append(p); continue
        if cur == "other":
            continue
        names = [n for rx in ATTR for n in rx.findall(p)]
        who = None
        if any(me.search(n) for n in names):
            who = "me"
        elif names:
            who = "other"
        elif PRONOUN.search(p) or p[:1] in "“\"":
            who = last
        last = who or last
        if who == "me":
            out += [q.strip().rstrip(",") for q in QUOTE.findall(p)]
    return out


def wordpress(base, aliases, max_pages=40, search=None, after=None, title_must=None, types=("posts",), log=print):
    docs = []
    for t in types:
        docs += _wordpress_type(base, aliases, t, max_pages, search, after, title_must, log)
    return docs


def _wordpress_type(base, aliases, rest_base, max_pages, search, after, title_must, log):
    docs, page = [], 1
    while page <= max_pages:
        params = {"per_page": 100, "page": page, "_fields": "date,link,title,content"}
        if search: params["search"] = search
        if after: params["after"] = after + "T00:00:00"
        try:
            items = get(f"{base}/wp-json/wp/v2/{rest_base}", params=params, as_json=True)
        except Exception:
            break
        if not items:
            break
        for it in items:
            title = BeautifulSoup(it["title"]["rendered"], "html.parser").get_text()
            if title_must and not re.search(title_must, title, re.I):
                continue
            ps = paras_of(BeautifulSoup(it["content"]["rendered"], "html.parser"))
            words = own_words(ps, aliases)
            if words:
                docs.append({"url": it["link"], "title": title, "date": it["date"][:10], "paras": words})
        log(f"    {base} ({rest_base}): page {page}, {len(docs)} posts with their words")
        page += 1
    return docs


def house_evo(base, aliases, section="/media/press-releases", max_pages=60, workers=6, log=print):
    links, page = [], 0
    while page < max_pages:
        try:
            html = get(f"{base}{section}", params={"page": page} if page else None)
        except Exception:
            break
        new = [l for l in dict.fromkeys(re.findall(r'href="(' + re.escape(section) + r'/[a-z0-9\-]+)"', html)) if l not in links]
        if not new:
            break
        links += new; page += 1
    log(f"    {base}: {len(links)} releases listed")

    def one(path):
        try:
            soup = BeautifulSoup(get(base + path), "html.parser")
        except Exception:
            return None
        body = soup.select_one(".evo-press-release__body") or soup.select_one("article")
        if not body:
            return None
        m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}",
                      (soup.select_one("article") or soup).get_text(" "))
        date = datetime.strptime(m.group(0), "%B %d, %Y").date().isoformat() if m else None
        h1 = soup.find("h1")
        title = re.sub(r"\s+", " ", h1.get_text(" ")).strip() if h1 else path
        words = own_words(paras_of(body), aliases)
        return {"url": base + path, "title": title, "date": date, "paras": words} if words and date else None

    with ThreadPoolExecutor(workers) as ex:
        return [d for d in ex.map(one, links) if d]


DATE = re.compile(r"(January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}")


def senate_rs_list(html, base, section):
    """[(url, date)] from one list page of the Senate member website platform."""
    soup, out = BeautifulSoup(html, "html.parser"), []
    for block in soup.select(".ArticleBlock, .ArticleBlock__title"):
        a = block.find("a", href=re.compile(re.escape(section) + r"/"))
        m = DATE.search(block.get_text(" "))
        if a and m:
            url = urllib.parse.urljoin(base, a["href"])
            out.append((url, datetime.strptime(m.group(0), "%B %d, %Y").date()))
    return list(dict.fromkeys(out))


def senate_rs_page(html, url, aliases):
    soup = BeautifulSoup(html, "html.parser")
    body = soup.select_one(".ArticleBody") or soup.select_one(".RawHTML") or soup.select_one("article")
    if not body:
        return None
    meta = soup.find("meta", attrs={"name": "date"})
    m = DATE.search((soup.select_one(".ArticleHeader") or soup).get_text(" "))
    date = (meta["content"][:10] if meta and meta.get("content") else
            datetime.strptime(m.group(0), "%B %d, %Y").date().isoformat() if m else None)
    h1 = soup.select_one(".ArticleTitle") or soup.find("h1")
    title = re.sub(r"\s+", " ", h1.get_text(" ")).strip() if h1 else url
    words = own_words(paras_of(body), aliases)
    return {"url": url, "title": title, "date": date, "paras": words} if words and date else None


def senate_rs(base, aliases, section="/news/press", after=None, max_pages=150, fetch=None, workers=6, log=print):
    """Releases from the Senate member website platform, newest first, back to `after` (an ISO date)."""
    fetch = fetch or get
    cutoff = datetime.fromisoformat(after).date() if after else None
    items, page = [], 1
    while page <= max_pages:
        try:
            got = senate_rs_list(get(f"{base}{section}", params={"pagenum_rs": page} if page > 1 else None), base, section)
        except Exception:
            break
        new = [x for x in got if x not in items]
        if not new:
            break
        items += [x for x in new if not cutoff or x[1] >= cutoff]
        if cutoff and min(d for _, d in new) < cutoff:
            break
        page += 1
    log(f"    {base}{section}: {len(items)} releases listed")

    def one(item):
        try:
            return senate_rs_page(fetch(item[0]), item[0], aliases)
        except Exception:
            return None

    with ThreadPoolExecutor(workers) as ex:
        return [d for d in ex.map(one, items) if d]
