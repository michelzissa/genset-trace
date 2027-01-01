"""Black-box checks for meter validation and CSV input. All rows are synthetic."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from genset_trace import ExcludedMeterDay, Sample, analyze, compare
from genset_trace.__main__ import FIELDS, main, meter_from_csv, samples_from_csv

UTC = timezone.utc
START = datetime(2026, 1, 15, tzinfo=UTC)


def hours(start, n, watts=3000):
    return (Sample(start + timedelta(hours=h), watts, 0, 0, 0) for h in range(n))


class ComparisonTests(unittest.TestCase):
    def test_filter_partial_days_and_missing_meter_dates(self):
        report = analyze(hours(START, 25), interval_s=3600)
        c = compare(report, {"2026-01-15": 70, "2026-01-16": 3, "2026-01-17": 2})
        self.assertEqual((c.matched_days, c.excluded_meter_days), (1, 2))
        self.assertEqual(c.excluded_meter_day_details, (
            ExcludedMeterDay("2026-01-16", "partial_coverage"),
            ExcludedMeterDay("2026-01-17", "outside_report"),
        ))
        self.assertEqual(c.mae_kwh, 2)
        self.assertAlmostEqual(c.absolute_error_ratio, 2 / 70)

    def test_excluded_meter_day_reasons_and_precedence(self):
        # Day 15: partial first day (starts 12:00) AND missing channel at 13:00 -> partial_coverage wins.
        # Day 16: full 24h span with missing channel at 05:00 -> missing_readings.
        # Day 17: full 24h span, complete readings -> matched.
        # Day 18: partial last day (ends 06:00) -> partial_coverage.
        # Day 19: absent from report -> outside_report.
        samples = [
            Sample(START + timedelta(hours=h), None if h in (13, 29) else 3000, 0, 0, 0)
            for h in range(12, 78)
        ]
        report = analyze(samples, interval_s=3600)
        c = compare(report, {
            "2026-01-15": 30,
            "2026-01-16": 69,
            "2026-01-17": 70,
            "2026-01-18": 18,
            "2026-01-19": 0,
        })
        self.assertEqual((c.matched_days, c.excluded_meter_days), (1, 4))
        self.assertEqual(len(c.excluded_meter_day_details), c.excluded_meter_days)
        self.assertEqual(c.excluded_meter_day_details, (
            ExcludedMeterDay("2026-01-15", "partial_coverage"),
            ExcludedMeterDay("2026-01-16", "missing_readings"),
            ExcludedMeterDay("2026-01-18", "partial_coverage"),
            ExcludedMeterDay("2026-01-19", "outside_report"),
        ))
        self.assertEqual(c.mae_kwh, 2)
        self.assertAlmostEqual(c.absolute_error_ratio, 2 / 70)

    def test_all_meter_days_excluded_reports_reasons(self):
        # 24h span with a gap inside the day -> missing_readings.
        samples = list(hours(START, 10)) + list(hours(START + timedelta(hours=12), 12))
        report = analyze(samples, interval_s=3600)
        with self.assertRaisesRegex(
            ValueError,
            r"No complete days overlap the meter data: 2026-01-15 \(missing_readings\), 2026-01-16 \(outside_report\)",
        ):
            compare(report, {"2026-01-15": 60, "2026-01-16": 0})

    def test_zero_generation_and_meter_only(self):
        report = analyze(hours(START, 48, 0), interval_s=3600)
        c = compare(report, {"2026-01-15": 0, "2026-01-16": 4})
        self.assertEqual((c.mae_kwh, c.positive_day_mae_kwh, c.meter_only_days), (2, 4, 1))

    def test_estimate_only_and_undefined_ratio(self):
        report = analyze(hours(START, 24), interval_s=3600)
        c = compare(report, {"2026-01-15": 0})
        self.assertEqual(c.estimate_only_days, 1)
        self.assertIsNone(c.absolute_error_ratio)
        self.assertIsNone(c.positive_day_mae_kwh)

    def test_short_and_long_clock_days(self):
        for month, day, start_hour, length in [(3, 8, 5, 23), (11, 1, 4, 25)]:
            s = datetime(2026, month, day, start_hour, tzinfo=UTC)
            report = analyze(hours(s, length), interval_s=3600, timezone="America/New_York")
            c = compare(report, {s.date().isoformat(): 3 * length})
            self.assertEqual(c.mae_kwh, 0)
            self.assertEqual((c.matched_days, c.excluded_meter_days), (1, 0))
            self.assertEqual(c.excluded_meter_day_details, ())

    def test_incomplete_data_and_invalid_meters(self):
        report = analyze(hours(START, 16), interval_s=3600)
        for value in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                compare(report, {"2026-01-15": value})
        with self.assertRaises(ValueError):
            meter_from_csv(io.StringIO("date,meter_kwh\n2026-01-15,2\n2026-01-15,2\n"))


class CsvTests(unittest.TestCase):
    header = "timestamp,load_w,solar_w,battery_w,grid_w\n"

    def test_mapping_reorders_columns_and_ignores_precomputed_values(self):
        source = io.StringIO("Time,Storage,Demand,PV,Utility,Generator\n"
                             "2026-01-15 02:00,-3000,3000,0,0,9999\n")
        columns = ("Time", "Demand", "PV", "Storage", "Utility")
        row, = samples_from_csv(source, ZoneInfo("Europe/Helsinki"),
                                local_time=True, columns=columns)
        self.assertEqual(row.at, START)
        self.assertEqual(analyze([row]).days[0].energy_kwh, 0.5)

    def test_duplicate_mapping_rejected(self):
        with self.assertRaises(ValueError):
            list(samples_from_csv(io.StringIO(self.header), ZoneInfo("UTC"),
                                  columns=["Time", "W", "PV", "W", "Grid"]))

    def test_local_dst_ambiguity_is_rejected(self):
        for stamp in ("2026-11-01 01:30", "2026-03-08 02:15"):
            source = io.StringIO(self.header + f"{stamp},3000,0,0,0\n")
            with self.assertRaises(ValueError):
                list(samples_from_csv(source, ZoneInfo("America/New_York"), local_time=True))

    def test_date_only_timestamps_are_rejected(self):
        for stamp in ("2026-01-15", "2026-01-15Z"):
            for local_time in (False, True):
                with self.subTest(stamp=stamp, local_time=local_time):
                    source = io.StringIO(self.header + f"{stamp},6000,0,0,0\n")
                    with self.assertRaisesRegex(ValueError, r"Line 2:.*time"):
                        list(samples_from_csv(source, UTC, local_time=local_time))

    def test_explicit_midnight_timestamps_are_accepted(self):
        for stamp, local_time, expected in (
            ("2026-01-15T00:00Z", False, START),
            ("2026-01-15T00:00:00+00:00", False, START),
            ("2026-01-15 00:00", True, START),
            ("2026-01-15_00:00Z", False, START),
        ):
            with self.subTest(stamp=stamp, local_time=local_time):
                source = io.StringIO(self.header + f"{stamp},6000,0,0,0\n")
                row, = samples_from_csv(source, UTC, local_time=local_time)
                self.assertEqual(row.at, expected)

    def test_bad_csv_and_timestamps(self):
        for data in ("a,b\n", self.header + "2026-01-01T01:00,1,2,3,4\n",
                     self.header + "2026-01-01T01:00Z,1,2,3\n",
                     self.header + "2026-01-01T01:00Z,a,2,3,4\n"):
            with self.assertRaises(ValueError):
                list(samples_from_csv(io.StringIO(data), ZoneInfo("UTC")))

    def test_command_line_json_and_meter(self):
        with tempfile.TemporaryDirectory() as directory:
            data, meter = Path(directory) / "input.csv", Path(directory) / "meter.csv"
            data.write_text(self.header + "2026-01-15T00:00Z,3000,0,0,0\n", encoding="utf-8-sig")
            meter.write_text("date,meter_kwh\n2026-01-15,72\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output:
                main([str(data), "--meter", str(meter), "--interval-s", "86400", "--json"])
            result = json.loads(output.getvalue())
            self.assertEqual(result["comparison"]["mae_kwh"], 0)
            self.assertEqual(result["runs"][0]["duration_s"], 86400)

    def test_daily_meter_example_excludes_partial_day(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        meter = examples / "daily_meter.csv"
        with redirect_stdout(io.StringIO()) as output:
            main([str(examples / "hourly.csv"), "--interval-s", "3600",
                  "--meter", str(meter), "--json"])
        report = json.loads(output.getvalue())

        full, partial = report["days"]
        self.assertEqual((full["observed_s"], partial["observed_s"]), (86400, 3600))
        self.assertAlmostEqual(full["energy_kwh"], 4.0)
        # A meter date with no readings would also count as excluded.
        with meter.open(encoding="utf-8", newline="") as source:
            self.assertEqual(meter_from_csv(source), {full["date"]: 4.2, partial["date"]: 8.0})

        comparison = report["comparison"]
        self.assertEqual(comparison["matched_days"], 1)
        self.assertEqual(comparison["excluded_meter_days"], 1)
        self.assertAlmostEqual(comparison["mae_kwh"], 0.2)

    def test_command_line_requires_explicit_local_time_zone(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            main(["dummy.csv", "--local-time"])
        self.assertEqual(exc.exception.code, 2)

    def test_command_line_runs_flag(self):
        sample = Path(__file__).resolve().parents[1] / "examples" / "hybrid.csv"
        args = [str(sample), "--timezone", "Europe/Helsinki"]
        with redirect_stdout(io.StringIO()) as summary:
            main(args)
        with redirect_stdout(io.StringIO()) as detailed:
            main(args + ["--runs"])
        self.assertNotIn("Start", summary.getvalue())
        self.assertTrue(detailed.getvalue().startswith(summary.getvalue()))
        table = detailed.getvalue()[len(summary.getvalue()):].strip().splitlines()
        self.assertEqual([line.split() for line in table], [
            ["Start", "End", "Running", "min", "Estimated", "kWh"],
            ["2026-01-15T23:55:00+02:00", "2026-01-16T00:05:00+02:00", "10.0", "1.000"],
            ["2026-01-16T00:20:00+02:00", "2026-01-16T00:25:00+02:00", "5.0", "0.300"],
        ])

        with redirect_stdout(io.StringIO()) as plain_json:
            main(args + ["--json"])
        with redirect_stdout(io.StringIO()) as both:
            main(args + ["--runs", "--json"])
        self.assertEqual(json.loads(both.getvalue()), json.loads(plain_json.getvalue()))
        self.assertEqual(len(json.loads(both.getvalue())["runs"]), 2)

    def test_runs_flag_with_no_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "quiet.csv"
            data.write_text(self.header + "2026-01-15T12:00:00Z,500,0,0,0\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as output:
                main([str(data), "--runs"])
            self.assertIn("0 estimated runs", output.getvalue())
            self.assertNotIn("Start", output.getvalue())



    def test_bad_power_values_name_line_and_column(self):
        for header, row, columns, expected in (
            (self.header, "2026-01-15T00:00Z,DEMO_RAW_CELL,0,0,0\n", None, "Line 2: load_w: not a number"),
            (self.header, "2026-01-15T00:00Z,6000,NaN,0,0\n", None, "Line 2: solar_w: not a finite number"),
            (self.header, "2026-01-15T00:00Z,6000,0,-inf,0\n", None, "Line 2: battery_w: not a finite number"),
            ("Time,Demand,PV,Storage,Utility\n", "2026-01-15 02:00,DEMO_RAW_CELL,3000,0,0\n",
             ("Time", "Demand", "PV", "Storage", "Utility"), "Line 2: Demand: not a number"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as caught:
                    list(samples_from_csv(io.StringIO(header + row), ZoneInfo("UTC"),
                                          local_time=columns is not None, columns=columns or FIELDS))
                message = str(caught.exception)
                self.assertRegex(message, expected.replace("(", r"\(").replace(")", r"\)"))
                self.assertNotIn("DEMO_RAW_CELL", message)
                self.assertNotIn("3000", message)

    def test_blank_power_cells_stay_unknown(self):
        source = io.StringIO(self.header + "2026-01-15T00:00Z,,6000,,0\n")
        row, = samples_from_csv(source, ZoneInfo("UTC"))
        self.assertIsNone(row.load_w)
        self.assertIsNone(row.battery_w)
        self.assertEqual((row.solar_w, row.grid_w), (6000, 0))

    def test_bad_meter_values_name_line_and_column(self):
        for row, expected in (
            ("2026-01-15,DEMO_METER_X\n", "Line 2: meter_kwh: not a number"),
            ("2026-01-15,NaN\n", "Line 2: meter_kwh: not a finite number"),
            ("2026-01-15,inf\n", "Line 2: meter_kwh: not a finite number"),
            ("2026-01-15,\n", "Line 2: meter_kwh is empty"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(ValueError) as caught:
                    meter_from_csv(io.StringIO("date,meter_kwh\n" + row))
                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertNotIn("DEMO_METER_X", message)

    def test_command_line_hides_bad_cells_from_stderr(self):
        with tempfile.TemporaryDirectory() as directory:
            data, meter = Path(directory) / "input.csv", Path(directory) / "meter.csv"
            data.write_text(self.header + "2026-01-15T00:00Z,DEMO_RAW_CELL,0,0,0\n", encoding="utf-8")
            meter.write_text("date,meter_kwh\n2026-01-15,DEMO_METER_X\n", encoding="utf-8")
            for args, expected in (
                ([str(data)], "Line 2: load_w: not a number"),
                ([str(data), "--meter", str(meter)], "Line 2: load_w: not a number"),
            ):
                with self.subTest(args=args), redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(SystemExit) as exc:
                    main(args)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(expected, err.getvalue())
                self.assertNotIn("DEMO_RAW_CELL", err.getvalue())
                self.assertNotIn("DEMO_METER_X", err.getvalue())
            data.write_text(self.header + "2026-01-15T00:00Z,6000,0,0,0\n", encoding="utf-8")
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main([str(data), "--meter", str(meter)])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("Line 2: meter_kwh: not a number", err.getvalue())
            self.assertNotIn("DEMO_METER_X", err.getvalue())

if __name__ == "__main__":
    unittest.main()
