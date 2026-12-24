"""PolitiViews admin: the database side (AI spending and position groups).

Runs in the data stack's private subnets and logs in to Aurora as `pv_admin` with IAM. That login can read every
table but change only stance_groups, stance_members and settings (see infra/jobs/run.py). Nobody calls it directly: the admin
function (infra/edit/edit_handlers.py, admin_handler) invokes it with {"op": ..., ...} after checking that the
caller is an admin.

Staging and production share one database, so a position-group change made on either site shows on both.
"""
import decimal
import json

from handler import _connect

LABELS = ("ai_unreviewed", "ai_verified", "human")


def _json(v):
    return json.loads(json.dumps(v, default=lambda o: float(o) if isinstance(o, decimal.Decimal) else str(o)))


class Bad(Exception):
    pass


def spend(cur, _):
    cur.execute("""select coalesce(sum(usd),0) as usd, count(*) as calls from ai_spend
                   where at >= date_trunc('month', now())""")
    month = cur.fetchone()
    cur.execute("""select purpose, coalesce(sum(usd),0) as usd, count(*) as calls,
                          coalesce(sum(input_tokens),0) as input_tokens, coalesce(sum(output_tokens),0) as output_tokens
                   from ai_spend where at >= date_trunc('month', now()) group by purpose order by usd desc""")
    by_purpose = cur.fetchall()
    cur.execute("""select to_char(d, 'YYYY-MM-DD') as day, coalesce(sum(a.usd),0) as usd, count(a.id) as calls
                   from generate_series(date_trunc('day', now()) - interval '30 days', date_trunc('day', now()),
                                        interval '1 day') d
                   left join ai_spend a on a.at >= d and a.at < d + interval '1 day'
                   group by d order by d""")
    by_day = cur.fetchall()
    cur.execute("""select to_char(date_trunc('month', at), 'YYYY-MM') as month, coalesce(sum(usd),0) as usd
                   from ai_spend where at >= date_trunc('month', now()) - interval '11 months' group by 1 order by 1""")
    by_month = cur.fetchall()
    cur.execute("select at, purpose, model, input_tokens, output_tokens, usd from ai_spend order by at desc limit 25")
    recent = cur.fetchall()
    from politiviews import settings
    return {"month_usd": month["usd"], "month_calls": month["calls"],
            "budget_usd": settings.load(cur.connection)["monthly_budget_usd"],
            "by_purpose": by_purpose, "by_day": by_day, "by_month": by_month, "recent": recent}


def stances(cur, ev):
    cur.execute("select key, label from topics order by label")
    topics = cur.fetchall()
    cur.execute("select id, name from people where active order by name")
    people = cur.fetchall()
    topic = ev.get("topic") or (topics[0]["key"] if topics else None)
    cur.execute("""select g.id, g.topic_key, g.subtopic, g.title, g.description, g.sort, g.label, g.reviewer,
                          g.reviewed_at, g.hidden, g.model,
                          coalesce(json_agg(json_build_object('person', m.person_id, 'ids', m.entry_ids)
                                   order by m.person_id) filter (where m.person_id is not null), '[]') as members
                   from stance_groups g left join stance_members m on m.group_id = g.id
                   where g.topic_key = %s group by g.id order by g.sort, g.id""", (topic,))
    groups = cur.fetchall()
    return {"topics": topics, "people": people, "topic": topic, "groups": groups}


def entries(cur, ev):
    """A person's entries on a topic, to choose the ones that place them in a group."""
    cur.execute("""select id, side, kind, left(text, 220) as text, date_text from entries
                   where person_id=%s and topic_key=%s and not hidden order by entry_date desc nulls last, id desc
                   limit 300""", (ev.get("person"), ev.get("topic")))
    return {"entries": cur.fetchall()}


def save_group(cur, ev):
    from politiviews.stances import check_label
    g = ev.get("group") or {}
    title = " ".join(str(g.get("title") or "").split()).rstrip(".")
    why = check_label(title)
    if why:
        raise Bad(f"Title: {why}. Keep it short and neutral, without party names or loaded words.")
    desc = " ".join(str(g.get("description") or "").split())[:400] or None
    label = g.get("label") if g.get("label") in LABELS else "human"
    reviewer = str(ev.get("reviewer") or "")[:40] or "admin"
    sub = (str(g.get("subtopic") or "").strip() or None)
    sort = int(g.get("sort") or 0)
    hidden = bool(g.get("hidden"))
    if g.get("id"):
        cur.execute("""update stance_groups set title=%s, description=%s, subtopic=%s, sort=%s, label=%s, hidden=%s,
                       reviewer=%s, reviewed_at=now() where id=%s returning id""",
                    (title, desc, sub, sort, label, hidden, reviewer, int(g["id"])))
        row = cur.fetchone()
        if not row:
            raise Bad("That group no longer exists.")
        return {"id": row["id"]}
    topic = str(g.get("topic_key") or "")
    cur.execute("select 1 from topics where key=%s", (topic,))
    if not cur.fetchone():
        raise Bad("Unknown topic.")
    cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, hidden, reviewer,
                   reviewed_at, model) values (%s,%s,%s,%s,%s,%s,%s,%s,now(),'human') returning id""",
                (topic, sub, title, desc, sort, label, hidden, reviewer))
    return {"id": cur.fetchone()["id"]}


def delete_group(cur, ev):
    cur.execute("delete from stance_groups where id=%s returning id", (int(ev.get("id") or 0),))
    if not cur.fetchone():
        raise Bad("That group no longer exists.")
    return {"ok": True}


def _touch(cur, gid, reviewer):
    """A member change counts as a review: the nightly rebuild then leaves this topic alone."""
    cur.execute("update stance_groups set reviewer=%s, reviewed_at=now(), label=case when label='ai_unreviewed' "
                "then 'human' else label end where id=%s returning topic_key", (reviewer, gid))
    row = cur.fetchone()
    if not row:
        raise Bad("That group no longer exists.")
    return row["topic_key"]


def set_member(cur, ev):
    gid, person = int(ev.get("group_id") or 0), str(ev.get("person_id") or "")
    try:
        ids = sorted({int(i) for i in ev.get("entry_ids") or []})
    except (TypeError, ValueError):
        raise Bad("Entry numbers must be numbers.")
    if not ids:
        raise Bad("Pick at least one of their entries that places them in this group.")
    topic = _touch(cur, gid, str(ev.get("reviewer") or "admin")[:40])
    cur.execute("select id from entries where id = any(%s) and person_id=%s and topic_key=%s", (ids, person, topic))
    found = {r["id"] for r in cur.fetchall()}
    if found != set(ids):
        raise Bad("Entries " + ", ".join(map(str, sorted(set(ids) - found))) + " aren't this person's on this topic.")
    cur.execute("""insert into stance_members(group_id, person_id, entry_ids) values (%s,%s,%s)
                   on conflict (group_id, person_id) do update set entry_ids=excluded.entry_ids""", (gid, person, ids))
    return {"ok": True}


def remove_member(cur, ev):
    gid = int(ev.get("group_id") or 0)
    _touch(cur, gid, str(ev.get("reviewer") or "admin")[:40])
    cur.execute("delete from stance_members where group_id=%s and person_id=%s", (gid, str(ev.get("person_id") or "")))
    return {"ok": True}


def get_settings(cur, _):
    from politiviews import settings
    return {"settings": settings.details(cur.connection)}


def save_settings(cur, ev):
    from politiviews import settings
    try:
        clean = settings.save(cur, ev.get("values") or {}, str(ev.get("reviewer") or "admin")[:40])
    except ValueError as e:
        raise Bad(str(e))
    return {"saved": clean}


OPS = {"settings": get_settings, "save_settings": save_settings, "spend": spend, "stances": stances, "entries": entries, "save_group": save_group, "delete_group": delete_group,
       "set_member": set_member, "remove_member": remove_member}
WRITES = {"save_settings", "save_group", "delete_group", "set_member", "remove_member"}


def handler(event, context=None):
    op = (event or {}).get("op")
    if op not in OPS:
        return {"ok": False, "error": "unknown operation"}
    con = _connect()
    try:
        with con.cursor() as cur:
            result = OPS[op](cur, event)
        con.commit() if op in WRITES else con.rollback()
        return {"ok": True, "result": _json(result), "changed": op in WRITES}
    except Bad as e:
        con.rollback()
        return {"ok": False, "error": str(e)}
    finally:
        con.close()


if __name__ == "__main__":       # local test: DATABASE_URL=... python admin_db.py '{"op":"spend"}'
    import sys
    print(json.dumps(handler(json.loads(sys.argv[1])), indent=1)[:4000])
