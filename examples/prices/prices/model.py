"""A linear regression: price = a weighted sum of the features, plus a constant."""

from sklearn.linear_model import LinearRegression
from sklearn.model_selection import train_test_split

FEATURES = ("area", "rooms", "age", "distance")
TEST_SHARE = 0.25
SEED = 7  # the same split every time, so the same data gives the same score


def split(houses):
    """(houses to learn from, houses kept aside to test with)."""
    return train_test_split(houses, test_size=TEST_SHARE, random_state=SEED)


def _features(houses):
    return [[house[name] for name in FEATURES] for house in houses]


def train(houses):
    prices = [house["price"] for house in houses]
    return LinearRegression().fit(_features(houses), prices)


def score(model, houses):
    """R squared: 1 is perfect, 0 is no better than guessing the average price."""
    return float(model.score(_features(houses), [house["price"] for house in houses]))


def predict(model, house):
    """The price the model expects for one house."""
    return float(model.predict(_features([house]))[0])
