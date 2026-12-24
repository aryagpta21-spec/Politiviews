"""Build the site's data from the database and write site/index.html (from site/template.html) and site/site-data.json.

  python -m politiviews.export_site
"""
import json
from pathlib import Path

from . import store

COLOR = {"Democratic": ("var(--ca)", "#fff"), "Republican": ("var(--cb)", "#fff"), "Libertarian": ("var(--cc)", "#2B2310")}
STRENGTH = {"Vetoed": 5.5, "Became law": 5, "Signed": 5, "Tie-breaking vote": 5, "Signed into law": 4.5,
            "Implemented": 4.5, "Amendment adopted": 4, "Passed Congress": 4, "Passed House": 3.5, "Passed Senate": 3.5,
            "Filed petition": 3.5, "Signed petition": 3, "Amendment rejected": 3, "Voted yes": 2.5, "Voted no": 2.5,
            "Reported by committee": 2.5, "Proposed": 1.5, "Introduced": 1.5, "Did not vote": 0}
MAX_DID = 60          # per person and topic on the site; everything stays in the database
NONE_SAID = "No statement on this topic found in the sources collected so far."
NONE_DID = "No official action on this topic found in the records collected so far."


def said_item(r):
    x = {"id": r["id"], "tags": r["subtopics"], "ctx": r["context"], "text": r["text"], "date": r["date_text"],
         "url": r["url"]}
    for k in ("where", "src", "link"):
        if r["extra"].get(k):
            x[k] = r["extra"][k]
    return x


def did_item(r):
    x = {"id": r["id"], "tags": r["subtopics"], "kind": r["kind"], "text": r["text"], "date": r["date_text"],
         "status": r["status"], "url": r["url"]}
    for k in ("record", "sub", "bill_url", "note", "court", "explain", "quote_explain"):
        if r["extra"].get(k):
            x[k] = r["extra"][k]
    if r["summary"]:
        x["ai_explain"], x["ai_basis"] = r["summary"], r["basis"]
        x.pop("explain", None)
        x.pop("quote_explain", None)
    if not x["kind"]:
        x.pop("kind")
    return x


def load_stances(con):
    """Visible position groups with their members' entry ids, or [] if the tables don't exist yet."""
    with con.cursor() as cur:
        cur.execute("select to_regclass('stance_groups') is not null as ok")
        if not cur.fetchone()["ok"]:
            return []
        cur.execute("""select g.*, coalesce(json_agg(json_build_object('person', m.person_id, 'ids', m.entry_ids))
                         filter (where m.person_id is not null), '[]') as members
                       from stance_groups g left join stance_members m on m.group_id = g.id
                       where not g.hidden group by g.id order by g.topic_key, g.sort, g.id""")
        return cur.fetchall()


def load_glossary(con):
    """[[term, definition], ...] from the glossary table, or [] if it doesn't exist yet."""
    with con.cursor() as cur:
        cur.execute("select to_regclass('glossary') is not null as ok")
        if not cur.fetchone()["ok"]:
            return []
        cur.execute("select term, definition from glossary where not hidden order by lower(term)")
        return [[r["term"], r["definition"]] for r in cur.fetchall()]


def build(con):
    people = store.active_people(con)
    with con.cursor() as cur:
        cur.execute("""select e.*, s.summary, s.basis from entries e
                       left join summaries s on s.record_id = e.summary_id and s.summary <> ''
                       join people p on p.id = e.person_id and p.active
                       where not e.hidden order by e.entry_date desc nulls last, e.id""")
        rows = cur.fetchall()
        cur.execute("select * from positions")
        pos = {(r["person_id"], r["topic_key"]): r for r in cur.fetchall()}
    groups = load_stances(con)
    cited = {i for g in groups for m in g["members"] for i in m["ids"]}
    C, DATA, WHERE = [], {}, {}
    for p in people:
        c, ct = COLOR.get(p["party"], ("var(--muted)", "#fff"))
        C.append({"id": p["id"], "name": p["name"], "party": p["party"], "c": c, "ct": ct, "al": p["aliases"]})
        DATA[p["id"]] = {"bio": p["bio"] or "", "topics": {}}
    for r in rows:
        tp = DATA[r["person_id"]]["topics"].setdefault(r["topic_key"], {"said": [], "did": []})
        tp[r["side"]].append(r)
    for (pid, t), q in pos.items():
        if pid in DATA:
            DATA[pid]["topics"].setdefault(t, {"said": [], "did": []})
    for pid, p in DATA.items():
        for t, tp in p["topics"].items():
            did = sorted(tp["did"], key=lambda r: (STRENGTH.get(r["status"], 2), str(r["entry_date"] or "")), reverse=True)
            did = did[:MAX_DID] + [r for r in did[MAX_DID:] if r["id"] in cited]   # never drop an action a group cites
            for i, r in enumerate(tp["said"]):
                WHERE[r["id"]] = ("s", i)
            for i, r in enumerate(did):
                WHERE[r["id"]] = ("d", i)
            q = pos.get((pid, t)) or {}
            key = q.get("key_point") or ("No statement on this topic collected yet. Official actions are listed under Done."
                                         if not tp["said"] else "")
            p["topics"][t] = {"key": key, "summary": q.get("summary") or "", "said": [said_item(r) for r in tp["said"]],
                              "did": [did_item(r) for r in did], "noneSaid": NONE_SAID, "noneDid": NONE_DID}
    C.sort(key=lambda x: (x["party"], x["name"].split()[-1]))
    return C, DATA, stance_data(groups, WHERE, DATA)


def stance_data(groups, where, data):
    """{topic: [group]} for the site. Each member points at items by position: {"id": person, "s": [i], "d": [i]}."""
    out = {}
    for g in groups:
        members = []
        for m in g["members"]:
            if m["person"] not in data:
                continue
            s = [where[i][1] for i in m["ids"] if where.get(i, ("",))[0] == "s"]
            d = [where[i][1] for i in m["ids"] if where.get(i, ("",))[0] == "d"]
            if s or d:
                members.append({"id": m["person"], "s": s, "d": d})
        if len(members) < 2:
            continue
        x = {"label": g["title"], "desc": g["description"] or "", "sub": g["subtopic"], "status": g["label"],
             "members": members}
        if g["reviewer"]:
            x["reviewer"], x["reviewed"] = g["reviewer"], g["reviewed_at"].date().isoformat() if g["reviewed_at"] else ""
        out.setdefault(g["topic_key"], []).append(x)
    return out


def inject(template, C, DATA, STANCES=None, GLOSS=None):
    page = open(template, encoding="utf-8").read().split("\n")
    i = next(i for i, l in enumerate(page) if l.startswith("var C="))
    j = next(i for i, l in enumerate(page) if l.startswith("var DATA="))
    page[i] = "var C=" + json.dumps(C, ensure_ascii=False) + ";"
    page[j] = "var DATA=" + json.dumps(DATA, ensure_ascii=False) + ";"
    k = next((i for i, l in enumerate(page) if l.startswith("var STANCES=")), None)
    if k is not None:                                   # templates from before the "By position" view have no line
        page[k] = "var STANCES=" + json.dumps(STANCES or {}, ensure_ascii=False) + ";"
    g = next((i for i, l in enumerate(page) if l.startswith("var GLOSS_AUTO=")), None)
    if g is not None and GLOSS:                         # glossary terms; the page shows each only where it is used
        page[g] = "var GLOSS_AUTO=" + json.dumps(GLOSS, ensure_ascii=False) + ";"
    return "\n".join(page)


def fingerprint(con):
    """A short hash of everything the read API serves. Equal before and after a job means visitors would see no
    change, so the job can leave the CloudFront caches alone."""
    import hashlib
    C, DATA, STANCES = build(con)
    body = json.dumps([C, DATA, STANCES, load_glossary(con)], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def export(con, template, out_dir):
    C, DATA, STANCES = build(con)
    GLOSS = load_glossary(con)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json.dump({"C": C, "DATA": DATA, "STANCES": STANCES, "GLOSS": GLOSS},
              open(out_dir / "site-data.json", "w", encoding="utf-8"), ensure_ascii=False)
    html = inject(template, C, DATA, STANCES, GLOSS)
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    n = sum(len(t["said"]) + len(t["did"]) for p in DATA.values() for t in p["topics"].values())
    return {"people": len(C), "entries_on_site": n, "position_groups": sum(len(v) for v in STANCES.values()),
            "glossary_terms": len(GLOSS), "site_bytes": len(html)}


def main():
    import sys
    if sys.argv[1:] == ["--fingerprint"]:
        print(fingerprint(store.connect()))
        return
    root = Path(__file__).resolve().parents[2]
    print(export(store.connect(), root / "site" / "template.html", root / "site"))


if __name__ == "__main__":
    main()
