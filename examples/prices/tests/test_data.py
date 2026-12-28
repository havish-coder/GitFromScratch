from prices.clean import load


def test_enough_good_rows_are_left():
    houses, dropped = load()
    assert len(houses) >= 200
    assert sum(dropped.values()) <= 0.2 * (len(houses) + sum(dropped.values()))
