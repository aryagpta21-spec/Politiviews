"""Fixed, broad positions per topic ("By position" view), written once and filled in as new entries arrive.

This replaces regrouping a whole topic whenever one of its entries changes (stances.py), which cost a large AI call
each time and produced labels so specific they fitted one or two people.

  1. Write, once per topic: one call (the position-group model) proposes 4 to 6 broad positions, for example on
     immigration "Increase border enforcement" or "Expand legal immigration". It sees a sample of statements with no
     names, so no position is shaped around a person. Labels get the same neutrality checks as before. New positions
     are saved hidden, waiting for an admin to approve them on the Admin page (Position groups); approving them
     replaces the topic's old groups.
  2. Sort, every night: each entry not yet checked goes to the cheaper model (the summary model), in batches, with
     the topic's positions: which of them does it clearly support? The answer is stored per entry (entry_positions),
     so an entry is never sent twice.
  3. Members: a person is in a position when at least one of their own entries supports it; those entries are the
     evidence the site links to. Recomputed from entry_positions, so an admin's corrections (on the Admin page) stay.

  4. Check monthly: once a month per topic, the position-group model sees the statements added since the last check
     (anonymous, as above) and the current positions, and may suggest at most two NEW broad positions for a clearly
     different view several people now hold. Existing positions are never changed or removed by this; suggestions
     wait for an admin like the first set, and only the topic's entries are re-checked against the new ones.

Each position carries the subtopic it fits best (or none), so the site's subtopic filters keep working.
Nothing is rewritten after that unless an admin edits a position or deletes a topic's positions (then they are
written again on the next run).

  python -m politiviews.positions [--topics immigration,guns] [--dry-run]
"""
import argparse
import json
import os
import random
import re

from . import stances

MIN_POSITIONS, MAX_POSITIONS = 4, 6
MAX_WORDS = 8
SAMPLE_SAID, SAMPLE_DID = 3, 3            # statements per person shown when writing positions (no names)
BATCH = 40                                 # entries per sorting call
PRICES = {"haiku": (1.0, 5.0), "sonnet": (3.0, 15.0), "opus": (15.0, 75.0)}    # rough USD per million tokens

WRITE_PROMPT = """You are helping a strictly nonpartisan student website organize what U.S. politicians say and do.

Topic: {topic}
Subtopics: {subtopics}

Write between {lo} and {hi} BROAD positions people take on this topic. They are fixed categories that will be used
for years, and each politician's statements and votes will later be sorted into them.

Rules for every position:
- At most {words} words, starting with a verb, written as the position itself ("Increase border enforcement",
  "Expand legal immigration", "Protect abortion access", "Restrict abortion").
- Broad enough that many politicians could hold it; never about one bill, event, date, person or place.
- Neutral: no party names, ideologies or loaded words; describe the position the way its supporters would accept.
- Clearly different from the others. Together they should cover the main range of views, including opposing ones.
- A short neutral description (at most 25 words) saying what holding the position means.
- subtopic: the one subtopic listed above that the position fits best, or null if it spans several.

Below is a sample of real statements and actions on this topic, with names removed, to show the range of views.
Do not copy their specifics.

{sample}

Reply with JSON only: {{"positions": [{{"title": "...", "description": "...", "subtopic": "... or null"}}]}}"""

CHECK_PROMPT = """You are helping a strictly nonpartisan student website keep its fixed list of positions on a topic.

Topic: {topic}
Subtopics: {subtopics}

Current positions (these stay as they are):
{positions}

Below are statements and actions on this topic added recently, with names removed.

{sample}

Is there a clearly DIFFERENT broad position, held by several of these statements, that none of the current
positions covers? Most of the time the answer is no. Suggest at most 2, following the same rules as the current ones:
at most {words} words, starting with a verb, broad (never about one bill, event, date, person or place), neutral
(no party names, ideologies or loaded words), plus a neutral description (at most 25 words) and the best subtopic.

Reply with JSON only: {{"positions": []}} or {{"positions": [{{"title": "...", "description": "...", "subtopic": "... or null"}}]}}"""
CHECK_EVERY_DAYS = 30

SORT_PROMPT = """Topic: {topic}

Positions:
{positions}

Below are numbered items, each a politician's own quote or official action on this topic. For each item, list the
positions it CLEARLY supports: the item states, argues for, or acts on that position. An item that only mentions the
issue, criticizes someone without saying what should be done, or is too vague supports none. Most items support
zero or one position.

{items}

Reply with only the JSON object: every item number as a key, nothing before or after it, no explanations or
reasoning. Example: {{"1": [2], "2": [], "3": [1, 4]}}"""


def price(model, usage):
    pin, pout = next((v for k, v in PRICES.items() if k in (model or "")), PRICES["sonnet"])
    return usage.get("input_tokens", 0) * pin / 1e6 + usage.get("output_tokens", 0) * pout / 1e6


LAST_STOP = None       # why the last reply ended ("max_tokens" means it was cut off)
# Newer models think before answering by default, and that thinking counts toward max_tokens. For sorting (a simple,
# short answer) it only uses up the limit, so it is turned off on models that allow it (Haiku 5.5 does; Sonnet 5.5
# doesn't, and is sent without the field).
NO_THINKING_OFF = ("sonnet-5-5",)


def request_body(model, prompt, max_tokens, think=True):
    body = {"model": model, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
    if not think and not any(m in (model or "") for m in NO_THINKING_OFF):
        body["thinking"] = {"type": "disabled"}
    return body


def ask(key, model, prompt, max_tokens=2000, think=True):
    """One API call. Returns (text, usd). think=False turns the model's up-front thinking off where it can be."""
    import time
    import requests
    body = request_body(model, prompt, max_tokens, think)
    for attempt in range(5):
        r = requests.post(stances.API, json=body, timeout=180, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if r.status_code in (429, 500, 529):
            time.sleep(2 ** attempt * 3)
            continue
        if r.status_code == 400 and "thinking" in body and "thinking" in r.text:
            body.pop("thinking")                 # this model won't take it: ask again as it is
            continue
        if not r.ok:
            raise RuntimeError(f"API error {r.status_code}: {r.text[:300]}")
        j = r.json()
        global LAST_STOP
        LAST_STOP = j.get("stop_reason")
        return "".join(c.get("text", "") for c in j.get("content", []) if c.get("type") == "text"), price(model, j.get("usage", {}))
    raise RuntimeError("API busy; try again later")


# ---------- pure steps (no database, no network) ----------
def check_position(title):
    """Reason a position title isn't allowed, or None."""
    why = stances.check_label(title)
    if why:
        return why
    if len(title.split()) > MAX_WORDS:
        return f"more than {MAX_WORDS} words"
    if re.search(r"\b(19|20)\d\d\b|\b(H\.?R\.?|S\.)\s?\d+|\bAct\b", title):
        return "names a specific bill or year"
    return None


def parse_positions(text, subtopics=()):
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        items = json.loads(m.group(0)).get("positions") or [] if m else []
    except ValueError:
        return [], [("(reply)", "not JSON")]
    kept, rejected, seen = [], [], set()
    for p in items:
        title = re.sub(r"\s+", " ", str(p.get("title") or "")).strip().rstrip(".")
        why = check_position(title) or ("duplicate" if title.lower() in seen else None)
        if why:
            rejected.append((title, why))
            continue
        desc = stances.clip(str(p.get("description") or ""), 200)
        if re.search(stances.PARTY_WORDS + "|" + stances.LOADED_WORDS, desc, re.I):
            desc = ""
        seen.add(title.lower())
        sub = p.get("subtopic")
        kept.append({"title": title, "description": desc, "subtopic": sub if sub in subtopics else None})
    return kept[:MAX_POSITIONS], rejected


def redact(text, names):
    """Replace the tracked people's names, so positions aren't written for or against anyone."""
    for n in names:
        text = re.sub(r"\b" + re.escape(n) + r"(?:'s|’s)?\b", "[a politician]", text, flags=re.I)
    return text


def sample_text(people, seed=0):
    """A shuffled, anonymous sample of statements and actions (no speakers, and tracked people's names removed)."""
    names = set()
    for p in people.values():
        full = (p.get("name") or "").strip()
        if full:
            names |= {full, full.split()[-1]}
    names = sorted(names, key=len, reverse=True)            # "Donald Trump" before "Trump"
    lines = []
    for p in people.values():
        # The fullest recent quotes (a complete thought says more about a position than a fragment).
        said = sorted(p["said"][:30], key=lambda r: -min(len((r.get("text") or "").split()), 60))[:SAMPLE_SAID]
        lines += [f'- Said: "{stances.clip(r["text"], 250)}"' for r in said]
        lines += [f"- {r.get('kind') or 'Action'}: {stances.clip(r['text'], 200)}" for r in p["did"][:SAMPLE_DID]]
    random.Random(seed).shuffle(lines)
    return redact("\n".join(lines), names)


def item_text(r):
    if r["side"] == "said":
        return f'Quote: "{stances.clip(r["text"], 400)}"'
    return f"{r.get('kind') or 'Action'}" + (f" ({r['status']})" if r.get("status") else "") + f": {stances.clip(r['text'], 300)}"


def parse_sort(text, n_items, n_positions):
    """{item number (1-based): [position numbers]} keeping only valid numbers; None if the reply can't be read."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        raw = json.loads(m.group(0)) if m else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        # Cut off, or wrapped in other text: keep every complete "number": [numbers] pair (the last one wins).
        raw = {k: re.findall(r"\d+", v) for k, v in re.findall(r'"(\d+)"\s*:\s*\[([\d,\s]*)\]', text or "")}
        if not raw:
            return None
    out = {}
    for k, v in raw.items():
        try:
            i = int(k)
        except (TypeError, ValueError):
            continue
        if 1 <= i <= n_items:
            out[i] = sorted({int(x) for x in (v if isinstance(v, list) else []) if str(x).isdigit() and 1 <= int(x) <= n_positions})
    return out


# ---------- database steps ----------
def fixed_positions(cur, topic):
    cur.execute("select id, title, description, hidden, label from stance_groups where topic_key=%s and fixed "
                "order by sort, id", (topic,))
    return cur.fetchall()


def write_positions(con, topic, key, model, log=print, dry_run=False):
    label, subs, people = stances.topic_inputs(con, topic)
    sample = sample_text(people)
    if not sample:
        log(f"{topic}: no entries yet; positions not written")
        return 0.0
    prompt = WRITE_PROMPT.format(topic=label, subtopics=", ".join(subs) or "none", lo=MIN_POSITIONS, hi=MAX_POSITIONS,
                                 words=MAX_WORDS, sample=sample)
    if dry_run:
        log(f"{topic}: would send {len(prompt):,} characters to write positions")
        return 0.0
    reply, usd = ask(key, model, prompt, max_tokens=4000)
    kept, rejected = parse_positions(reply, subs)
    for t, why in rejected:
        log(f"  position dropped ({t}): {why}")
    if len(kept) < 2:
        log(f"{topic}: only {len(kept)} usable positions; will try again next run (about ${usd:.3f})")
        return usd
    with con.cursor() as cur:
        cur.execute("delete from entry_positions where topic_key=%s", (topic,))    # sorted against older positions
        for i, p in enumerate(kept):
            # Hidden until an admin approves them; the topic's old groups stay on the site until then.
            cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, hidden, model, fixed)
                           values (%s,%s,%s,%s,%s,'ai_unreviewed',true,%s,true)""",
                        (topic, p["subtopic"], p["title"], p["description"], i, model))
        _checked(cur, topic)
    con.commit()
    log(f"{topic}: {len(kept)} positions written, waiting for approval: " + "; ".join(p["title"] for p in kept) +
        f" (about ${usd:.3f})")
    return usd


def _checked(cur, topic):
    cur.execute("""insert into position_checks(topic_key, checked_at) values (%s, now())
                   on conflict (topic_key) do update set checked_at=now()""", (topic,))


def check_due(cur, topic):
    """True when the topic's approved positions haven't been checked for missing views for CHECK_EVERY_DAYS."""
    cur.execute("select exists(select 1 from stance_groups where topic_key=%s and fixed and approved_at is not null) as a",
                (topic,))
    if not cur.fetchone()["a"]:
        return False                             # nothing approved yet: nothing to check
    cur.execute("select checked_at from position_checks where topic_key=%s", (topic,))
    row = cur.fetchone()
    if not row:
        _checked(cur, topic)                     # topics written before checks existed start counting now
        return False
    cur.execute("select %s::timestamptz < now() - make_interval(days => %s) as due", (row["checked_at"], CHECK_EVERY_DAYS))
    return cur.fetchone()["due"]


def monthly_check(con, topic, key, model, log=print, dry_run=False):
    """Suggest new broad positions for views the current ones miss. Never changes existing ones. Returns USD."""
    with con.cursor() as cur:
        pos = fixed_positions(cur, topic)
        cur.execute("select checked_at from position_checks where topic_key=%s", (topic,))
        since = cur.fetchone()["checked_at"]
        cur.execute("""select e.person_id, e.side, e.kind, e.text, p.name from entries e join people p on p.id=e.person_id
                       where e.topic_key=%s and not e.hidden and e.created_at > %s order by e.id desc limit 120""",
                    (topic, since))
        rows = cur.fetchall()
        cur.execute("select label from topics where key=%s", (topic,))
        label = (cur.fetchone() or {}).get("label", topic)
        cur.execute("select name from subtopics where topic_key=%s order by sort, name", (topic,))
        subs = [r["name"] for r in cur.fetchall()]
    if len({r["person_id"] for r in rows}) < 2:
        with con.cursor() as cur:
            _checked(cur, topic)
        con.commit()
        log(f"{topic}: monthly check: too little new to look at; positions unchanged")
        return 0.0
    people = {}
    for r in rows:
        people.setdefault(r["person_id"], {"name": r["name"], "said": [], "did": []})[r["side"]].append(r)
    sample = sample_text(people)
    if dry_run:
        log(f"{topic}: would run the monthly check on {len(rows)} new entries")
        return 0.0
    prompt = CHECK_PROMPT.format(topic=label, subtopics=", ".join(subs) or "none", words=MAX_WORDS, sample=sample,
                                 positions="\n".join(f"- {p['title']}" for p in pos))
    reply, usd = ask(key, model, prompt, max_tokens=3000)
    kept, rejected = parse_positions(reply, subs)
    have = {p["title"].lower() for p in pos}
    kept = [k for k in kept if k["title"].lower() not in have][:2]
    for t, why in rejected:
        log(f"  suggestion dropped ({t}): {why}")
    new_ids = []
    with con.cursor() as cur:
        for k in kept:
            cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, hidden, model, fixed)
                           values (%s,%s,%s,%s,99,'ai_unreviewed',true,%s,true) returning id""",
                        (topic, k["subtopic"], k["title"], k["description"], model))
            new_ids.append(cur.fetchone()["id"])
        _checked(cur, topic)
    con.commit()
    if not kept:
        log(f"{topic}: monthly check: current positions still cover the views; unchanged (about ${usd:.3f})")
        return usd
    log(f"{topic}: monthly check suggested {len(kept)} new position(s), waiting for approval: "
        + "; ".join(k["title"] for k in kept) + f" (about ${usd:.3f})")
    return usd + sort_entries(con, topic, key, _summary_model(), 1.0, log, dry_run, only=new_ids)


def unsorted_entries(cur, topic):
    cur.execute("""select e.id, e.person_id, e.side, e.kind, e.text, e.status from entries e
                   join people p on p.id=e.person_id and p.active
                   left join entry_positions ep on ep.entry_id=e.id
                   where e.topic_key=%s and not e.hidden and ep.entry_id is null
                   order by e.id""", (topic,))
    return cur.fetchall()


def sort_entries(con, topic, key, model, budget_left, log=print, dry_run=False, only=None):
    """Classify the topic's unchecked entries against its positions. Returns USD spent.
    only: position ids; then every checked entry of the topic is checked against just those positions, and any
    match is added to what it already supports (nothing else about it changes)."""
    with con.cursor() as cur:
        pos = fixed_positions(cur, topic)
        if only:
            pos = [p for p in pos if p["id"] in set(only)]
            cur.execute("""select e.id, e.person_id, e.side, e.kind, e.text, e.status from entries e
                           join entry_positions ep on ep.entry_id=e.id where e.topic_key=%s and not e.hidden
                           and ep.model <> 'admin' order by e.id""", (topic,))
            rows = cur.fetchall()
        else:
            rows = unsorted_entries(cur, topic)
        cur.execute("select label from topics where key=%s", (topic,))
        t = cur.fetchone()
    if not pos or not rows:
        return 0.0
    plist = "\n".join(f"{i}. {p['title']}" + (f": {p['description']}" if p["description"] else "") for i, p in enumerate(pos, 1))
    if dry_run:
        log(f"{topic}: would sort {len(rows)} entries into {len(pos)} positions")
        return 0.0
    spent, done, bad = 0.0, 0, 0
    for start in range(0, len(rows), BATCH):
        if bad >= 2:
            log(f"{topic}: stopped after 2 unreadable replies, so a problem can't run up costs; the rest wait")
            break
        if spent >= budget_left:
            log(f"{topic}: budget reached; {len(rows) - done} entries left for the next run")
            break
        batch = rows[start:start + BATCH]
        items = "\n".join(f"{i}. {item_text(r)}" for i, r in enumerate(batch, 1))
        reply, usd = ask(key, model, SORT_PROMPT.format(topic=t["label"] if t else topic, positions=plist, items=items),
                         max_tokens=2500, think=False)
        spent += usd
        got = parse_sort(reply, len(batch), len(pos))
        if got is None:
            log(f"{topic}: couldn't read the sorting reply ({LAST_STOP}; starts {(reply or '')[:120]!r}); "
                "those entries will be tried again next run")
            bad += 1
            continue
        if len(got) < len(batch):
            log(f"{topic}: the sorting reply answered {len(got)} of {len(batch)} items ({LAST_STOP}); the rest wait")
        with con.cursor() as cur:
            for i, r in enumerate(batch, 1):
                if i not in got:
                    continue                             # not answered: stays unchecked and is retried
                ids = [pos[n - 1]["id"] for n in got[i]]
                if only:
                    if ids:
                        cur.execute("""update entry_positions set group_ids = array(select distinct unnest(group_ids || %s::bigint[]))
                                       where entry_id=%s""", (ids, r["id"]))
                else:
                    cur.execute("""insert into entry_positions(entry_id, topic_key, group_ids, model) values (%s,%s,%s,%s)
                                   on conflict (entry_id) do nothing""", (r["id"], topic, ids, model))
                done += 1
        con.commit()
    log(f"{topic}: {done} entries sorted into {len(pos)} positions (about ${spent:.3f})")
    return spent


def refresh_members(con, topic):
    """stance_members for the topic's fixed positions, from entry_positions."""
    with con.cursor() as cur:
        cur.execute("""delete from stance_members where group_id in
                       (select id from stance_groups where topic_key=%s and fixed)""", (topic,))
        cur.execute("""insert into stance_members(group_id, person_id, entry_ids)
                       select g.id, e.person_id, array_agg(e.id order by e.entry_date desc nulls last, e.id)
                       from stance_groups g
                       join entry_positions ep on g.id = any(ep.group_ids)
                       join entries e on e.id = ep.entry_id and not e.hidden
                       where g.topic_key=%s and g.fixed
                       group by g.id, e.person_id""", (topic,))
        # Largest positions first, never by party.
        cur.execute("""update stance_groups g set sort = s.rn from (
                         select g2.id, row_number() over (order by count(m.person_id) desc, g2.title) - 1 as rn
                         from stance_groups g2 left join stance_members m on m.group_id = g2.id
                         where g2.topic_key=%s and g2.fixed group by g2.id) s
                       where g.id = s.id""", (topic,))
    con.commit()


def update(con, budget, topics=None, dry_run=False, log=print):
    """Nightly: write positions for topics that have none, then sort new entries. Returns topics changed."""
    from . import store
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key and not dry_run:
        log("positions: skipped (no ANTHROPIC_API_KEY)")
        return 0
    write_model, sort_model = stances.MODEL, os.environ.get("PV_SORT_MODEL") or _summary_model()
    with con.cursor() as cur:
        if topics is None:
            cur.execute("select key from topics where active order by sort, key")
            topics = [r["key"] for r in cur.fetchall()]
    changed = 0
    for t in topics:
        left = budget - (store.spent_this_month(con) if not dry_run else 0)
        if left <= 0:
            log(f"positions: monthly budget of ${budget:.2f} reached; the rest on the next run")
            break
        try:
            with con.cursor() as cur:
                has = fixed_positions(cur, t)
            if not has:
                usd = write_positions(con, t, key, write_model, log, dry_run)
                if usd:
                    store.log_spend(con, "positions", write_model, usd)
                    left -= usd
            usd = sort_entries(con, t, key, sort_model, left, log, dry_run)
            if usd:
                store.log_spend(con, "sort positions", sort_model, usd)
            if has:
                with con.cursor() as cur:
                    due = check_due(cur, t)
                con.commit()
                if due:
                    u2 = monthly_check(con, t, key, write_model, log, dry_run)
                    if u2:
                        store.log_spend(con, "position check", write_model, u2)
                        usd = (usd or 0) + u2
            if not dry_run:
                refresh_members(con, t)
                changed += 1 if usd else 0
        except Exception as e:                      # one topic failing never stops the others
            con.rollback()
            log(f"{t}: positions failed ({e})")
    return changed


def _summary_model():
    from . import summarize
    return summarize.MODEL


def main():
    from . import settings, store
    ap = argparse.ArgumentParser()
    ap.add_argument("--topics", default="", help="comma-separated topic keys (default: all active topics)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be sent; no AI call, nothing saved")
    a = ap.parse_args()
    con = store.connect()
    s = settings.apply(con)
    update(con, s["monthly_budget_usd"], [t for t in a.topics.split(",") if t] or None, a.dry_run)


if __name__ == "__main__":
    main()
