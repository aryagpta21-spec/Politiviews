"""Said miner: turn transcripts into ranked, verified quote candidates per topic.

Every quote is an exact substring of one paragraph spoken by the person (checked again at the end).
Topic: weighted keyword rules (strong/weak words, exclusions). Quality: stance and specificity signals.
"""
import re, json, html, hashlib, collections
from datetime import datetime

try:
    from .topics import W
except ImportError:
    from topics import W
TOPICS = {k: {'words': v.split('|')} for k, v in W.items()}

# --- topic rules -------------------------------------------------------------
WEAK = {'vote','election','elections','war','wars','military','defense','families','working families','drug','drugs',
        'tax','taxes','jobs','prices','economy','economic','health','insurance','school','schools','media','race','gay',
        'trade','manufacturing','farm','energy','environment','tech','technology','privacy','retirement','seniors',
        'budget','waste','debt','border','oversight','investigation','investigations','judges','democracy','nuclear',
        'gas','oil','wind','solar','college','teachers','rent','families','duties','imports','exports','raids','visa','visas'}
CASE = {'ice':'ICE','aca':'ACA','va':'VA','ai':'AI','dei':'DEI','irs':'IRS','cdc':'CDC','fda':'FDA','epa':'EPA',
        'snap':'SNAP','roe':'Roe','nato':'NATO','daca':'DACA','doge':'DOGE','evs':'EVs','lgbt':'LGBT','lgbtq':'LGBTQ'}
DROP = {'trans','weed','the wall','duties','raids','waste','race','wind','tech','oil'}   # too ambiguous alone
EXTRA = {'energy':['natural gas','oil and gas','clean energy','green new deal','paris agreement','paris climate','coal'],
         'veterans':['department of veterans affairs','veterans affairs'],
         'foreign':['ukraine','zelenskyy','zelensky','china','xi jinping','iran','hezbollah','houthis','afghanistan'],
         'trade':['tariff','tariffs','trade deal','trade deficit','usmca'],
         'lgbtq':['transgender','gay marriage','same-sex','marriage equality'],
         'civil':['civil rights','voting rights','racial justice','equal rights'],
         'guns':['gun violence','assault weapons','red flag','nra'],
         'abortion':['reproductive freedom','reproductive health','planned parenthood','dobbs decision','dobbs v. jackson'],
         'health':['affordable care act','prescription drug','drug prices','medical debt','insulin'],
         'crime':['public safety','murder','homicide'],
         'tech':['artificial intelligence','big tech'],
         'spending':['continuing resolution','omnibus'],
         'democracy':['the constitution','rule of law','peaceful transfer','january 6th','insurrection'],
         'israel':['october 7th','october 7'],
         'agriculture':['farmers','ranchers','farm bill']}

def topic_rules():
    rules = {}
    for k, t in TOPICS.items():
        ws = [w for w in t['words'] if w not in DROP] + EXTRA.get(k, [])
        pats = []
        for w in set(ws):
            weight = 1 if w in WEAK else 2
            if w in CASE:
                pats.append((re.compile(r'(?<!Phil )(?<![A-Za-z])' + re.escape(CASE[w]) + r'(?![A-Za-z])'), weight))
            else:
                pats.append((re.compile(r'\b' + re.escape(w).replace(r'\ ', r'[\s-]') + r'\b', re.I), weight))
        rules[k] = pats
    return rules
RULES = topic_rules()

def topics_of(text):
    sc = {}
    for k, pats in RULES.items():
        s = sum(w for p, w in pats if p.search(text))
        if s >= 2:
            sc[k] = s
    return sc

# --- quality ---------------------------------------------------------------
STANCE = re.compile(r"\b(I will|I'll|I won't|I would|I support|I oppose|I believe|I think|I've (?:always )?(?:said|fought|supported|opposed)|we must|we need to|we should|we will|we're going to|we are going to|I'm going to|I am going to|should|must|will never|will not|never|my plan|our plan|my administration|I signed|I'll sign|I will sign|veto|ban|protect|cut|lower|raise|end|fight|stand with|oppose|support)\b", re.I)
SPECIFIC = re.compile(r"\b(\d[\d,.]*\s?(?:percent|%|billion|million|trillion|dollars)?|\$\d|law|bill|Congress|Senate|House|Supreme Court|tax|tariff|Medicare|Medicaid|Social Security|border|abortion|Roe|NATO|China|Russia|Ukraine|Israel|Gaza|Iran)\b")
JUNK = re.compile(r"(applause|laughter|inaudible|crosstalk|thank you|thanks so much|good (?:morning|afternoon|evening)|God bless|please (?:have a )?seat|how are you|I want to thank|let me thank|give it up|round of applause|happy birthday|it's great to be|it is great to be|great to be (?:back|here)|I'm (?:so )?(?:honored|thrilled|excited) to)", re.I)

def quality(q):
    words = len(q.split())
    s = 0.0
    s += 2.0 * len(STANCE.findall(q)) ** 0.5
    s += 1.0 * min(len(SPECIFIC.findall(q)), 4) ** 0.5
    if q.rstrip().endswith('?'): s -= 3
    if JUNK.search(q): s -= 4
    if words < 12: s -= 2
    if words > 60: s -= (words - 60) / 10
    if q.count('--') + q.count('—') > 3: s -= 1
    if re.search(r'\b(um|uh|you know)\b', q, re.I): s -= 1
    if re.match(r'^(And|But|So|Because|Which|That|Now|Well|Look),?\s', q): s -= 0.3
    if q[0].islower(): s -= 3
    first = len(re.findall(r"\b(I|I'm|I've|I'll|we|we're|we've|we'll|our|my|us)\b", q))
    third = len(re.findall(r"\b(he|she|his|her|him)\b", q, re.I))
    if first == 0 and not re.search(r'\b(must|should|need to|will)\b', q): s -= 3
    if third > first: s -= 2
    if TRIBUTE.search(q): s -= 4
    if OPP.search(q): s -= 2.5
    return s

TRIBUTE = re.compile(r"(passed away|condolences|our prayers|thoughts and prayers|rest in peace|her legacy|his legacy|life and legacy|mourn|congratulat|happy (?:new year|holidays|thanksgiving)|birthday)", re.I)
OPP = re.compile(r"\b(they want|they'd|the Democrats want|Democrats want|Republicans want|their plan|they're going to|they would)\b", re.I)
SENT = re.compile(r'(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bSt\.)(?<!\bMrs\.)(?<=[.!?])["”]?\s+(?=["“A-Z])')

def sentences(p):
    p = re.sub(r'\s*\((?:Applause|Laughter|Cheers)[^)]*\)\s*', ' ', p).strip()
    p = re.sub(r'\s*\[(?:Applause|Laughter)[^\]]*\]\s*', ' ', p).strip()
    return [s.strip() for s in SENT.split(p) if s.strip()], p

def windows(par):
    sents, clean = sentences(par)
    out = []
    for i in range(len(sents)):
        for n in (1, 2, 3):
            q = ' '.join(sents[i:i + n])
            if i + n > len(sents): break
            w = len(q.split())
            if 12 <= w <= 70 and q in clean:
                out.append(q)
    return out, clean

def norm(q):
    return re.sub(r'[^a-z0-9 ]', '', q.lower())

def shingles(q, k=3):
    w = norm(q).split()
    return {' '.join(w[i:i + k]) for i in range(max(1, len(w) - k + 1))}

def mine(docs, per_topic=15, existing=()):
    """docs: [{url,title,date,where,src,ctx_lead,paras:[text spoken by the person]}].
    Returns {topic: [said items]} ranked, deduped, verified."""
    cands = collections.defaultdict(list)
    for d in docs:
        for par in d['paras']:
            ws, clean = windows(par)
            for q in ws:
                first = SENT.split(q)[0]
                tp = {k: v for k, v in topics_of(q).items() if k in topics_of(first)}
                if not tp: continue
                qs = quality(q)
                if qs < 1.5: continue
                for k, s in tp.items():
                    cands[k].append((qs + 0.6 * min(s, 6), q, d, clean))
    seen_global = [shingles(e) for e in existing]
    out = {}
    for k, lst in cands.items():
        lst.sort(key=lambda x: -x[0])
        picked, used_docs, sh = [], set(), list(seen_global)
        for sc, q, d, clean in lst:
            if d['url'] in used_docs: continue
            s = shingles(q)
            if any(len(s & o) / max(1, min(len(s), len(o))) > 0.3 for o in sh): continue
            assert q in clean
            picked.append({'score': round(sc, 2), 'q': q, 'd': d})
            used_docs.add(d['url']); sh.append(s)
            if len(picked) >= per_topic: break
        out[k] = picked
    return out
