-- ===========================================================================
-- fact_push_kpis — server-side cache of the Alerts & Notifications (A-series)
-- KPIs, fetched from the Production Admin Analytics API by etl_push.py.
--
-- WHY THIS TABLE EXISTS
-- The eight A-series KPIs (A10,A11,A12,A14,A19,A20,A21,A22) are produced by the
-- Dallal admin API endpoint /api/admin/analytics/push_notifications. The browser
-- dashboard cannot call it directly: it requires an admin JWT (401 otherwise) and
-- the API sends no CORS allow-origin for GitHub Pages (CSP connect-src 'self').
-- So etl_push.py authenticates server-side, fetches each reporting period, and
-- upserts the mapped KPI values here. The dashboard reads this table under the
-- signed-in user's JWT, exactly like every other fact_* table.
--
-- One row per (period_key, kpi_id). period_key ∈
--   '7d' | '30d' | 'this_month' | 'last_month' | 'qtd'   (matches the UI picker)
-- ===========================================================================

create table if not exists public.fact_push_kpis (
  period_key    text        not null,   -- reporting period the UI selector maps to
  kpi_id        text        not null,   -- A10 / A11 / ... workbook id
  value         numeric,                -- the KPI value (pct, ratio or count per unit)
  prev_value    numeric,                -- same KPI over the previous comparable window
  unit          text,                   -- 'pct' | 'ratio' | 'count'
  numerator     numeric,
  denominator   numeric,
  measurable    boolean     default true,  -- false when the metric cannot yet be measured (A19/A22)
  components     jsonb       default '{}'::jsonb, -- raw source breakdown (by_platform, fcm/cometchat, …)
  window_start  date,
  window_end    date,
  captured_at   timestamptz not null default now(),
  primary key (period_key, kpi_id)
);

comment on table public.fact_push_kpis is
  'Push/Alerts A-series KPIs cached from /api/admin/analytics/push_notifications by etl_push.py. Never populated client-side.';

-- ---------------------------------------------------------------------------
-- RLS: signed-in users may read; only the service_role (etl_push.py) writes.
-- ---------------------------------------------------------------------------
alter table public.fact_push_kpis enable row level security;

drop policy if exists "push_kpis read for authenticated" on public.fact_push_kpis;
create policy "push_kpis read for authenticated"
  on public.fact_push_kpis for select
  to authenticated
  using (true);

-- (writes come through PostgREST with the service_role key, which bypasses RLS)
