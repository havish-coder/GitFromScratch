"""Read the house data and drop the rows that can't be used."""

import csv
import math
from collections import Counter
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data" / "houses.csv"

# The rules. A value outside its range is absurd, and its row is dropped.
AREA_RANGE = (15, 600)  # square metres
ROOMS_RANGE = (1, 12)
AGE_RANGE = (0, 150)  # years
DISTANCE_RANGE = (0, 60)  # kilometres to the centre
PRICE_RANGE = (20_000, 2_000_000)

RANGES = {
    "area": AREA_RANGE,
    "rooms": ROOMS_RANGE,
    "age": AGE_RANGE,
    "distance": DISTANCE_RANGE,
    "price": PRICE_RANGE,
}


def normalize_name(name):
    """' Area ' and 'AREA' both mean the column 'area'."""
    return name.strip().lower()


def is_missing(text):
    """No value at all, or only spaces."""
    return text is None or not text.strip()


def parse_number(text):
    """The number in the text, or None. 'nan' and 'inf' don't count as numbers."""
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def is_negative(number):
    """No column of a house can be below zero."""
    return number < 0


def is_absurd(column, number):
    """A number, but not one a real house would have."""
    lowest, highest = RANGES[column]
    return not lowest <= number <= highest


def check_value(column, text):
    """(number, None) for a good value, else (None, why it is bad)."""
    if is_missing(text):
        return None, "missing"
    number = parse_number(text)
    if number is None:
        return None, "not a number"
    if is_negative(number):
        return None, "negative"
    if is_absurd(column, number):
        return None, "absurd"
    return number, None


def clean_row(row):
    """(house, None) if every column is good, else (None, the first reason)."""
    row = {normalize_name(name): text for name, text in row.items()}
    house = {}
    for column in RANGES:
        house[column], reason = check_value(column, row.get(column))
        if reason:
            return None, reason
    return house, None


def clean_rows(rows):
    """The good houses, and how many rows were dropped for each reason."""
    houses, dropped = [], Counter()
    for row in rows:
        house, reason = clean_row(row)
        if reason:
            dropped[reason] += 1
        else:
            houses.append(house)
    return houses, dropped


def load(path=DATA):
    """Read the CSV file and clean it."""
    with open(path, newline="", encoding="utf-8") as file:
        return clean_rows(csv.DictReader(file))
