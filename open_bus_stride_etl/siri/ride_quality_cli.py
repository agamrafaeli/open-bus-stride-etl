"""Manual diagnostic command. Output is local, never published automatically."""
import datetime as dt
import json
import os
import tempfile
from pathlib import Path

from .ride_quality import VERSION, assess, canonical_json, digest, summarize
from .ride_quality_source import fetch_db, fetch_replay


def write_report(path, scope, source, plans, reports, fix_loader, fix_limit):
    records, unmatched = assess(plans, reports, fix_loader, fix_limit=fix_limit)
    report = {"schema_version": VERSION, "algorithm_version": VERSION, "scope": scope,
              "source": source, "fix_limit": fix_limit,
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
        max_reports=10000, fix_limit=2000):
    scope = {"service_date": service_date, "operator_ref": operator_ref, "line_ref": line_ref}
    if replay:
        plans, reports, fixes = fetch_replay(replay, scope, max_plans, max_reports)
        with open(replay, encoding="utf-8") as f:
            backend = json.load(f).get("backend")
        if backend not in (None, "stride", "stride-lite"):
            raise ValueError("unsupported replay backend")
        source = "replay:" + backend if backend else "replay"
        result = write_report(output, scope, source, plans, reports, fixes, fix_limit)
    else:
        from open_bus_stride_db import db
        with db.get_session() as session:
            plans, reports, fixes = fetch_db(session, scope, max_plans, max_reports)
            result = write_report(output, scope, "stride-db", plans, reports, fixes, fix_limit)
    print(json.dumps(result["summary"], sort_keys=True))
    print("Artifact SHA256: {}".format(result["artifact_sha256"]))
    return result
