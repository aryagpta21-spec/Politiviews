"""Glossary upkeep for the nightly job: notice hard terms in the site's summaries and action text, and draft a plain,
neutral definition for new ones (AI, within the monthly budget). The site shows a term only when it appears on the site.

  python -m politiviews.glossary            # seed + find + define, then print what changed
"""
import json
import os
import re
from collections import Counter
from pathlib import Path

import requests

from . import store

ROOT = Path(__file__).resolve().parents[2]
API = "https://api.anthropic.com/v1/messages"
MODEL = os.environ.get("PV_SUMMARY_MODEL", "claude-haiku-5-5")
PRICE = {"in": 1.0 / 1e6, "out": 5.0 / 1e6}       # rough, for the budget stop only
MAX_NEW_PER_RUN = 15

ACRONYM = re.compile(r"(?<![A-Za-z0-9.])([A-Z][A-Z0-9]{1,5}(?:-[A-Z0-9]{1,3})?)(?![A-Za-z0-9])")
PHRASE = re.compile(r"\b(Section \d{2,4}|Title [IVXL]+|Part [A-D])\b")
# not worth defining: states, common abbreviations, bill and record prefixes, roman numerals, units
SKIP = set("""U.S US USA AM PM TV OK AI II III IV VI VII VIII IX XI XII FY HR S SJ HJ RES CON PL ID NO MS DC AL AK AZ AR CA CO CT DE FL GA
HI IA IL IN KS KY LA MA MD ME MI MN MO MT NC ND NE NH NJ NM NV NY OH OR PA RI SC SD TN TX UT VA VT WA WI WV WY GOP DEM REP
COVID CEO LLC INC CO2 GDP USD JR SR DR MR MRS""".split())

PROMPT = """You write glossary entries for a nonpartisan civic website about U.S. politics.

Term: {term}
Where it appears on the site: "{example}"

Write one or two plain sentences, at most 35 words, saying what this term means in U.S. government or policy.
Neutral wording only: no opinions and no claims about whether something is good or bad. Spell out an acronym first.
If it is a person's initials, a typo, or not a real government or policy term, reply exactly: SKIP

Reply with the definition only."""


def apply_schema(con):
    store.apply_schema(con, ROOT / "db" / "schema_glossary.sql")


def seed(con):
    rows = json.load(open(ROOT / "db" / "glossary_seed.json", encoding="utf-8"))
    with con.cursor() as cur:
        for term, definition in rows:
            cur.execute("""insert into glossary(term, definition, source) values (%s,%s,'seed')
                           on conflict (term) do nothing""", (term, definition))
    con.commit()
    return len(rows)


def site_text(con):
    with con.cursor() as cur:
        cur.execute("""select e.text, e.context, e.extra->>'sub' as sub, s.summary
                       from entries e join people p on p.id = e.person_id and p.active
                       left join summaries s on s.record_id = e.summary_id where not e.hidden""")
        return [" ".join(filter(None, (r["text"], r["context"], r["sub"], r["summary"]))) for r in cur.fetchall()]


def find_candidates(con, core_terms=()):
    """Acronyms and section/title references used on the site that have no definition yet."""
    with con.cursor() as cur:
        cur.execute("select lower(term) as t from glossary")
        known = {r["t"] for r in cur.fetchall()} | {t.lower() for t in core_terms}
    uses, example = Counter(), {}
    for text in site_text(con):
        for m in list(ACRONYM.finditer(text)) + list(PHRASE.finditer(text)):
            term = m.group(1)
            if term in SKIP or term.lower() in known or re.fullmatch(r"[IVXL]+", term):
                continue
            uses[term] += 1
            if term not in example:
                a, b = max(0, m.start() - 120), min(len(text), m.end() + 120)
                example[term] = text[a:b].strip()
    with con.cursor() as cur:
        for term, n in uses.items():
            if n < 2:                                # one stray mention isn't worth a definition yet
                continue
            cur.execute("""insert into glossary_candidates(term, example, uses) values (%s,%s,%s)
                           on conflict (term) do update set uses = excluded.uses""", (term, example[term], n))
    con.commit()
    return sum(1 for n in uses.values() if n >= 2)


def ask(key, term, example):
    r = requests.post(API, timeout=60, headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                                                 "content-type": "application/json"},
                      json={"model": MODEL, "max_tokens": 200, "thinking": {"type": "disabled"},
                            "messages": [{"role": "user", "content": PROMPT.format(term=term, example=example[:400])}]})
    if not r.ok:
        raise RuntimeError(f"API error {r.status_code}: {r.text[:200]}")
    j = r.json()
    text = "".join(c.get("text", "") for c in j.get("content", [])).strip()
    u = j.get("usage", {})
    return text, u.get("input_tokens", 0) * PRICE["in"] + u.get("output_tokens", 0) * PRICE["out"]


def define_new(con, budget, log=print):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        log("glossary: no ANTHROPIC_API_KEY, skipping new definitions")
        return 0
    left = budget - store.spent_this_month(con)
    if left <= 0:
        log("glossary: monthly budget used")
        return 0
    with con.cursor() as cur:
        cur.execute("select term, example from glossary_candidates where status='new' order by uses desc limit %s",
                    (MAX_NEW_PER_RUN,))
        todo = cur.fetchall()
    made, spent = 0, 0.0
    for r in todo:
        if spent >= left:
            break
        text, cost = ask(key, r["term"], r["example"] or "")
        spent += cost
        ok = text and text != "SKIP" and len(text.split()) <= 45
        with con.cursor() as cur:
            if ok:
                cur.execute("""insert into glossary(term, definition, source, example) values (%s,%s,'ai',%s)
                               on conflict (term) do nothing""", (r["term"], text, r["example"]))
                made += 1
            cur.execute("update glossary_candidates set status=%s where term=%s", ("defined" if ok else "skipped", r["term"]))
        con.commit()
    if spent:
        store.log_spend(con, "glossary", MODEL, spent)
    log(f"glossary: {made} new definitions (about ${spent:.2f})")
    return made


def for_site(con):
    """[[term, definition], ...] for the page's GLOSS_AUTO list. The page shows each one only where it is used."""
    with con.cursor() as cur:
        cur.execute("select term, definition from glossary where not hidden order by lower(term)")
        return [[r["term"], r["definition"]] for r in cur.fetchall()]


def update(con, budget, log=print):
    apply_schema(con)
    seed(con)
    found = find_candidates(con)
    made = define_new(con, budget, log)
    return {"glossary_candidates": found, "glossary_new": made}


def main():
    from . import settings
    con = store.connect()
    print(update(con, settings.apply(con)["monthly_budget_usd"]))


if __name__ == "__main__":
    main()
