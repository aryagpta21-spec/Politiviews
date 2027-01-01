"""Transcripts where a speaker label says who is talking, as "Said" sources.

General readers (not tied to one person):
  sunday_shows(since)   full transcripts that the networks publish themselves:
                        CBS "Face the Nation" and NBC "Meet the Press".
  state_gov(since)      the State Department's official transcripts of the Secretary's interviews, remarks and
                        press availabilities, and the Secretary's own press statements.

Who said what comes only from the transcript's own speaker labels ("SENATOR JOHN THUNE:", "SEC. MARCO RUBIO:").
A person is matched by their full name in a label; after that, a label with only their last name ("THUNE:",
"SECRETARY RUBIO:") counts in the same transcript. Someone heard only in a short clip (fewer than MIN_TURNS labelled
turns) is skipped: a clip played on air is cut by the show, and the site quotes people where they were the guest.
Every quote stays an exact excerpt of the linked transcript.
"""
import datetime as dt
import re

from bs4 import BeautifulSoup

LABEL = re.compile(r"^([A-Z][A-Z0-9 .,'’\-()]{1,70}?)\s*:\s*(.*)$", re.S)
MIN_TURNS = 3
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


def norm(s):
    return re.sub(r"[^A-Z ]", "", re.sub(r"[.\-’']", " ", s.upper())).split()


def speaker_turns(paras):
    """[(label, text)]: a label line starts a turn; lines without one continue it. A label alone on its line
    (NBC) applies to the lines after it."""
    turns, cur = [], None
    for p in paras:
        p = re.sub(r"\s+", " ", p).strip()
        if not p:
            continue
        m = LABEL.match(p)
        if m and not re.search(r"[a-z]", m.group(1)) and len(m.group(1).split()) <= 8:
            cur = m.group(1).strip()
            if m.group(2).strip():
                turns.append((cur, m.group(2).strip()))
            continue
        if re.match(r"^[\[(](.*)[\])]$", p):           # (COMMERCIAL BREAK), [CLIP]
            continue
        if cur:
            turns.append((cur, p))
    return turns


def matcher(full_names, known=False):
    """A function label -> True if the label names this person, given the labels seen so far.
    known=True: the document is the person's own (a State Department transcript of the Secretary), so a label with
    their last name counts from the start."""
    fulls = [norm(n) for n in full_names]
    lasts = {tuple(f[1:]) for f in fulls if len(f) > 1}
    state = {"seen": known}

    def is_me(label):
        words = norm(label.split(",")[0].split("(")[0])
        for f in fulls:
            if len(words) >= len(f) and any(words[i:i + len(f)] == f for i in range(len(words) - len(f) + 1)):
                state["seen"] = True
                return True
        # "THUNE", "SECRETARY RUBIO", "SEN. BOOKER": the last name alone or after a title, and only once the full
        # name has appeared (so "KIRSTEN JOHNSON" is never Mike Johnson)
        return state["seen"] and any(len(words) >= len(l) and tuple(words[-len(l):]) == l
                                     and all(w in TITLES for w in words[:-len(l)]) for l in lasts)
    return is_me


TITLES = {"SEN", "SENATOR", "SEC", "SECRETARY", "REP", "REPRESENTATIVE", "CONGRESSMAN", "CONGRESSWOMAN", "SPEAKER",
          "LEADER", "PRESIDENT", "VICE", "PRES", "VP", "GOV", "GOVERNOR", "MR", "MS", "MRS", "AMBASSADOR", "FORMER",
          "FMR", "MAJORITY", "MINORITY", "DEMOCRATIC", "REPUBLICAN", "THE", "OF", "STATE"}




def own_turns(paras, full_names, min_turns=MIN_TURNS, known=False):
    """The person's own paragraphs in a transcript, or [] if they aren't a guest in it."""
    is_me = matcher(full_names, known)
    mine = [t for lab, t in speaker_turns(paras) if is_me(lab)]
    return mine if len(mine) >= min_turns else []


def paras_of_html(html, selector):
    soup = BeautifulSoup(html, "html.parser")
    body = None
    for sel in selector.split("|"):
        body = soup.select_one(sel.strip())
        if body:
            break
    if not body:
        return [], soup
    for br in body.find_all("br"):
        br.replace_with("\n")
    out = []
    for p in body.find_all(["p", "li", "h3", "h4"]):
        for part in p.get_text("").split("\n"):
            if part.strip():
                out.append(part.strip())
    return out, soup


# ---------------------------------------------------------------- Sunday shows
def sundays(since, until=None):
    d = until or dt.date.today()
    d -= dt.timedelta(days=(d.weekday() + 1) % 7)
    while d >= since:
        yield d
        d -= dt.timedelta(days=7)


def cbs_face_the_nation(since, fetch, log=print):
    """Full episode transcripts at a fixed address per Sunday: /news/face-the-nation-full-transcript-MM-DD-YYYY/."""
    out = []
    for d in sundays(since):
        url = f"https://www.cbsnews.com/news/face-the-nation-full-transcript-{d:%m-%d-%Y}/"
        html = fetch(url)
        if not html:
            continue
        paras, _ = paras_of_html(html, "section.content__body|.content__body|article")
        if len(paras) > 40:
            out.append({"url": url, "title": f"“Face the Nation” transcript, {d:%B} {d.day}, {d.year}", "date": d,
                        "paras": paras, "src": "CBS News, “Face the Nation” transcript", "show": "CBS’s “Face the Nation”"})
    log(f"    Face the Nation: {len(out)} transcripts since {since}")
    return out


NBC_ARCHIVE = "https://www.nbcnews.com/meet-the-press/meet-press-transcripts-n51976"


def nbc_meet_the_press(since, fetch, fetch_fresh, log=print):
    """The archive page lists every transcript; each link is /meet-the-press/transcripts/meet-press-<date>-rcna..."""
    try:
        listing = fetch_fresh(NBC_ARCHIVE)
    except Exception as e:
        log(f"    Meet the Press: archive failed ({e!r})")
        return []
    out = []
    links = dict.fromkeys(re.findall(r'href="(https://www\.nbcnews\.com/meet-the-press/transcripts/meet-press-([a-z]+)-(\d{1,2})-(\d{4})-rcna\d+)"', listing))
    for url, mon, day, year in links:
        try:
            d = dt.datetime.strptime(f"{mon} {day} {year}", "%B %d %Y").date()
        except ValueError:
            continue
        if d < since:
            continue
        html = fetch(url)
        if not html:
            continue
        paras, _ = paras_of_html(html, ".article-body__content|article")
        if len(paras) > 40:
            out.append({"url": url, "title": f"“Meet the Press” transcript, {d:%B} {d.day}, {d.year}", "date": d,
                        "paras": paras, "src": "NBC News, “Meet the Press” transcript", "show": "NBC’s “Meet the Press”"})
    log(f"    Meet the Press: {len(out)} transcripts since {since}")
    return out


def sunday_shows(since, fetch, fetch_fresh, log=print):
    return cbs_face_the_nation(since, fetch, log) + nbc_meet_the_press(since, fetch, fetch_fresh, log)


# ---------------------------------------------------------------- State Department
STATE_SITEMAPS = "https://www.state.gov/sitemap_index.xml"
# Interviews, remarks and press availabilities of the Secretary, and the Secretary's statements.
STATE_URL = re.compile(r"/releases/office-of-the-spokesman/(\d{4})/(\d{2})/[^\"<]*?(secretary-(of-state-)?(marco-)?rubio-"
                       r"(with|on|at|remarks|interview|delivers|to|and)|remarks-to-the-press|press-availability|"
                       r"interview-with-secretary|secretary-rubios-remarks|op-ed)[^\"<]*/")
STATE_KINDS = re.compile(r"^(Interview|Remarks|Press Statement|Statement|Op-Ed|Press Availability|Testimony)$", re.I)


def state_urls(since, fetch_fresh, log=print):
    try:
        idx = fetch_fresh(STATE_SITEMAPS)
    except Exception as e:
        log(f"    state.gov: sitemap failed ({e!r})")
        return []
    urls = []
    for sm in re.findall(r"<loc>(https://www\.state\.gov/state_press_release-sitemap\d*\.xml)</loc>", idx):
        try:
            xml = fetch_fresh(sm)
        except Exception:
            continue
        for m in re.finditer(r"<loc>(https://www\.state\.gov" + STATE_URL.pattern + r")</loc>", xml):
            y, mo = int(m.group(2)), int(m.group(3))
            if dt.date(y, mo, 28) >= since:
                urls.append(m.group(1))
    return list(dict.fromkeys(urls))


def state_doc(html, url, full_names, surname):
    """One State Department page -> {title, date, kind, paras (the Secretary's own words)} or None."""
    paras, soup = paras_of_html(html, ".entry-content|main article|main")
    if not paras:
        return None
    h1 = soup.find("h1")
    title = re.sub(r"\s+", " ", h1.get_text(" ")).strip() if h1 else ""
    head = paras[:8]
    kind = next((p for p in head if STATE_KINDS.match(p)), "")
    byline = any(surname.lower() in p.lower() and "secretary of state" in p.lower() for p in head)
    date = None
    for p in head:
        m = re.match(rf"^({MONTHS}) \d{{1,2}}, \d{{4}}$", p)
        if m:
            date = dt.datetime.strptime(p, "%B %d, %Y").date()
            break
    if not date:
        return None
    start = next((i + 1 for i, p in enumerate(paras[:10]) if re.match(rf"^({MONTHS}) \d{{1,2}}, \d{{4}}$", p)), 0)
    body = paras[start:]
    if kind.lower() in ("press statement", "statement", "op-ed") and byline:
        words = [p for p in body if len(p) > 40 and not re.match(r"^(Tags|Office of the Spokesman)$", p)]
        words = words[:words.index("###")] if "###" in words else words
    else:
        words = own_turns(body, full_names, min_turns=1, known=True)
    return {"url": url, "title": title or kind, "date": date, "kind": kind or "Remarks", "paras": words} if words else None


def state_gov(since, full_names, surname, fetch, fetch_fresh, log=print):
    urls = state_urls(since, fetch_fresh, log)
    log(f"    state.gov: {len(urls)} of the Secretary's interviews, remarks and statements listed since {since}")
    out = []
    for u in urls:
        html = fetch(u)
        if html:
            x = state_doc(html, u, full_names, surname)
            if x and x["date"] >= since:
                out.append(x)
    return out
