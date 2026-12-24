"""The daily job: collect new official records for active people, store them, summarize what's new, group shared
positions, define new glossary terms, export the site.

  python -m politiviews.daily --bulk data/billstatus [--download] [--no-ai] [--no-export] [--full-scan]

Bill data: --download fetches only the GovInfo files that changed since the last download, and only bills whose
content changed since the last run are scanned (see bulkcache.py). --full-scan rescans every bill.
--no-export skips writing site/index.html (on AWS the site reads its data from the read API instead).

Environment: DATABASE_URL (required), ANTHROPIC_API_KEY (for summaries, position groups and glossary definitions),
PV_MONTHLY_BUDGET (USD, default 10). Only people with people.active = true are collected. Everything is safe to rerun:
records already stored are skipped, position groups are rebuilt only for topics whose entries changed, and glossary
terms are defined once.
"""
import argparse
import datetime as dt
import os
import time
from pathlib import Path

from . import actions as A
from . import bulkcache
from . import glossary
from . import stances
from . import store
from . import summarize as SUM
from .export_site import export

ROOT = Path(__file__).resolve().parents[2]


def configure_actions(people):
    cfg = {}
    for p in people:
        c = {"name": p["name"]}
        if p["bioguide"]:
            c["bioguide"] = p["bioguide"]
        vp = store.spans(p, "Vice President")
        if vp:
            c["vp"] = vp[0]
        pres = [(o["start_date"].isoformat(), (o["end_date"] or dt.date(2100, 1, 1)).isoformat())
                for o in p["offices"] if o["title"] == "President" and o["start_date"]]
        if pres:
            c["president"] = pres
            c["fr_slug"] = p["fr_slug"]
        cfg[p["id"]] = c
    A.configure(cfg)


def collect_actions(con, bulk, log=print, full=False, people_config=None):
    rules = bulkcache.rules_id(people_config if people_config is not None else A.PEOPLE)
    only, current, note = bulkcache.plan(con, bulk, rules, full=full)
    log(note)
    titles = A.bill_title_index(bulk)
    found = A.scan_billstatus(bulk, log=lambda *a: None, only=only) if (only is None or only) else []
    bills = len(found)
    for k, p in A.PEOPLE.items():
        if p.get("president") and p.get("fr_slug"):
            found += A.federal_register(p["fr_slug"], k, p["president"], log=lambda *a: None)
    if any(p.get("vp") for p in A.PEOPLE.values()):
        found += A.tie_breakers(titles, log=lambda *a: None)
    if any(p.get("bioguide") for p in A.PEOPLE.values()):
        found += A.discharge_petitions(titles, congresses=(118, 119), log=lambda *a: None)
    new = 0
    with con.cursor() as cur:
        for x in found:
            kind, role = store.KIND_OF_ACTION.get(x["kind"], ("record", "actor"))
            sid = store.upsert_source(cur, x["url"], kind, x.get("record"), None, store.parse_date(x.get("iso")))
            store.link(cur, sid, x["who"], role)
            for t in x["_topics"]:
                r = store.upsert_entry(cur, x["who"], t, "did", x, sid, SUM.record_id(x))
                new += bool(r["inserted"])
    con.commit()
    bulkcache.mark(con, current, rules)     # only after the entries are stored
    log(f"actions: {len(found)} found ({bills} from bills), {new} new entries")
    return new


def summarize_new(con, bulk, budget, log=print):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        log("summaries: skipped (no ANTHROPIC_API_KEY)")
        return 0
    left = budget - store.spent_this_month(con)
    if left <= 0:
        log(f"summaries: monthly budget of ${budget:.2f} already used")
        return 0
    with con.cursor() as cur:
        cur.execute("""select e.id, e.kind, e.text, e.url, e.status, e.date_text as date, e.extra
                       from entries e left join summaries s on s.record_id = e.summary_id
                       where e.side='did' and e.summary_id is not null and s.record_id is null""")
        rows = cur.fetchall()
    if not rows:
        log("summaries: nothing new")
        return 0
    entries = [dict(kind=r["kind"], text=r["text"], url=r["url"], status=r["status"], date=r["date"],
                    sub=r["extra"].get("sub"), bill_url=r["extra"].get("bill_url")) for r in rows]
    spent = []
    want = {k for k in map(SUM.bill_key, entries) if k}
    made, _ = SUM.ensure_summaries(entries, SUM.crs_index(bulk, want), key, budget=left, log=log,
                                   cache=store.summary_cache(con), saver=store.summary_saver(con),
                                   on_spend=spent.append)
    if spent:
        store.log_spend(con, "summary", SUM.MODEL, sum(spent))
    return made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bulk", default=str(ROOT / "data" / "billstatus"))
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "site"))
    ap.add_argument("--no-export", action="store_true", help="don't write the full page (the API serves the data)")
    ap.add_argument("--full-scan", action="store_true", help="rescan every bill, not just the ones that changed")
    a = ap.parse_args()
    t0 = time.time()
    con = store.connect()
    store.apply_schema(con, ROOT / "db" / "schema_stances.sql")      # adds the position tables if missing
    glossary.apply_schema(con)                                       # adds the glossary tables if missing
    rid = store.start_run(con, "daily")
    people = store.active_people(con)
    print("active:", ", ".join(p["name"] for p in people))
    configure_actions(people)
    if a.download or not any(Path(a.bulk).glob("BILLSTATUS-*.zip")):
        A.download_bulk(a.bulk)
    budget = float(os.environ.get("PV_MONTHLY_BUDGET", "10"))
    stats = {"new_actions": collect_actions(con, a.bulk, full=a.full_scan)}
    stats["new_summaries"] = 0 if a.no_ai else summarize_new(con, a.bulk, budget)
    stats["position_topics_rebuilt"] = 0 if a.no_ai else stances.update(con, budget)
    if a.no_ai:
        glossary.seed(con)
        stats["glossary_candidates"] = glossary.find_candidates(con)
    else:
        stats.update(glossary.update(con, budget))
    stats["said"] = "statement collectors run separately (phase 2)"
    if not a.no_export:
        stats.update(export(con, ROOT / "site" / "template.html", Path(a.out)))
    stats["seconds"] = round(time.time() - t0)
    store.finish_run(con, rid, stats)
    print(stats)


if __name__ == "__main__":
    main()
