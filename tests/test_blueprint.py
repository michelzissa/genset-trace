"""Render the actual YAML templates against synthetic sensor states."""
from datetime import datetime, timezone
import math
from pathlib import Path
import unittest

from genset_trace import Sample, analyze

try:
    import yaml
    from jinja2 import Environment, StrictUndefined
except ImportError as exc:
    raise unittest.SkipTest("Blueprint checks require Jinja2 and PyYAML") from exc

ROOT = Path(__file__).resolve().parents[1] / "home-assistant"
START = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
ROUNDING_W = 0.01  # the template state is rounded to two decimals

# Load, solar, battery and grid in W (discharge and import positive), cutoff,
# factor and the power worked out by hand. One hour at P W is P / 1000 kWh.
SHARED_CASES = [
    ("battery charging", (5000, 1000, -2000, 0), 2000, 1.0, 6000),  # 5000 - 1000 + 2000
    ("grid export", (4000, 500, 0, -2500), 2000, 1.0, 6000),  # 4000 - 500 + 2500
    ("residual equal to threshold", (3000, 1000, 0, 0), 2000, 1.0, 0),  # not above 2000
    ("custom factor", (7000, 1000, 0, 0), 2000, 1.1, 6600),  # 6000 x 1.1
    ("blank source", (3000, 0, 0, ""), 2000, 1.0, None),
    ("unavailable source", (3000, 0, 0, "unavailable"), 2000, 1.0, None),
]


class InputLoader(yaml.SafeLoader):
    """Resolve blueprint input tags to the corresponding input names."""


InputLoader.add_constructor("!input", lambda loader, node: loader.construct_scalar(node))


def is_number(value):
    try:
        return math.isfinite(float(value))
    except (ValueError, TypeError):
        return False


class BlueprintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = yaml.load((ROOT / "generator_power.yaml").read_text(), Loader=InputLoader)
        sample = yaml.safe_load((ROOT / "example.yaml").read_text())
        use = sample["template"][0]["use_blueprint"]
        cls.settings = use["input"]
        cls.variables = data["variables"]
        cls.declared = data["blueprint"]["input"]
        env = Environment(undefined=StrictUndefined)
        cls.available = env.from_string(data["sensor"]["availability"])
        cls.power = env.from_string(data["sensor"]["state"])

    def compute(self, values, units=("W", "W", "W", "W"), **overrides):
        settings = {**self.settings, **overrides}
        context = {k: settings[v] for k, v in self.variables.items()}
        ids = [settings[key + "_sensor"] for key in ("load", "solar", "battery", "grid")]
        context.update(states=lambda entity: str(values[ids.index(entity)]),
                       state_attr=lambda entity, attr: units[ids.index(entity)],
                       is_number=is_number)
        if self.available.render(**context).strip() == "True":
            return float(self.power.render(**context).strip())
        return None

    def test_example_inputs_match_blueprint(self):
        self.assertEqual(set(self.settings), set(self.declared))
        self.assertEqual(set(self.variables.values()), set(self.declared))
        for key, spec in self.declared.items():
            if "default" in spec:
                self.assertEqual(self.settings[key], spec["default"])

    def test_mixed_units_and_reversed_signs(self):
        self.assertEqual(self.compute([4, 1000, 3, 0], ("kW", "W", "kW", "W"),
                                      charging_positive=True), 6000)
        self.assertEqual(self.compute([4000, 1000, 0, 500], export_positive=True), 3500)
        self.assertEqual(self.compute([4000, 1000, 0, -500]), 3500)

    def test_threshold_and_calibration(self):
        self.assertEqual(self.compute([3000, 1000, 0, 0]), 0)
        self.assertEqual(self.compute([3000, 1000, 0, 0], cutoff_w=1000, correction=1.1), 2200)

    def test_unavailable_instead_of_misleading_power(self):
        for v in ("unknown", "unavailable", "nan", "inf", ""):
            self.assertIsNone(self.compute([3000, 0, 0, v]))
        self.assertIsNone(self.compute([3000, 0, 0, 0], ("W", "kWh", "W", "W")))
        self.assertIsNone(self.compute([3000, 0, 0, 0], grid_sensor=self.settings["load_sensor"]))

    def test_template_and_estimator_agree(self):
        for name, values, cutoff, factor, expected_w in SHARED_CASES:
            with self.subTest(name):
                template_w = self.compute(values, cutoff_w=cutoff, correction=factor)
                powers = [None if isinstance(v, str) else v for v in values]
                day, = analyze([Sample(START, *powers)], threshold_w=cutoff,
                               factor=factor, interval_s=3600).days
                if expected_w is None:
                    self.assertIsNone(template_w)
                    self.assertEqual(day.unknown_s, 3600)
                    self.assertEqual(day.energy_kwh, 0)
                    continue
                self.assertEqual(day.unknown_s, 0)
                self.assertAlmostEqual(template_w, expected_w, delta=ROUNDING_W)
                self.assertAlmostEqual(day.energy_kwh * 1000, expected_w, delta=ROUNDING_W)
                self.assertAlmostEqual(day.energy_kwh * 1000, template_w, delta=ROUNDING_W)
