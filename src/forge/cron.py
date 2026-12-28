"""Cron lines: five fields, minute hour day month weekday, all in UTC.

The idea: a line is five sets of allowed values. The next time is found by going through
days, not minutes, so a rare date such as 29 February is still quick to reach.
"""

import re
from datetime import datetime, time, timedelta, timezone

FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12),
          ("weekday", 0, 7))
PART = re.compile(r"(\*|([0-9]{1,2})(-([0-9]{1,2}))?)(/([0-9]{1,2}))?")
LONGEST = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)  # days of each month


def _values(text, name, low, high):
    """The set of values that one field allows."""
    values = set()
    for part in text.split(","):
        found = PART.fullmatch(part)
        # A step needs something to step over: `*` or a range, not a single number.
        if not found or found[5] and found[1] != "*" and not found[3]:
            raise ValueError(f'the {name} field "{text}" is not a cron field')
        first = low if found[1] == "*" else int(found[2])
        last = high if found[1] == "*" else int(found[4] or found[2])
        step = int(found[6] or 1)
        if not low <= first <= last <= high or not step:
            raise ValueError(f'the {name} field "{text}" is outside {low} to {high}, '
                             "runs backwards or has a step of 0")
        values.update(range(first, last + 1, step))
    return values


def _read(text):
    """(minutes, hours, days, months, weekdays, either) of a line that can come true.
    `either`: day and weekday are both limited, so one of them is enough."""
    texts = text.split()
    if len(texts) != 5:
        raise ValueError("a cron line has five fields: minute hour day month weekday")
    minutes, hours, days, months, weekdays = (
        _values(part, *field) for part, field in zip(texts, FIELDS))
    weekdays = {day % 7 for day in weekdays}  # 7 is Sunday, as 0 is
    either = not texts[2].startswith("*") and not texts[4].startswith("*")
    # With `either`, the weekday alone comes true in every month.
    if not either and min(days) > max(LONGEST[month - 1] for month in months):
        raise ValueError(f'"{" ".join(texts)}" names a day that its months never have')
    return minutes, hours, days, months, weekdays, either


def check(text):
    """Raise ValueError unless `text` is a cron line with a time that comes."""
    _read(text)


def after(text, moment):
    """The first time later than `moment` (which has a time zone) that `text` names."""
    minutes, hours, days, months, weekdays, either = _read(text)
    start = moment.astimezone(timezone.utc).replace(second=0, microsecond=0)
    start += timedelta(minutes=1)
    day = start.date()
    while True:  # ends, as `_read` refused what never comes
        in_days, in_weekdays = day.day in days, day.isoweekday() % 7 in weekdays
        fits = in_days or in_weekdays if either else in_days and in_weekdays
        if fits and day.month in months:
            earliest = start.time() if day == start.date() else time()
            for hour in sorted(hours):
                for minute in sorted(minutes):
                    if time(hour, minute) >= earliest:
                        return datetime.combine(day, time(hour, minute), timezone.utc)
        day += timedelta(days=1)
