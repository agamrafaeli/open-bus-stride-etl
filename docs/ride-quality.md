# Stage 1: planned-ride data quality

## Why

DataBus has SIRI assignments, planned GTFS rides, archived vehicle locations and
legacy links. A recorded SIRI assignment is not a verified service, and the
absence of one is not non-operation. Production's legacy `gtfs_ride_id` can be
populated by a route/time fallback; an equal scheduled time does not establish
a journey identity. The existing rides_execution endpoint also joins planned
and SIRI scheduled time slots, not actual GPS start times. Duplicate clock
slots can multiply rows. Preserve both legacy mechanisms unchanged.

This manual diagnostic produces exactly one row for every selected planned
GTFS bus ride, even without a SIRI assignment. Unresolved SIRI assignments are
listed separately and do not enlarge the denominator. It is a development
artifact for a later partial-route detector, not a new endpoint, operational
metric, enforcement evidence, or change to Airflow.

## Run

Use the existing local development environment from the project README.
Choose a mature service date, internal operator_ref and (preferably) a single
internal line_ref, **not** the displayed route number. Use a fresh output path.
Do not run against production without the maintainers' permission; no
database writes are necessary.

```sh
open-bus-stride-etl siri ride-quality \
  --service-date 2026-12-07 --operator-ref 34 --line-ref 32542 \
  --output /tmp/ride-quality-2026-12-07-32542.json
```

The DB adapter starts a read-only REPEATABLE READ transaction with a 60-second
statement timeout. It checks gtfs_data processing success and rejects an
explicit different processing date; plans are scoped by gtfs_route.date,
route_type=3, operator and optional line, not midnight UTC. Raw SIRI service
date is kept separate from UTC departure time. Reads are bounded: 2,000
planned rides, 10,000 SIRI rows and 2,000 fixes per assignment by default.
A plan/report cap aborts the whole artifact; a fix cap leaves that ride
unknown. CLI safety caps can be raised within explicit limits, but use small
partitions when measuring performance. Location queries use batches of 50
assignments; only unique corroborated matches are inspected. Do not schedule
nationwide runs before DB integration and load benchmarking.

An offline replay uses the same classifier and CLI, no DB or network. A
bounded read-only collector for a single route-day is included for
reproducibility; use an existing, authorized public Stride API endpoint.
It issues sequential GET requests with a hard budget (35 by default, max 60),
and stops on capped or failed retrievals. It requests the planned service day,
three civil days of scheduled reports (day-1 through day+1) and location data
within the same window. Late or malformed reports outside the API window may
not be visible; this is a bounded API replay, not a DB completeness claim.
Snapshot statuses are looked up only for hours of fetched fixes. Never
commit replay files containing raw locations or vehicle-identifying data.

```sh
python scripts/build_ride_quality_replay.py \
  --backend stride --api-base https://open-bus-stride-api.hasadna.org.il \
  --service-date 2026-12-07 --operator-ref 34 --line-ref 32542 \
  --output /tmp/ride-replay.json

open-bus-stride-etl siri ride-quality \
  --service-date 2026-12-07 --operator-ref 34 --line-ref 32542 \
  --replay /tmp/ride-replay.json --output /tmp/ride-quality-replay.json
```

For a lightweight offline test environment without the full legacy CLI
dependencies, invoke the registered Click subgroup directly:
```sh
python -c 'from open_bus_stride_etl.siri.cli import siri; siri()' \
  ride-quality --service-date 2026-12-07 --operator-ref 34 --line-ref 32542 \
  --replay /tmp/ride-replay.json --output /tmp/ride-quality-replay.json
python -m unittest discover -s tests -v
```

## Data contract

Input: a bounded GTFS service-date scope plus SIRI reports and raw fix rows.
The normalized replay JSON contains `scope` (service_date, operator_ref,
line_ref or null), `complete_scope: true`, `backend` (stride or stride-lite),
`plans`, `reports`, `fixes`, and `fetched_assignment_ids`. The latter
explicitly distinguishes a completed empty archive fetch from an unfetched one.
The collector generates this format; deterministic synthetic examples are in
tests/test_ride_quality.py. A backend's response is not an independent
observation of actual service.

Output (local JSON, schema_version=1, algorithm_version=1):
- `scope`, `source`, `fix_limit`, `generated_at_utc`, `artifact_sha256`.
  The fingerprint is SHA-256 of sorted canonical JSON excluding the fingerprint
  itself and generation timestamp. It changes with relevant input/evidence;
  reruns on unchanged inputs produce the same fingerprint. Output paths are
  immutable: create a new version rather than overwriting.
- `results[]`: unique scoped GTFS ride ID, service date, operator/line/route ID,
  GTFS journey ref, planned start/end UTC, match quality, GPS preflight and
  match_input_sha256. IDs are backend-local. Do not merge artifacts across
  backend namespaces solely on numeric IDs.
- `match.status`: exact_single or unknown. Exact_single requires recognized
  GTFS ref DatedVehicleJourneyRef_ddmmyy and SIRI ref YYYY-MM-DD-DatedVehicleJourneyRef,
  same service date, operator/line and UTC scheduled time, exactly one
  planned identity and exactly one report. Zero/malformed refs, multiple
  assignments, competing stored links and conflicts abstain. The pattern is
  consistent with existing ETL conversion and published SM spec; **a mismatch
  is a diagnostics signal, not proof the Ministry sent incorrect data**.
  Feed revisions or downstream transformation require raw archive auditing.
- `match.stored_link_status`: single_same_slot, multiple_or_time_mismatch,
  or none. Separately reports legacy link count and exact same-time legacy link
  count; this is a weaker association than independent identity comparison.
  The field may be absent/stale; no synthetic fallback is written to DB.
- `gps.status`: not_assessed (not unique exact match), unknown, or
  ready_for_geometry. The last means passes this preflight, not necessarily
  that the partial-route detector can assess it. Counts raw/distinct fixes,
  distinct timestamps and coordinates, invalid fixes, observed first/last time,
  maximum time gap/speed, fraction of planned time interval overlapped by
  observed span (not route coverage), checksum of input fixes and reason codes.
  Gaps >180 seconds, speeds >40 m/s, conflicting timestamps, invalid positions,
  no spatial movement, cap, no overlap, stale/missing stored boundaries,
  missing or non-loaded snapshot status abstain. Cap means observed count is
  a lower bound. No claim of complete capture, peer health or stop service.
- `unmatched_siri_assignments[]`: scoped report IDs with no unique exact
  result and their input fingerprints, not extra planned trips.
- `summary`: planned denominator, reason counts (nonexclusive), number of
  unresolved assignments, match and GPS state counts, and ready fraction.
  Empty scopes have null fraction. No unknown row counts as compliant/failed.

## Acceptance and current limits

Tests cover 2×2 clock-slot collisions, duplicate planned identities, date
offset, wrong raw identity, exact/multiple/missing reports, midnight, malformed
refs, invalid/duplicate/conflicting GPS, impossible motion, stale boundaries,
cap, snapshot status, incomplete replay, immutability and SQL SELECT
scope/caps on a small relational fixture. A late fix is re-evaluated from
source even if legacy duration has already been calculated. No GPS rows are
written, no schema migration, no Airflow definition, no existing API/FE changes.

Before scheduling, run a real PostgreSQL integration test using the pinned
stride-db migration and representative input, inspect EXPLAIN for the bounded
queries, measure elapsed time/peak RSS/I/O on a realistic operator-day, and
set per-partition backfill budgets. The offline relational fixture does not
simulate PostgreSQL query planning or transaction isolation.

One measured diagnostic using public Stride Lite (not a national sample):
Tunufa 617, line_ref 32542, 2026-12-07, GTFS 78 planned rides, 57 scoped
SIRI assignments, 2 raw-identity/time exact singles, 52 same-slot but no exact
identity, 24 no exact report/same slot. Stored-link same-slot single count 50,
two multiple/mismatch, 26 no stored link. Both exact singles pass GPS preflight,
55 SIRI assignments remain unresolved. The collector fetched 147 raw fixes
in 7 GETs (~33 seconds including network), local calculation ~0.05 seconds,
~16 MiB peak RSS. This deliberately stronger raw-identity gate differs from
legacy stored link/time rates. No claim these observations are service violations. A second control route (Dan 45, line_ref 2466, same service date) returned 69 planned rides and 72 scoped assignments: all 69 had a single stored same-slot association, zero had a raw-identity/time exact match; all 69 were unassessed for GPS. Two GETs (~10 seconds), local computation ~0.009 seconds. This demonstrates the need for a small raw-source identifier audit before treating the stricter definition as a nationwide quality statistic.

## Next stages (not implemented here)

Stage 2: pure detector over the versioned result plus full ordered GTFS stops,
subject trace, independent local peer observations and national snapshot health.
Keep reason codes and preflight gate distinct from `candidate` and
`endpoints_observed`. Start with a controlled fixture and freeze thresholds
before a fresh holdout; audit raw SIRI/GTFS identifiers and feed versions before
any relaxation.

Stage 3: only after measured compatibility and accuracy, an idempotent
versioned persistence layer, paginated search API, and UI. Plan-level
denominator always includes unknowns. Stride and Stride Lite require an explicit
common contract or a single canonical result store; don't duplicate detectors.
See [partial route #1989](https://github.com/hasadna/open-bus-map-search/pull/1989)
and [results #1990](https://github.com/hasadna/open-bus-map-search/pull/1990).
