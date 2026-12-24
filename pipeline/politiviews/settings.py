"""Settings admins change on the Admin page (Settings tab), kept in the database's `settings` table.

Each value falls back to its environment variable, then to the default here. The jobs call apply() when they start,
so a change takes effect from the next run.
"""
import json
import os
import re

TABLE = """create table if not exists settings (
  key        text primary key,
  value      jsonb not null,
  updated_at timestamptz not null default now(),
  updated_by text
)"""

# key: (default, environment variable, description)
SPEC = {
    "monthly_budget_usd": (10.0, "PV_MONTHLY_BUDGET", "Monthly cap on AI spending, in US dollars"),
    "summary_model": ("claude-haiku-5-5", "PV_SUMMARY_MODEL", "Model for bill summaries, glossary terms and quote review"),
    "stance_model": ("claude-sonnet-5-5", "PV_STANCE_MODEL", "Model for position groups"),
}
MODEL_RE = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{2,60}$")


def validate(key, value):
    """The cleaned value, or ValueError with a message for the admin."""
    if key not in SPEC:
        raise ValueError(f"Unknown setting: {key}")
    if key == "monthly_budget_usd":
        try:
            v = round(float(value), 2)
        except (TypeError, ValueError):
            raise ValueError("The monthly budget must be a number of dollars.")
        if not 0 <= v <= 200:
            raise ValueError("The monthly budget must be between $0 and $200.")
        return v
    v = str(value or "").strip()
    if not MODEL_RE.match(v):
        raise ValueError(f"'{v}' doesn't look like a Claude model name (for example claude-haiku-5-5).")
    return v


def _env_default(key):
    default, env, _ = SPEC[key]
    raw = os.environ.get(env)
    if raw in (None, ""):
        return default
    try:
        return validate(key, raw)
    except ValueError:
        return default


def load(con):
    """{key: value} with database values over environment values over defaults."""
    out = {k: _env_default(k) for k in SPEC}
    with con.cursor() as cur:
        cur.execute("select to_regclass('public.settings') is not null as ok")
        if cur.fetchone()["ok"]:
            cur.execute("select key, value from settings")
            for r in cur.fetchall():
                if r["key"] in SPEC:
                    try:
                        out[r["key"]] = validate(r["key"], r["value"])
                    except ValueError:
                        pass
    con.commit()
    return out


def details(con):
    """For the Admin page: each setting with its value, default, description and last change."""
    vals = load(con)
    changed = {}
    with con.cursor() as cur:
        cur.execute("select to_regclass('public.settings') is not null as ok")
        if cur.fetchone()["ok"]:
            cur.execute("select key, updated_at, updated_by from settings")
            changed = {r["key"]: r for r in cur.fetchall()}
    con.commit()
    return [{"key": k, "value": vals[k], "default": _env_default(k), "description": SPEC[k][2],
             "updated_at": changed.get(k, {}).get("updated_at"), "updated_by": changed.get(k, {}).get("updated_by")}
            for k in SPEC]


def save(cur, values, who):
    """Validate and store {key: value}. Returns the cleaned values."""
    clean = {k: validate(k, v) for k, v in (values or {}).items()}
    for k, v in clean.items():
        cur.execute("""insert into settings(key, value, updated_by) values (%s, %s::jsonb, %s)
                       on conflict (key) do update set value=excluded.value, updated_at=now(),
                       updated_by=excluded.updated_by""", (k, json.dumps(v), who))
    return clean


def apply(con, log=print):
    """Load the settings and point each module at its model. Returns the settings."""
    from . import glossary, said, stances, summarize
    s = load(con)
    summarize.MODEL = glossary.MODEL = said.MODEL = s["summary_model"]
    stances.MODEL = s["stance_model"]
    log(f"settings: AI budget ${s['monthly_budget_usd']:.2f}/month; models {s['summary_model']}, {s['stance_model']}")
    return s
