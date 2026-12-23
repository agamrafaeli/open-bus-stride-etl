"""Manual diagnostic command. Output is local, never published automatically."""
import datetime as dt
import json
import os
import tempfile
from pathlib import Path

from .ride_quality import VERSION, assess, canonical_json, digest, summarize
from .ride_quality_source import fetch_db, fetch_replay, relevant_reports


def write_report(path, scope, source, plans, reports, fix_loader, fix_limit, bridge=None, mapping_metadata=None):
    reports = relevant_reports(plans, reports, scope, bridge=bridge)
    records, unmatched = assess(plans, reports, fix_loader, bridge=bridge, fix_limit=fix_limit)
    report = {"schema_version": VERSION, "algorithm_version": VERSION, "scope": scope,
              "source": source, "fix_limit": fix_limit, "mapping": mapping_metadata,
              "meaning": "data quality only; not service execution or violation",
              "results": records, "unmatched_siri_assignments": unmatched,
              "summary": summarize(records, unmatched)}
    report["artifact_sha256"] = digest(report)
    report["generated_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    # Atomic publish after successfully computing the full bounded scope.
    output = Path(path)
    if output.exists():
        raise ValueError("output already exists; supply a new revision path")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as f:
            tmp = f.name
            f.write(canonical_json(report) + "\n")
        # Refuse overwriting another version even if a concurrent writer finished.
        os.link(tmp, output)
    finally:
        if tmp is not None:
            os.unlink(tmp)
    return report


def run(service_date, operator_ref, line_ref, output, replay=None, max_plans=2000,
        max_reports=10000, fix_limit=2000, trip_id_to_date=None, mapping_feed_date=None):
    scope = {"service_date": service_date, "operator_ref": operator_ref, "line_ref": line_ref}
    if bool(trip_id_to_date) != bool(mapping_feed_date):
        raise ValueError("provide both --trip-id-to-date and --mapping-feed-date")

    def produce(source, plans, reports, fixes, recorded_mapping=None):
        from .trip_id_bridge import load_bridge
        bridge, metadata = load_bridge(trip_id_to_date, mapping_feed_date, service_date, plans) if trip_id_to_date else (None, None)
        if recorded_mapping is not None and metadata != recorded_mapping:
            raise ValueError("replay was collected with a different mapping; use the same archived file")
        return write_report(output, scope, source, plans, reports, fixes, fix_limit, bridge, metadata)

    if replay:
        plans, reports, fixes = fetch_replay(replay, scope, max_plans, max_reports)
        with open(replay, encoding="utf-8") as f:
            replay_metadata = json.load(f)
            backend = replay_metadata.get("backend")
        if trip_id_to_date and (replay_metadata.get("report_scope_version") != 3 or not replay_metadata.get("mapping")):
            raise ValueError("mapped replay requires fresh version-3 collection with the archived mapping")
        if backend not in (None, "stride", "stride-lite"):
            raise ValueError("unsupported replay backend")
        source = "replay:" + backend if backend else "replay"
        result = produce(source, plans, reports, fixes, replay_metadata.get("mapping"))
    else:
        from open_bus_stride_db import db
        with db.get_session() as session:
            plans, reports, fixes = fetch_db(session, scope, max_plans, max_reports)
            result = produce("stride-db", plans, reports, fixes)
    print(json.dumps(result["summary"], sort_keys=True))
    print("Artifact SHA256: {}".format(result["artifact_sha256"]))
    return result
