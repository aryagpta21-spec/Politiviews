"""Database layer for PolitiViews (PostgreSQL; on AWS, Aurora). Reads DATABASE_URL from the environment."""
import datetime as dt
import hashlib
import json
import os
import re

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def connect(url=None):
    url = url or os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL (a PostgreSQL connection string) first.")
    return psycopg.connect(url, row_factory=dict_row, autocommit=False)


def apply_schema(con, path):
    with con.cursor() as cur:
        cur.execute(open(path, encoding="utf-8").read())
    con.commit()


# ---------- people and topics ----------
def active_people(con):
    with con.cursor() as cur:
        cur.execute("select * from people where active order by party, name")
        people = cur.fetchall()
        cur.execute("select * from offices order by start_date nulls first")
        offs = cur.fetchall()
    for p in people:
        p["offices"] = [o for o in offs if o["person_id"] == p["id"]]
    return people


def spans(person, title_word):
    """Date spans (ISO strings) when someone held an office whose title contains title_word."""
    out = []
    for o in person["offices"]:
        if title_word.lower() in o["title"].lower() and o["start_date"]:
            end = o["end_date"] or dt.date(2100, 1, 1)
            out.append((o["start_date"].isoformat(), end.isoformat()))
    return out


# ---------- sources ----------
KIND_OF_ACTION = {"Wrote a bill": ("bill", "sponsor"), "Cosponsored a bill": ("bill", "cosponsor"),
                  "Amendment": ("amendment", "sponsor"), "Signed into law": ("bill", "signer"),
                  "Veto": ("bill", "vetoed_by"), "Executive order": ("order", "signer"),
                  "Proclamation": ("proclamation", "signer"), "Memorandum": ("memorandum", "signer"),
                  "Tie-breaking vote": ("tie_vote", "tie_breaker"), "Discharge petition": ("petition", "petition_signer"),
                  "Vote": ("vote", "voter"), "Missed vote": ("vote", "voter")}


def upsert_source(cur, url, kind, title=None, publisher=None, published=None, text=None, meta=None):
    sha = hashlib.sha256(text.encode()).hexdigest() if text else None
    cur.execute("""insert into sources(url, kind, title, publisher, published, text, sha256, meta)
                   values (%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (url) do update set title=coalesce(excluded.title, sources.title),
                     publisher=coalesce(excluded.publisher, sources.publisher),
                     published=coalesce(excluded.published, sources.published),
                     text=coalesce(excluded.text, sources.text), sha256=coalesce(excluded.sha256, sources.sha256),
                     meta=sources.meta || excluded.meta
                   returning id""", (url, kind, title, publisher, published, text, sha, Jsonb(meta or {})))
    return cur.fetchone()["id"]


def link(cur, source_id, person_id, role, detail=None):
    cur.execute("""insert into source_people(source_id, person_id, role, detail) values (%s,%s,%s,%s)
                   on conflict do nothing""", (source_id, person_id, role, Jsonb(detail or {})))


# ---------- entries ----------
EXTRA_KEYS = ("record", "sub", "bill_url", "note", "court", "where", "src", "link", "explain", "quote_explain")


def parse_date(text):
    for fmt in ("%B %d, %Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime((text or "").strip(), fmt).date()
        except ValueError:
            continue
    m = re.search(r"(\d{4})", text or "")
    return dt.date(int(m.group(1)), 1, 1) if m else None


def upsert_entry(cur, person_id, topic, side, x, source_id=None, summary_id=None):
    extra = {k: x[k] for k in EXTRA_KEYS if x.get(k)}
    cur.execute("""insert into entries(person_id, topic_key, side, kind, text, context, status, entry_date, date_text,
                                      url, source_id, subtopics, extra, summary_id)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (person_id, topic_key, side, md5(url || '|' || text)) do update set
                     kind=excluded.kind, status=excluded.status, context=coalesce(excluded.context, entries.context),
                     extra=entries.extra || excluded.extra, source_id=coalesce(excluded.source_id, entries.source_id),
                     summary_id=coalesce(excluded.summary_id, entries.summary_id)
                   returning id, (xmax = 0) as inserted""",
                (person_id, topic, side, x.get("kind"), x["text"], x.get("ctx"), x.get("status"),
                 parse_date(x.get("iso") or x.get("date")), x.get("date"), x["url"], source_id,
                 x.get("tags") or [], Jsonb(extra), summary_id))
    return cur.fetchone()


def set_position(cur, person_id, topic, key_point, summary=None):
    cur.execute("""insert into positions(person_id, topic_key, key_point, summary) values (%s,%s,%s,%s)
                   on conflict (person_id, topic_key) do update set
                     key_point=coalesce(positions.key_point, excluded.key_point),
                     summary=coalesce(nullif(positions.summary,''), excluded.summary)""",
                (person_id, topic, key_point, summary))


# ---------- summaries cache and AI spending ----------
def summary_cache(con):
    with con.cursor() as cur:
        cur.execute("select record_id as id, summary, basis, model, made::text as made from summaries")
        return {r["id"]: dict(r) for r in cur.fetchall()}


def summary_saver(con):
    def save(rec):
        with con.cursor() as cur:
            cur.execute("""insert into summaries(record_id, summary, basis, model) values (%s,%s,%s,%s)
                           on conflict (record_id) do update set summary=excluded.summary, basis=excluded.basis,
                           model=excluded.model, made=current_date""",
                        (rec["id"], rec["summary"], rec["basis"], rec["model"]))
        con.commit()
    return save


def spent_this_month(con):
    with con.cursor() as cur:
        cur.execute("select usd from ai_spend_this_month")
        return float(cur.fetchone()["usd"])


def log_spend(con, purpose, model, usd):
    with con.cursor() as cur:
        cur.execute("insert into ai_spend(purpose, model, usd) values (%s,%s,%s)", (purpose, model, round(usd, 4)))
    con.commit()


def start_run(con, step):
    with con.cursor() as cur:
        cur.execute("insert into runs(step) values (%s) returning id", (step,))
        rid = cur.fetchone()["id"]
    con.commit()
    return rid


def finish_run(con, rid, stats):
    with con.cursor() as cur:
        cur.execute("update runs set finished_at=now(), stats=%s where id=%s", (Jsonb(stats), rid))
    con.commit()
