-- ---------- positions shared by several people ("By position" view) ----------
-- Built per topic by politiviews.stances: one AI call proposes groups, code checks that every member is backed by
-- their own saved entries, and reviewers approve them like entries.
create table if not exists stance_groups (
  id          bigserial primary key,
  topic_key   text not null references topics(key) on delete cascade,
  subtopic    text,
  title       text not null,                 -- the position, e.g. 'Make the 2017 tax cuts permanent'
  description text,                          -- one neutral sentence
  sort        int not null default 0,        -- by group size, never by party
  label       text not null default 'ai_unreviewed' check (label in ('ai_unreviewed','ai_verified','human')),
  reviewer    text,
  reviewed_at timestamptz,
  hidden      boolean not null default false,
  model       text,
  created_at  timestamptz not null default now()
);
create index if not exists stance_groups_topic on stance_groups(topic_key, sort);

create table if not exists stance_members (
  group_id  bigint not null references stance_groups(id) on delete cascade,
  person_id text   not null references people(id) on delete cascade,
  entry_ids bigint[] not null,               -- the entries that place this person in the group (checked by code)
  primary key (group_id, person_id)
);

create table if not exists stance_topics (   -- when each topic was last grouped, so unchanged topics are skipped
  topic_key  text primary key references topics(key) on delete cascade,
  input_hash text not null,
  groups     int  not null default 0,
  model      text,
  usd        numeric(10,4) not null default 0,
  built_at   timestamptz not null default now()
);

-- Fixed, broad positions (politiviews.positions): written once per topic, approved by an admin, never regrouped.
alter table stance_groups add column if not exists fixed boolean not null default false;
alter table stance_groups add column if not exists approved_at timestamptz;   -- set when an admin approves a broad position

create table if not exists entry_positions (  -- which fixed positions each entry supports (checked once per entry)
  entry_id   bigint primary key references entries(id) on delete cascade,
  topic_key  text   not null references topics(key) on delete cascade,
  group_ids  bigint[] not null default '{}',  -- empty: checked, supports none
  model      text,                            -- the model that sorted it, or 'admin' for a correction
  checked_at timestamptz not null default now()
);
create index if not exists entry_positions_topic on entry_positions(topic_key);

create table if not exists position_checks (  -- when each topic's positions were last checked for missing views (monthly)
  topic_key  text primary key references topics(key) on delete cascade,
  checked_at timestamptz not null default now()
);

-- Same lock as the other tables: the browser's public key can't read or write these.
alter table stance_groups  enable row level security;
alter table stance_members enable row level security;
alter table stance_topics  enable row level security;
alter table entry_positions enable row level security;
alter table position_checks enable row level security;
