"""One-time move of everything already on the site into the database, so nothing collected so far is lost.

  python -m politiviews.import_site site/template.html [--summaries ~/.config/politiviews/summaries.jsonl]
"""
import argparse
import json
from pathlib import Path

from . import store
from .summarize import record_id

KIND_SOURCE = {"Wrote a bill": "bill", "Cosponsored a bill": "bill", "Signed into law": "bill", "Veto": "bill",
               "Amendment": "amendment", "Executive order": "order", "Proclamation": "proclamation",
               "Memorandum": "memorandum", "Tie-breaking vote": "tie_vote", "Discharge petition": "petition"}


def page_var(path, name, default=None):
    page = open(path, encoding="utf-8").read()
    line = next((l for l in page.split("\n") if l.startswith(f"var {name}=")), None)
    return json.loads(line[len(f"var {name}="):].rstrip().rstrip(";")) if line else default


def site_data(path):
    return page_var(path, "DATA")


def import_stances(cur, stances, ids):
    """Copy the page's position groups into the database. ids maps (person, topic, 's'|'d', index) -> entry id."""
    n = 0
    for topic, groups in (stances or {}).items():
        cur.execute("select count(*) as n from stance_groups where topic_key=%s", (topic,))
        if cur.fetchone()["n"]:
            continue                                  # already in the database; never overwrite
        for i, g in enumerate(groups):
            members = {m["id"]: [ids[(m["id"], topic, "s", k)] for k in m.get("s", []) if (m["id"], topic, "s", k) in ids]
                       + [ids[(m["id"], topic, "d", k)] for k in m.get("d", []) if (m["id"], topic, "d", k) in ids]
                       for m in g["members"]}
            members = {p: v for p, v in members.items() if v}
            if len(members) < 2:
                continue
            cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, model)
                           values (%s,%s,%s,%s,%s,%s,'imported') returning id""",
                        (topic, g.get("sub"), g["label"], g.get("desc"), i, g.get("status") or "ai_unreviewed"))
            gid = cur.fetchone()["id"]
            for pid, eids in members.items():
                cur.execute("insert into stance_members(group_id, person_id, entry_ids) values (%s,%s,%s)", (gid, pid, eids))
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("site")
    ap.add_argument("--summaries", default="")
    a = ap.parse_args()
    con = store.connect()
    data = site_data(a.site)
    n = {"said": 0, "did": 0, "summaries": 0, "position_groups": 0}
    ids = {}
    with con.cursor() as cur:
        cur.execute("select id from people")
        known = {r["id"] for r in cur.fetchall()}
        cur.execute("select key from topics")
        topics = {r["key"] for r in cur.fetchall()}
        for who, p in data.items():
            if who not in known:
                continue
            if p.get("bio"):
                cur.execute("update people set bio=coalesce(bio,%s) where id=%s", (p["bio"], who))
            for t, e in p["topics"].items():
                if t not in topics:
                    continue
                store.set_position(cur, who, t, e.get("key"), e.get("summary"))
                for i, x in enumerate(e["said"]):
                    sid = store.upsert_source(cur, x["url"], "statement", x.get("where"), x.get("src"))
                    store.link(cur, sid, who, "speaker")
                    ids[(who, t, "s", i)] = store.upsert_entry(cur, who, t, "said", x, sid)["id"]
                    n["said"] += 1
                for i, x in enumerate(e["did"]):
                    kind = x.get("kind") or ("Vote" if x.get("sub") else None)
                    x = dict(x, kind=kind)
                    sk = KIND_SOURCE.get(kind, "vote" if x.get("sub") else "record")
                    sid = store.upsert_source(cur, x["url"].split("#")[0], sk, x.get("record"))
                    store.link(cur, sid, who, store.KIND_OF_ACTION.get(kind, (None, "actor"))[1])
                    ids[(who, t, "d", i)] = store.upsert_entry(cur, who, t, "did", x, sid, record_id(x))["id"]
                    n["did"] += 1
                    if x.get("ai_explain") and record_id(x):
                        cur.execute("""insert into summaries(record_id, summary, basis, model) values (%s,%s,%s,'imported')
                                       on conflict do nothing""", (record_id(x), x["ai_explain"], x.get("ai_basis")))
        n["position_groups"] = import_stances(cur, page_var(a.site, "STANCES", {}), ids)
    con.commit()
    if a.summaries and Path(a.summaries).expanduser().exists():
        save = store.summary_saver(con)
        for line in open(Path(a.summaries).expanduser(), encoding="utf-8"):
            save(json.loads(line))
            n["summaries"] += 1
    print(n)


if __name__ == "__main__":
    main()
