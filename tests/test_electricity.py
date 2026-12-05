from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from electricity import ElectricityTariff, parse_time, validated_rates
from monthly import monthly_report


class ElectricityRateTests(TestCase):
    def setUp(self):
        # The January price is a test fixture for a future rate.
        self.january = {"from": "2027-01-01", "price_per_kwh": 0.71}
        self.settings = {
            "price_per_kwh": 0.64,
            "electricity_rates": validated_rates([self.january, {"from": "2026-07-01", "price_per_kwh": 0.6352}]),
            "clock_discount_percent": 0,
        }

    def test_local_cutovers_in_summer_and_winter(self):
        tariff = ElectricityTariff(self.settings)
        cases = [
            ("2026-06-30T20:00:00Z", "2026-06-30T21:00:00Z", 64),
            ("2026-06-30T21:00:00Z", "2026-06-30T22:00:00Z", 63.52),
            ("2026-12-31T21:00:00Z", "2026-12-31T22:00:00Z", 63.52),
            ("2026-12-31T22:00:00Z", "2026-12-31T23:00:00Z", 71),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start):
                self.assertAlmostEqual(tariff.cost(100, parse_time(start), parse_time(end)), expected)

    def test_midnight_split_by_elapsed_seconds(self):
        tariff = ElectricityTariff(self.settings)
        cost = tariff.cost(10, parse_time("2026-06-30T20:59:50Z"), parse_time("2026-06-30T21:00:30Z"))
        self.assertAlmostEqual(cost, 2.5 * 0.64 + 7.5 * 0.6352)

    def test_ongoing_session_crossing_midnight_uses_both_rates(self):
        rows = [("live", "2026-06-30T20:00:00Z", None, 20, "Lidor", None)]
        with patch("monthly.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 6, 30, 22, tzinfo=timezone.utc)
            report = monthly_report(rows, self.settings)
        self.assertAlmostEqual(report["totals"]["lidor"]["cost"], 10 * 0.64 + 10 * 0.6352)

    def test_discount_applies_inside_each_rate_period(self):
        self.settings.update(clock_start="00:00", clock_end="07:00", clock_discount_percent=20)
        tariff = ElectricityTariff(self.settings)
        cost = tariff.cost(30, parse_time("2026-06-30T20:00:00Z"), parse_time("2026-06-30T23:00:00Z"))
        self.assertAlmostEqual(cost, 10 * 0.64 + 20 * 0.6352 * 0.8)

    def test_historical_profit_follows_cost_and_preserves_charge(self):
        rows = [("session", "2026-07-02T10:00:00Z", "2026-07-02T11:00:00Z", 100, "Bar", 85)]
        old = monthly_report(rows, {"price_per_kwh": 0.64})["totals"]["neighbours"]
        new = monthly_report(rows, self.settings)["totals"]["neighbours"]
        self.assertEqual(old["charged"], new["charged"])
        self.assertAlmostEqual(new["profit"] - old["profit"], 0.48)
        self.assertAlmostEqual(old["cost"] - new["cost"], 0.48)

    def test_validation_rejects_ambiguous_or_invalid_rates_and_accepts_zero(self):
        for rows in (
            [self.january, self.january], [{"from": "2026-02-30", "price_per_kwh": 1}],
            [{"from": "2026-07-01", "price_per_kwh": -1}],
            [{"from": "2026-07-01", "price_per_kwh": "NaN"}], [None],
        ):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                validated_rates(rows)
        self.assertEqual(validated_rates([{**self.january, "price_per_kwh": 0}])[0]["price_per_kwh"], 0)
