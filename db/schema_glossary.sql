-- Glossary: plain definitions of hard terms used on the site. Safe to run more than once.
create table if not exists glossary (
  term        text primary key,              -- as shown, e.g. 'CBP', 'ad valorem'
  definition  text not null,
  source      text not null default 'seed',  -- seed (written with PolitiViews) | ai (drafted by the nightly job)
  label       text not null default 'ai_unreviewed' check (label in ('ai_unreviewed','ai_verified','human')),
  example     text,                          -- a sentence from the site where it was found
  made        date not null default current_date,
  reviewed_by text,
  reviewed_at timestamptz,
  hidden      boolean not null default false
);
-- terms the nightly job noticed in summaries and action text, waiting for a definition (or skipped)
create table if not exists glossary_candidates (
  term       text primary key,
  example    text,
  uses       int not null default 0,
  first_seen date not null default current_date,
  status     text not null default 'new' check (status in ('new','defined','skipped'))
);
alter table glossary enable row level security;
alter table glossary_candidates enable row level security;
