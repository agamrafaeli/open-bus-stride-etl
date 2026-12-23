"""Bounded sources for ride-quality diagnostic. No writes to Stride DB."""
import datetime as dt
import json
from collections import defaultdict

import pytz

from .ride_quality import day, plan_identity, slot, siri_identity, timestamp
from .trip_id_bridge import licensing_slot

PLAN_SQL = """
SELECT g.id, g.gtfs_route_id, g.journey_ref, g.start_time, g.end_time,
       r.date AS service_date, r.operator_ref, r.line_ref
FROM gtfs_ride g JOIN gtfs_route r ON g.gtfs_route_id = r.id
WHERE r.date = :service_date AND r.route_type = '3'
  AND r.operator_ref = :operator_ref
  AND (:line_ref IS NULL OR r.line_ref = :line_ref)
ORDER BY g.id LIMIT :limit
"""
REPORT_SQL = """
SELECT s.id, s.journey_ref, s.scheduled_start_time AS start_time,
       r.operator_ref, r.line_ref, s.gtfs_ride_id AS stored_gtfs_ride_id,
       s.first_vehicle_location_id AS first_fix_id, s.last_vehicle_location_id AS last_fix_id
FROM siri_ride s JOIN siri_route r ON s.siri_route_id = r.id
WHERE r.operator_ref = :operator_ref
  AND (:line_ref IS NULL OR r.line_ref = :line_ref)
  AND ((s.scheduled_start_time >= :window_start AND s.scheduled_start_time < :window_end)
       OR s.journey_ref LIKE :journey_date_prefix
       OR s.journey_ref LIKE :overnight_date_prefix)
ORDER BY s.id LIMIT :limit
"""
FIX_SQL = """
SELECT * FROM (
 SELECT f.id, s.siri_ride_id AS ride_id, f.recorded_at_time, f.lat, f.lon,
        n.snapshot_id, n.etl_status AS snapshot_status,
        ROW_NUMBER() OVER (PARTITION BY s.siri_ride_id ORDER BY f.recorded_at_time, f.id) AS rn
 FROM siri_ride_stop s JOIN siri_vehicle_location f ON f.siri_ride_stop_id = s.id
 LEFT JOIN siri_snapshot n ON n.id = f.siri_snapshot_id
 WHERE s.siri_ride_id IN :ride_ids
) AS fixes WHERE rn <= :fix_limit ORDER BY ride_id, rn
"""
GTFS_STATUS_SQL = """
SELECT date, processing_success, processing_used_stride_date
FROM gtfs_data WHERE date = :service_date
"""


def limit_check(rows, limit, kind):
    if len(rows) > limit:
        raise ValueError("{} cap exceeded; narrow the scope, no artifact written".format(kind))
    return rows


def in_scope(plan, date, op, line):
    return (day(plan.get("service_date")) == date and plan.get("operator_ref") == op
            and (line is None or plan.get("line_ref") == line))


def relevant_reports(plans, reports, scope, bridge=None):
    slots = {slot(p) for p in plans} - {None}
    ids = {p["id"] for p in plans}
    identities = {plan_identity(p, bridge) for p in plans} - {None}
    result = []
    for r in reports:
        if r.get("operator_ref") != scope["operator_ref"] or (
                scope["line_ref"] is not None and r.get("line_ref") != scope["line_ref"]):
            continue
        raw = siri_identity(r)
        # Keep same-date reports even with malformed reference and same civil day.
        when = timestamp(r.get("start_time"))
        civil_day = when.astimezone(pytz.timezone("Asia/Jerusalem")).date().isoformat() if when else None
        if (raw in identities or (raw and raw[0] == scope["service_date"]) or
                slot(r) in slots or r.get("stored_gtfs_ride_id") in ids or
                (not raw and civil_day == scope["service_date"])):
            result.append(r)
    return result


def fetch_db(session, scope, max_plans, max_reports):
    # Lazy import so deterministic offline tests run without DB dependencies.
    from sqlalchemy import bindparam, text

    def execute(sql, params):
        return [dict(row) for row in session.execute(text(sql), params).mappings()]

    # One coherent, read-only transaction. No long-running scheduler entry.
    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    session.execute(text("SET LOCAL statement_timeout = '60s'"))
    date = dt.date.fromisoformat(scope["service_date"])
    params = {"service_date": date, "operator_ref": scope["operator_ref"], "line_ref": scope["line_ref"]}
    status = execute(GTFS_STATUS_SQL, params)
    if not status or status[0]["processing_success"] is not True:
        raise ValueError("GTFS day not confirmed processed; no artifact written")
    used = status[0]["processing_used_stride_date"]
    if used is not None and day(used) != scope["service_date"]:
        raise ValueError("GTFS used another service date; no artifact written")
    plans = limit_check(execute(PLAN_SQL, {**params, "limit": max_plans+1}), max_plans, "planned rows")
    # Include overnight times and a margin to catch clock/date mismatches.
    times = [timestamp(v["start_time"]) for v in plans if timestamp(v["start_time"])]
    midnight = pytz.timezone("Asia/Jerusalem").localize(dt.datetime.combine(date, dt.time.min))
    last_midnight = pytz.timezone("Asia/Jerusalem").localize(dt.datetime.combine(date+dt.timedelta(days=1), dt.time.min))
    lower = min(times + [midnight]) - dt.timedelta(days=1)
    upper = max(times + [last_midnight]) + dt.timedelta(days=1)
    # DB stores timezone-naive UTC timestamps (DateTimeWithTimeZone model).
    lower = lower.astimezone(dt.timezone.utc).replace(tzinfo=None)
    upper = upper.astimezone(dt.timezone.utc).replace(tzinfo=None)
    overnight = any(key and key[0] < date for key in (licensing_slot(p["start_time"]) for p in plans))
    overnight_prefix = ((date-dt.timedelta(days=1)).isoformat()+"-%" if overnight
                        else scope["service_date"]+"-%")
    rows = limit_check(execute(REPORT_SQL, {**params, "window_start":lower, "window_end":upper,
                        "journey_date_prefix": scope["service_date"]+"-%",
                        "overnight_date_prefix": overnight_prefix, "limit": max_reports+1}),
                       max_reports, "SIRI rows")

    def fix_loader(ids, limit):
        stmt = text(FIX_SQL).bindparams(bindparam("ride_ids", expanding=True))
        result = defaultdict(list)
        for row in session.execute(stmt, {"ride_ids": ids, "fix_limit": limit}).mappings():
            result[row["ride_id"]].append(dict(row))
        return result
    return plans, rows, fix_loader


def fetch_replay(path, scope, max_plans, max_reports):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("scope") != scope or data.get("complete_scope") is not True:
        raise ValueError("replay scope mismatch or incomplete scope")
    plans = limit_check(data["plans"], max_plans, "planned rows")
    if not all(in_scope(p, scope["service_date"], scope["operator_ref"], scope["line_ref"]) for p in plans):
        raise ValueError("out-of-scope plan in replay")
    reports = limit_check(data["reports"], max_reports, "SIRI rows")
    fixes = defaultdict(list)
    for row in data["fixes"]:
        fixes[row["ride_id"]].append(row)
    # A replay row absence is only evidence of no pings if that assignment's
    # archive query was successfully completed and uncapped.
    fetched = set(data["fetched_assignment_ids"])
    def fix_loader(ids, limit):
        if set(ids) - fetched:
            raise ValueError("replay lacks a completed archive fetch for an exact assignment")
        return {ride_id: fixes[ride_id][:limit] for ride_id in ids}
    return plans, reports, fix_loader
