"""Cron lines (docs/contracts/m7.md, section 3). All times are UTC.

`forge.cron` is imported inside the helpers, so that a missing module fails each test on
its own and never stops the collection of the whole suite.
"""

import random
from datetime import datetime, timedelta, timezone

import pytest


def cron():
    from forge import cron

    return cron


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


# --- check -----------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "* * * * *",
    "5 4 3 2 1",
    "0 2 * * *",
    "*/15 1-5 1-30/10 1,6,12 0,7",
    "59 23 31 12 7",
    "1-5,*/15,40 * * * *",
    "0 0 29 2 *",
    "0 0 30 2 1",
])
def test_a_good_line(text):
    cron().check(text)


@pytest.mark.parametrize("text", [
    "", "* * * *", "* * * * * *", "@daily", "a * * * *", "? * * * *", "1.5 * * * *",
    "-1 * * * *", "1- * * * *", "1,,2 * * * *", "1, * * * *", "*/0 * * * *", "*/ * * * *",
    "*/x * * * *", "1-2-3 * * * *", "5-1 * * * *", "* * * JAN *",
    "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *", "* * * 0 *", "* * * 13 *",
    "* * * * 8", "0-60 * * * *",
    "0 0 30 2 *", "0 0 31 4 *", "0 0 30,31 2 *", "0 0 31 2,4,6,9,11 *",
])
def test_a_bad_line(text):
    with pytest.raises(ValueError) as caught:
        cron().check(text)
    message = str(caught.value)
    assert len(message) > 10 and "\n" not in message.strip()


# --- after -----------------------------------------------------------------------


@pytest.mark.parametrize("text, moment, expected", [
    # strictly later, whole minutes
    ("* * * * *", utc(2026, 3, 1, 12, 0), utc(2026, 3, 1, 12, 1)),
    ("* * * * *", utc(2026, 3, 1, 12, 0, 30, 5), utc(2026, 3, 1, 12, 1)),
    ("0 2 * * *", utc(2026, 3, 1, 2, 0), utc(2026, 3, 2, 2, 0)),
    ("0 2 * * *", utc(2026, 3, 1, 1, 59, 59, 999999), utc(2026, 3, 1, 2, 0)),
    ("* * * * *", utc(2026, 12, 31, 23, 59), utc(2027, 1, 1, 0, 0)),
    # steps, ranges, lists
    ("*/15 * * * *", utc(2026, 3, 1, 12, 46), utc(2026, 3, 1, 13, 0)),
    ("10-40/15 * * * *", utc(2026, 3, 1, 12, 25), utc(2026, 3, 1, 12, 40)),
    ("10-40/15 * * * *", utc(2026, 3, 1, 12, 40), utc(2026, 3, 1, 13, 10)),
    ("0 9-17 * * *", utc(2026, 3, 1, 17, 0), utc(2026, 3, 2, 9, 0)),
    ("5,50 3,4 * * *", utc(2026, 3, 1, 3, 50), utc(2026, 3, 1, 4, 5)),
    ("0 0 */10 * *", utc(2026, 3, 21), utc(2026, 3, 31)),
    ("0 0 */10 * *", utc(2026, 3, 31), utc(2026, 4, 1)),
    ("0 0 1 */5 *", utc(2026, 6, 1), utc(2026, 11, 1)),
    # weekdays: 1 March 2026 is a Sunday
    ("0 0 * * 0", utc(2026, 3, 1), utc(2026, 3, 8)),
    ("0 0 * * 7", utc(2026, 3, 1), utc(2026, 3, 8)),
    ("0 0 * * 1", utc(2026, 3, 1), utc(2026, 3, 2)),
    ("0 0 * * 5-7", utc(2026, 3, 1), utc(2026, 3, 6)),
    ("0 0 * * 5-7", utc(2026, 3, 7), utc(2026, 3, 8)),
    # day OR weekday when both are limited
    ("0 0 15 * 1", utc(2026, 3, 9), utc(2026, 3, 15)),
    ("0 0 15 * 1", utc(2026, 3, 15), utc(2026, 3, 16)),
    ("0 0 30 2 1", utc(2026, 2, 1), utc(2026, 2, 2)),
    ("0 0 30 2 1", utc(2026, 2, 23), utc(2027, 2, 1)),
    # month ends and leap days
    ("0 0 31 * *", utc(2026, 1, 31), utc(2026, 3, 31)),
    ("0 0 31 * *", utc(2026, 3, 31), utc(2026, 5, 31)),
    ("0 0 30 * *", utc(2026, 1, 30), utc(2026, 3, 30)),
    ("0 0 29 2 *", utc(2026, 1, 1), utc(2028, 2, 29)),
    ("0 0 29 2 *", utc(2028, 2, 29), utc(2032, 2, 29)),
    ("0 0 29 2 *", utc(2096, 2, 29), utc(2104, 2, 29)),  # 2100 has no 29 February
    ("59 23 29 2 *", utc(2096, 3, 1), utc(2104, 2, 29, 23, 59)),
])
def test_after(text, moment, expected):
    found = cron().after(text, moment)
    assert found == expected
    assert found.utcoffset() == timedelta(0)


# --- against a slow but obvious reference ----------------------------------------

LIMITS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]


def part(rng, low, high):
    """(text, the set of values) of one number, range or range with a step."""
    a = rng.randint(low, high)
    kind = rng.choice(["number", "range", "steps"])
    if kind == "number":
        return str(a), {a}
    b = rng.randint(a, high)
    if kind == "range":
        return f"{a}-{b}", set(range(a, b + 1))
    step = rng.randint(1, 12)
    return f"{a}-{b}/{step}", set(range(a, b + 1, step))


def field(rng, low, high, star_step):
    kind = rng.choice(["parts", "star", "step"] if star_step else ["parts", "star"])
    if kind == "star":
        return "*", set(range(low, high + 1))
    if kind == "step":
        step = rng.randint(2, 20)
        return f"*/{step}", set(range(low, high + 1, step))
    parts = [part(rng, low, high) for _ in range(rng.randint(1, 3))]
    return ",".join(t for t, _ in parts), set().union(*(s for _, s in parts))


def day_field(rng, low, high):
    """A day or weekday field that is `*`, or really leaves a day out.

    A field like `0-6` names every day without being `*`; the contract doesn't say whether
    that is "limited", so it is drawn again. `*/n` is left out for the same reason.
    """
    every = {v % 7 for v in range(8)} if high == 7 else set(range(1, 32))
    while True:
        text, values = field(rng, low, high, star_step=False)
        if high == 7:
            values = {v % 7 for v in values}
        if text == "*" or values != every:
            return text, values


def random_line(rng):
    """A cron line, its five fields, and the values each one allows (weekdays 0 to 6)."""
    fields = [day_field(rng, *LIMITS[i]) if i in (2, 4) else field(rng, *LIMITS[i], star_step=True)
              for i in range(5)]
    texts = [t for t, _ in fields]
    return " ".join(texts), texts, [s for _, s in fields]


def reference(texts, sets, moment):
    """Walk forward until a minute fits. A day or hour that can't fit is skipped whole."""
    minutes, hours, days, months, weekdays = sets
    at = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = at + timedelta(days=366 * 9)
    while at < end:
        day = at.day in days
        weekday = at.isoweekday() % 7 in weekdays
        if texts[2] != "*" and texts[4] != "*":
            fits = day or weekday
        else:
            fits = day and weekday
        if not (fits and at.month in months):
            at = at.replace(hour=0, minute=0) + timedelta(days=1)
        elif at.hour not in hours:
            at = at.replace(minute=0) + timedelta(hours=1)
        elif at.minute not in minutes:
            at += timedelta(minutes=1)
        else:
            return at
    return None


def test_after_agrees_with_walking_the_calendar():
    rng = random.Random(7)
    done = 0
    while done < 200:
        text, texts, sets = random_line(rng)
        moment = utc(2025, 1, 1) + timedelta(seconds=rng.randrange(80 * 365 * 86400))
        expected = reference(texts, sets, moment)
        if expected is None:  # a time that never comes
            with pytest.raises(ValueError):
                cron().check(text)
            continue
        cron().check(text)
        found = cron().after(text, moment)
        assert found == expected, f"after({text!r}, {moment})"
        # and the one after that, from exactly on a match
        assert cron().after(text, found) == reference(texts, sets, found), f"after({text!r}, {found})"
        done += 1
