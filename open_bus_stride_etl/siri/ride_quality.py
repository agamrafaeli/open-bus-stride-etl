"""Read-only, versioned evidence preflight; never classifies service performed."""
import datetime as dt
import hashlib
import json
import math
import re
from collections import Counter, defaultdict

VERSION = 3
MAX_GAP_SECONDS = 180
MAX_SPEED_MPS = 40
UTC = dt.timezone.utc
PLAN_REF = re.compile(r"([0-9]+)_([0-9]{6})$")
SIRI_REF = re.compile(r"(\d{4}-\d{2}-\d{2})-([0-9]+)$")


def timestamp(value):
    """Database timestamps without tz are UTC; replay inputs use ISO timestamps."""
    if not value:
        return None
    try:
        value = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def utc_text(value):
    parsed = timestamp(value)
    return parsed.isoformat() if parsed else None


def day(value):
    return value.isoformat() if isinstance(value, dt.date) else value


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str,
                      ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def safe_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def positive_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def index_unique(rows, name):
    result = {}
    for row in rows:
        key = row.get("id")
        if not positive_id(key) or key in result:
            raise ValueError("invalid or duplicate {} id".format(name))
        result[key] = row
    return result


def direct_ref_identity(plan):
    """Unvalidated coincidence of string prefixes, retained as a diagnostic only."""
    ref = PLAN_REF.fullmatch(str(plan.get("journey_ref") or ""))
    service_date = day(plan.get("service_date"))
    if not ref or int(ref[1]) == 0:
        return None
    return (service_date, plan.get("operator_ref"), plan.get("line_ref"), ref[1])


def plan_identity(plan, bridge):
    from .trip_id_bridge import licensing_slot
    if bridge is None:
        return None
    slot_key = licensing_slot(plan.get("start_time"))
    if not slot_key:
        return None
    date, minute = slot_key
    trip_ids = bridge.get((date.isoformat(), plan.get("line_ref"), minute), [])
    if len(trip_ids) != 1:
        return None
    return (date.isoformat(), plan.get("operator_ref"), plan.get("line_ref"), trip_ids[0])


def siri_identity(report):
    ref = SIRI_REF.fullmatch(str(report.get("journey_ref") or ""))
    if not ref or int(ref[2]) == 0:
        return None
    try:
        dt.date.fromisoformat(ref[1])
    except ValueError:
        return None
    if not positive_id(report.get("operator_ref")) or not positive_id(report.get("line_ref")):
        return None
    return (ref[1], report["operator_ref"], report["line_ref"], str(int(ref[2])))


def slot(row):
    when = utc_text(row.get("start_time"))
    if when and positive_id(row.get("operator_ref")) and positive_id(row.get("line_ref")):
        return row["operator_ref"], row["line_ref"], when
    return None


def distance_m(lat1, lon1, lat2, lon2):
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def gps_quality(plan, report, fix_rows, limit):
    """Inspect raw archive bounds, distinct fixes and time coverage; no route geometry."""
    raw = list(fix_rows)
    # Normalize before hashing to avoid DB/JSON datetime-format differences, and
    # encode invalid numbers explicitly (NaN JSON is not portable).
    normalized = []
    reasons = []
    seen = set()
    points = defaultdict(set)
    fix_ids = set()
    invalid = 0
    for row in raw:
        time = timestamp(row.get("recorded_at_time"))
        lat, lon = safe_number(row.get("lat")), safe_number(row.get("lon"))
        norm = {"id": row.get("id"), "ride_id": row.get("ride_id"),
                "time": utc_text(time), "lat": lat, "lon": lon,
                "snapshot_id": row.get("snapshot_id"), "snapshot_status": row.get("snapshot_status")}
        normalized.append(norm)
        if not positive_id(row.get("id")) or row["id"] in fix_ids:
            reasons.append("duplicate-or-invalid-row-id")
        fix_ids.add(row.get("id"))
        if row.get("ride_id") != report["id"]:
            reasons.append("assignment-mismatch")
            invalid += 1
            continue
        if (not time or lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180
                or (lat == 0 and lon == 0)):
            invalid += 1
            continue
        if row.get("snapshot_status") != "loaded":
            reasons.append("snapshot-not-confirmed-loaded")
        seen.add((time, lat, lon))
        points[time].add((lat, lon))
    if len(raw) >= limit:
        reasons.append("fix-cap")
    if invalid:
        reasons.append("invalid-fix")
    if not raw:
        reasons.append("no-pings")
    elif len(seen) < 2 or len(points) < 2:
        reasons.append("too-few-fixes")
    coordinates = {(lat, lon) for _, lat, lon in seen}
    if len(seen) >= 2 and len(coordinates) < 2:
        reasons.append("no-spatial-movement")
    if any(len(values) > 1 for values in points.values()):
        reasons.append("conflicting-simultaneous-fixes")
    times = sorted(points)
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
    max_gap = max(gaps, default=None)
    if max_gap is not None and max_gap > MAX_GAP_SECONDS:
        reasons.append("gps-gap")
    velocities = []
    for a, b in zip(times, times[1:]):
        if len(points[a]) == len(points[b]) == 1:
            lat1, lon1 = next(iter(points[a]))
            lat2, lon2 = next(iter(points[b]))
            velocities.append(distance_m(lat1, lon1, lat2, lon2) / (b - a).total_seconds())
    max_speed = max(velocities, default=None)
    if max_speed is not None and max_speed > MAX_SPEED_MPS:
        reasons.append("impossible-speed")
    first, last = report.get("first_fix_id"), report.get("last_fix_id")
    if not positive_id(first) or not positive_id(last):
        reasons.append("missing-legacy-boundaries")
    elif not times or first == last or not any(
            row["id"] == first and row["time"] == utc_text(times[0]) for row in normalized
    ) or not any(row["id"] == last and row["time"] == utc_text(times[-1]) for row in normalized):
        reasons.append("stale-or-conflicting-legacy-boundaries")
    planned_start = timestamp(plan["start_time"])
    planned_end = timestamp(plan["end_time"])
    first_time, last_time = (times[0], times[-1]) if times else (None, None)
    # Coverage within planned interval is elapsed observed span, not stop service
    # coverage; pings may appear before/after the trip or while parked.
    overlap = None
    if first_time and planned_start and planned_end and planned_end > planned_start:
        overlap = max(0.0, (min(last_time, planned_end) - max(first_time, planned_start)).total_seconds())
        overlap /= (planned_end - planned_start).total_seconds()
        if overlap == 0:
            reasons.append("outside-planned-window")
    return {
        "status": "unknown" if reasons else "ready_for_geometry",
        "reasons": sorted(set(reasons)),
        "raw_fix_count": len(raw), "distinct_fix_count": len(seen),
        "distinct_timestamp_count": len(points), "distinct_coordinate_count": len(coordinates),
        "invalid_fix_count": invalid,
        "first_recorded_at": utc_text(first_time), "last_recorded_at": utc_text(last_time),
        "max_gap_seconds": max_gap, "max_speed_mps": round(max_speed, 3) if max_speed is not None else None,
        "planned_time_overlap_fraction": round(overlap, 6) if overlap is not None else None,
        "fix_input_sha256": digest(sorted(normalized, key=canonical_json)),
    }


def report_fingerprint(r):
    return {k: utc_text(v) if k == "start_time" else v for k, v in r.items() if k != "vehicle_ref"}


def assess(plans, reports, fix_loader, *, bridge=None, fix_limit=2000):
    """One result per plan and independent accounting of unmatched reports.

    fix_loader receives IDs of unique exact identity-and-time assignments only,
    in bounded batches, and returns a mapping ride_id -> raw rows.
    """
    plans = index_unique(plans, "planned ride")
    reports = index_unique(reports, "SIRI assignment")
    plans_by_identity, reports_by_identity, reports_by_slot, reports_by_stored = (
        defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    )
    for plan in plans.values():
        identity = plan_identity(plan, bridge)
        if identity:
            plans_by_identity[identity].append(plan)
    for report in reports.values():
        if siri_identity(report):
            reports_by_identity[siri_identity(report)].append(report)
        if slot(report):
            reports_by_slot[slot(report)].append(report)
        if positive_id(report.get("stored_gtfs_ride_id")):
            reports_by_stored[report["stored_gtfs_ride_id"]].append(report)
    selected = {}
    records = []
    for plan_id, plan in sorted(plans.items()):
        identity = plan_identity(plan, bridge)
        direct_identity = direct_ref_identity(plan)
        start, end = timestamp(plan.get("start_time")), timestamp(plan.get("end_time"))
        same_identity = reports_by_identity.get(identity, []) if identity else []
        direct_matches = [r for r in reports_by_identity.get(direct_identity, []) if slot(r) == slot(plan)] if direct_identity and slot(plan) else []
        same_slot = reports_by_slot.get(slot(plan), [])
        exact = [r for r in same_identity if slot(r) == slot(plan)] if slot(plan) else []
        stored = reports_by_stored.get(plan_id, [])
        stored_slot = [r for r in stored if slot(r) == slot(plan)] if slot(plan) else []
        reasons = []
        if (not plan.get("journey_ref") or not positive_id(plan.get("operator_ref"))
                or not positive_id(plan.get("line_ref")) or not start or not end or end <= start):
            reasons.append("invalid-plan")
        if bridge is None:
            reasons.append("mapping-unavailable")
        elif not identity:
            from .trip_id_bridge import licensing_slot
            lslot = licensing_slot(plan.get("start_time"))
            candidates = bridge.get((lslot[0].isoformat(), plan.get("line_ref"), lslot[1]), []) if lslot else []
            reasons.append("ambiguous-mapping" if len(candidates) > 1 else "no-unique-mapping")
        if identity and len(plans_by_identity[identity]) != 1:
            reasons.append("ambiguous-planned-identity")
        if len(exact) > 1:
            reasons.append("multiple-exact-assignments")
        elif not exact and identity:
            if same_identity:
                reasons.append("identity-time-mismatch")
            elif same_slot:
                reasons.append("same-slot-without-exact-identity")
            else:
                reasons.append("no-exact-report")
        # An exact assignment plus another report with the same journey identity
        # but a different departure is contradictory; not safe to select one.
        if len(same_identity) > len(exact) and exact:
            reasons.append("conflicting-identity-times")
        if len(exact) == 1 and exact[0].get("stored_gtfs_ride_id") not in (None, plan_id):
            reasons.append("stored-link-conflict")
        if len(exact) == 1 and any(r["id"] != exact[0]["id"] for r in stored):
            reasons.append("competing-stored-assignment")
        match = {"status": "unknown" if reasons else "mapped_single",
                 "direct_ref_agreement_count": len(direct_matches),
                 "mapped_licensing_date": identity[0] if identity else None,
                 "mapped_trip_id": identity[3] if identity else None,
                 "reasons": sorted(set(reasons)),
                 "same_identity_report_count": len(same_identity),
                 "same_slot_report_count": len(same_slot),
                 "exact_report_count": len(exact),
                 "stored_link_report_count": len(stored),
                 "stored_same_slot_report_count": len(stored_slot),
                 "stored_link_status": ("none" if not stored else
                    "single_same_slot" if len(stored) == len(stored_slot) == 1 else
                    "multiple_or_time_mismatch"),
                 "siri_ride_id": exact[0]["id"] if not reasons else None,
                 "stored_link_matches": exact[0].get("stored_gtfs_ride_id") == plan_id if len(exact) == 1 else None}
        rec = {"gtfs_ride_id": plan_id, "service_date": day(plan.get("service_date")),
               "operator_ref": plan.get("operator_ref"), "line_ref": plan.get("line_ref"),
               "gtfs_route_id": plan.get("gtfs_route_id"), "gtfs_journey_ref": plan.get("journey_ref"),
               "planned_start_time": utc_text(start), "planned_end_time": utc_text(end),
               "match": match, "gps": {"status": "not_assessed", "reasons": ["no_unique_mapped_match"]}}
        evidence = {r["id"]: r for r in same_identity + same_slot + stored + direct_matches}
        rec["match_input_sha256"] = digest({"plan": rec.copy(), "reports": [
            report_fingerprint(evidence[k]) for k in sorted(evidence)]})
        if not reasons:
            selected[exact[0]["id"]] = (plan, exact[0], rec)
        records.append(rec)
    ids = sorted(selected)
    for i in range(0, len(ids), 50):
        batch = ids[i:i+50]
        rows = fix_loader(batch, fix_limit)
        if set(rows) - set(batch):
            raise ValueError("fix loader returned an out-of-batch assignment")
        for ride_id in batch:
            plan, report, rec = selected[ride_id]
            rec["gps"] = gps_quality(plan, report, rows.get(ride_id, []), fix_limit)
    unmatched = [{"siri_ride_id": r["id"], "operator_ref": r.get("operator_ref"),
                  "line_ref": r.get("line_ref"), "scheduled_start_time": utc_text(r.get("start_time")),
                  "reason": "not_unique_mapped_assignment",
                  "input_sha256": digest(report_fingerprint(r))}
                 for rid, r in sorted(reports.items()) if rid not in selected]
    return records, unmatched


def summarize(records, unmatched):
    matches = Counter(r["match"]["status"] for r in records)
    gps = Counter(r["gps"]["status"] for r in records)
    return {"planned_count": len(records), "unmatched_assignment_count": len(unmatched),
            "match_status_counts": dict(matches), "gps_status_counts": dict(gps),
            "direct_ref_agreement_plans": sum(r["match"]["direct_ref_agreement_count"] > 0 for r in records),
            "stored_link_status_counts": dict(Counter(r["match"]["stored_link_status"] for r in records)),
            "match_reasons": dict(Counter(reason for r in records for reason in r["match"]["reasons"])),
            "gps_reasons": dict(Counter(reason for r in records for reason in r["gps"]["reasons"])),
            "ready_fraction": gps["ready_for_geometry"] / len(records) if records else None}
