#!/usr/bin/env python3
"""
Dallal dashboard — Firebase Crashlytics (app stability)
=======================================================
Pulls crash health for the two PROD mobile apps straight from the Crashlytics
Reports API and lands it in Supabase for the "App Analytics" tab.

Two reports per platform (iOS + Android), prod Firebase project only:
  • appSummary  (granularity = daily)  -> fact_crashlytics
       crash-free users %, crash-free sessions %, crashes (FATAL), non-fatals
       (NON_FATAL), ANRs (ANR), impacted users, total users — one tidy row per
       day / platform / metric.
  • topIssues   (over the window)      -> fact_crashlytics_issues
       the current worst issues (title, subtitle, error type, events, impacted
       users, console link). The ETL replaces each platform's snapshot per run.

API (same endpoint the Firebase CLI / MCP uses):
  GET https://firebasecrashlytics.googleapis.com/v1alpha
        /projects/{projectNumber}/apps/{appId}/reports/{report}
        ?filter.interval.start_time=<ISO>&filter.interval.end_time=<ISO>
        &filter.issue.error_types=FATAL&granularity=TIME_GRANULARITY_DAY&page_size=N

Auth: a Google service account with the "Firebase Crashlytics Viewer" role on the
prod Firebase project. Point FIREBASE_CRASHLYTICS_CREDENTIALS at its JSON key
(falls back to GOOGLE_APPLICATION_CREDENTIALS / ADC). Scope: cloud-platform.
NOTE: the existing Play reports SA (dallal-play-reports@dallal-e23a2) is a
different GCP project and is Play-only — it cannot read Crashlytics.

Env (loaded from .env by run_sync.sh):
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY            (required to write)
    FIREBASE_CRASHLYTICS_CREDENTIALS                   (SA key path; optional if ADC)
    CRASHLYTICS_IOS_APP_ID, CRASHLYTICS_ANDROID_APP_ID (optional overrides)
    CRASHLYTICS_WINDOW_DAYS (default 30), CRASHLYTICS_TOP_ISSUES (default 15)

Usage:
    python3 etl_crashlytics.py                 # fetch + print, write CSV to data/
    python3 etl_crashlytics.py --supabase      # fetch + upsert to Supabase
    python3 etl_crashlytics.py --days 14        # custom lookback window
"""
import argparse
import csv
import os
import sys
from datetime import datetime, timezone, timedelta

import requests

import etl_asana  # reuse env() + write_supabase() + SB_CONFLICT

# upsert both tables on their stable text id
etl_asana.SB_CONFLICT["fact_crashlytics"] = "id"
etl_asana.SB_CONFLICT["fact_crashlytics_issues"] = "id"

HERE = os.path.dirname(os.path.abspath(__file__))
API_ROOT = os.environ.get("FIREBASE_CRASHLYTICS_URL", "https://firebasecrashlytics.googleapis.com")
API_VERSION = "v1alpha"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
TIMEOUT_S = 60

# Prod Firebase project (858427950805). Overridable via env for UAT/other apps.
APPS = [
    {"platform": "ios",     "app_id": os.environ.get("CRASHLYTICS_IOS_APP_ID",
                                                      "1:858427950805:ios:c2258787c1fb75908e045c")},
    {"platform": "android", "app_id": os.environ.get("CRASHLYTICS_ANDROID_APP_ID",
                                                      "1:858427950805:android:9cf3cb21f340c3ea8e045c")},
]

# Crashlytics error_type -> the tidy metric name for its daily event count.
EVENT_METRICS = {"FATAL": "crashes", "NON_FATAL": "non_fatals", "ANR": "anrs"}


def project_number(app_id):
    """'1:858427950805:ios:...' -> '858427950805'."""
    parts = app_id.split(":")
    if len(parts) < 2:
        sys.exit(f"cannot parse project number from app id: {app_id}")
    return parts[1]


def access_token():
    """Bearer token from the SA key (FIREBASE_CRASHLYTICS_CREDENTIALS /
    GOOGLE_APPLICATION_CREDENTIALS) or ambient Application Default Credentials."""
    import google.auth
    from google.auth.transport.requests import Request as GARequest

    key_path = (os.environ.get("FIREBASE_CRASHLYTICS_CREDENTIALS")
                or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"))
    if key_path and os.path.exists(key_path):
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_file(key_path, scopes=[SCOPE])
    else:
        creds, _ = google.auth.default(scopes=[SCOPE])
    creds.refresh(GARequest())
    return creds.token


def get_report(token, app_id, report, filt=None, granularity=None, page_size=10):
    """GET one Crashlytics report; returns the parsed JSON (with a 'groups' list)."""
    num = project_number(app_id)
    url = f"{API_ROOT.rstrip('/')}/{API_VERSION}/projects/{num}/apps/{app_id}/reports/{report}"
    params = []
    if filt:
        if filt.get("start"):
            params.append(("filter.interval.start_time", filt["start"]))
        if filt.get("end"):
            params.append(("filter.interval.end_time", filt["end"]))
        for et in filt.get("error_types", []):
            params.append(("filter.issue.error_types", et))
    if granularity:
        params.append(("granularity", granularity))
    params.append(("page_size", str(page_size)))
    r = requests.get(url, headers={"Authorization": "Bearer " + token},
                     params=params, timeout=TIMEOUT_S)
    if r.status_code != 200:
        raise RuntimeError(f"{report} {app_id}: {r.status_code} {r.text[:300]}")
    return r.json()


def _day(ts):
    """ISO timestamp -> 'YYYY-MM-DD' (Crashlytics interval startTime is UTC)."""
    if not ts:
        return None
    return str(ts)[:10]


def collect_metrics(token, app, filt):
    """appSummary (daily) + per-error-type daily event counts -> tidy rows.

    appSummary carries crash-free %, impacted/total users and the FATAL counts.
    NON_FATAL and ANR event counts come from their own filtered appSummary pulls."""
    platform, app_id = app["platform"], app["app_id"]
    daily = {}   # date -> {metric: value}

    def put(date, metric, value):
        if date is None or value is None:
            return
        daily.setdefault(date, {})[metric] = value

    # 1) Overall daily health (no error-type filter): crash-free %, users, FATAL crashes.
    summary = get_report(token, app_id, "appSummary",
                         filt={"start": filt["start"], "end": filt["end"]},
                         granularity="TIME_GRANULARITY_DAY", page_size=1)
    for group in summary.get("groups", []):
        for m in group.get("metrics", []):
            d = _day(m.get("startTime"))
            put(d, "crashes", m.get("eventsCount"))
            put(d, "impacted_users", m.get("impactedUsersCount"))
            put(d, "total_users", m.get("totalUsersCount"))
            if m.get("crashFreeUsersPercentage") is not None:
                put(d, "crash_free_users_pct", round(float(m["crashFreeUsersPercentage"]), 4))
            if m.get("crashFreeSessionsPercentage") is not None:
                put(d, "crash_free_sessions_pct", round(float(m["crashFreeSessionsPercentage"]), 4))

    # 2) Daily NON_FATAL and ANR event counts (ANR is Android-only; iOS returns zeros).
    for et in ("NON_FATAL", "ANR"):
        if platform == "ios" and et == "ANR":
            continue
        try:
            rep = get_report(token, app_id, "appSummary",
                             filt={"start": filt["start"], "end": filt["end"], "error_types": [et]},
                             granularity="TIME_GRANULARITY_DAY", page_size=1)
        except Exception as e:
            print(f"  {platform} {et} counts: {e}", file=sys.stderr)
            continue
        for group in rep.get("groups", []):
            for m in group.get("metrics", []):
                put(_day(m.get("startTime")), EVENT_METRICS[et], m.get("eventsCount"))

    rows = []
    now = datetime.now(timezone.utc).isoformat()
    for date in sorted(daily):
        for metric, value in daily[date].items():
            rows.append({
                "id": f"{platform}|{date}|{metric}",
                "date": date,
                "platform": platform,
                "metric": metric,
                "value": value,
                "updated_at": now,
            })
    return rows


def collect_issues(token, app, filt, top_n, window_days):
    """topIssues report over the window -> one row per issue."""
    platform, app_id = app["platform"], app["app_id"]
    rep = get_report(token, app_id, "topIssues",
                     filt={"start": filt["start"], "end": filt["end"]},
                     granularity="TIME_GRANULARITY_NONE", page_size=top_n)
    today = datetime.now(timezone.utc).date().isoformat()
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for group in rep.get("groups", []):
        issue = group.get("issue") or {}
        iid = issue.get("id")
        if not iid:
            continue
        m = (group.get("metrics") or [{}])[0]
        rows.append({
            "id": f"{platform}|{iid}",
            "platform": platform,
            "issue_id": iid,
            "title": issue.get("title"),
            "subtitle": issue.get("subtitle"),
            "error_type": issue.get("errorType"),
            "events": int(m.get("eventsCount") or 0),
            "impacted_users": int(m.get("impactedUsersCount") or 0),
            "uri": issue.get("uri"),
            "first_seen_version": issue.get("firstSeenVersion"),
            "last_seen_version": issue.get("lastSeenVersion"),
            "window_days": window_days,
            "captured_date": today,
            "updated_at": now,
        })
    return rows


def sb_delete(table, filt):
    """DELETE rows matching a PostgREST filter (used to replace an issues snapshot)."""
    url = etl_asana.env("SUPABASE_URL").rstrip("/") + f"/rest/v1/{table}?{filt}"
    key = os.environ.get("SUPABASE_SERVICE_KEY") or etl_asana.env("SUPABASE_SERVICE_ROLE_KEY")
    h = {"apikey": key, "Authorization": "Bearer " + key, "Prefer": "return=minimal"}
    r = requests.delete(url, headers=h, timeout=TIMEOUT_S)
    if r.status_code not in (200, 204):
        print(f"  issues prune {table}: {r.status_code} {r.text[:200]}", file=sys.stderr)


def write_csv(rows, path):
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--supabase", action="store_true", help="upsert to Supabase (else CSV only)")
    ap.add_argument("--days", type=int, default=int(os.environ.get("CRASHLYTICS_WINDOW_DAYS", "30")))
    ap.add_argument("--top", type=int, default=int(os.environ.get("CRASHLYTICS_TOP_ISSUES", "15")))
    ap.add_argument("--out", default=os.path.join(HERE, "data"))
    args = ap.parse_args()

    # Crashlytics only retains ~90 days; clamp the lookback to stay inside the API limit.
    days = max(1, min(args.days, 89))
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    filt = {"start": start.isoformat(), "end": end.isoformat()}

    try:
        token = access_token()
    except Exception as e:
        sys.exit("Crashlytics auth failed — set FIREBASE_CRASHLYTICS_CREDENTIALS to a service "
                 "account key with the Firebase Crashlytics Viewer role (or configure ADC).\n"
                 f"  {e}")

    all_metrics, all_issues = [], []
    for app in APPS:
        try:
            metrics = collect_metrics(token, app, filt)
            issues = collect_issues(token, app, filt, args.top, days)
        except Exception as e:
            print(f"  SKIP {app['platform']} ({app['app_id']}): {e}", file=sys.stderr)
            continue
        all_metrics += metrics
        all_issues += issues
        latest = max((r["date"] for r in metrics), default="—")
        cfu = next((r["value"] for r in reversed(metrics) if r["metric"] == "crash_free_users_pct"), None)
        print(f"  {app['platform']:<7} {len(metrics):>4} metric rows · {len(issues):>2} issues · "
              f"latest {latest} · crash-free users {cfu if cfu is not None else '—'}%")

    os.makedirs(args.out, exist_ok=True)
    write_csv(all_metrics, os.path.join(args.out, "fact_crashlytics.csv"))
    write_csv(all_issues, os.path.join(args.out, "fact_crashlytics_issues.csv"))

    if args.supabase:
        if all_metrics:
            etl_asana.write_supabase({"fact_crashlytics": all_metrics})
        # Replace each platform's issues snapshot so resolved issues drop off.
        for app in APPS:
            if any(i["platform"] == app["platform"] for i in all_issues):
                sb_delete("fact_crashlytics_issues", f"platform=eq.{app['platform']}")
        if all_issues:
            etl_asana.write_supabase({"fact_crashlytics_issues": all_issues})

    print(f"crashlytics: {len(all_metrics)} metric rows, {len(all_issues)} issues "
          f"({'written to Supabase' if args.supabase else 'CSV only'})")


if __name__ == "__main__":
    main()
