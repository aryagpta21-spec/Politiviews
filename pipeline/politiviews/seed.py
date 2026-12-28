"""Load people, offices and topics into the database (safe to rerun), and turn people on or off.

The nightly job runs this before each update, so a change to db/seed.json reaches the database once it's merged.
A person's optional "active": true/false in seed.json switches collection on or off for them; without it, people
keep their current setting (new people start on if they're in LAUNCH).

  python -m politiviews.seed                       # schema + seed data from db/seed.json
  python -m politiviews.seed --activate d,r,vance  # switch collection on for these people
  python -m politiviews.seed --deactivate l
"""
import argparse
import datetime as dt
import json
import re
from pathlib import Path

from . import actions as A
from . import store

ROOT = Path(__file__).resolve().parents[2]
LAUNCH = ["d", "jeffries", "aoc", "schumer", "mjohnson", "t000250", "r", "vance"]


def parse_office(s):
    """'U.S. Senator from California (2017–2021)' -> fields. Nominations are not offices."""
    m = re.match(r"(.+?) \((\d{4})–(\d{4}|present)\)$", s)
    if not m:
        return None
    title, a, b = m.groups()
    jur = None
    jm = re.search(r" from (.+)$", title)
    if jm:
        jur, title = jm.group(1), title[:jm.start()]
    level = ("local" if re.search(r"District Attorney|Mayor|City Council", title) else
             "state" if re.search(r"State|Assembly|Attorney General|Louisiana House|Governor", title) else "federal")
    return {"title": title, "jurisdiction": jur, "level": level, "start_date": dt.date(int(a), 1, 1),
            "end_date": None if b == "present" else dt.date(int(b), 1, 1)}


# exact start/end dates for the offices that decide which records are attributed to whom
EXACT = {("d", "Vice President"): ("2021-01-20", "2025-01-20"),
         ("vance", "Vice President"): ("2025-01-20", None),
         ("r", "President", 2017): ("2017-01-20", "2021-01-20"),
         ("r", "President", 2025): ("2025-01-20", None)}


def seed(con, data):
    with con.cursor() as cur:
        for i, t in enumerate(data["topics"]):
            cur.execute("""insert into topics(key, label, primer, icon, sort) values (%s,%s,%s,%s,%s)
                           on conflict (key) do update set label=excluded.label, primer=excluded.primer,
                           icon=excluded.icon, sort=excluded.sort""",
                        (t["key"], t["label"], t["primer"], t["icon"], t["sort"]))
            for j, s in enumerate(t["subs"]):
                cur.execute("insert into subtopics values (%s,%s,%s) on conflict do nothing", (t["key"], s, j))
            for w in t["words"]:
                cur.execute("insert into topic_rules values (%s,'search_word',%s) on conflict do nothing", (t["key"], w))
            rule = A.TOPICS.get(t["key"])
            if rule:
                for area in rule["areas"]:
                    cur.execute("insert into topic_rules values (%s,'policy_area',%s) on conflict do nothing", (t["key"], area))
                cur.execute("insert into topic_rules values (%s,'word',%s) on conflict do nothing", (t["key"], rule["words"]))
        for p in data["people"]:
            known = A.PEOPLE.get(p["id"], {})
            wanted = p.get("active")                    # None: leave as it is
            cur.execute("""insert into people(id, name, party, bioguide, fr_slug, aliases, active)
                           values (%s,%s,%s,%s,%s,%s,%s)
                           on conflict (id) do update set name=excluded.name, party=excluded.party,
                             bioguide=coalesce(excluded.bioguide, people.bioguide),
                             fr_slug=coalesce(excluded.fr_slug, people.fr_slug), aliases=excluded.aliases,
                             active=coalesce(%s, people.active)""",
                        (p["id"], p["name"], p["party"], known.get("bioguide"), known.get("fr_slug"),
                         p.get("al") or [], wanted if wanted is not None else p["id"] in LAUNCH, wanted))
            if p.get("bio"):                            # a one-line bio for people added after launch
                cur.execute("update people set bio=%s where id=%s and coalesce(bio,'')=''", (p["bio"], p["id"]))
            cur.execute("delete from offices where person_id=%s", (p["id"],))
            for s in data["offices"].get(p["id"], []):
                o = parse_office(s)
                if not o:
                    continue
                ex = EXACT.get((p["id"], o["title"])) or EXACT.get((p["id"], o["title"], o["start_date"].year))
                if ex:
                    o["start_date"] = dt.date.fromisoformat(ex[0])
                    o["end_date"] = dt.date.fromisoformat(ex[1]) if ex[1] else None
                cur.execute("""insert into offices(person_id, title, jurisdiction, level, start_date, end_date)
                               values (%s,%s,%s,%s,%s,%s)""",
                            (p["id"], o["title"], o["jurisdiction"], o["level"], o["start_date"], o["end_date"]))
    con.commit()


def set_active(con, ids, on):
    with con.cursor() as cur:
        cur.execute("update people set active=%s where id = any(%s)", (on, ids))
    con.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--activate", default="")
    ap.add_argument("--deactivate", default="")
    a = ap.parse_args()
    con = store.connect()
    if a.activate or a.deactivate:
        if a.activate:
            set_active(con, a.activate.split(","), True)
        if a.deactivate:
            set_active(con, a.deactivate.split(","), False)
    else:
        store.apply_schema(con, ROOT / "db" / "schema.sql")
        store.apply_schema(con, ROOT / "db" / "schema_stances.sql")
        seed(con, json.load(open(ROOT / "db" / "seed.json", encoding="utf-8")))
    with con.cursor() as cur:
        cur.execute("select id, name, active from people order by active desc, name")
        for r in cur.fetchall():
            print(("ON " if r["active"] else "off"), r["id"], r["name"])


if __name__ == "__main__":
    main()
