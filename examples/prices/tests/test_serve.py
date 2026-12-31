import http.client
import json
import threading
from urllib.parse import urlencode

import pytest

from prices import serve
from prices.clean import load
from prices.model import predict, split, train
from prices.report import EXAMPLE


@pytest.fixture(scope="module")
def model():
    return train(split(load()[0])[0])


@pytest.fixture
def get(model):
    """get(path) is (status, answer), from a real server on a free port."""
    server = serve.make_server(model, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()

    def ask(path):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read()
        connection.close()
        is_json = response.headers["Content-Type"] == "application/json"
        return response.status, json.loads(body) if is_json else body.decode()

    yield ask
    server.shutdown()
    server.server_close()


def test_predict_answers_with_the_models_price(get, model):
    status, answer = get("/predict?" + urlencode(EXAMPLE))
    assert (status, answer) == (200, {"price": round(predict(model, EXAMPLE))})


@pytest.mark.parametrize(
    "change, error",
    [
        ({"area": None}, "area: missing"),
        ({"rooms": ""}, "rooms: missing"),
        ({"age": "old"}, "age: not a number"),
        ({"distance": "nan"}, "distance: not a number"),
        ({"distance": -1}, "distance: negative"),
        ({"area": 9000}, "area: absurd"),
    ],
)
def test_a_bad_house_is_refused_with_the_reason(get, change, error):
    house = {name: value for name, value in {**EXAMPLE, **change}.items() if value is not None}
    assert get("/predict?" + urlencode(house)) == (400, {"error": error})


def test_a_price_is_never_negative(get):
    house = {"area": 15, "rooms": 1, "age": 150, "distance": 60}
    status, answer = get("/predict?" + urlencode(house))
    assert status == 200 and answer["price"] >= 0


def test_health_is_good_when_the_model_works(get):
    assert get("/health") == (200, {"status": "ok"})


@pytest.mark.parametrize("price", [-5, 9e9, float("nan"), None])
def test_health_is_bad_when_the_model_does_not(get, monkeypatch, price):
    def broken(model, house):
        if price is None:
            raise ValueError("broken")
        return price

    monkeypatch.setattr(serve, "predict", broken)
    assert get("/health") == (500, {"status": "broken"})


def test_the_first_page_says_where_and_which_version(get, monkeypatch):
    monkeypatch.setenv("TINYFORGE_ENV", "uat")
    monkeypatch.setenv("TINYFORGE_COMMIT", "0123456789" * 4)
    monkeypatch.setenv("GREETING", "Hello, tester")
    status, text = get("/")
    assert status == 200
    assert "Hello, tester" in text and "uat" in text and "0123456" in text and "/predict?" in text


def test_only_a_deployment_listens_to_everybody():
    assert serve.address({}) == ("127.0.0.1", 8000)
    assert serve.address({"PORT": "9000", "TINYFORGE_ENV": "dev"}) == ("0.0.0.0", 9000)


def test_other_addresses_are_not_found(get):
    assert get("/nothing") == (404, {"error": "not found"})
    assert get("/predict/more?area=1")[0] == 404
