-- Firebase Crashlytics — app stability (crash-free rates, crashes, ANRs, top issues).
-- Populated by etl_crashlytics.py (Crashlytics Reports API, prod project only):
--   • appSummary report, daily granularity  -> fact_crashlytics (one tidy row per
--     day / platform / metric: crash-free users & sessions %, crashes, non-fatals,
--     ANRs, impacted & total users).
--   • topIssues report over the window       -> fact_crashlytics_issues (the current
--     worst issues, one row per issue; the ETL replaces the snapshot each run).
-- Covers both mobile apps in the prod Firebase project (858427950805):
--   iOS  com.app.dalal   (1:858427950805:ios:c2258787c1fb75908e045c)
--   Android com.app.dallal (1:858427950805:android:9cf3cb21f340c3ea8e045c)
-- The dashboard "App Analytics" tab (app-v2.js renderCrashlytics) reads these live.
--
-- RLS mirrors the other fact_* tables: signed-in users read; the ETL writes with
-- the service_role key (which bypasses RLS).

-- ---------------------------------------------------------------------------
-- 1. fact_crashlytics — tidy/long daily metrics, one value per day/platform/metric.
--    metric ∈ {crash_free_users_pct, crash_free_sessions_pct, crashes,
--              non_fatals, anrs, impacted_users, total_users}
--    platform ∈ {ios, android}
-- ---------------------------------------------------------------------------
create table if not exists public.fact_crashlytics (
  id          text        primary key,   -- '<platform>|<date>|<metric>' so reruns upsert idempotently
  date        date        not null,
  platform    text        not null default 'ios',
  metric      text        not null,
  value       numeric     not null default 0,
  updated_at  timestamptz not null default now(),
  unique (date, platform, metric)
);
create index if not exists idx_crashlytics_date     on public.fact_crashlytics (date desc);
create index if not exists idx_crashlytics_platform on public.fact_crashlytics (platform);

-- ---------------------------------------------------------------------------
-- 2. fact_crashlytics_issues — current top issues snapshot, one row per issue.
--    The ETL clears a platform's rows and re-inserts the latest top-N each run.
-- ---------------------------------------------------------------------------
create table if not exists public.fact_crashlytics_issues (
  id                 text        primary key,   -- '<platform>|<issue_id>'
  platform           text        not null default 'ios',
  issue_id           text        not null,
  title              text,
  subtitle           text,
  error_type         text,                       -- FATAL | NON_FATAL | ANR
  events             integer     not null default 0,
  impacted_users     integer     not null default 0,
  uri                text,                        -- deep link to the issue in the Firebase console
  first_seen_version text,
  last_seen_version  text,
  window_days        integer,                     -- the lookback the counts cover
  captured_date      date,                        -- the day this snapshot was taken
  updated_at         timestamptz not null default now(),
  unique (platform, issue_id)
);
create index if not exists idx_crashlytics_issues_platform on public.fact_crashlytics_issues (platform, events desc);

-- ---------------------------------------------------------------------------
-- Row Level Security — read for signed-in users; writes via service_role only.
-- ---------------------------------------------------------------------------
alter table public.fact_crashlytics        enable row level security;
alter table public.fact_crashlytics_issues enable row level security;

drop policy if exists "authenticated read crashlytics"        on public.fact_crashlytics;
drop policy if exists "authenticated read crashlytics_issues" on public.fact_crashlytics_issues;

create policy "authenticated read crashlytics"
  on public.fact_crashlytics        for select to authenticated using (true);
create policy "authenticated read crashlytics_issues"
  on public.fact_crashlytics_issues for select to authenticated using (true);

-- ---------------------------------------------------------------------------
-- 3. crashlytics_alert_status() — minimal, anon-callable surface for the daily
--    "crash-free < 99%" email-alert routine (a cloud agent with only the public
--    anon key). SECURITY DEFINER returns ONLY the latest *complete* day's
--    crash-free users % per platform (two numbers) — the fact_crashlytics_issues
--    stack traces stay authenticated-only. Routine: trig_01CVu8MteYGUgg6Jr39mNC5P.
-- ---------------------------------------------------------------------------
create or replace function public.crashlytics_alert_status()
returns table(platform text, day date, crash_free_users_pct numeric)
language sql stable security definer set search_path = public as $$
  select distinct on (platform) platform, date as day, value as crash_free_users_pct
  from public.fact_crashlytics
  where metric = 'crash_free_users_pct' and date < current_date
  order by platform, date desc
$$;
revoke all on function public.crashlytics_alert_status() from public;
grant execute on function public.crashlytics_alert_status() to anon, authenticated;
