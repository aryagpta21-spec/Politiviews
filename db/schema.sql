-- PolitiViews database (PostgreSQL; on AWS, Aurora Serverless v2).
-- Built for everyone and every topic; who actually gets collected is controlled by people.active.
-- Safe to run more than once.

-- ---------- who ----------
create table if not exists people (
  id          text primary key,              -- short site id, e.g. 'aoc'
  name        text not null,
  party       text,
  bioguide    text unique,                   -- Congress ID, when they have served in Congress
  fr_slug     text,                          -- Federal Register president slug, for presidents
  state_id    text,                          -- for state officials later (e.g. Open States ID)
  aliases     text[] not null default '{}',
  bio         text,
  active      boolean not null default false, -- only active people are collected and built
  added_at    timestamptz not null default now()
);

create table if not exists offices (
  id           bigserial primary key,
  person_id    text not null references people(id) on delete cascade,
  title        text not null,                -- "U.S. Senator", "Vice President", "Mayor"
  jurisdiction text,                         -- "California", "New York City"
  level        text not null check (level in ('federal','state','local')),
  start_date   date,
  end_date     date,                         -- null = current
  source_url   text
);
create index if not exists offices_person on offices(person_id);

-- ---------- what (topics are data, not code) ----------
create table if not exists topics (
  key     text primary key,                  -- 'economy'
  label   text not null,
  primer  text,                              -- neutral background shown on the site
  icon    text,                              -- inline SVG paths
  sort    int not null default 0,
  active  boolean not null default true
);
create table if not exists subtopics (
  topic_key text not null references topics(key) on delete cascade,
  name      text not null,
  sort      int not null default 0,
  primary key (topic_key, name)
);
create table if not exists topic_rules (     -- how records and passages are matched to topics
  topic_key text not null references topics(key) on delete cascade,
  kind      text not null check (kind in ('policy_area','word','search_word')),
  value     text not null,
  primary key (topic_key, kind, value)
);

-- ---------- sources: every document once, linked to everyone involved ----------
create table if not exists sources (
  id           bigserial primary key,
  url          text not null unique,
  kind         text not null,                -- speech, floor_speech, press_release, press_conference, hearing,
                                             -- debate, interview, bill, amendment, vote, order, proclamation,
                                             -- memorandum, petition, tie_vote, social_post
  title        text,
  publisher    text,
  published    date,
  fetched_at   timestamptz not null default now(),
  sha256       text,                         -- fingerprint of the saved text
  text         text,                         -- may be null when stored in file storage instead
  storage_path text,                         -- path of a large text stored outside the table (unused so far)
  meta         jsonb not null default '{}'
);
create index if not exists sources_kind_date on sources(kind, published);

create table if not exists source_people (
  source_id bigint not null references sources(id) on delete cascade,
  person_id text   not null references people(id) on delete cascade,
  role      text   not null,                 -- speaker, author, sponsor, cosponsor, voter, signer,
                                             -- petition_signer, tie_breaker
  detail    jsonb  not null default '{}',    -- e.g. {"vote":"Yea"}
  primary key (source_id, person_id, role)
);
create index if not exists source_people_person on source_people(person_id, role);

-- searchable pieces of text, with who is speaking
create table if not exists passages (
  id         bigserial primary key,
  source_id  bigint not null references sources(id) on delete cascade,
  seq        int not null,
  speaker_id text references people(id) on delete set null,
  text       text not null,
  tsv        tsvector generated always as (to_tsvector('english', text)) stored,
  unique (source_id, seq)
);
create index if not exists passages_tsv on passages using gin(tsv);
create index if not exists passages_speaker on passages(speaker_id);

create table if not exists passage_topics (
  passage_id bigint not null references passages(id) on delete cascade,
  topic_key  text   not null references topics(key) on delete cascade,
  primary key (passage_id, topic_key)
);

-- ---------- what the site shows ----------
create table if not exists entries (
  id             bigserial primary key,
  person_id      text not null references people(id) on delete cascade,
  topic_key      text not null references topics(key) on delete cascade,
  side           text not null check (side in ('said','did')),
  kind           text,                       -- 'Wrote a bill', 'Vote', 'Executive order' ... (null for said)
  text           text not null,              -- the quote, or the action sentence filled in by code
  context        text,                       -- one-line context for quotes
  status         text,
  entry_date     date,
  date_text      text,                       -- as displayed, e.g. 'June 7, 2021'
  url            text not null,
  source_id      bigint references sources(id) on delete set null,
  subtopics      text[] not null default '{}',
  extra          jsonb not null default '{}',-- record, sub, bill_url, note, court, where, src, link ...
  summary_id     text,                       -- record id in summaries
  label          text not null default 'ai_unreviewed' check (label in ('ai_unreviewed','ai_verified','human')),
  quote_verified boolean,                    -- word-for-word check result (said)
  reviewer       text,
  reviewed_at    timestamptz,
  hidden         boolean not null default false,
  created_at     timestamptz not null default now()
);
create unique index if not exists entries_unique on entries(person_id, topic_key, side, md5(url || '|' || text));
create index if not exists entries_person_topic on entries(person_id, topic_key, side);

-- one-line position and summary per person and topic
create table if not exists positions (
  person_id  text not null references people(id) on delete cascade,
  topic_key  text not null references topics(key) on delete cascade,
  key_point  text,
  summary    text,
  label      text not null default 'ai_unreviewed',
  updated_at timestamptz not null default now(),
  primary key (person_id, topic_key)
);

-- "What it does" summaries, written once per record and reused everywhere
create table if not exists summaries (
  record_id   text primary key,              -- 'bill:119-hr-1', 'fr:2025-02006'
  summary     text not null,                 -- empty string = tried, nothing usable
  basis       text,
  model       text,
  made        date not null default current_date,
  reviewed_by text,
  reviewed_at timestamptz
);

-- ---------- housekeeping ----------
create table if not exists search_log (
  id        bigserial primary key,
  q         text,
  topic_key text,
  person_id text,
  at        timestamptz not null default now()
);
create table if not exists jobs (            -- the same build never runs twice at once
  key         text primary key,              -- 'build:aoc|guns'
  status      text not null,                 -- running, done, failed
  started_at  timestamptz not null default now(),
  finished_at timestamptz,
  note        text
);
create table if not exists ai_spend (
  id            bigserial primary key,
  at            timestamptz not null default now(),
  purpose       text not null,               -- 'summary', 'quotes', 'position', 'stances'
  model         text,
  input_tokens  int,
  output_tokens int,
  usd           numeric(10,4) not null default 0
);
create or replace view ai_spend_this_month as
  select coalesce(sum(usd),0)::numeric(10,2) as usd from ai_spend where at >= date_trunc('month', now());

create table if not exists settings (      -- changed on the Admin page (pipeline/politiviews/settings.py)
  key        text primary key,
  value      jsonb not null,
  updated_at timestamptz not null default now(),
  updated_by text
);

create table if not exists runs (
  id          bigserial primary key,
  started_at  timestamptz not null default now(),
  finished_at timestamptz,
  step        text,
  stats       jsonb not null default '{}'
);

-- ---------- row-level security ----------
-- On for every table. The jobs log in as the tables' owner and are not affected; the read API's read-only login
-- (pv_api) gets a select-only policy on each table from infra/jobs/run.py. Nobody else can read or write.
do $$ declare t text; begin
  foreach t in array array['people','offices','topics','subtopics','topic_rules','sources','source_people','passages',
                           'passage_topics','entries','positions','summaries','search_log','jobs','ai_spend','runs'] loop
    execute format('alter table %I enable row level security', t);
  end loop;
end $$;
