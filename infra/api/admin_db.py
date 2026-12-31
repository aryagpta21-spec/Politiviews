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
                          g.reviewed_at, g.hidden, g.model, g.fixed, g.approved_at,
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
    # In a topic with broad positions, a new one is one of them: the topic's entries are sorted again (cheaply) so
    # the new position gets its people. Corrections an admin made are kept.
    cur.execute("select exists(select 1 from stance_groups where topic_key=%s and fixed) as f", (topic,))
    fixed = cur.fetchone()["f"]
    cur.execute("""insert into stance_groups(topic_key, subtopic, title, description, sort, label, hidden, reviewer,
                   reviewed_at, model, fixed, approved_at) values (%s,%s,%s,%s,%s,%s,%s,%s,now(),'human',%s,
                   case when %s then now() end) returning id""",
                (topic, sub, title, desc, sort, label, hidden, reviewer, fixed, fixed))
    gid = cur.fetchone()["id"]
    if fixed:
        cur.execute("delete from entry_positions where topic_key=%s and model <> 'admin'", (topic,))
    return {"id": gid}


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


def _is_fixed(cur, gid):
    cur.execute("select fixed, topic_key from stance_groups where id=%s", (gid,))
    row = cur.fetchone()
    if not row:
        raise Bad("That group no longer exists.")
    return row["fixed"], row["topic_key"]


def _refresh(cur, topic):
    from politiviews import positions
    cur.connection.commit()
    positions.refresh_members(cur.connection, topic)


def approve_positions(cur, ev):
    """Show the topic's waiting broad positions on the site and remove its old, regrouped ones.
    Positions approved before (and any an admin hid) are left as they are."""
    topic = str(ev.get("topic") or "")
    reviewer = str(ev.get("reviewer") or "admin")[:40]
    cur.execute("select count(*) as n from stance_groups where topic_key=%s and fixed and approved_at is null", (topic,))
    if not cur.fetchone()["n"]:
        raise Bad("This topic has no new positions to approve yet.")
    cur.execute("delete from stance_groups where topic_key=%s and not fixed", (topic,))
    old = cur.rowcount
    cur.execute("""update stance_groups set hidden=false, approved_at=now(), label=case when label='ai_unreviewed'
                   then 'ai_verified' else label end, reviewer=%s, reviewed_at=now()
                   where topic_key=%s and fixed and approved_at is null""", (reviewer, topic))
    return {"approved": cur.rowcount, "old_removed": old}


def rewrite_positions(cur, ev):
    """Throw away the topic's waiting positions. Before any are approved, the next nightly job writes a new set;
    after that, waiting ones are monthly suggestions, and throwing them away just dismisses them."""
    topic = str(ev.get("topic") or "")
    cur.execute("select count(*) as n from stance_groups where topic_key=%s and fixed and approved_at is not null", (topic,))
    approved = cur.fetchone()["n"]
    cur.execute("delete from stance_groups where topic_key=%s and fixed and approved_at is null", (topic,))
    if not approved:
        cur.execute("delete from entry_positions where topic_key=%s", (topic,))
    return {"ok": True, "dismissed": bool(approved)}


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
    fixed, _ = _is_fixed(cur, gid)
    if fixed:
        # A correction to the sorting: these entries support the position, the person's others don't.
        cur.execute("select id from entries where person_id=%s and topic_key=%s", (person, topic))
        for (eid,) in [(r["id"],) for r in cur.fetchall()]:
            add = eid in found
            cur.execute("""insert into entry_positions(entry_id, topic_key, group_ids, model)
                           values (%s,%s,case when %s then array[%s]::bigint[] else '{}' end,'admin')
                           on conflict (entry_id) do update set model='admin', checked_at=now(), group_ids =
                             case when %s then array(select distinct unnest(entry_positions.group_ids || array[%s]::bigint[]))
                                  else array_remove(entry_positions.group_ids, %s) end""",
                        (eid, topic, add, gid, add, gid, gid))
        _refresh(cur, topic)
        return {"ok": True}
    cur.execute("""insert into stance_members(group_id, person_id, entry_ids) values (%s,%s,%s)
                   on conflict (group_id, person_id) do update set entry_ids=excluded.entry_ids""", (gid, person, ids))
    return {"ok": True}


def remove_member(cur, ev):
    gid, person = int(ev.get("group_id") or 0), str(ev.get("person_id") or "")
    topic = _touch(cur, gid, str(ev.get("reviewer") or "admin")[:40])
    fixed, _ = _is_fixed(cur, gid)
    if fixed:                                    # none of their entries support it (kept, so it isn't re-sorted)
        cur.execute("""update entry_positions set group_ids=array_remove(group_ids, %s), model='admin', checked_at=now()
                       where topic_key=%s and entry_id in (select id from entries where person_id=%s)""", (gid, topic, person))
        _refresh(cur, topic)
        return {"ok": True}
    cur.execute("delete from stance_members where group_id=%s and person_id=%s", (gid, person))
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


OPS = {"approve_positions": approve_positions, "rewrite_positions": rewrite_positions, "settings": get_settings, "save_settings": save_settings, "spend": spend, "stances": stances, "entries": entries, "save_group": save_group, "delete_group": delete_group,
       "set_member": set_member, "remove_member": remove_member}
WRITES = {"approve_positions", "rewrite_positions", "save_settings", "save_group", "delete_group", "set_member", "remove_member"}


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
