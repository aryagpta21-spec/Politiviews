#!/bin/sh
# One-time copy of the PolitiViews tables from Supabase into Aurora. Runs in the official postgres image on Fargate
# (infra/run-job.sh copy). Needs SOURCE_URL (the Supabase address) and the PG* settings for Aurora.
# Refuses to run if Aurora already has tables, so it can't copy twice by accident (set PV_FORCE=yes to override).
set -eu

say() { echo "[copy] $*"; }
# (No dollar-brace variables in this file: CloudFormation would read them as placeholders, since the script goes into the template.)
API_USER=$(printenv PV_API_DB_USER || echo pv_api)
POLICY="$API_USER"_read

say "Waking Aurora and checking it's empty..."
n=$(psql -tAc "select count(*) from information_schema.tables where table_schema = 'public'")
if [ "$n" != "0" ] && [ "$(printenv PV_FORCE || true)" != "yes" ]; then
  say "Aurora already has $n tables, so nothing was copied. (To copy anyway, run with PV_FORCE=yes.)"
  exit 1
fi

say "Reading the tables from Supabase (public schema only)..."
pg_dump "$SOURCE_URL" --schema=public --no-owner --no-privileges --no-comments --no-publications \
  --no-subscriptions --format=plain > /tmp/dump.sql
# Aurora's database already has a public schema; skip the line that would create it again.
sed -i -e '/^CREATE SCHEMA public;$/d' /tmp/dump.sql
say "Read $(grep -c '^COPY ' /tmp/dump.sql) tables ($(wc -c < /tmp/dump.sql) bytes)."

say "Writing them into Aurora..."
psql -v ON_ERROR_STOP=1 -q -f /tmp/dump.sql > /dev/null

say "Letting the read API log in (IAM, read-only)..."
psql -v ON_ERROR_STOP=1 -q <<SQL
do \$\$ begin
  if not exists (select 1 from pg_roles where rolname = '$API_USER') then create role $API_USER login; end if;
end \$\$;
grant rds_iam to $API_USER;
grant connect on database "$PGDATABASE" to $API_USER;
grant usage on schema public to $API_USER;
grant select on all tables in schema public to $API_USER;
alter default privileges in schema public grant select on tables to $API_USER;
-- Supabase turns on row-level security; without a policy the read API would see no rows at all.
do \$\$ declare t text; begin
  for t in select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where n.nspname = 'public' and c.relkind in ('r', 'p') and c.relrowsecurity loop
    if not exists (select 1 from pg_policies where schemaname = 'public' and tablename = t and policyname = '$POLICY') then
      execute format('create policy %I on public.%I for select to $API_USER using (true)', '$POLICY', t);
    end if;
  end loop;
end \$\$;
SQL

say "Comparing row counts, table by table:"
tables=$(psql -tAc "select tablename from pg_tables where schemaname = 'public' order by 1")
bad=0
for t in $tables; do
  a=$(psql "$SOURCE_URL" -tAc "select count(*) from public.\"$t\"")
  b=$(psql -tAc "select count(*) from public.\"$t\"")
  if [ "$a" = "$b" ]; then mark="ok"; else mark="DIFFERENT"; bad=$((bad + 1)); fi
  printf '[copy]   %-32s supabase %8s   aurora %8s   %s\n' "$t" "$a" "$b" "$mark"
done
if [ "$bad" -ne 0 ]; then say "$bad tables differ. Don't switch over yet."; exit 1; fi
say "Done: every table matches."
