-- Watchman cloud monitor: schema ops on project lv-preaching (cvuwdlmlukepwfffpgdu).
-- Additive only. Touches no app schema. Roll back with: drop schema ops cascade;
-- plus select cron.unschedule('ops-retention');
--
-- Access model: RLS on every table with NO policies, and no grants to anon or
-- authenticated, so the Data API can never read or write ops. The Edge
-- Functions (beat, monitor, notify, status) connect with SUPABASE_DB_URL and
-- check their own X-Ops-Token against the SHA-256 hashes in ops.tokens.

create schema if not exists ops;
comment on schema ops is 'Watchman cloud monitor (heartbeats, expected schedule, alerts). Private: no API exposure.';
revoke all on schema ops from public, anon, authenticated;

-- Tokens: only SHA-256 hashes live here. Plaintext is generated on Anthony's
-- machine by scripts/make-ops-tokens.py and never stored in the database.
create table ops.tokens (
  name          text primary key check (name ~ '^[a-z0-9][a-z0-9-]{1,39}$'),
  token_sha256  text not null unique check (token_sha256 ~ '^[0-9a-f]{64}$'),
  scopes        text[] not null check (scopes <@ array['beat','notify','status','monitor','manifest']::text[] and cardinality(scopes) > 0),
  hosts         text[],
  note          text,
  created_at    timestamptz not null default now(),
  revoked_at    timestamptz
);
comment on table ops.tokens is 'X-Ops-Token hashes with scopes. hosts null = any host may be claimed in a beat.';

-- The expected-schedule manifest (watchman/config/expected.json), synced.
create table ops.expected (
  id                     text primary key,
  job                    text not null,
  host                   text not null,
  evidence               text not null,
  state                  text not null check (state in ('active','paused','retired','planned')),
  severity               text not null check (severity in ('high','default','digest')),
  interval_minutes       integer,
  grace_minutes          integer,
  max_silence_hours      numeric,
  escalate_after_hours   numeric,
  fail_threshold         integer not null default 1,
  start_timeout_minutes  integer,
  detail                 text not null default 'drop' check (detail in ('allow','drop')),
  needs_mac              boolean not null default false,
  rotate_by              date,
  spec                   jsonb not null,
  activated_at           timestamptz not null default now(),
  synced_at              timestamptz not null default now(),
  unique (job, host)
);

-- Append log of every accepted beat (35-day retention).
create table ops.beats (
  id           bigint generated always as identity primary key,
  received_at  timestamptz not null default now(),
  job          text not null,
  host         text not null,
  status       text not null check (status in ('start','ok','warn','fail')),
  ts           timestamptz not null,
  run_id       text,
  duration_s   numeric,
  detail       text,
  source       text,
  token_name   text,
  known        boolean not null default false
);
create index beats_job_host_ts on ops.beats (job, host, ts desc);
create index beats_received_at on ops.beats (received_at);

-- Latest state per (job, host).
create table ops.job_state (
  job            text not null,
  host           text not null,
  last_status    text not null,
  last_ts        timestamptz not null,
  last_ok_ts     timestamptz,
  last_fail_ts   timestamptz,
  last_start_ts  timestamptz,
  fail_streak    integer not null default 0,
  last_detail    text,
  last_run_id    text,
  known          boolean not null default false,
  updated_at     timestamptz not null default now(),
  primary key (job, host)
);

-- Latest result per uptime check, with a failure streak and weekly counters.
create table ops.uptime (
  id                text primary key,
  url               text not null,
  last_checked_at   timestamptz,
  last_ok_at        timestamptz,
  last_status_code  integer,
  last_error        text,
  fail_streak       integer not null default 0,
  down_since        timestamptz,
  checks_total      integer not null default 0,
  checks_ok         integer not null default 0,
  counters_since    timestamptz not null default now()
);

-- What was sent, for dedupe (one message per streak plus a daily reminder).
create table ops.alerts (
  id                   bigint generated always as identity primary key,
  job                  text not null,
  kind                 text not null,
  streak_key           text not null,
  severity             text not null default 'default',
  message              text not null,
  first_seen_at        timestamptz not null default now(),
  last_sent_at         timestamptz,
  send_count           integer not null default 0,
  delivered            boolean not null default false,
  resolved_at          timestamptz,
  recovered_notified   boolean not null default false,
  unique (job, kind, streak_key)
);
create index alerts_open on ops.alerts (resolved_at) where resolved_at is null;

-- Weekly digest (Sunday 17:30 Pacific), also read by the weekly report.
create table ops.digest (
  id           bigint generated always as identity primary key,
  week_ending  date not null unique,
  created_at   timestamptz not null default now(),
  summary      text not null,
  body         jsonb not null
);

-- Relay sends (rate limit and audit; no message bodies stored).
create table ops.notify_log (
  id          bigint generated always as identity primary key,
  sent_at     timestamptz not null default now(),
  token_name  text,
  event       text,
  delivered   boolean not null default false
);
create index notify_log_sent_at on ops.notify_log (sent_at);

-- One row per monitor run.
create table ops.runs (
  id           bigint generated always as identity primary key,
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  issues       integer,
  sent         boolean,
  error        text
);
create index runs_started_at on ops.runs (started_at);

-- Record one beat: append to ops.beats and move ops.job_state forward.
-- A late, older beat is logged but never rewinds the state; a resent beat
-- (same ts, same status) never double-counts a failure streak.
create or replace function ops.record_beat(
  p_job text, p_host text, p_status text, p_ts timestamptz, p_run_id text,
  p_duration numeric, p_detail text, p_source text, p_token text
) returns boolean
language plpgsql
set search_path = ''
as $$
declare
  v_known  boolean := false;
  v_allow  boolean := false;
  v_detail text;
begin
  select true, e.detail = 'allow' into v_known, v_allow
    from ops.expected e where e.job = p_job and e.host = p_host;
  v_known := coalesce(v_known, false);
  v_detail := case when coalesce(v_allow, false) then left(p_detail, 140) end;

  insert into ops.beats (job, host, status, ts, run_id, duration_s, detail, source, token_name, known)
  values (p_job, p_host, p_status, p_ts, p_run_id, p_duration, v_detail, p_source, p_token, v_known);

  insert into ops.job_state as s (job, host, last_status, last_ts, last_ok_ts, last_fail_ts,
                                  last_start_ts, fail_streak, last_detail, last_run_id, known, updated_at)
  values (p_job, p_host, p_status, p_ts,
          case when p_status in ('ok','warn') then p_ts end,
          case when p_status = 'fail' then p_ts end,
          case when p_status = 'start' then p_ts end,
          case when p_status = 'fail' then 1 else 0 end,
          v_detail, p_run_id, v_known, now())
  on conflict (job, host) do update set
    fail_streak = case
      when excluded.last_ts < s.last_ts then s.fail_streak
      when excluded.last_ts = s.last_ts and excluded.last_status = s.last_status then s.fail_streak
      when excluded.last_status = 'fail' then s.fail_streak + 1
      when excluded.last_status = 'start' then s.fail_streak
      else 0 end,
    last_status   = case when excluded.last_ts >= s.last_ts then excluded.last_status else s.last_status end,
    last_detail   = case when excluded.last_ts >= s.last_ts then excluded.last_detail else s.last_detail end,
    last_run_id   = case when excluded.last_ts >= s.last_ts then excluded.last_run_id else s.last_run_id end,
    last_ts       = greatest(s.last_ts, excluded.last_ts),
    last_ok_ts    = greatest(s.last_ok_ts, excluded.last_ok_ts),
    last_fail_ts  = greatest(s.last_fail_ts, excluded.last_fail_ts),
    last_start_ts = greatest(s.last_start_ts, excluded.last_start_ts),
    known         = excluded.known,
    updated_at    = now();
  return v_known;
end;
$$;

-- Replace ops.expected with the manifest (source of truth: the repo file).
-- Entries switching into state active get a fresh activated_at, so a newly
-- shipped job is not reported as "never reported" before its first window.
create or replace function ops.sync_expected(p_jobs jsonb) returns integer
language plpgsql
set search_path = ''
as $$
declare
  v_count integer;
begin
  if jsonb_typeof(p_jobs) <> 'array' or jsonb_array_length(p_jobs) = 0 then
    raise exception 'sync_expected: expected a non-empty JSON array';
  end if;

  insert into ops.expected as x (id, job, host, evidence, state, severity, interval_minutes,
    grace_minutes, max_silence_hours, escalate_after_hours, fail_threshold, start_timeout_minutes,
    detail, needs_mac, rotate_by, spec, activated_at, synced_at)
  select j->>'id',
         coalesce(j->>'job', j->>'id'),
         j->>'host',
         j->>'evidence',
         j->>'state',
         j->>'severity',
         (j->>'interval_minutes')::integer,
         (j->>'grace_minutes')::integer,
         (j->>'max_silence_hours')::numeric,
         (j->>'escalate_after_hours')::numeric,
         coalesce((j->>'fail_threshold')::integer, 1),
         (j->>'start_timeout_minutes')::integer,
         coalesce(j->>'detail', 'drop'),
         coalesce((j->>'needs_mac')::boolean, false),
         (j->>'rotate_by')::date,
         j,
         now(), now()
    from jsonb_array_elements(p_jobs) j
  on conflict (id) do update set
    job = excluded.job, host = excluded.host, evidence = excluded.evidence,
    activated_at = case when x.state <> 'active' and excluded.state = 'active' then now() else x.activated_at end,
    state = excluded.state, severity = excluded.severity,
    interval_minutes = excluded.interval_minutes, grace_minutes = excluded.grace_minutes,
    max_silence_hours = excluded.max_silence_hours, escalate_after_hours = excluded.escalate_after_hours,
    fail_threshold = excluded.fail_threshold, start_timeout_minutes = excluded.start_timeout_minutes,
    detail = excluded.detail, needs_mac = excluded.needs_mac, rotate_by = excluded.rotate_by,
    spec = excluded.spec, synced_at = now();

  delete from ops.expected e
   where not exists (select 1 from jsonb_array_elements(p_jobs) j where j->>'id' = e.id);

  update ops.job_state s set known = exists (
    select 1 from ops.expected e where e.job = s.job and e.host = s.host);

  select count(*) into v_count from ops.expected;
  return v_count;
end;
$$;

-- Lock everything down: no API role can see or call anything in ops.
alter table ops.tokens     enable row level security;
alter table ops.expected   enable row level security;
alter table ops.beats      enable row level security;
alter table ops.job_state  enable row level security;
alter table ops.uptime     enable row level security;
alter table ops.alerts     enable row level security;
alter table ops.digest     enable row level security;
alter table ops.notify_log enable row level security;
alter table ops.runs       enable row level security;

revoke all on all tables in schema ops from public, anon, authenticated;
revoke all on all sequences in schema ops from public, anon, authenticated;
revoke all on all functions in schema ops from public, anon, authenticated;
alter default privileges in schema ops revoke all on tables from public, anon, authenticated;
alter default privileges in schema ops revoke all on sequences from public, anon, authenticated;
alter default privileges in schema ops revoke all on functions from public, anon, authenticated;

-- Retention (daily 03:17 Pacific in summer): beats, runs and relay log 35 days,
-- resolved alerts 90 days, digests about a year.
select cron.schedule(
  'ops-retention',
  '17 10 * * *',
  $job$
    delete from ops.beats      where received_at < now() - interval '35 days';
    delete from ops.runs       where started_at  < now() - interval '35 days';
    delete from ops.notify_log where sent_at     < now() - interval '35 days';
    delete from ops.alerts     where resolved_at < now() - interval '90 days';
    delete from ops.digest     where created_at  < now() - interval '400 days';
  $job$
);
