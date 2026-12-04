from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo


JERUSALEM = ZoneInfo("Asia/Jerusalem")


def _minutes(value):
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def _parse_time(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError):
        return None


def _cost(energy, start, end, rate, clock_start, clock_end, discount):
    if energy <= 0:
        return 0.0
    if end is None:
        return energy * rate
    # Match the Monthly page's minute rounding, sampling and Jerusalem DST.
    duration = max(1, int((end - start).total_seconds() / 60 + 0.5))
    step = max(1, duration // 100)
    clock_minutes = 0
    for offset in range(0, duration, step):
        local = (start + timedelta(minutes=offset)).astimezone(JERUSALEM)
        minute = local.hour * 60 + local.minute
        if clock_start <= clock_end:
            discounted = clock_start <= minute < clock_end
        else:
            discounted = minute >= clock_start or minute < clock_end
        if discounted:
            clock_minutes += step
    clock_minutes = min(clock_minutes, duration)
    return (energy * (clock_minutes / duration) * rate * discount
            + energy * ((duration - clock_minutes) / duration) * rate)


def _bucket():
    return {"sessions": 0, "kwh": 0.0, "cost": 0.0, "charged": 0.0, "profit": 0.0}


def _add(bucket, energy, cost, charged):
    bucket["sessions"] += 1
    bucket["kwh"] += energy
    bucket["cost"] += cost
    bucket["charged"] += charged
    bucket["profit"] += charged - cost


def _month_number(month):
    return month.year * 12 + month.month


def monthly_report(sessions, settings, through: date | None = None):
    """Return details for three Jerusalem calendar months, plus the overview on the first page."""
    now = datetime.now(timezone.utc)
    current = now.astimezone(JERUSALEM).date().replace(day=1)
    last_month = _month_number(through or current)
    rate = settings.get("price_per_kwh", 0.64)
    clock_start = _minutes(settings.get("clock_start") or "23:00")
    clock_end = _minutes(settings.get("clock_end") or "07:00")
    discount = 1 - settings.get("clock_discount_percent", 20) / 100
    months = {}
    people = {}
    older = None
    missing_count = 0
    missing_id = None

    for sid, started, ended, energy, user, price in sessions:
        name = user.strip().lower()
        has_price = price is not None and price != ""
        # Match the pricing reminder on the Sessions page.
        if through is None and not has_price and name not in ("", "lidor", "unknown", "unknown (offline)"):
            missing_count += 1
            missing_id = sid
        start = _parse_time(started)
        if start is None:
            continue
        month = start.astimezone(JERUSALEM).date().replace(day=1)
        age = last_month - _month_number(month)
        on_page = 0 <= age < 3
        if age >= 3 and (older is None or month > older):
            older = month
        if through is not None and not on_page:
            continue

        cost = _cost(energy, start, _parse_time(ended) if ended else now,
                     rate, clock_start, clock_end, discount)
        try:
            charged = float(price) if has_price else 0.0
        except (TypeError, ValueError):
            charged = 0.0
        if month not in months:
            months[month] = {"key": month.isoformat()[:7], "lidor": _bucket(), "neighbours": _bucket()}
        side = "lidor" if name == "lidor" else "neighbours"
        _add(months[month][side], energy, cost, charged)
        if on_page:
            users = people.setdefault(month, {})
            if side == "neighbours":
                if user not in users:
                    users[user] = {"user": user, **_bucket()}
                _add(users[user], energy, cost, charged)

    result = {
        "months": [{**months[m], "byUser": sorted(people[m].values(), key=lambda u: -u["profit"])}
                   for m in sorted(people, reverse=True)],
        "older": older,
    }
    if through is None:
        result["current"] = current.isoformat()[:7]
        result["totals"] = {
            side: {field: sum(m[side][field] for m in months.values()) for field in ("cost", "charged", "profit")}
            for side in ("lidor", "neighbours")
        }
        result["chart"] = [
            {"key": m["key"], "lidor_cost": m["lidor"]["cost"],
             "neighbour_cost": m["neighbours"]["cost"], "neighbour_profit": m["neighbours"]["profit"]}
            for m in sorted(months.values(), key=lambda m: m["key"])[-12:]
        ]
        result["missing"] = {"count": missing_count, "id": missing_id if missing_count == 1 else None}
        result["user_colors"] = settings.get("user_colors", {})
    return result
