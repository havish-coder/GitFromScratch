import pytest

from prices.clean import load
from prices.model import predict, score, split, train


@pytest.fixture(scope="module")
def trained():
    houses, _ = load()
    learn, test = split(houses)
    return train(learn), test


def test_model_is_good_enough(trained):
    model, test = trained
    assert score(model, test) >= 0.9


def test_price_of_a_plain_house(trained):
    model, _ = trained
    house = {"area": 90, "rooms": 3, "age": 20, "distance": 5}
    assert 250_000 < predict(model, house) < 350_000
