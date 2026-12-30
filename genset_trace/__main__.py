"""CSV command line interface for Genset Trace."""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict
from datetime import date, datetime, timezone
import json
import math
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import Sample, analyze, compare

FIELDS = ("timestamp", "load_w", "solar_w", "battery_w", "grid_w")


def _rows(stream, columns):
    reader = csv.DictReader(stream, strict=True)
    names = reader.fieldnames or []
    if len(set(names)) != len(names):
        raise ValueError("Duplicate CSV header")
    missing = [name for name in columns if name not in names]
    if missing:
        raise ValueError("Missing CSV header(s): " + ", ".join(missing))
    for row in reader:
        if None in row or None in row.values():
            raise ValueError(f"Line {reader.line_num}: incorrect number of columns")
        yield reader.line_num, [row[name].strip() for name in columns]


def _moment(text, zone, local_time):
    stamp = text.removesuffix("Z")
    # Reject a complete date alone while preserving datetime.fromisoformat separators.
    if len(stamp) <= 10:
        try:
            date.fromisoformat(stamp)
        except ValueError:
            pass
        else:
            raise ValueError("Include a time of day in every timestamp")
    moment = datetime.fromisoformat(stamp + ("+00:00" if text.endswith("Z") else ""))
    if moment.utcoffset() is not None:
        return moment
    if not local_time:
        raise ValueError("Include a UTC offset or Z in every timestamp")
    # Local dashboard exports omit offsets. Reject clock-change ambiguity.
    a, b = (moment.replace(tzinfo=zone, fold=fold) for fold in (0, 1))
    if (a.utcoffset() != b.utcoffset()
            or a.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != moment):
        raise ValueError("Ambiguous or nonexistent local time. Use standard CSV with explicit offsets.")
    return a


def _reading(text, column):
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{column}: not a number") from None
    if not math.isfinite(value):
        raise ValueError(f"{column}: not a finite number")
    return value


def samples_from_csv(stream, zone, *, local_time=False, columns=FIELDS):
    if len(columns) != 5 or len(set(columns)) != 5 or not all(columns):
        raise ValueError("Specify five distinct nonempty column names")
    for line, (stamp, *values) in _rows(stream, columns):
        try:
            moment = _moment(stamp, zone, local_time)
            readings = [_reading(value, columns[index + 1]) for index, value in enumerate(values)]
            yield Sample(moment, *readings)
        except ValueError as error:
            raise ValueError(f"Line {line}: {error}") from error


def meter_from_csv(stream):
    meter = {}
    for line, (day, value) in _rows(stream, ("date", "meter_kwh")):
        if day in meter:
            raise ValueError(f"Line {line}: duplicate meter date {day}")
        if not value:
            raise ValueError(f"Line {line}: meter_kwh is empty")
        try:
            meter[day] = _reading(value, "meter_kwh")
        except ValueError as error:
            raise ValueError(f"Line {line}: {error}") from error
    return meter


def main(argv=None):
    parser = argparse.ArgumentParser(description="Estimate backup generator runs and daily kWh from local CSV.")
    parser.add_argument("input", help="CSV file containing time-ordered readings")
    parser.add_argument("--timezone", help="Reporting time zone such as Europe/Helsinki (default UTC)")
    parser.add_argument("--local-time", action="store_true", help="Allow local clock times without offsets")
    parser.add_argument("--columns", nargs=5, default=FIELDS, metavar=("TIME", "LOAD", "SOLAR", "BATTERY", "GRID"),
                        help="Column names for timestamps and four power readings in watts")
    parser.add_argument("--interval-s", default=300, type=float, help="Nominal sample length in seconds (default 300)")
    parser.add_argument("--threshold-w", default=2000, type=float, help="Minimum residual to exceed in watts (default 2000)")
    parser.add_argument("--factor", default=1.0, type=float, help="Multiplier for site-specific calibration (default 1.0)")
    parser.add_argument("--meter", help="Optional CSV of local date,meter_kwh totals")
    parser.add_argument("--json", action="store_true", help="Emit days, runs and any meter comparison as JSON")
    parser.add_argument("--runs", action="store_true", help="Show individual estimated runs")
    args = parser.parse_args(argv)
    if args.local_time and not args.timezone:
        parser.error("--local-time requires --timezone for local timestamps")
    name = args.timezone or "UTC"
    try:
        try:
            zone = ZoneInfo(name)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"Unknown time zone {name}. Check system time zone data.") from error
        with open(args.input, encoding="utf-8-sig", newline="") as source:
            result = analyze(samples_from_csv(source, zone, local_time=args.local_time, columns=args.columns),
                             timezone=name, threshold_w=args.threshold_w,
                             factor=args.factor, interval_s=args.interval_s)
        check = None
        if args.meter:
            with open(args.meter, encoding="utf-8-sig", newline="") as source:
                check = compare(result, meter_from_csv(source))
        if args.json:
            data = asdict(result)
            if check:
                data["comparison"] = asdict(check)
            print(json.dumps(data, default=datetime.isoformat, indent=2, allow_nan=False))
        else:
            print("Date        Observed min  Unknown min  Running min  Estimated kWh")
            for day in result.days:
                print(f"{day.date}  {day.observed_s/60:12.1f}  {day.unknown_s/60:11.1f}"
                      f"  {day.runtime_s/60:11.1f}  {day.energy_kwh:13.3f}")
            print(f"{result.samples} readings, {len(result.runs)} estimated runs ({name})")
            if check:
                print(f"{check.matched_days} matched days, {check.excluded_meter_days} excluded meter days")
                print(f"Daily mean absolute error: {check.mae_kwh:.3f} kWh")
                print(f"Estimate only: {check.estimate_only_days} days. Meter only: {check.meter_only_days} days.")
            if args.runs and result.runs:
                print("\nStart                     End                       Running min Estimated kWh")
                for run in result.runs:
                    print(
                        f"{run.start.isoformat()} {run.end.isoformat()} "
                        f"{run.duration_s / 60:11.1f} {run.energy_kwh:13.3f}"
                    )
    except (ValueError, OSError, csv.Error, OverflowError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
