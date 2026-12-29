"""5-field cron parser and DST-safe next-fire evaluator for routines."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo


def _parse_cron_field(
    field_str: str,
    min_val: int,
    max_val: int,
    field_name: str,
    is_dow: bool = False,
) -> set[int]:
    field_str = field_str.strip()
    if not field_str:
        raise ValueError(f"empty cron field for {field_name}")

    parts = field_str.split(",")
    result: set[int] = set()
    limit_max = 7 if is_dow else max_val

    for p in parts:
        p = p.strip()
        if not p:
            raise ValueError(f"invalid empty item in {field_name}: '{field_str}'")

        if "/" in p:
            subparts = p.split("/", 1)
            item, step_s = subparts[0].strip(), subparts[1].strip()
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValueError(f"invalid step in {field_name}: '{step_s}'")
            step = int(step_s)
            if item == "*":
                start, end = min_val, max_val
            elif "-" in item:
                range_parts = item.split("-", 1)
                s_s, e_s = range_parts[0].strip(), range_parts[1].strip()
                if not (s_s.isdigit() and e_s.isdigit()):
                    raise ValueError(f"invalid range in {field_name}: '{item}'")
                start, end = int(s_s), int(e_s)
            elif item.isdigit():
                start, end = int(item), max_val
            else:
                raise ValueError(f"invalid expression before step in {field_name}: '{item}'")
        elif p == "*":
            start, end, step = min_val, max_val, 1
        elif "-" in p:
            range_parts = p.split("-", 1)
            s_s, e_s = range_parts[0].strip(), range_parts[1].strip()
            if not (s_s.isdigit() and e_s.isdigit()):
                raise ValueError(f"invalid range in {field_name}: '{p}'")
            start, end, step = int(s_s), int(e_s), 1
        elif p.isdigit():
            start, end, step = int(p), int(p), 1
        else:
            raise ValueError(f"invalid element in {field_name}: '{p}'")

        if start > end:
            raise ValueError(f"range start > end in {field_name}: '{start}-{end}'")
        if start < min_val or start > limit_max or end < min_val or end > limit_max:
            raise ValueError(f"value out of range ({min_val}-{limit_max}) in {field_name}: '{p}'")

        for v in range(start, end + 1, step):
            result.add(0 if (is_dow and v == 7) else v)

    return result


def parse_cron(
    cron_expr: str,
) -> tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]:
    """Parse a 5-field cron expression.

    Returns (minutes, hours, dom, months, dow, dom_restricted, dow_restricted).
    Raises ValueError with descriptive message on any invalid token.
    """
    tokens = cron_expr.strip().split()
    if len(tokens) != 5:
        raise ValueError(
            f"cron expression must have exactly 5 fields (minute hour day-of-month month day-of-week), got {len(tokens)}"
        )
    m_s, h_s, dom_s, mon_s, dow_s = tokens
    minutes = _parse_cron_field(m_s, 0, 59, "minute")
    hours = _parse_cron_field(h_s, 0, 23, "hour")
    dom = _parse_cron_field(dom_s, 1, 31, "day-of-month")
    months = _parse_cron_field(mon_s, 1, 12, "month")
    dow = _parse_cron_field(dow_s, 0, 6, "day-of-week", is_dow=True)

    dom_restricted = (dom_s != "*")
    dow_restricted = (dow_s != "*")
    return minutes, hours, dom, months, dow, dom_restricted, dow_restricted


def validate_cron(cron_expr: str) -> None:
    """Validate a 5-field cron expression, raising ValueError on failure."""
    parse_cron(cron_expr)


def _next_day_start_utc(local: datetime, curr_utc: datetime, tz: ZoneInfo) -> datetime:
    """UTC instant of the earliest existing minute of local's next calendar day."""
    next_date = local.date() + timedelta(days=1)
    next_day_utc = datetime(next_date.year, next_date.month, next_date.day, tzinfo=tz).astimezone(timezone.utc)
    # Zones that change at midnight may have no local 00:00; step back to stay at the earliest minute.
    while (next_day_utc - timedelta(hours=1)).astimezone(tz).date() == next_date:
        next_day_utc -= timedelta(hours=1)
    if next_day_utc <= curr_utc:
        next_day_utc = curr_utc + timedelta(days=1)
    return next_day_utc


def next_fire(
    cron_expr: str,
    after_dt: datetime | None = None,
    tz: ZoneInfo | str | Any = None,
) -> datetime:
    """Evaluate the next aware UTC fire time strictly after after_dt in the given timezone.

    Follows standard cron dom/dow OR semantics when both are restricted.
    """
    minutes, hours, dom, months, dow, dom_res, dow_res = parse_cron(cron_expr)

    if hasattr(tz, "user_timezone"):
        tz = getattr(tz, "user_timezone")
    if tz is None:
        tz = ZoneInfo("America/Toronto")
    elif isinstance(tz, str):
        try:
            tz = ZoneInfo(tz)
        except Exception:
            tz = ZoneInfo("UTC")

    if after_dt is None:
        after_dt = datetime.now(timezone.utc)
    elif after_dt.tzinfo is None:
        after_dt = after_dt.replace(tzinfo=timezone.utc)

    # Start searching strictly after after_dt at the start of the next minute
    after_utc = after_dt.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
    curr_utc = after_utc

    # Safety iteration limit (5 years)
    max_days = 365 * 5 + 2
    for _ in range(max_days * 24):
        local = curr_utc.astimezone(tz)

        # Check month
        if local.month not in months:
            curr_utc = _next_day_start_utc(local, curr_utc, tz)
            continue

        # Check day
        cron_dow = (local.weekday() + 1) % 7
        dom_match = local.day in dom
        dow_match = cron_dow in dow
        if dom_res and dow_res:
            day_match = dom_match or dow_match
        else:
            day_match = dom_match and dow_match

        if not day_match:
            curr_utc = _next_day_start_utc(local, curr_utc, tz)
            continue

        # Check hour
        if local.hour not in hours:
            # Spring forward: wall-clock hours that do not exist today. A job
            # due in them runs right after the jump (as cron does) instead of
            # being skipped for the whole day.
            before = (curr_utc - timedelta(minutes=1)).astimezone(tz)
            if before.utcoffset() != local.utcoffset() and local.utcoffset() > before.utcoffset():
                skipped = {(before.hour + step) % 24 for step in range(1, (local.hour - before.hour) % 24)}
                if skipped & set(hours) and minutes:
                    return curr_utc.astimezone(timezone.utc)
            next_hour_utc = (
                (local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
                .astimezone(tz)
                .astimezone(timezone.utc)
            )
            if next_hour_utc <= curr_utc:
                next_hour_utc = curr_utc + timedelta(hours=1)
            curr_utc = next_hour_utc
            continue

        # Check minute
        if local.minute not in minutes:
            curr_utc = curr_utc + timedelta(minutes=1)
            continue

        # Fall back: the same wall-clock minute happens twice. Fire on the
        # first occurrence only, so a 01:30 job runs once that night.
        # (Jobs with "*" in the hour field keep running hourly, as in cron.)
        if local.fold == 1 and len(set(hours)) < 24:
            curr_utc = curr_utc + timedelta(minutes=1)
            continue

        return curr_utc.astimezone(timezone.utc)

    raise ValueError(f"No matching fire time found for cron '{cron_expr}' within 5 years")
