"""Electricity cost estimates in Jerusalem local time."""

from datetime import date, datetime, time, timedelta, timezone
from math import isfinite
from zoneinfo import ZoneInfo


JERUSALEM = ZoneInfo("Asia/Jerusalem")


def valid_price(value):
    try:
        price = float(value)
    except (ValueError, TypeError, OverflowError):
        price = -1
    if isinstance(value, bool) or not isfinite(price) or price < 0:
        raise ValueError("Enter a non-negative price per kWh.")
    return price


def validated_rates(rows):
    if not isinstance(rows, list):
        raise ValueError("Enter a list of dated electricity rates.")
    by_date = {}
    for row in rows:
        start = row.get("from") if isinstance(row, dict) else None
        try:
            canonical = date.fromisoformat(start).isoformat()
        except (ValueError, TypeError):
            canonical = None
        if not canonical or canonical != start:
            raise ValueError("Each electricity rate needs a start date in YYYY-MM-DD format.")
        if start in by_date:
            raise ValueError(f"Two electricity rates start on {start}. Use one rate per date.")
        by_date[start] = valid_price(row.get("price_per_kwh"))
    return [{"from": start, "price_per_kwh": by_date[start]} for start in sorted(by_date)]


def parse_time(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError):
        return None


def _minutes(value):
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


class ElectricityTariff:
    def __init__(self, settings):
        self.base = valid_price(settings.get("price_per_kwh", 0.64))
        self.changes = []
        for row in settings.get("electricity_rates", []):
            midnight = datetime.combine(date.fromisoformat(row["from"]), time.min, JERUSALEM)
            self.changes.append((midnight, row["price_per_kwh"]))
        self.clock_start = _minutes(settings.get("clock_start") or "23:00")
        self.clock_end = _minutes(settings.get("clock_end") or "07:00")
        self.discount = settings.get("clock_discount_percent", 20) / 100

    def _discounted_cost(self, energy, start, end, price):
        # Preserve the monthly report's clock-window sampling within each tariff period.
        if not self.discount or not price:
            return energy * price
        duration = max(1, int((end - start).total_seconds() / 60 + 0.5))
        step = max(1, duration // 100)
        clock_minutes = 0
        for offset in range(0, duration, step):
            local = (start + timedelta(minutes=offset)).astimezone(JERUSALEM)
            minute = local.hour * 60 + local.minute
            if self.clock_start <= self.clock_end:
                discounted = self.clock_start <= minute < self.clock_end
            else:
                discounted = minute >= self.clock_start or minute < self.clock_end
            if discounted:
                clock_minutes += step
        fraction = min(clock_minutes, duration) / duration
        return energy * price * (1 - fraction * self.discount)

    def cost(self, energy, start, end):
        """Allocate session kWh across rate changes in proportion to elapsed time (UTC)."""
        if energy <= 0:
            return 0.0
        price = self.base
        if start is None:
            return energy * price
        cursor = start
        total = 0.0
        for boundary, next_price in self.changes:
            if boundary <= start:
                price = next_price
                continue
            if end is None or boundary >= end:
                break
            boundary = boundary.astimezone(timezone.utc)
            portion = (boundary - cursor) / (end - start)
            total += self._discounted_cost(energy * portion, cursor, boundary, price)
            cursor = boundary
            price = next_price
        if end is None:
            return energy * price
        if end <= start:
            return self._discounted_cost(energy, start, start, price)
        portion = (end - cursor) / (end - start)
        return total + self._discounted_cost(energy * portion, cursor, end, price)
