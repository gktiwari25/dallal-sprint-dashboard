#!/usr/bin/env python3
"""
etl_push.py — Alerts & Notifications (A-series) KPI sync for the KPI Command Center.

The eight A-series KPIs live only in the Dallal admin API:
    GET https://api-v2.dallal.com.kw/api/admin/analytics/push_notifications
        ?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD        (max range 90 days)
    Authorization: Bearer <admin JWT>

The browser dashboard cannot call it (admin auth + no CORS). This server-side
script authenticates, fetches each reporting period, maps the response to the
workbook KPI ids, and upserts public.fact_push_kpis (service_role key). The
dashboard then reads that table under the signed-in user's JWT.

Auth: set admin credentials in .env (see keys below). You can instead paste a
short-lived bearer token via DALLAL_ADMIN_TOKEN to run without storing a password.

    .env keys
    ---------
    SUPABASE_URL=...
    SUPABASE_SERVICE_ROLE_KEY=...          # secret, server-side only
    DALLAL_ADMIN_API=https://api-v2.dallal.com.kw   # Production (default); uat-api for UAT
    DALLAL_ADMIN_EMAIL=you@dallal.com.kw
    DALLAL_ADMIN_PASSWORD=...
    # --- or, instead of email+password: ---
    DALLAL_ADMIN_TOKEN=eyJ...               # a bearer token copied from the admin UI

Run:  ./.venv/bin/python etl_push.py            # all standard periods
      ./.venv/bin/python etl_push.py --period 30d
"""
import os
import sys
import json
import argparse
import datetime as dt
from calendar import monthrange

import requests
from dotenv import load_dotenv

load_dotenv()

API_BASE = os.environ.get("DALLAL_ADMIN_API", "https://api-v2.dallal.com.kw").rstrip("/")
LOGIN_URL = API_BASE + "/api/admin/auth/login"
PUSH_URL = API_BASE + "/api/admin/analytics/push_notifications"
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
MAX_RANGE_DAYS = 90

TODAY = dt.date.today()


# --------------------------------------------------------------------------- #
#  Period windows — identical semantics to the dashboard's period picker.
# --------------------------------------------------------------------------- #
def _month_start(d):
    return d.replace(day=1)


def period_window(key):
    """Return (start_date, end_date) for a period key."""
    if key == "7d":
        return TODAY - dt.timedelta(days=6), TODAY
    if key == "30d":
        return TODAY - dt.timedelta(days=29), TODAY
    if key == "this_month":
        return _month_start(TODAY), TODAY
    if key == "last_month":
        first_this = _month_start(TODAY)
        last_prev = first_this - dt.timedelta(days=1)
        return _month_start(last_prev), last_prev
    if key == "qtd":
        q = (TODAY.month - 1) // 3
        start = dt.date(TODAY.year, q * 3 + 1, 1)
        return start, TODAY
    raise ValueError("unknown period %r" % key)


def prev_window(start, end):
    length = (end - start).days + 1
    p_end = start - dt.timedelta(days=1)
    p_start = p_end - dt.timedelta(days=length - 1)
    return p_start, p_end


def clamp_range(start, end):
    """The API caps the range at 90 days. Clamp from the start if needed."""
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        return end - dt.timedelta(days=MAX_RANGE_DAYS - 1), end, True
    return start, end, False


PERIODS = ["7d", "30d", "this_month", "last_month", "qtd"]


# --------------------------------------------------------------------------- #
#  Admin auth
# --------------------------------------------------------------------------- #
def get_token():
    tok = os.environ.get("DALLAL_ADMIN_TOKEN", "").strip()
    if tok:
        return tok
    email = os.environ.get("DALLAL_ADMIN_EMAIL", "").strip()
    password = os.environ.get("DALLAL_ADMIN_PASSWORD", "")
    if not (email and password):
        sys.exit("No admin credentials. Set DALLAL_ADMIN_TOKEN, or DALLAL_ADMIN_EMAIL + "
                 "DALLAL_ADMIN_PASSWORD in .env.")
    r = requests.post(LOGIN_URL, json={"email": email, "password": password}, timeout=30)
    if r.status_code != 200:
        sys.exit("Admin login failed (%s): %s" % (r.status_code, r.text[:300]))
    body = r.json()
    # token field varies; probe the usual locations
    for path in (("token",), ("access_token",), ("data", "token"),
                 ("data", "access_token"), ("meta", "token")):
        cur = body
        ok = True
        for p in path:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                ok = False
                break
        if ok and isinstance(cur, str) and cur:
            return cur
    sys.exit("Logged in but no token in response: %s" % json.dumps(body)[:300])


def fetch_push(token, start, end):
    s, e, clamped = clamp_range(start, end)
    r = requests.get(
        PUSH_URL,
        params={"start_date": s.isoformat(), "end_date": e.isoformat()},
        headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
        timeout=45,
    )
    if r.status_code != 200:
        raise RuntimeError("push_notifications %s: %s" % (r.status_code, r.text[:300]))
    data = r.json()
    # the payload may be wrapped in {data: {...}}
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], dict):
        data = data["data"]
    data["_clamped"] = clamped
    data["_start"] = s.isoformat()
    data["_end"] = e.isoformat()
    return data


# --------------------------------------------------------------------------- #
#  Map the API response to workbook KPI rows.
#  Field paths verified against the Production analytics bundle.
# --------------------------------------------------------------------------- #
def g(d, *path, default=None):
    cur = d
    for p in path:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return default
    return cur


def map_kpis(resp):
    """resp -> { kpi_id: {value, unit, numerator, denominator, measurable, components} }"""
    out = {}

    out["A10"] = dict(value=g(resp, "seekers_opted_in", "value"), unit="count",
                      components={"previous_value": g(resp, "seekers_opted_in", "previous_value")})

    out["A11"] = dict(value=g(resp, "notifications_sent_per_opted_in_seeker", "per_seeker"), unit="ratio",
                      numerator=g(resp, "notifications_sent_per_opted_in_seeker", "notifications_sent"),
                      denominator=g(resp, "notifications_sent_per_opted_in_seeker", "opted_in_seekers"),
                      components={})

    out["A12"] = dict(value=g(resp, "notifications_sent", "value"), unit="count",
                      components={"fcm": g(resp, "notifications_sent", "by_channel", "fcm"),
                                  "cometchat": g(resp, "notifications_sent", "by_channel", "cometchat"),
                                  "by_platform": g(resp, "notifications_sent", "by_platform")})

    out["A14"] = dict(value=g(resp, "notification_taps", "value"), unit="count",
                      components={"tap_rate_percentage": g(resp, "notification_taps", "tap_rate_percentage"),
                                  "sent_in_range": g(resp, "notification_taps", "sent_in_range"),
                                  "tapped_from_sent_in_range": g(resp, "notification_taps", "tapped_from_sent_in_range"),
                                  "by_platform": g(resp, "notification_taps", "by_platform")})

    ss = g(resp, "saved_search_alerts_matched_within_7_days", default={}) or {}
    out["A19"] = dict(value=ss.get("percentage"), unit="pct",
                      numerator=ss.get("value"), denominator=ss.get("measurable"),
                      measurable=(ss.get("measurable") not in (None, 0)),
                      components={"matched": ss.get("value"),
                                  "measurable": ss.get("measurable"),
                                  "pending_window": ss.get("pending_window"),
                                  "window_days": ss.get("window_days", 7)})

    out["A20"] = dict(value=g(resp, "push_opt_out_rate", "opt_out_rate_percentage"), unit="pct",
                      numerator=g(resp, "push_opt_out_rate", "opt_outs"),
                      denominator=g(resp, "push_opt_out_rate", "opted_in_at_start"),
                      components={})

    unopened = g(resp, "notifications_unopened_over_7_days", "value", default=0) or 0
    marked = g(resp, "notifications_marked_not_relevant", "value", default=0) or 0
    out["A21"] = dict(value=(unopened + marked), unit="count",
                      components={"unopened_over_7_days": unopened,
                                  "marked_not_relevant": marked,
                                  "notifications_sent": g(resp, "notifications_sent", "value")})

    enq = g(resp, "enquiry_notifications_within_1_minute", default={}) or {}
    out["A22"] = dict(value=enq.get("percentage"), unit="pct",
                      measurable=(enq.get("measurable") not in (None, 0)),
                      components={"value": enq.get("value"),
                                  "sla_seconds": enq.get("sla_seconds", 60)})
    return out


# --------------------------------------------------------------------------- #
#  Supabase upsert (PostgREST, service_role bypasses RLS)
# --------------------------------------------------------------------------- #
def upsert(rows):
    if not (SUPABASE_URL and SERVICE_KEY):
        sys.exit("Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in .env.")
    url = SUPABASE_URL + "/rest/v1/fact_push_kpis?on_conflict=period_key,kpi_id"
    r = requests.post(url, json=rows, timeout=45, headers={
        "apikey": SERVICE_KEY,
        "Authorization": "Bearer " + SERVICE_KEY,
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    })
    if r.status_code >= 300:
        raise RuntimeError("upsert failed %s: %s" % (r.status_code, r.text[:400]))


def run(periods):
    token = get_token()
    all_rows = []
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for key in periods:
        start, end = period_window(key)
        cur = fetch_push(token, start, end)
        p_start, p_end = prev_window(start, end)
        try:
            prev = fetch_push(token, p_start, p_end)
            prev_map = map_kpis(prev)
        except Exception as ex:                       # previous window is best-effort
            print("  (prev window skipped: %s)" % ex)
            prev_map = {}
        cur_map = map_kpis(cur)
        for kid, m in cur_map.items():
            all_rows.append({
                "period_key": key,
                "kpi_id": kid,
                "value": m.get("value"),
                "prev_value": (prev_map.get(kid) or {}).get("value"),
                "unit": m.get("unit"),
                "numerator": m.get("numerator"),
                "denominator": m.get("denominator"),
                "measurable": m.get("measurable", True),
                "components": m.get("components", {}),
                "window_start": cur["_start"],
                "window_end": cur["_end"],
                "captured_at": now,
            })
        print("  %-11s %s..%s  %d KPIs%s" % (key, cur["_start"], cur["_end"],
              len(cur_map), "  [range clamped to 90d]" if cur.get("_clamped") else ""))
    upsert(all_rows)
    print("Upserted %d rows into fact_push_kpis." % len(all_rows))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--period", choices=PERIODS, help="sync a single period (default: all)")
    args = ap.parse_args()
    run([args.period] if args.period else PERIODS)
