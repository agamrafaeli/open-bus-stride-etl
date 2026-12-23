"""Official TripIdToDate bridge (GTFS developer spec §§2.6, 4.1–4.11).

GTFS trip_id is opaque; the numeric prefix and date suffix are not licensing
identifiers. The licensing day runs 04:00–03:59 in Israel local time.
"""
import csv
import datetime as dt
import hashlib
import io
import itertools
import re
import zipfile
from collections import defaultdict
from pathlib import Path

import pytz

from .ride_quality import timestamp

TZ = pytz.timezone("Asia/Jerusalem")
REQUIRED = {"LineDetailRecordId", "FromDate", "Todate", "TripId", "DayInWeek", "DepartureTime"}
MAX_BYTES = 256 * 1024 * 1024


def licensing_slot(start):
    """00:00–03:59 belongs to previous licensing date; exact minute only."""
    when = timestamp(start)
    if not when or when.second or when.microsecond:
        return None
    local = when.astimezone(TZ)
    date = local.date()
    hour = local.hour
    if hour < 4:
        date -= dt.timedelta(days=1)
        hour += 24
    return date, hour * 60 + local.minute


def parse_date(value):
    value = value.strip().split()[0]
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError("unexpected TripIdToDate date format")


def parse_minute(value):
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::00)?", value.strip())
    if not match:
        raise ValueError("unexpected TripIdToDate departure time")
    hour, minute = map(int, match.groups())
    if not 4 <= hour <= 27 or not 0 <= minute < 60:
        raise ValueError("TripIdToDate departure outside 04:00–27:59")
    return hour * 60 + minute


def index_rows(rows, plans):
    """Index only requested route/licensing-day/departure slots."""
    days_by_route_minute = defaultdict(set)
    for plan in plans:
        s = licensing_slot(plan.get("start_time"))
        if s and isinstance(plan.get("line_ref"), int):
            days_by_route_minute[(plan["line_ref"], s[1])].add(s[0])
    result = defaultdict(list)
    relevant_lines = {line for line, _ in days_by_route_minute}
    for row in rows:
        line = int(row["LineDetailRecordId"])
        if line not in relevant_lines:
            continue
        minute = parse_minute(row["DepartureTime"])
        dates = days_by_route_minute.get((line, minute), set())
        if not dates:
            continue
        from_date, to_date = parse_date(row["FromDate"]), parse_date(row["Todate"])
        weekday = int(row["DayInWeek"])
        trip_id = row["TripId"].strip()
        if not 1 <= weekday <= 7 or not trip_id.isdigit() or int(trip_id) == 0 or from_date > to_date:
            raise ValueError("invalid relevant TripIdToDate row")
        for date in dates:
            if from_date <= date <= to_date and (date.weekday()+1) % 7 + 1 == weekday:
                key = (date.isoformat(), line, minute)
                result[key].append(str(int(trip_id)))
    return dict(result)


def load_bridge(path, feed_date, service_date, plans):
    """Require a caller-attested same-date file; do not substitute a current feed for history."""
    if dt.date.fromisoformat(feed_date) != dt.date.fromisoformat(service_date):
        raise ValueError("TripIdToDate capture date must match this GTFS service date")
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("mapping file too large")
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024*1024), b""):
            sha.update(chunk)

    def read(handle):
        header = handle.readline()
        delimiter = "\t" if "\t" in header and "," not in header else ","
        reader = csv.DictReader(itertools.chain([header], handle), delimiter=delimiter)
        columns = {name.strip().casefold(): name for name in reader.fieldnames or []}
        if not {name.casefold() for name in REQUIRED}.issubset(columns):
            raise ValueError("unexpected TripIdToDate CSV header")
        rows = ({name: row[columns[name.casefold()]] for name in REQUIRED} for row in reader)
        return index_rows(rows, plans)

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if not m.is_dir()]
            if len(members) != 1 or members[0].file_size > MAX_BYTES:
                raise ValueError("unexpected TripIdToDate archive size/layout")
            with archive.open(members[0]) as raw:
                with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as handle:
                    index = read(handle)
    else:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            index = read(handle)
    return index, {"format": "TripIdToDate", "capture_date_attested": feed_date, "sha256": sha.hexdigest()}
