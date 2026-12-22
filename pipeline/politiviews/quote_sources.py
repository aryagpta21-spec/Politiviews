import re, html, json, hashlib, os
from datetime import datetime, date
from bs4 import BeautifulSoup

LOWER = set("a an the at in on of for to and with during after before about by from into via as campaign event events rally roundtable round table conversation moderated reception summit meeting meetings conference discussion tour fundraiser luncheon dinner breakfast visit celebration ceremony signing announcing announcement exchange reporters press briefing bilateral virtual call video message remarks town hall hall forum panel gathering memorial convention".split())

def nice_event(title):
    t = re.sub(r'^(?:Video )?(?:Remarks|Statement|Address|Interview|Keynote|Opening Remarks)\b.*?(?=\b(?:at|in|on|during|to|with|for|before|after|announcing|upon)\b)', '', title, count=1).strip()
    if t == title: return ''
    words = t.split()
    out = [w if (w.strip('",“”').lower() not in LOWER or i == 0 and False) else w.lower() for i, w in enumerate(words)]
    return ' '.join(out).rstrip('.')

def app_parse(raw, labels):
    soup = BeautifulSoup(raw, 'html.parser')
    h1 = soup.select_one('h1'); title = h1.get_text(' ', strip=True) if h1 else ''
    de = soup.select_one('.date-display-single')
    try: d = datetime.strptime(de.get_text(strip=True), '%B %d, %Y').date()
    except Exception: d = None
    body = soup.select_one('.field-docs-content')
    if not body: return None
    paras, cur, any_label = [], None, False
    for el in body.find_all('p'):
        text = re.sub(r'\s+', ' ', el.get_text()).strip()
        if not text: continue
        lab = None
        m = re.match(r"^([A-Z][A-Z .'\-]{1,40}):\s", text)
        if m: lab = m.group(1).strip()
        else:
            first = next((c for c in el.children if not (isinstance(c, str) and not c.strip())), None)
            if first is not None and not isinstance(first, str) and first.name in ('i', 'em', 'b', 'strong'):
                l = first.get_text(' ', strip=True)
                if not l.startswith('[') and re.search(r'[.:]$', l) and len(l) <= 45: lab = l.rstrip('.:').strip()
        if lab:
            any_label = True
            cur = 'me' if lab.upper() in labels else 'other'
            text = text[len(m.group(0)):] if m else re.sub(r'^' + re.escape(first.get_text(' ', strip=True)) + r'\s*', '', text)
        paras.append((cur, text))
    if not any_label: paras = [('me', t) for _, t in paras]
    return {'title': title, 'date': d, 'paras': [t for w, t in paras if w == 'me']}

DCPD_LABEL = re.compile(r"^(Q|The President|The Vice President|(?:(?:[A-Z][\w'’.\-]*|of|the|and|for|de|van|von|al)\s){1,9}(?:[A-Z][\w'’.\-]*|of|the|and|for|de|van|von|al))\.\s+(?=[\"“A-Z0-9\[—])")
META = re.compile(r"^(DCPD Number|Categories|Subjects|Names|Locations|NOTE):")

def dcpd_parse(raw):
    soup = BeautifulSoup(raw, 'html.parser')
    ps = [re.sub(r'\s+', ' ', p.get_text()).strip() for p in soup.find_all(['p', 'h1'])]
    ps = [p for p in ps if p]
    if len(ps) < 4:
        pre = soup.find('pre')
        if not pre: return None
        txt = pre.get_text()
        ps = [re.sub(r'\s+', ' ', x).strip() for x in re.split(r'\n\s*\n', txt) if x.strip()]
    # find title/date
    d = None; title = ''
    for i, p in enumerate(ps[:8]):
        try:
            d = datetime.strptime(p, '%B %d, %Y').date(); title = ps[i - 1] if i else ''; body = ps[i + 1:]; break
        except ValueError: pass
    if d is None: return None
    out, cur = [], 'me'
    for p in body:
        if META.match(p): break
        m = DCPD_LABEL.match(p)
        if m and len(m.group(1)) <= 70:
            cur = 'me' if m.group(1) == 'The President' else 'other'
            p = p[m.end():]
        if p.startswith('[') and p.endswith(']'): continue
        if cur == 'me': out.append(p)
    return {'title': title, 'date': d, 'paras': out}

def ctx_line(role, title, ds):
    t = title.lower()
    if t.startswith('statement') or 'statement' in t[:40]: verb = 'issued a written statement'
    elif 'interview' in t: verb = 'said this in an interview'
    elif 'debate' in t: verb = 'said this during a debate'
    elif 'news conference' in t or 'press conference' in t: verb = 'said this at a news conference'
    elif 'exchange with reporters' in t or 'gaggle' in t: verb = 'said this to reporters'
    elif 'address' in t[:12]: verb = 'said this in an address'
    elif 'op-ed' in t: verb = 'wrote this in an opinion article'
    else: verb = 'said this in remarks'
    return f"{role} {verb} on {ds}."
