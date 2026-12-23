import json
import tempfile
import unittest
from pathlib import Path

from click.testing import CliRunner
from open_bus_stride_etl.siri.cli import siri
from open_bus_stride_etl.siri.ride_quality import assess, summarize
from open_bus_stride_etl.siri.ride_quality_cli import write_report
from open_bus_stride_etl.siri.ride_quality_source import fetch_replay, relevant_reports
from open_bus_stride_etl.siri.trip_id_bridge import licensing_slot, index_rows, load_bridge

SCOPE = {"service_date": "2026-12-07", "operator_ref": 5, "line_ref": 39}


def plan(i=1, journey="100_071226", start="2026-12-07T08:00:00+00:00", end="2026-12-07T08:05:00+00:00"):
    return dict(id=i, gtfs_route_id=19, journey_ref=journey, service_date=SCOPE["service_date"],
                operator_ref=5, line_ref=39, start_time=start, end_time=end)


def report(i=10, journey="2026-12-07-100", start="2026-12-07T08:00:00+00:00", stored=1):
    return dict(id=i, journey_ref=journey, operator_ref=5, line_ref=39, start_time=start,
                stored_gtfs_ride_id=stored, first_fix_id=101, last_fix_id=103)


def fix(i, minute, lon=34.8, ride_id=10, state="loaded"):
    return dict(id=i, ride_id=ride_id, recorded_at_time="2026-12-07T08:{:02d}:00Z".format(minute),
                lat=32.08, lon=lon, snapshot_id="2026/12/07/08/{:02d}".format(minute), snapshot_status=state)


def good_fixes():
    return [fix(101, 0), fix(102, 2, 34.801), fix(103, 4, 34.802)]


def loader(fixes):
    def load(ids, limit):
        return {i: [f for f in fixes if f["ride_id"] == i][:limit] for i in ids}
    return load


class RideQualityTest(unittest.TestCase):
    def evaluate(self, plans=None, reports=None, fixes=None, limit=2000, bridge="default"):
        plans = [plan()] if plans is None else plans
        if bridge == "default":
            bridge = {}
            for p in plans:
                key = licensing_slot(p.get("start_time"))
                if key:
                    bridge[(key[0].isoformat(), p["line_ref"], key[1])] = ["100"]
        return assess(plans, [report()] if reports is None else reports,
                      loader(good_fixes() if fixes is None else fixes), bridge=bridge, fix_limit=limit)

    def test_exact_and_ready(self):
        rows, unmatched = self.evaluate()
        self.assertEqual(rows[0]["match"]["status"], "mapped_single")
        self.assertEqual(rows[0]["gps"]["status"], "ready_for_geometry")
        self.assertEqual(rows[0]["gps"]["planned_time_overlap_fraction"], .8)
        self.assertEqual(unmatched, [])

    def test_missing_report_stays_in_denominator(self):
        rows, unmatched = self.evaluate(reports=[])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["match"]["reasons"], ["no-exact-report"])
        self.assertEqual(summarize(rows, unmatched)["planned_count"], 1)

    def test_two_plans_two_same_clock_reports_not_cartesian(self):
        rows, other = self.evaluate(plans=[plan(), plan(2, "200_071226")],
                                    reports=[report(), report(20, "2026-12-07-200", stored=2)])
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["match"]["siri_ride_id"] for r in rows], [None, None])
        self.assertTrue(all("ambiguous-planned-identity" in r["match"]["reasons"] for r in rows))
        self.assertEqual([r["match"]["same_slot_report_count"] for r in rows], [2, 2])

    def test_same_time_different_identity_no_guess(self):
        rows, other = self.evaluate(reports=[report(journey="2026-12-07-200")])
        self.assertIn("same-slot-without-exact-identity", rows[0]["match"]["reasons"])
        self.assertEqual(len(other), 1)
        self.assertEqual(rows[0]["match"]["stored_link_status"], "single_same_slot")

    def test_duplicate_planned_identity_not_selected(self):
        rows, other = self.evaluate(plans=[plan(), plan(2)])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all("ambiguous-planned-identity" in r["match"]["reasons"] for r in rows))
        self.assertEqual(len(other), 1)

    def test_multiple_exact_assignments_abstain(self):
        rows, other = self.evaluate(reports=[report(), report(20)])
        self.assertIn("multiple-exact-assignments", rows[0]["match"]["reasons"])
        self.assertEqual(len(other), 2)

    def test_plus_24_hours_not_exact(self):
        rows, _ = self.evaluate(reports=[report(start="2026-12-08T08:00:00Z")])
        self.assertEqual(rows[0]["match"]["reasons"], ["identity-time-mismatch"])

    def test_stored_link_conflict(self):
        rows, _ = self.evaluate(reports=[report(stored=123)])
        self.assertIn("stored-link-conflict", rows[0]["match"]["reasons"])

    def test_invalid_plan_timestamp(self):
        rows, _ = self.evaluate(plans=[plan(end="2026-12-07T07:59:00Z")])
        self.assertIn("invalid-plan", rows[0]["match"]["reasons"])

    def test_overnight_keeps_service_date(self):
        p = plan(start="2026-12-08T00:00:00Z", end="2026-12-08T00:10:00Z")
        r = report(start="2026-12-08T00:00:00Z")
        rows, _ = self.evaluate(plans=[p], reports=[r], fixes=[])
        self.assertEqual(rows[0]["match"]["status"], "mapped_single")
        self.assertEqual(rows[0]["service_date"], "2026-12-07")

    def test_opaque_gtfs_id_is_not_licensing_id(self):
        rows, _ = self.evaluate(plans=[plan(journey="opaque_schedule_id_011226")])
        self.assertEqual(rows[0]["match"]["status"], "mapped_single")
        self.assertEqual(rows[0]["match"]["direct_ref_agreement_count"], 0)
        for ref in ["", None]:
            rows, _ = self.evaluate(plans=[plan(journey=ref)])
            self.assertIn("invalid-plan", rows[0]["match"]["reasons"])
        rows, _ = self.evaluate(reports=[report(journey="2026-12-07-0")])
        self.assertEqual(rows[0]["match"]["status"], "unknown")

    def test_missing_bridge_never_promotes_prefix_coincidence(self):
        rows, _ = self.evaluate(bridge=None)
        self.assertEqual(rows[0]["match"]["status"], "unknown")
        self.assertEqual(rows[0]["match"]["direct_ref_agreement_count"], 1)
        self.assertIn("mapping-unavailable", rows[0]["match"]["reasons"])
        self.assertEqual(rows[0]["gps"]["status"], "not_assessed")

    def test_multiple_official_ids_same_slot_abstain(self):
        date, minute = licensing_slot(plan()["start_time"])
        rows, _ = self.evaluate(bridge={(date.isoformat(), 39, minute): ["100", "200"]})
        self.assertIn("ambiguous-mapping", rows[0]["match"]["reasons"])

    def test_bridge_28_hour_day_and_weekday(self):
        p = plan(start="2026-12-08T00:00:00Z", end="2026-12-08T00:10:00Z")
        row = {"LineDetailRecordId":"39", "FromDate":"07/12/2026 00:00:00",
               "Todate":"07/12/2026 00:00:00", "TripId":"101",
               "DayInWeek":"2", "DepartureTime":"26:00"}
        self.assertEqual(index_rows([row], [p]), {("2026-12-07", 39, 1560): ["101"]})
        self.assertEqual(index_rows([{**row, "DayInWeek":"3"}], [p]), {})
        self.assertEqual(index_rows([row, {**row,"TripId":"102"}], [p]),
                         {("2026-12-07", 39, 1560): ["101","102"]})
        rows, _ = self.evaluate(plans=[p], reports=[report(journey="2026-12-08-101", start=p["start_time"])],
                                bridge=index_rows([row],[p]), fixes=[])
        self.assertEqual(rows[0]["match"]["status"], "unknown")

    def test_mapping_zip_and_capture_date(self):
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"TripIdToDate.zip"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("TripIdToDate.txt",
                           "LineDetailRecordId,FromDate,Todate,TripId,DayInWeek,DepartureTime\n"
                           "39,07/12/2026 00:00:00,07/12/2026 00:00:00,100,2,10:00\n")
            bridge, metadata = load_bridge(path, SCOPE["service_date"], SCOPE["service_date"], [plan()])
            self.assertEqual(bridge, {("2026-12-07", 39, 600): ["100"]})
            self.assertEqual(len(metadata["sha256"]), 64)
            with self.assertRaises(ValueError):
                load_bridge(path, "2026-12-08", "2026-12-07", [plan()])


    def test_gps_missing_or_bad_stays_unknown(self):
        for fixes, reason in [
            ([], "no-pings"), ([fix(101, 0), fix(103, 4)], "gps-gap"),
            ([fix(101, 0), fix(102, 2), fix(103, 4)], "no-spatial-movement"),
            ([fix(101, 0), fix(102, 2, float("nan")), fix(103, 4)], "invalid-fix"),
            ([fix(101, 0), fix(102, 2, 35.8), fix(103, 4)], "impossible-speed"),
            ([fix(101, 0), fix(102, 0, 34.9), fix(103, 4)], "conflicting-simultaneous-fixes"),
            ([fix(101, 0), fix(102, 2, state="error"), fix(103, 4)], "snapshot-not-confirmed-loaded"),
        ]:
            with self.subTest(reason=reason):
                rows, _ = self.evaluate(fixes=fixes)
                self.assertIn(reason, rows[0]["gps"]["reasons"])
                self.assertEqual(rows[0]["gps"]["status"], "unknown")

    def test_capped_raw_rows(self):
        rows, _ = self.evaluate(limit=3)
        self.assertIn("fix-cap", rows[0]["gps"]["reasons"])

    def test_late_fix_changes_version_even_if_legacy_boundary_stale(self):
        rows, _ = self.evaluate()
        revised, _ = self.evaluate(fixes=good_fixes()+[fix(104, 6, 34.803)])
        self.assertNotEqual(rows[0]["gps"]["fix_input_sha256"], revised[0]["gps"]["fix_input_sha256"])
        self.assertIn("stale-or-conflicting-legacy-boundaries", revised[0]["gps"]["reasons"])

    def test_order_invariant(self):
        rows, unmatched = self.evaluate()
        rev, other = self.evaluate(fixes=list(reversed(good_fixes())))
        self.assertEqual((rows, unmatched), (rev, other))

    def test_empty_plan_scope_has_null_fraction(self):
        rows, other = self.evaluate(plans=[])
        self.assertEqual(rows, [])
        self.assertEqual(len(other), 1)
        self.assertIsNone(summarize(rows, other)["ready_fraction"])

    def test_duplicate_ids_fail_whole_scope(self):
        with self.assertRaises(ValueError):
            self.evaluate(plans=[plan(), plan()])

    def test_outside_scope_reports_filtered_but_same_slot_mismatch_kept(self):
        wrong_date = report(11, journey="2026-12-08-100", start="2026-12-08T08:00:00Z", stored=None)
        same_slot = report(12, journey="2026-12-08-100", stored=None)
        self.assertEqual([r["id"] for r in relevant_reports([plan()], [wrong_date, same_slot], SCOPE)], [12])

    def test_cli_and_atomic_output_no_overwrite(self):
        data = {"scope": SCOPE, "complete_scope": True, "plans": [plan(), plan(2, "200_071226")],
                "reports": [report()], "fixes": good_fixes(), "fetched_assignment_ids": [10]}
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d)/"replay.json", Path(d)/"report.json"
            src.write_text(json.dumps(data))
            args = ["ride-quality", "--service-date", SCOPE["service_date"], "--operator-ref", "5",
                    "--line-ref", "39", "--replay", str(src), "--output", str(out)]
            result = CliRunner().invoke(siri, args)
            self.assertEqual(result.exit_code, 0, result.output)
            artifact = json.loads(out.read_text())
            self.assertEqual(artifact["summary"]["planned_count"], 2)
            self.assertEqual(len(artifact["results"]), 2)
            original = out.read_bytes()
            result = CliRunner().invoke(siri, args)
            self.assertNotEqual(result.exit_code, 0)
            self.assertEqual(out.read_bytes(), original)

    def test_overnight_replay_preserves_conflicting_mapped_identity(self):
        p = plan(journey="opaque", start="2026-12-06T23:00:00Z", end="2026-12-06T23:10:00Z")
        exact = report(journey="2026-12-06-123", start=p["start_time"], stored=None)
        conflicting = report(20, journey=exact["journey_ref"], start="2026-12-06T23:30:00Z", stored=None)
        unrelated = report(30, journey="2026-12-06-456", start=conflicting["start_time"], stored=None)
        with tempfile.TemporaryDirectory() as d:
            src, mapping = Path(d)/"replay.json", Path(d)/"TripIdToDate.txt"
            mapping.write_text("LineDetailRecordId,FromDate,Todate,TripId,DayInWeek,DepartureTime\n"
                               "39,06/12/2026 00:00:00,06/12/2026 00:00:00,123,1,25:00\n")
            _, metadata = load_bridge(mapping, SCOPE["service_date"], SCOPE["service_date"], [p])
            for i, reports in enumerate(([exact, unrelated], [exact, conflicting, unrelated])):
                out = Path(d)/("report-{}.json".format(i))
                src.write_text(json.dumps({"scope": SCOPE, "complete_scope": True,
                    "report_scope_version": 3, "plans": [p], "reports": reports,
                    "mapping": metadata, "fixes": [], "fetched_assignment_ids": [10]}))
                args = ["ride-quality", "--service-date", SCOPE["service_date"], "--operator-ref", "5",
                    "--line-ref", "39", "--replay", str(src), "--output", str(out),
                    "--trip-id-to-date", str(mapping), "--mapping-feed-date", SCOPE["service_date"]]
                result = CliRunner().invoke(siri, args)
                self.assertEqual(result.exit_code, 0, result.output)
                artifact = json.loads(out.read_text())
                match = artifact["results"][0]["match"]
                if i == 0:
                    self.assertEqual(match["status"], "mapped_single")
                    self.assertEqual(artifact["unmatched_siri_assignments"], [])
                else:
                    self.assertEqual(match["status"], "unknown")
                    self.assertIn("conflicting-identity-times", match["reasons"])
                    self.assertEqual(len(artifact["unmatched_siri_assignments"]), 2)
            # Earlier collectors irreversibly filtered out contradictory rows.
            old = json.loads(src.read_text())
            del old["report_scope_version"]
            src.write_text(json.dumps(old))
            out = Path(d)/"old-report.json"
            args[args.index("--output")+1] = str(out)
            result = CliRunner().invoke(siri, args)
            self.assertNotEqual(result.exit_code, 0)
            self.assertFalse(out.exists())

    def test_collector_does_not_fetch_gps_for_overnight_conflict(self):
        # Mock the API at the HTTP boundary; verify actual collector output.
        import io
        import sys
        from unittest.mock import patch
        from scripts import build_ride_quality_replay as collector
        start = "2026-12-06T23:00:00Z"
        planned = dict(id=1, gtfs_route_id=19, journey_ref="opaque", start_time=start,
                       end_time="2026-12-06T23:10:00Z", gtfs_route__date=SCOPE["service_date"],
                       gtfs_route__operator_ref=5, gtfs_route__line_ref=39)
        def api_report(i, identity, when):
            return dict(id=i, journey_ref=identity, scheduled_start_time=when,
                        siri_route__operator_ref=5, siri_route__line_ref=39,
                        gtfs_ride_id=None, first_vehicle_location_id=None, last_vehicle_location_id=None)
        assigned = [api_report(10, "2026-12-06-123", start),
                    api_report(20, "2026-12-06-123", "2026-12-06T23:30:00Z"),
                    api_report(30, "2026-12-06-456", "2026-12-06T23:30:00Z")]
        with tempfile.TemporaryDirectory() as d:
            output, mapping = Path(d)/"collected.json", Path(d)/"TripIdToDate.txt"
            mapping.write_text("LineDetailRecordId,FromDate,Todate,TripId,DayInWeek,DepartureTime\n"
                               "39,06/12/2026 00:00:00,06/12/2026 00:00:00,123,1,25:00\n")
            argv = ["collector", "--api-base", "https://example.invalid", "--backend", "stride",
                    "--service-date", SCOPE["service_date"], "--operator-ref", "5", "--line-ref", "39",
                    "--trip-id-to-date", str(mapping), "--mapping-feed-date", SCOPE["service_date"],
                    "--output", str(output)]
            with patch.object(sys, "argv", argv), patch.object(collector.time, "sleep"), patch.object(
                    collector.urllib.request, "urlopen", side_effect=[
                        io.BytesIO(json.dumps([planned]).encode()),
                        io.BytesIO(json.dumps(assigned).encode())]) as http:
                collector.main()
                self.assertEqual(http.call_count, 2)
            data = json.loads(output.read_text())
            self.assertEqual(data["report_scope_version"], 3)
            self.assertEqual([r["id"] for r in data["reports"]], [10, 20])
            self.assertEqual(data["fetched_assignment_ids"], [])

    def test_incomplete_replay_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d)/"replay.json"
            src.write_text(json.dumps({"scope": SCOPE, "complete_scope": False}))
            with self.assertRaises(ValueError):
                fetch_replay(src, SCOPE, 100, 100)

    def test_missing_archive_fetch_no_artefact(self):
        data = {"scope": SCOPE, "complete_scope": True, "plans": [plan()], "reports": [report()],
                "fixes": [], "fetched_assignment_ids": []}
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d)/"replay.json", Path(d)/"report.json"
            src.write_text(json.dumps(data))
            p, r, f = fetch_replay(src, SCOPE, 100, 100)
            with self.assertRaises(ValueError):
                write_report(out, SCOPE, "replay", p, r, f, 2000, bridge={("2026-12-07", 39, 600): ["100"]})
            self.assertFalse(out.exists())


class SourceSQLTest(unittest.TestCase):
    """Exercise the actual read queries against a small relational fixture.

    PostgreSQL transaction semantics still belong to integration deployment.
    SQLite accepts these select statements after expanding IN bind placeholders.
    """
    def test_query_scope_and_per_assignment_cap(self):
        import sqlite3
        from open_bus_stride_etl.siri.ride_quality_source import PLAN_SQL, REPORT_SQL, FIX_SQL, GTFS_STATUS_SQL
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE gtfs_route(id INTEGER, date TEXT, operator_ref INTEGER, line_ref INTEGER, route_type TEXT);
        CREATE TABLE gtfs_ride(id INTEGER, gtfs_route_id INTEGER, journey_ref TEXT, start_time TEXT, end_time TEXT);
        CREATE TABLE siri_route(id INTEGER, operator_ref INTEGER, line_ref INTEGER);
        CREATE TABLE siri_ride(id INTEGER, siri_route_id INTEGER, journey_ref TEXT, scheduled_start_time TEXT,
            gtfs_ride_id INTEGER, first_vehicle_location_id INTEGER, last_vehicle_location_id INTEGER);
        CREATE TABLE siri_ride_stop(id INTEGER, siri_ride_id INTEGER);
        CREATE TABLE siri_vehicle_location(id INTEGER, siri_ride_stop_id INTEGER, recorded_at_time TEXT,
            lat REAL, lon REAL, siri_snapshot_id INTEGER);
        CREATE TABLE siri_snapshot(id INTEGER, snapshot_id TEXT, etl_status TEXT);
        CREATE TABLE gtfs_data(date TEXT, processing_success BOOLEAN, processing_used_stride_date TEXT);
        INSERT INTO gtfs_route VALUES (1,'2026-12-07',5,39,'3'),(2,'2026-12-07',6,39,'3'),(3,'2026-12-07',5,39,'2');
        INSERT INTO gtfs_ride VALUES (1,1,'100_071226','2026-12-07T08:00:00Z','2026-12-07T08:10:00Z'),
          (2,1,'200_071226','2026-12-08T00:00:00Z','2026-12-08T00:10:00Z'),
          (3,2,'300_071226','2026-12-07T08:00:00Z','2026-12-07T08:10:00Z'),
          (4,3,'400_071226','2026-12-07T08:00:00Z','2026-12-07T08:10:00Z');
        INSERT INTO siri_route VALUES (1,5,39),(2,6,39);
        INSERT INTO siri_ride VALUES (10,1,'2026-12-07-100','2026-12-07T08:00:00Z',1,101,103),
          (20,1,'2026-12-07-200','2026-12-08T00:00:00Z',2,201,203),
          (30,2,'2026-12-07-300','2026-12-07T08:00:00Z',3,301,303);
        INSERT INTO siri_ride_stop VALUES (11,10),(12,10),(21,20);
        INSERT INTO siri_snapshot VALUES (1,'2026/12/07/08/00','loaded');
        INSERT INTO siri_vehicle_location VALUES (101,11,'2026-12-07T08:00:00Z',32,34,1),
          (102,11,'2026-12-07T08:02:00Z',32,34,1),(103,12,'2026-12-07T08:04:00Z',32,34,1),
          (201,21,'2026-12-08T00:00:00Z',32,34,1),(202,21,'2026-12-08T00:02:00Z',32,34,1);
        INSERT INTO gtfs_data VALUES ('2026-12-07',1,NULL);
        """)
        params = {**SCOPE, "limit": 100, "window_start": "2026-12-06",
                  "window_end": "2026-12-09", "journey_date_prefix": "2026-12-07-%", "overnight_date_prefix": "2026-12-07-%"}
        plans = [dict(r) for r in db.execute(PLAN_SQL, params)]
        reports = [dict(r) for r in db.execute(REPORT_SQL, params)]
        self.assertEqual([p["id"] for p in plans], [1, 2])
        self.assertEqual([r["id"] for r in reports], [10, 20])
        # A prior licensing-day reference with a corrupted timestamp outside
        # the scan window must still reach the mapped-identity filter.
        db.execute("INSERT INTO siri_ride VALUES (40,1,'2026-12-06-123','2026-12-01T23:30:00Z',NULL,NULL,NULL)")
        self.assertEqual([r["id"] for r in db.execute(REPORT_SQL, params)], [10, 20])
        revised = {**params, "overnight_date_prefix": "2026-12-06-%"}
        self.assertEqual([r["id"] for r in db.execute(REPORT_SQL, revised)], [10, 20, 40])
        self.assertEqual(len(list(db.execute(GTFS_STATUS_SQL, params))), 1)
        sql = FIX_SQL.replace("IN :ride_ids", "IN (:first, :second)")
        fixes = [dict(r) for r in db.execute(sql, {"first": 10, "second": 20, "fix_limit": 2})]
        self.assertEqual([r["id"] for r in fixes], [101, 102, 201, 202])
        self.assertTrue(all(r["snapshot_status"] == "loaded" for r in fixes))


if __name__ == "__main__":
    unittest.main()
