import pytest

from prices.clean import clean_row, clean_rows

GOOD = {"area": "90", "rooms": "3", "age": "20", "distance": "5", "price": "300000"}


def test_good_row_becomes_numbers():
    house, reason = clean_row(GOOD)
    assert reason is None
    assert house == {"area": 90, "rooms": 3, "age": 20, "distance": 5, "price": 300000}


def test_column_names_are_normalized():
    messy = {f" {name.upper()} ": text for name, text in GOOD.items()}
    assert clean_row(messy) == clean_row(GOOD)


@pytest.mark.parametrize(
    "column, text, reason",
    [
        ("area", "", "missing"),
        ("rooms", "   ", "missing"),
        ("price", None, "missing"),
        ("age", "old", "not a number"),
        ("price", "nan", "not a number"),
        ("distance", "-3", "negative"),
        ("area", "9000", "absurd"),
        ("rooms", "0", "absurd"),
    ],
)
def test_bad_value_drops_the_row(column, text, reason):
    assert clean_row({**GOOD, column: text}) == (None, reason)


def test_dropped_rows_are_counted():
    houses, dropped = clean_rows([GOOD, {**GOOD, "area": ""}, {**GOOD, "age": "-1"}])
    assert len(houses) == 1
    assert dropped == {"missing": 1, "negative": 1}
