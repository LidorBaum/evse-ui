from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from monthly import monthly_report


class MonthlyReportTests(TestCase):
    def test_three_calendar_months_and_full_history_overview(self):
        rows = [
            ("jan", "2025-12-31T22:30:00Z", None, 1, "Bar", 0),
            ("nov", "2025-11-01T12:00:00Z", "2025-11-01T13:00:00Z", 2, "Lidor", None),
            ("old", "2024-02-10T12:00:00Z", "2024-02-10T13:00:00Z", 3, "Bar", None),
            ("offline", "2024-01-10T12:00:00Z", "2024-01-10T13:00:00Z", 4, "Unknown (offline)", None),
        ]
        settings = {"price_per_kwh": 1, "clock_discount_percent": 0}
        with patch("monthly.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2025, 12, 31, 23, tzinfo=timezone.utc)
            first = monthly_report(rows, settings)
        self.assertEqual(first["current"], "2026-01")
        self.assertEqual([m["key"] for m in first["months"]], ["2026-01", "2025-11"])
        self.assertEqual(first["older"], date(2024, 2, 1))
        self.assertEqual(first["totals"]["neighbours"]["cost"], 8)
        self.assertEqual(first["missing"], {"count": 1, "id": "old"})
        self.assertEqual([m["key"] for m in first["chart"]], ["2024-01", "2024-02", "2025-11", "2026-01"])

        older = monthly_report(rows, settings, first["older"])
        self.assertEqual([m["key"] for m in older["months"]], ["2024-02", "2024-01"])
        self.assertIsNone(older["older"])
        self.assertNotIn("chart", older)

    def test_jerusalem_summer_offset_and_partial_discount_window(self):
        rows = [("summer", "2025-07-10T19:30:00Z", "2025-07-10T20:30:00Z", 10, "Bar", 12)]
        settings = {"clock_start": "23:00", "clock_end": "07:00", "clock_discount_percent": 20, "price_per_kwh": 1}
        result = monthly_report(rows, settings, date(2025, 7, 1))
        bar, = result["months"][0]["byUser"]
        self.assertEqual((bar["cost"], bar["charged"], bar["profit"]), (9, 12, 3))
