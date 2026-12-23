#!/usr/bin/env python3
"""Fetch a bounded route/service-day replay from the public Stride API.

No credentials, independent backend choice, sequential requests with an
explicit budget. Failed/capped responses abort rather than publishing a
partial scope. GPS is fetched only for unique exact assignments.
"""
import argparse
import datetime as dt
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# Run from checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytz

from open_bus_stride_etl.siri.ride_quality import assess
from open_bus_stride_etl.siri.ride_quality_source import relevant_reports
from open_bus_stride_etl.siri.trip_id_bridge import load_bridge



def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api-base", required=True, help="Public Stride/Stride Lite HTTPS URL")
    ap.add_argument("--backend", choices=["stride", "stride-lite"], required=True)
    ap.add_argument("--service-date", required=True)
    ap.add_argument("--operator-ref", type=int, required=True)
    ap.add_argument("--line-ref", type=int, required=True, help="Internal line_ref, not displayed line number")
    ap.add_argument("--trip-id-to-date", type=Path)
    ap.add_argument("--mapping-feed-date")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--budget", type=int, default=35)
    args = ap.parse_args()
    if not args.api_base.startswith("https://") or not 1 <= args.budget <= 60 or args.output.exists():
        ap.error("HTTPS API, budget 1..60, and a new output path required")
    if min(args.operator_ref, args.line_ref) < 1:
        ap.error("operator and line refs must be positive")
    date = dt.date.fromisoformat(args.service_date)
    count = 0

    def get(path, params, limit):
        nonlocal count
        if count >= args.budget:
            raise RuntimeError("request budget exceeded; no replay saved")
        count += 1
        if count > 1:
            time.sleep(.5)
        query = urllib.parse.urlencode({**params, "limit": limit, "order_by": "id asc"})
        request = urllib.request.Request(args.api_base.rstrip("/") + path + "?" + query,
                                         headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=40) as response:
            rows = json.load(response)
        if not isinstance(rows, list) or len(rows) >= limit:
            raise ValueError("incomplete or capped response: " + path)
        if len({x["id"] for x in rows}) != len(rows):
            raise ValueError("duplicate rows: " + path)
        print("GET", path, "rows", len(rows), "requests", count, flush=True)
        return rows

    tz = pytz.timezone("Asia/Jerusalem")
    local_day = lambda d: tz.localize(dt.datetime.combine(d, dt.time.min))
    lo, hi = local_day(date-dt.timedelta(days=1)), local_day(date+dt.timedelta(days=2))
    scope = {"service_date": args.service_date, "operator_ref": args.operator_ref, "line_ref": args.line_ref}

    def plan(row):
        return {"id": row["id"], "gtfs_route_id": row["gtfs_route_id"], "journey_ref": row["journey_ref"],
                "start_time": row["start_time"], "end_time": row["end_time"],
                "service_date": row["gtfs_route__date"], "operator_ref": row["gtfs_route__operator_ref"],
                "line_ref": row["gtfs_route__line_ref"]}

    def report(row):
        return {"id": row["id"], "journey_ref": row["journey_ref"], "start_time": row["scheduled_start_time"],
                "operator_ref": row["siri_route__operator_ref"], "line_ref": row["siri_route__line_ref"],
                "stored_gtfs_ride_id": row["gtfs_ride_id"], "first_fix_id": row["first_vehicle_location_id"],
                "last_fix_id": row["last_vehicle_location_id"]}

    plans = [plan(row) for row in get("/gtfs_rides/list", {
        "gtfs_route__line_refs": args.line_ref, "gtfs_route__date_from": args.service_date,
        "gtfs_route__date_to": args.service_date, "gtfs_route__route_type": "3"}, 2000)
        if row["gtfs_route__operator_ref"] == args.operator_ref]
    raw_reports = [report(row) for row in get("/siri_rides/list", {
        "siri_route__line_refs": args.line_ref, "scheduled_start_time_from": lo.isoformat(),
        "scheduled_start_time_to": (hi-dt.timedelta(milliseconds=1)).isoformat()}, 10000)]
    if bool(args.trip_id_to_date) != bool(args.mapping_feed_date):
        ap.error("provide both mapping path and capture date")
    bridge, metadata = load_bridge(args.trip_id_to_date, args.mapping_feed_date, args.service_date, plans) if args.trip_id_to_date else (None, None)
    reports = relevant_reports(plans, raw_reports, scope, bridge=bridge)
    # Preflight selects only official-mapping-supported unique assignments.
    results, _ = assess(plans, reports, lambda ids, limit: {}, bridge=bridge)
    eligible = [x["match"]["siri_ride_id"] for x in results if x["match"]["status"] == "mapped_single"]
    raw = []
    for i in range(0, len(eligible), 20):
        ids = eligible[i:i+20]
        rows = get("/siri_vehicle_locations/list", {"siri_rides__ids": ",".join(map(str, ids)),
                   "recorded_at_time_from": lo.isoformat(), "recorded_at_time_to": hi.isoformat()}, 10000)
        if any(x["siri_ride__id"] not in ids for x in rows):
            raise ValueError("out-of-scope fix returned")
        raw.extend(rows)
    prefixes = sorted({x["siri_snapshot__snapshot_id"][:13] for x in raw if x.get("siri_snapshot__snapshot_id")})
    snapshots = {}
    for prefix in prefixes:
        rows = get("/siri_snapshots/list", {"snapshot_id_prefix": prefix}, 100)
        snapshots.update({r["snapshot_id"]: r["etl_status"] for r in rows})
    fixes = [{"id": r["id"], "ride_id": r["siri_ride__id"], "recorded_at_time": r["recorded_at_time"],
              "lat": r["lat"], "lon": r["lon"], "snapshot_id": r.get("siri_snapshot__snapshot_id"),
              "snapshot_status": snapshots.get(r.get("siri_snapshot__snapshot_id"))} for r in raw]
    data = {"scope": scope, "complete_scope": True, "report_scope_version": 3, "backend": args.backend, "plans": plans,
            "reports": reports, "fetched_assignment_ids": eligible, "fixes": fixes,
            "request_count": count, "mapping": metadata}
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True)
    print("plans", len(plans), "reports", len(reports), "exact eligible", len(eligible),
          "fixes", len(fixes), "requests", count)


if __name__ == "__main__":
    main()
