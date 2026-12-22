"""Five-field cron expressions: minute hour day-of-month month day-of-week.

Supports standard 5-field expressions (ASCII numbers, ``*``, ``?`` in day fields,
ranges ``a-b``, steps ``*/n``, ``a/n`` and ``a-b/n``, lists ``a,b``, 3-letter
month names ``jan``..``dec``, and 3-letter weekday names ``sun``..``sat``) as
well as macro descriptors (``@yearly``, ``@annually``, ``@monthly``,
``@weekly``, ``@daily``, ``@midnight``, ``@hourly``). Day of week is 0-7,
0 and 7 both Sunday. As in Vixie cron, if either day field starts with a star
(including ``*/n`` or ``?``), both fields must match. Otherwise either suffices.

Worker schedules use UTC. The helper also accepts fixed offsets, but does
not resolve DST gaps or repeated wall times.
"""

from calendar import monthrange
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from sys import int_info

# (lowest, highest) for minute, hour, day of month, month, day of week
_BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))

_MACROS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_WEEKDAY_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}

_FIELD_NAMES: tuple[Mapping[str, int] | None, ...] = (
    None,
    None,
    None,
    _MONTH_NAMES,
    _WEEKDAY_NAMES,
)


class CronError(ValueError):
    """Invalid schedule, unsupported clock, or no previous firing time."""


def _number(text: str) -> int:
    # Stay within Python's guaranteed safe decimal conversion length, even
    # when the interpreter's configurable integer string limit is disabled.
    if (
        len(text) > int_info.str_digits_check_threshold
        or not text.isascii()
        or not text.isdecimal()
    ):
        raise CronError("expected an ASCII decimal number of bounded length")
    return int(text)


def _value(text: str, names: Mapping[str, int] | None) -> int:
    if names is not None and text.isascii():
        named = names.get(text.lower())
        if named is not None:
            return named
    return _number(text)


def _parse_field(
    text: str, low: int, high: int, names: Mapping[str, int] | None = None
) -> frozenset[int]:
    """Expand the allowed values of one field."""
    values: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"empty item in {text!r}")
        base, separator, step_text = part.partition("/")
        step = _number(step_text) if separator else 1
        if not step:
            raise CronError(f"bad step in {part!r}")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start_text, _, end_text = base.partition("-")
            start, end = _value(start_text, names), _value(end_text, names)
            if high == 7 and end == 0 and start > 0:
                end = 7
        else:
            start = _value(base, names)
            end = high if separator else start  # "5/10" means 5-max/10
        if start < low or end > high or start > end:
            raise CronError(f"{part!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronSpec:
    """A parsed expression. ``weekdays`` use 0 for Sunday."""

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    match_both_days: bool

    def day_matches(self, day: date) -> bool:
        """Does the expression fire at some time on ``day``?"""
        if day.month not in self.months:
            return False
        in_days = day.day in self.days
        in_weekdays = (day.weekday() + 1) % 7 in self.weekdays
        if self.match_both_days:
            return in_days and in_weekdays
        return in_days or in_weekdays

    def matching_dates(self, until: date) -> Iterator[date]:
        """Walk back at most one Gregorian cycle, including its first day."""
        earliest = (
            until.replace(year=until.year - 400) if until.year > 400 else date.min
        )
        months = sorted(self.months, reverse=True)
        if self.match_both_days:
            # A leap year gives the maximum possible length of each month.
            first = min(self.days)
            months = [m for m in months if monthrange(2000, m)[1] >= first]
            if not months:
                return
        for year in range(until.year, earliest.year - 1, -1):
            for month in months:
                if year == until.year and month > until.month:
                    continue
                last = monthrange(year, month)[1]
                if year == until.year and month == until.month:
                    last = until.day
                for number in range(last, 0, -1):
                    if self.match_both_days and number not in self.days:
                        continue
                    day = date(year, month, number)
                    if day < earliest:
                        return
                    if self.day_matches(day):
                        yield day


def parse_cron(expr: str) -> CronSpec:
    """Parse ``expr`` or raise CronError."""
    if not isinstance(expr, str):
        raise CronError("cron expression must be a string")
    stripped = expr.strip()
    if stripped.startswith("@"):
        expanded = _MACROS.get(stripped.lower())
        if expanded is None:
            raise CronError(f"unsupported cron macro: {expr!r}")
        fields = expanded.split()
    else:
        fields = stripped.split()
    if len(fields) != 5:
        raise CronError("cron needs 5 fields: minute hour day month weekday")
    fields = [
        "*" if idx in (2, 4) and text == "?" else text
        for idx, text in enumerate(fields)
    ]
    minutes, hours, days, months, weekdays = (
        _parse_field(text, low, high, names)
        for text, (low, high), names in zip(fields, _BOUNDS, _FIELD_NAMES, strict=True)
    )
    return CronSpec(
        minutes=tuple(sorted(minutes)),
        hours=tuple(sorted(hours)),
        days=days,
        months=months,
        weekdays=frozenset(d % 7 for d in weekdays),
        match_both_days=fields[2].startswith("*") or fields[4].startswith("*"),
    )


def last_fire(expr: str, now: datetime) -> datetime:
    """Return the latest firing minute at or before a UTC or fixed-offset time."""
    if now.tzinfo is None or now.tzinfo.utcoffset(None) is None:
        raise CronError("now must use UTC or a fixed offset")
    spec = parse_cron(expr)
    for day in spec.matching_dates(now.date()):
        today = day == now.date()
        for hour in reversed(spec.hours):
            if today and hour > now.hour:
                continue
            for minute in reversed(spec.minutes):
                if today and hour == now.hour and minute > now.minute:
                    continue
                return datetime(
                    day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo
                )
    raise CronError(f"{expr!r} has no firing time at or before {now!r}")
