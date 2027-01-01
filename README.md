# Genset Trace

**Estimate when a backup generator ran and how much energy it supplied.** Genset Trace reads a CSV of load, solar, battery and grid power. It produces a daily summary and a list of estimated runs, including runs that cross midnight.

A typical use case is a hybrid inverter with no separate generator channel. If you have a reference meter, you can compare the estimates with its daily totals. For live readings, try the [Home Assistant blueprint](home-assistant/README.md).

The tool runs locally. It needs Python 3.10 or newer and access to an IANA time zone database. Install the Python package `tzdata` if your system lacks one. No inverter login or cloud service is involved.

## Make your first contribution

[Browse beginner issues](https://github.com/michelzissa/genset-trace/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22) · [See all requests for help](https://github.com/michelzissa/genset-trace/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22) · [Set up and test a change](CONTRIBUTING.md)

You can work on the Python tool with the included sample data. You won’t need an inverter or an energy account. Pick an open issue, check that nobody is working on it and describe your approach in a comment. If you use Home Assistant, the project also needs feedback on how the blueprint behaves with real sensor update delays. Share only synthetic examples.

## Try the example

From this directory, run

```sh
python3 -m genset_trace examples/hybrid.csv --timezone Europe/Helsinki
python3 -m genset_trace examples/hybrid.csv --timezone Europe/Helsinki --json
python3 -m genset_trace examples/hybrid.csv --timezone Europe/Helsinki --runs
```

The synthetic example contains two runs. The first lasts ten minutes at 6 kW and supplies 1 kWh, split equally across midnight. The second supplies 0.3 kWh. An absent timestamp and a blank battery field together account for ten minutes of unknown operation.

For the installed command, use `python3 -m pip install .` and replace `python3 -m genset_trace` with `genset-trace`.

## Bring your own readings

Use UTF-8 CSV with one row per interval. Every power channel is in watts.

```csv
timestamp,load_w,solar_w,battery_w,grid_w
2026-01-15T12:00:00+02:00,4000,1000,-3000,0
2026-01-15T12:05:00+02:00,3000,2000,1000,0
```

| Field | Meaning |
| --- | --- |
| `timestamp` | ISO 8601 start of the interval, including a UTC offset or Z |
| `load_w` | Demand on the monitored system |
| `solar_w` | Solar power delivered to the system |
| `battery_w` | Positive for discharge, negative for charging |
| `grid_w` | Positive for import, negative for export |

Align channels to the same measurement boundary and sample time. Rows must be strictly chronological. Leave unknown values blank. An extra generator column, if present, is ignored.

If your columns have other names, list the five names in time, load, solar, battery and grid order. The CSV itself can be in any order. For local timestamps without offsets, set both `--local-time` and `--timezone`. Ambiguous or skipped clock times require explicit offsets.

```sh
python3 -m genset_trace readings.csv --columns Time Demand PV Storage Utility --local-time --timezone Europe/Helsinki
```

## How the estimate works

For each complete interval, calculate

```text
unexplained watts = load − solar − battery − grid
```

If the difference exceeds `--threshold-w` (default 2000), the tool assigns it to the generator and multiplies it by `--factor` (default 1.0). It then sums watts × elapsed seconds / 3,600,000 to get kWh. In the first row above, the battery is charging, so the estimated generator output is 6 kW.

- Use `--interval-s` to match the sampling period. Each reading is held until the next reading or the nominal interval ends, whichever comes first. The last reading gets one nominal interval. The default is 300 seconds.
- Missing channels or longer gaps break a run and count as unknown. Coverage is reported only within the input span. The first and last dates may be partial.
- Time is measured in UTC. Reporting uses `--timezone` (default UTC). A continuous run spanning local midnight stays one run while its energy is split between days.
- A residual can come from an unmeasured source, sensor timing, conversion losses or incorrect signs. Short or low-load runs can be missed. Treat the results as estimates. A generator running without a load cannot be identified this way.

## Check against a meter

The short `hybrid.csv` example has no complete days. To try a comparison, use the synthetic [hourly readings](examples/hourly.csv) and [daily meter totals](examples/daily_meter.csv). Run this command from the project root.

```sh
python3 -m genset_trace examples/hourly.csv --interval-s 3600 --meter examples/daily_meter.csv --json
```

`--interval-s 3600` gives each reading one hour of coverage. The dates use UTC by default.

- **2026-01-15** has all 24 readings. The first row shows a 4,000 W load with no grid, solar or battery contribution. The grid covers the load for the next 23 hours. Estimated generator energy is 4 kW × 1 hour = 4 kWh, compared with 4.2 kWh on the meter.
- **2026-01-16** has a meter total of 8 kWh, but the readings cover only midnight to 01:00. The tool excludes this date because the other 23 hours are missing.

In the JSON `comparison` object, expect `matched_days` = 1 and `excluded_meter_days` = 1. Only 15 January contributes to the mean absolute error, so `mae_kwh` is approximately 0.2 kWh (4.2 − 4.0). `excluded_meter_day_details` lists each excluded date once with its `reason`, checked in this order:

1. `outside_report`: the date is not present in the report.
2. `partial_coverage`: the report span does not cover the full local calendar day (observed plus unknown seconds do not match the day length).
3. `missing_readings`: the report spans the full local calendar day, but one or more intervals are unknown (missing channel or gap exceeding `--interval-s`).

For your own meter CSV, supply one independent total per local calendar day in this format.

```csv
date,meter_kwh
2026-01-15,4.2
2026-01-16,8.0
```

```sh
python3 -m genset_trace readings.csv --timezone Europe/Helsinki --meter daily.csv --json
python3 -m examples.compare_day
```

Only dates with full coverage and a meter value are compared. The JSON includes mean absolute error, error on days with metered generation, counts of days when only one source detected generation, and the sum of absolute errors divided by total metered kWh. The ratio is null when metered energy is zero. Calibrate on one period and check on another before relying on a correction factor.

## Python API

```python
from datetime import datetime
from genset_trace import Sample, analyze

report = analyze([
    Sample(datetime.fromisoformat("2026-01-15T12:00:00+02:00"),
           load_w=4000, solar_w=1000, battery_w=-3000, grid_w=0)
], timezone="Europe/Helsinki")
print(report.days[0].energy_kwh)  # 0.5
```

## Development

See [the contribution guide](CONTRIBUTING.md) for the full test setup. Run `python3 -m unittest discover -s tests -v`. Contributions with synthetic examples for new file formats, missing data or clock transitions are welcome. Please keep real device identifiers, credentials and household exports out of reports and pull requests.

The first release was developed with AI assistance. The Python tests use synthetic examples and the blueprint has been tested in a simulated environment.

Licensed under the MIT License.
