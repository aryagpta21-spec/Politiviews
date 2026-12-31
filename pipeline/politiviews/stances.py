"""Group people who take the same position on a topic ("By position" view on the site).

NOTE: the nightly job no longer regroups topics this way. It uses fixed, broad positions (positions.py), written once
per topic and approved by an admin. This module still provides the shared checks (check_label, topic_inputs) and can
be run by hand.

Example: on Economy, everyone whose own words or official actions say tax cuts should go to the middle class rather than
the wealthy goes in one group, and everyone who calls for making the 2017 tax cuts permanent goes in another.

How it works (same rules as the rest of PolitiViews):
  1. Code collects the saved entries for a topic (quotes, plus each person's strongest actions and votes).
  2. One AI call per topic proposes groups. Each person it puts in a group must be backed by entry references.
  3. Code checks every group before saving: references must exist and belong to that person and topic, a group needs
     at least MIN_MEMBERS people, labels must be short and use no party names or loaded words. Anything else is dropped.
  4. Groups are saved as AI-generated (unreviewed). Reviewers approve or edit them like any other entry.
  5. Topics are rebuilt only when their entries change, so nightly runs cost nothing when nothing is new.
     Topics with reviewer-approved groups are left alone unless --force is given.

  python -m politiviews.stances --topics economy,guns [--force] [--dry-run] [--budget 2]

Environment: DATABASE_URL, ANTHROPIC_API_KEY, PV_STANCE_MODEL (default claude-sonnet-5-5).
"""
import argparse
import hashlib
import json
import os
import re
import time

API = "https://api.anthropic.com/v1/messages"
MODEL = os.environ.get("PV_STANCE_MODEL", "claude-sonnet-5-5")
PRICE = {"in": 3.0 / 1e6, "out": 15.0 / 1e6}     # rough USD per token, for the budget stop only; check current pricing
MIN_MEMBERS = 2          # a "group" means at least two people say or do the same thing
MAX_GROUPS = 8
DID_PER_PERSON = 20      # strongest actions sent per person (votes, laws, orders)
SAID_PER_PERSON = 8      # clearest quotes sent per person; fewer words sent means a cheaper rebuild


def quote_score(text, where=""):
    """How clearly a quote states a position, by fixed rules (the same idea as the site's "key items"): a full
    thought, a specific commitment or claim, and a speech or hearing rather than a fragment."""
    t = text or ""
    w = len(t.split())
    s = 0.0
    if 12 <= w <= 70:
        s += 2
    if re.search(r"\b(I will|we will|I'll|we must|must|should|I support|I oppose|we need to|my plan|our plan|veto|"
                 r"sign|ban|cut|raise|lower|repeal|protect|end)\b", t, re.I):
        s += 2
    if re.search(r"\b(bill|law|act|Congress|percent|billion|million|tax|tariff)\b|\d", t, re.I):
        s += 1
    if re.search(r"debate|address|remarks|hearing|floor|interview|news conference", where or "", re.I):
        s += 0.5
    if t.rstrip().endswith("?"):
        s -= 2
    return s


def top_quotes(rows, n=SAID_PER_PERSON):
    """The n clearest quotes; ties go to the newer one (rows arrive newest first)."""
    ranked = sorted(enumerate(rows), key=lambda x: (-quote_score(x[1].get("text"), x[1].get("where")), x[0]))
    return [r for _, r in ranked[:n]]
MAX_LABEL = 70
PARTY_WORDS = r"\b(democrat\w*|republican\w*|gop|liberal\w*|conservative\w*|progressive\w*|maga|left[- ]wing|right[- ]wing)\b"
LOADED_WORDS = r"\b(radical|extreme\w*|common[- ]sense|socialis\w*|fascis\w*|reckless|disastrous|failed|lies|lying|scam)\b"

PROMPT = """You organize a nonpartisan civic website that shows what politicians have said and done, with sources.

Topic: {topic_label}
Subtopics: {subtopics}

Below are the saved entries for each person on this topic. "S" entries are their own words (verbatim quotes).
"D" entries are official actions (bills, votes, orders). Each entry has a reference like [aoc:S2].

Group people who take the SAME position, so a reader can see who says similar things.

Rules:
- A person goes in a group only if their cited entries themselves state or clearly show that position. Never place
  someone because of their party, their reputation, or what you know from outside these entries.
- Every member must cite at least one reference that belongs to them. Prefer their own words; add actions or votes
  when they directly show the same position (for example voting for or against the bill in question).
- A group needs at least {min_members} people. People can be in several groups, or in none.
- Group across party lines whenever the entries support it. Positions, not teams.
- Label: a plain description of the position, at most 9 words, like "Make the 2017 tax cuts permanent" or
  "Cap credit card interest rates". No party names, no ideology words, no judgment words, no "good"/"bad".
  When people disagree about who is to blame, say whom they blame, as their position ("Blames tariffs for higher prices").
- Description: one neutral sentence (at most 30 words) saying what members of the group say or do.
- subtopic: one of the subtopics listed above, or null.
- Up to {max_groups} groups; skip themes that are not a position (such as just mentioning the economy).

Reply with JSON only, in this shape:
{{"groups": [{{"label": "...", "description": "...", "subtopic": "... or null",
  "members": [{{"person": "person id", "refs": ["aoc:S2", "aoc:D5"]}}]}}]}}

Entries:
{entries}"""


# ---------- pure steps (no database, no network): easy to test ----------
def clip(t, n=400):
    t = re.sub(r"\s+", " ", t or "").strip()
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "…"


def make_refs(people_entries):
    """people_entries: {person_id: {"name":..., "said":[row], "did":[row]}} -> ({ref: (person_id, entry_id)}, text)."""
    refs, lines = {}, []
    for pid, p in people_entries.items():
        if not p["said"] and not p["did"]:
            continue
        lines.append(f"\n## {p['name']} (person id: {pid})")
        for i, r in enumerate(p["said"]):
            ref = f"{pid}:S{i}"
            refs[ref] = (pid, r["id"])
            lines.append(f"[{ref}] ({r.get('date_text') or ''}) \"{clip(r['text'])}\"" +
                         (f" — context: {clip(r['context'], 200)}" if r.get("context") else ""))
        for i, r in enumerate(p["did"]):
            ref = f"{pid}:D{i}"
            refs[ref] = (pid, r["id"])
            lines.append(f"[{ref}] ({r.get('date_text') or ''}) {r.get('kind') or 'Action'}: {clip(r['text'], 300)}")
    return refs, "\n".join(lines)


def input_hash(text, model=None):
    return hashlib.sha256(((model or MODEL) + "\n" + PROMPT + "\n" + text).encode()).hexdigest()


def parse_reply(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return []
    try:
        return json.loads(m.group(0)).get("groups") or []
    except ValueError:
        return []


def check_label(label):
    """Reason the label is not allowed, or None."""
    if not label or len(label) > MAX_LABEL:
        return "label missing or too long"
    if re.search(PARTY_WORDS, label, re.I):
        return "label names a party or ideology"
    if re.search(LOADED_WORDS, label, re.I):
        return "label uses a loaded word"
    return None


def validate(groups, refs, subtopics):
    """Keep only groups that pass every check. Returns (kept, rejected) where rejected lists (label, reason)."""
    kept, rejected, seen_labels = [], [], set()
    for g in groups[:MAX_GROUPS * 2]:
        label = re.sub(r"\s+", " ", str(g.get("label") or "")).strip().rstrip(".")
        why = check_label(label)
        if why:
            rejected.append((label, why))
            continue
        if label.lower() in seen_labels:
            rejected.append((label, "duplicate label"))
            continue
        desc = clip(str(g.get("description") or ""), 240)
        if re.search(PARTY_WORDS + "|" + LOADED_WORDS, desc, re.I):
            desc = ""                                    # keep the group, drop the sentence
        members = {}
        for m in g.get("members") or []:
            pid = str(m.get("person") or "")
            ids = []
            for ref in m.get("refs") or []:
                owner = refs.get(str(ref).strip("[] "))
                if owner and owner[0] == pid and owner[1] not in ids:
                    ids.append(owner[1])
                elif owner is None or owner[0] != pid:
                    rejected.append((label, f"{pid}: reference {ref} is not theirs or does not exist"))
            if ids:
                members.setdefault(pid, [])
                members[pid] += [i for i in ids if i not in members[pid]]
        if len(members) < MIN_MEMBERS:
            rejected.append((label, f"only {len(members)} person(s) with valid references"))
            continue
        sub = g.get("subtopic")
        seen_labels.add(label.lower())
        kept.append({"label": label, "description": desc, "subtopic": sub if sub in subtopics else None,
                     "members": members})
        if len(kept) == MAX_GROUPS:
            break
    kept.sort(key=lambda g: (-len(g["members"]), g["label"].lower()))   # by size, never by party
    return kept, rejected


def ask(key, prompt, session=None):
    import requests
    session = session or requests.Session()
    body = {"model": MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]}
    for attempt in range(4):
        r = session.post(API, json=body, timeout=180,
                         headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if r.status_code in (429, 500, 529):
            time.sleep(2 ** attempt * 3)
            continue
        if not r.ok:
            raise RuntimeError(f"API error {r.status_code}: {r.text[:300]}")
        j = r.json()
        u = j.get("usage", {})
        out = "".join(c.get("text", "") for c in j.get("content", []) if c.get("type") == "text")
        return out, u.get("input_tokens", 0) * PRICE["in"] + u.get("output_tokens", 0) * PRICE["out"]
    raise RuntimeError("API busy; try again later")


# ---------- database steps ----------
STRENGTH_SQL = """case status when 'Vetoed' then 6 when 'Became law' then 5 when 'Signed' then 5 when 'Tie-breaking vote' then 5
  when 'Signed into law' then 5 when 'Implemented' then 5 when 'Amendment adopted' then 4 when 'Passed Congress' then 4
  when 'Passed House' then 4 when 'Passed Senate' then 4 when 'Voted yes' then 3 when 'Voted no' then 3
  when 'Filed petition' then 3 when 'Signed petition' then 3 else 1 end"""


def topic_inputs(con, topic):
    with con.cursor() as cur:
        cur.execute("select key, label from topics where key=%s", (topic,))
        t = cur.fetchone()
        cur.execute("select name from subtopics where topic_key=%s order by sort, name", (topic,))
        subs = [r["name"] for r in cur.fetchall()]
        cur.execute("""select e.id, e.person_id, e.side, e.kind, e.text, e.context, e.status, e.date_text, p.name
                       from entries e join people p on p.id=e.person_id and p.active
                       where e.topic_key=%s and not e.hidden
                       order by e.person_id, e.side, (case when e.side='did' then """ + STRENGTH_SQL + """ else 0 end) desc,
                                e.entry_date desc nulls last, e.id""", (topic,))
        rows = cur.fetchall()
    people = {}
    for r in rows:
        p = people.setdefault(r["person_id"], {"name": r["name"], "said": [], "did": []})
        if r["side"] == "said" or len(p["did"]) < DID_PER_PERSON:
            p[r["side"]].append(r)
    for p in people.values():
        p["said"] = top_quotes(p["said"])
    return (t["label"] if t else topic), subs, people


def topic_state(con, topic):
    with con.cursor() as cur:
        cur.execute("select input_hash from stance_topics where topic_key=%s", (topic,))
        row = cur.fetchone()
        # Approved groups, or any an admin changed on the admin page, keep the topic from being rebuilt.
        cur.execute("select count(*) as n from stance_groups where topic_key=%s and (label <> 'ai_unreviewed' "
                    "or reviewer is not null)", (topic,))
        reviewed = cur.fetchone()["n"]
    return (row["input_hash"] if row else None), reviewed


def save(con, topic, groups, h, usd):
    with con.cursor() as cur:
        cur.execute("delete from stance_groups where topic_key=%s", (topic,))       # members cascade
        for i, g in enumerate(groups):
            cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, model)
                           values (%s,%s,%s,%s,%s,%s) returning id""",
                        (topic, g["subtopic"], g["label"], g["description"], i, MODEL))
            gid = cur.fetchone()["id"]
            for pid, ids in g["members"].items():
                cur.execute("insert into stance_members(group_id, person_id, entry_ids) values (%s,%s,%s)", (gid, pid, ids))
        cur.execute("""insert into stance_topics(topic_key, input_hash, groups, model, usd, built_at)
                       values (%s,%s,%s,%s,%s,now()) on conflict (topic_key) do update set input_hash=excluded.input_hash,
                       groups=excluded.groups, model=excluded.model, usd=excluded.usd, built_at=now()""",
                    (topic, h, len(groups), MODEL, round(usd, 4)))
    con.commit()


def build_topic(con, topic, key, force=False, dry_run=False, log=print):
    """Returns the USD spent (0 when skipped)."""
    label, subs, people = topic_inputs(con, topic)
    if sum(1 for p in people.values() if p["said"] or p["did"]) < MIN_MEMBERS:
        log(f"{topic}: fewer than {MIN_MEMBERS} people with entries; skipped")
        return 0.0
    refs, text = make_refs(people)
    h = input_hash(text)
    old, reviewed = topic_state(con, topic)
    if old == h and not force:
        log(f"{topic}: unchanged since last build; skipped")
        return 0.0
    if reviewed and not force:
        log(f"{topic}: entries changed but {reviewed} group(s) are reviewer-approved; rerun with --force to rebuild")
        return 0.0
    prompt = PROMPT.format(topic_label=label, subtopics=", ".join(subs) or "none", min_members=MIN_MEMBERS,
                           max_groups=MAX_GROUPS, entries=text)
    if dry_run:
        log(f"{topic}: would send {len(prompt):,} characters for {len(refs)} entries")
        return 0.0
    reply, usd = ask(key, prompt)
    groups, rejected = validate(parse_reply(reply), refs, subs)
    for lab, why in rejected:
        log(f"  dropped ({lab}): {why}")
    save(con, topic, groups, h, usd)
    log(f"{topic}: {len(groups)} groups saved (about ${usd:.3f})")
    return usd


def update(con, budget, topics=None, force=False, dry_run=False, log=print):
    """Rebuild groups for topics whose entries changed, within budget. Used by the daily job."""
    from . import store
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key and not dry_run:
        log("stances: skipped (no ANTHROPIC_API_KEY)")
        return 0
    if topics is None:
        with con.cursor() as cur:
            cur.execute("select key from topics where active order by sort, key")
            topics = [r["key"] for r in cur.fetchall()]
    spent, built = 0.0, 0
    for t in topics:
        if not dry_run and store.spent_this_month(con) >= budget:
            log(f"stances: monthly budget of ${budget:.2f} reached; the rest will be built on the next run")
            break
        try:
            usd = build_topic(con, t, key, force=force, dry_run=dry_run, log=log)
        except Exception as e:                       # one topic failing never stops the others
            con.rollback()
            log(f"{t}: failed ({e})")
            continue
        if usd:
            store.log_spend(con, "stances", MODEL, usd)
            spent += usd
            built += 1
    return built


def main():
    from . import store
    ap = argparse.ArgumentParser()
    ap.add_argument("--topics", default="", help="comma-separated topic keys (default: all active topics)")
    ap.add_argument("--force", action="store_true", help="rebuild even if unchanged or already reviewed")
    ap.add_argument("--dry-run", action="store_true", help="show what would be sent; no AI call, nothing saved")
    ap.add_argument("--budget", type=float, default=None, help="default: the monthly budget setting")
    a = ap.parse_args()
    from . import settings
    topics = [t for t in a.topics.split(",") if t] or None
    con = store.connect()
    s = settings.apply(con)
    update(con, a.budget if a.budget is not None else s["monthly_budget_usd"], topics, a.force, a.dry_run)


if __name__ == "__main__":
    main()
