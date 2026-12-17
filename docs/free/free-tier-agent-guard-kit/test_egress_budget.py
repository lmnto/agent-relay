#!/usr/bin/env python3
"""Unit tests for egress_budget.py (stdlib unittest only).

Run from the kit/ directory or the product root:
    python3 -m unittest kit.test_egress_budget -v
    python3 -m unittest discover -s kit -v
    python3 kit/test_egress_budget.py
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import egress_budget  # noqa: E402


class TestEstimate(unittest.TestCase):
    def test_zero_usage_is_ok_and_free(self):
        r = egress_budget.estimate()
        self.assertEqual(r["cost_usd"]["known_total"], 0.0)
        self.assertEqual(r["percent_of_1gib"], 0.0)
        self.assertEqual(r["percent_of_800mb_safety"], 0.0)
        self.assertEqual(r["action"], "ok")
        self.assertFalse(r["subcent_risk"])
        self.assertEqual(r["unknown_destinations"], [])

    def test_within_free_tier_percentages(self):
        # 0.4 GiB pooled = 40% of 1 GiB, 50% of the 800 MB safety mark.
        r = egress_budget.estimate(apac=0.4)
        self.assertEqual(r["percent_of_1gib"], 40.0)
        self.assertEqual(r["percent_of_800mb_safety"], 50.0)
        self.assertEqual(r["cost_usd"]["known_total"], 0.0)
        self.assertEqual(r["free_remaining_gib"], 0.6)
        self.assertEqual(r["action"], "ok")

    def test_free_tier_is_pooled_not_per_region(self):
        # 0.6 + 0.6 pooled = 1.2 GiB: only 0.2 GiB billable,
        # not 1 GiB free in each region separately.
        r = egress_budget.estimate(apac=0.6, americas=0.6)
        self.assertAlmostEqual(r["billable_pooled_gib"], 0.2)
        self.assertAlmostEqual(r["cost_usd"]["pooled_billable"], 0.024)
        self.assertAlmostEqual(r["free_remaining_gib"], 0.0)

    def test_over_free_tier_at_pooled_rate(self):
        # 1.5 GiB pooled -> 0.5 GiB over x $0.12 = $0.06.
        r = egress_budget.estimate(apac=1.5)
        self.assertAlmostEqual(r["cost_usd"]["known_total"], 0.06)
        self.assertEqual(r["percent_of_1gib"], 150.0)
        self.assertEqual(r["action"], "stop")

    def test_threshold_boundaries(self):
        cases = [
            (0.69, "ok"),
            (0.70, "warn"),
            (0.89, "warn"),
            (0.90, "bulk-block"),
            (0.94, "bulk-block"),
            (0.95, "fail-closed"),
            (0.99, "fail-closed"),
            (1.00, "stop"),
        ]
        for gib, expected in cases:
            with self.subTest(gib=gib, expected=expected):
                self.assertEqual(
                    egress_budget.action_for_percent(gib * 100), expected
                )
                r = egress_budget.estimate(emea=gib)
                self.assertEqual(r["action"], expected)

    def test_australia_and_china_rates_no_free_allowance(self):
        # 2 GiB AU x $0.19 = $0.38; 1 GiB CN x $0.23 = $0.23; total $0.61.
        r = egress_budget.estimate(australia=2.0, china=1.0)
        self.assertAlmostEqual(r["cost_usd"]["australia"], 0.38)
        self.assertAlmostEqual(r["cost_usd"]["china"], 0.23)
        self.assertAlmostEqual(r["cost_usd"]["known_total"], 0.61)
        # Paid-rate traffic floors the action at warn even at 0% pooled.
        self.assertEqual(r["percent_of_1gib"], 0.0)
        self.assertEqual(r["action"], "warn")

    def test_google_carrier_unknown_flagged_subcent_risk(self):
        r = egress_budget.estimate(google=0.05, carrier=0.02)
        self.assertTrue(r["subcent_risk"])
        self.assertEqual(r["unknown_destinations"], ["google", "carrier"])
        self.assertAlmostEqual(r["unknown_gib"], 0.07)
        self.assertIsNone(r["cost_usd"]["google"])
        self.assertIsNone(r["cost_usd"]["carrier"])
        self.assertIsNone(r["rates_usd_per_gib"]["google"])
        self.assertEqual(r["cost_usd"]["known_total"], 0.0)
        self.assertEqual(r["action"], "warn")  # floor for unknown traffic
        self.assertTrue(any("UNKNOWN" in n for n in r["notes"]))

    def test_negative_input_rejected(self):
        with self.assertRaises(ValueError):
            egress_budget.estimate(apac=-0.1)
        with self.assertRaises(ValueError):
            egress_budget.estimate(china=-1)


class TestCli(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(HERE / "egress_budget.py"), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_cli_outputs_json(self):
        proc = self._run("--apac", "0.45", "--americas", "0.25",
                         "--emea", "0.20", "--australia", "0.10",
                         "--google", "0.05")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["percent_of_1gib"], 90.0)
        self.assertEqual(data["percent_of_800mb_safety"], 112.5)
        self.assertAlmostEqual(data["cost_usd"]["known_total"], 0.019)
        self.assertTrue(data["subcent_risk"])
        self.assertEqual(data["action"], "bulk-block")

    def test_cli_negative_exits_nonzero(self):
        proc = self._run("--apac", "-1")
        self.assertNotEqual(proc.returncode, 0)

    def test_cli_defaults_zero(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["action"], "ok")
        self.assertEqual(data["cost_usd"]["known_total"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
