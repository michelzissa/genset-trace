"""Estimate energy from an unmetered backup generator using a signed power balance."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as tz
from math import isfinite
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["Sample", "Run", "Day", "Report", "analyze", "compare", "Comparison", "ExcludedMeterDay"]


@dataclass(frozen=True)
class Sample:
    """Start of a power interval in watts. Discharge and grid import are positive."""
    at: datetime
    load_w: float | None
    solar_w: float | None
    battery_w: float | None
    grid_w: float | None


@dataclass(frozen=True)
class Run:
    """A contiguous interval above the threshold, half-open, in reporting time."""
    start: datetime
    end: datetime
    duration_s: float
    energy_kwh: float


@dataclass
class Day:
    date: str
    observed_s: float = 0
    unknown_s: float = 0
    runtime_s: float = 0
    energy_kwh: float = 0


@dataclass(frozen=True)
class Report:
    samples: int
    days: tuple[Day, ...]
    runs: tuple[Run, ...]
    timezone: str


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, zone).astimezone(tz.utc)


def _number(v: float, name: str) -> None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v):
        raise ValueError(f"{name} must be a finite number")


def _power(sample: Sample, threshold: float, factor: float) -> float | None:
    fields = (sample.load_w, sample.solar_w, sample.battery_w, sample.grid_w)
    for value in fields:
        if value is not None:
            _number(value, "power")
    if None in fields:
        return None
    load, solar, battery, grid = fields
    residual = load - solar - battery - grid
    _number(residual, "residual power")
    watts = factor * residual if residual > threshold else 0.0
    _number(watts, "estimated power")
    return watts


def analyze(samples: Iterable[Sample], *, threshold_w: float = 2000,
            factor: float = 1.0, interval_s: float = 300, timezone: str = "UTC") -> Report:
    """Integrate ordered samples, splitting days in the chosen time zone.

    Each observation applies to the next interval_s seconds at most, stopping
    early at the next reading. Missing power or uncovered time is unknown.
    The final observation receives one nominal interval.
    """
    for value, name in ((threshold_w, "threshold_w"), (factor, "factor"),
                        (interval_s, "interval_s")):
        _number(value, name)
    if threshold_w < 0 or factor <= 0 or not 0.000001 <= interval_s <= 86400:
        raise ValueError("Need threshold >= 0, factor > 0 and interval 1 µs to 1 day")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise ValueError(f"Unknown time zone {timezone!r}. Check your system time zone database.") from exc
    step = timedelta(seconds=interval_s)
    days: dict[str, Day] = {}
    runs: list[Run] = []
    run_start = None
    run_kwh = 0.0

    def close_run(stop):
        nonlocal run_start, run_kwh
        if run_start is not None:
            runs.append(Run(run_start.astimezone(zone), stop.astimezone(zone),
                            (stop - run_start).total_seconds(), run_kwh))
            run_start, run_kwh = None, 0.0

    def integrate(start, stop, watts):
        # All duration arithmetic uses UTC, including across repeated local hours.
        nonlocal run_start, run_kwh
        if not watts:
            close_run(start)
        elif run_start is None:
            run_start = start
        while start < stop:
            local_day = start.astimezone(zone).date()
            key = local_day.isoformat()
            if key not in days:
                days[key] = Day(key)
            day = days[key]
            edge = min(stop, _midnight(local_day + timedelta(days=1), zone))
            if edge <= start:
                raise ValueError("Unsupported time zone transition at midnight")
            seconds = (edge - start).total_seconds()
            if watts is None:
                day.unknown_s += seconds
            else:
                day.observed_s += seconds
                if watts > 0:
                    energy = watts / 3_600_000 * seconds
                    day.runtime_s += seconds
                    day.energy_kwh += energy
                    run_kwh += energy
            start = edge

    previous = None
    power = None
    count = 0
    for count, row in enumerate(samples, 1):
        if not isinstance(row.at, datetime) or row.at.utcoffset() is None:
            raise ValueError(f"Sample {count} needs a time zone offset")
        current = row.at.astimezone(tz.utc)
        if previous is not None:
            if current <= previous:
                raise ValueError(f"Sample {count} is duplicated or out of order")
            end = min(previous + step, current)
            integrate(previous, end, power)
            if end < current:
                integrate(end, current, None)
        previous, power = current, _power(row, threshold_w, factor)
    if previous is None:
        raise ValueError("At least one sample is required")
    integrate(previous, previous + step, power)
    close_run(previous + step)
    return Report(count, tuple(days.values()), tuple(runs), timezone)


@dataclass(frozen=True)
class ExcludedMeterDay:
    date: str
    reason: str


@dataclass(frozen=True)
class Comparison:
    matched_days: int
    excluded_meter_days: int
    meter_positive_days: int
    estimate_only_days: int
    meter_only_days: int
    mae_kwh: float
    positive_day_mae_kwh: float | None
    absolute_error_ratio: float | None
    excluded_meter_day_details: tuple[ExcludedMeterDay, ...] = ()


def compare(report: Report, meter_kwh: Mapping[str, float]) -> Comparison:
    """Compare estimates to daily meter totals on complete, overlapping local dates."""
    zone = ZoneInfo(report.timezone)
    days = {d.date: d for d in report.days}
    pairs = []
    excluded = []
    for key, reference in meter_kwh.items():
        _number(reference, "meter_kwh")
        if reference < 0:
            raise ValueError("Meter energy cannot be negative")
        day = date.fromisoformat(key)
        if day.isoformat() != key:
            raise ValueError("Use YYYY-MM-DD dates for meter totals")
        length = (_midnight(day + timedelta(days=1), zone) - _midnight(day, zone)).total_seconds()
        d = days.get(key)
        if d is None:
            excluded.append(ExcludedMeterDay(key, "outside_report"))
        elif abs(d.observed_s + d.unknown_s - length) >= 1e-6:
            excluded.append(ExcludedMeterDay(key, "partial_coverage"))
        elif d.unknown_s != 0:
            excluded.append(ExcludedMeterDay(key, "missing_readings"))
        else:
            pairs.append((d.energy_kwh, reference))
    if not pairs:
        detail = ", ".join(f"{item.date} ({item.reason})" for item in excluded)
        message = "No complete days overlap the meter data"
        raise ValueError(f"{message}: {detail}" if detail else message)
    absolute = sum(abs(x - y) for x, y in pairs)
    total = sum(y for x, y in pairs)
    positive_errors = [abs(x - y) for x, y in pairs if y > 0]
    return Comparison(
        len(pairs), len(excluded), len(positive_errors),
        sum(x > 0 and y == 0 for x, y in pairs),
        sum(x == 0 and y > 0 for x, y in pairs),
        absolute / len(pairs),
        sum(positive_errors) / len(positive_errors) if positive_errors else None,
        absolute / total if total else None,
        tuple(excluded),
    )
