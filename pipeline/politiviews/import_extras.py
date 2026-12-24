"""One-time import of the quotes, actions, key points and position groups that used to ship as site/said-more.js
and site/stances-more.js. The nightly job runs this after politiviews.seed; once a file's contents are imported
(recorded in the `imports` table), later runs skip it, so it's safe to leave in place and to rerun.

It follows the rules the page used when it merged those files in the browser:
- a quote is added unless the person already has the same or a near-identical quote on that topic (more than half
  of its three-word phrases shared); an action is added unless one with the same link is already there
- a key point is filled only where the database has none (KEY_FIX entries replace it)
- position groups are added only for topics with no groups yet; each member must be backed by their own quotes,
  found by the quote's opening words, and a group needs at least two members

  python -m politiviews.import_extras [--dry-run]
"""
import argparse
import hashlib
import json
import re
from pathlib import Path

from . import store

ROOT = Path(__file__).resolve().parents[2]
EXTRAS = ROOT / "db" / "extras"
LABELS = ("ai_unreviewed", "ai_verified", "human")

TABLE = """create table if not exists imports (
  name        text primary key,
  sha         text not null,
  stats       jsonb not null default '{}',
  imported_at timestamptz not null default now()
)"""


def clean(text):
    """The page's cleanup: drop applause and laughter notes and a leading 'MR. NAME.' speaker label."""
    t = re.sub(r"\s*[—-]*\s*\((?:Applause|applause|Laughter|laughter)\.?\)\s*[—-]*\s*", " ", str(text))
    t = re.sub(r"^(?:Mr|Ms|Mrs)\. [A-Z][A-Z' -]+\. ", "", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def not_a_quote(text):
    return bool(re.match(r"^(Text of an? |Fact sheet:)", text or ""))


def grams(text):
    w = re.sub(r"[^a-z0-9 ]", " ", str(text).lower()).split()
    return {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}


def similar(a, b):
    if not a or not b:
        return False
    return len(a & b) / min(len(a), len(b)) > 0.5


def norm(text):
    t = re.sub(r"\((?:Applause|applause|Laughter|laughter)\.?\)", "", str(text))
    t = re.sub(r"^(?:Mr|Ms|Mrs)\. [A-Z][A-Z' -]+\. ", "", t)
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _done(cur, name, sha):
    cur.execute("select sha from imports where name=%s", (name,))
    row = cur.fetchone()
    return row is not None and row["sha"] == sha


def _known(cur):
    cur.execute("select id from people")
    people = {r["id"] for r in cur.fetchall()}
    cur.execute("select key from topics")
    return people, {r["key"] for r in cur.fetchall()}


def import_said_more(con, path, log=print):
    data = json.loads(path.read_text(encoding="utf-8"))
    st = {"said_added": 0, "said_skipped": 0, "did_added": 0, "did_skipped": 0, "keys_filled": 0, "keys_fixed": 0}
    with con.cursor() as cur:
        people, topics = _known(cur)
        cur.execute("select person_id, topic_key, side, text, url from entries")
        have = {}
        for r in cur.fetchall():
            have.setdefault((r["person_id"], r["topic_key"], r["side"]), []).append(r)
        for pid, by_topic in data.get("SAID_MORE", {}).items():
            for topic, items in by_topic.items():
                if pid not in people or topic not in topics:
                    st["said_skipped"] += len(items)
                    continue
                cur_rows = have.setdefault((pid, topic, "said"), [])
                texts = {clean(r["text"]) for r in cur_rows}
                g = [grams(clean(r["text"])) for r in cur_rows]
                for x in items:
                    text = clean(x.get("text", ""))
                    if not text or not x.get("url") or not_a_quote(text) or text in texts:
                        st["said_skipped"] += 1
                        continue
                    gx = grams(text)
                    if any(similar(gx, o) for o in g):
                        st["said_skipped"] += 1
                        continue
                    r = store.upsert_entry(cur, pid, topic, "said", {**x, "text": text})
                    st["said_added"] += bool(r["inserted"])
                    texts.add(text)
                    g.append(gx)
                    cur_rows.append({"text": text, "url": x["url"]})
        for pid, by_topic in data.get("DID_MORE", {}).items():
            for topic, items in by_topic.items():
                if pid not in people or topic not in topics:
                    st["did_skipped"] += len(items)
                    continue
                urls = {r["url"] for r in have.setdefault((pid, topic, "did"), [])}
                for x in items:
                    if not x.get("url") or not x.get("text") or x["url"] in urls:
                        st["did_skipped"] += 1
                        continue
                    r = store.upsert_entry(cur, pid, topic, "did", x)
                    st["did_added"] += bool(r["inserted"])
                    urls.add(x["url"])
        for k, key in data.get("SAID_KEYS", {}).items():
            pid, _, topic = k.partition(":")
            if pid in people and topic in topics and key:
                cur.execute("select key_point from positions where person_id=%s and topic_key=%s", (pid, topic))
                row = cur.fetchone()
                if not row or not row["key_point"] or row["key_point"].startswith("No statement on this topic"):
                    cur.execute("""insert into positions(person_id, topic_key, key_point) values (%s,%s,%s)
                                   on conflict (person_id, topic_key) do update set key_point=excluded.key_point""",
                                (pid, topic, key))
                    st["keys_filled"] += 1
        for k, key in data.get("KEY_FIX", {}).items():
            pid, _, topic = k.partition(":")
            if pid in people and topic in topics and key:
                cur.execute("""insert into positions(person_id, topic_key, key_point) values (%s,%s,%s)
                               on conflict (person_id, topic_key) do update set key_point=excluded.key_point""",
                            (pid, topic, key))
                st["keys_fixed"] += 1
    log("quotes and actions: " + ", ".join(f"{k} {v}" for k, v in st.items()))
    return st


def import_stances_more(con, path, log=print):
    from . import stances
    data = json.loads(path.read_text(encoding="utf-8")).get("STANCES_MORE", {})
    st = {"topics_filled": 0, "groups_added": 0, "groups_dropped": 0, "topics_skipped": 0}
    with con.cursor() as cur:
        _, topics = _known(cur)
        for topic, groups in data.items():
            if topic not in topics:
                st["topics_skipped"] += 1
                continue
            cur.execute("select count(*) as n from stance_groups where topic_key=%s", (topic,))
            if cur.fetchone()["n"]:
                st["topics_skipped"] += 1           # the database already has groups here; the page didn't add any
                continue
            cur.execute("""select id, person_id, text from entries where topic_key=%s and side='said' and not hidden
                           order by entry_date desc nulls last, id""", (topic,))
            said = {}
            for r in cur.fetchall():
                said.setdefault(r["person_id"], []).append((r["id"], norm(r["text"])))
            made = []
            for g in groups:
                members = {}
                for m in g.get("members", []):
                    ids = []
                    for pre in m.get("s", []):
                        p = norm(pre)[:50]
                        hit = next((i for i, t in said.get(m["id"], []) if p and t.startswith(p)), None)
                        if hit is not None and hit not in ids:
                            ids.append(hit)
                    if ids:
                        members[m["id"]] = ids
                if len(members) >= 2:
                    made.append((g, members))
                else:
                    st["groups_dropped"] += 1
            made.sort(key=lambda gm: (-len(gm[1]), gm[0]["label"].lower()))   # by size, never by party
            for i, (g, members) in enumerate(made):
                cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, model)
                               values (%s,%s,%s,%s,%s,%s,'imported') returning id""",
                            (topic, g.get("sub") or None, g["label"], g.get("desc") or None, i,
                             g.get("status") if g.get("status") in LABELS else "ai_unreviewed"))
                gid = cur.fetchone()["id"]
                for pid, ids in members.items():
                    cur.execute("insert into stance_members(group_id, person_id, entry_ids) values (%s,%s,%s)",
                                (gid, pid, ids))
            if made:
                st["topics_filled"] += 1
                st["groups_added"] += len(made)
                # Record what the groups were built from, so the nightly job only regroups this topic (with AI)
                # once its entries change, the same as for groups it made itself.
                label, subs, people = stances.topic_inputs(con, topic)
                _, text = stances.make_refs(people)
                cur.execute("""insert into stance_topics(topic_key, input_hash, groups, model, usd, built_at)
                               values (%s,%s,%s,'imported',0,now()) on conflict (topic_key) do update set
                               input_hash=excluded.input_hash, groups=excluded.groups, model=excluded.model""",
                            (topic, stances.input_hash(text), len(made)))
    log("position groups: " + ", ".join(f"{k} {v}" for k, v in st.items()))
    return st


def run(con, dry_run=False, log=print):
    with con.cursor() as cur:
        cur.execute(TABLE)
    con.commit()
    done = {}
    for name, fn in (("said_more.json", import_said_more), ("stances_more.json", import_stances_more)):
        path = EXTRAS / name
        if not path.exists():
            continue
        sha = _sha(path)
        with con.cursor() as cur:
            if _done(cur, name, sha):
                log(f"{name}: already imported")
                continue
        stats = fn(con, path, log)
        if dry_run:
            con.rollback()
            log(f"{name}: dry run, nothing saved")
            continue
        with con.cursor() as cur:
            cur.execute("""insert into imports(name, sha, stats) values (%s,%s,%s::jsonb) on conflict (name) do update
                           set sha=excluded.sha, stats=excluded.stats, imported_at=now()""",
                        (name, sha, json.dumps(stats)))
        con.commit()
        done[name] = stats
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    run(store.connect(), dry_run=a.dry_run)


if __name__ == "__main__":
    main()
