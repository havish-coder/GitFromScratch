"""Answer over HTTP what a house may cost: python -m prices.serve

/predict?area=90&rooms=3&age=20&distance=5 gives the price, and /health says whether the model
works. The model is trained before the server listens, so an app that answers is ready.
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

from prices.clean import PRICE_RANGE, check_value, load
from prices.model import FEATURES, predict, split, train
from prices.report import EXAMPLE


def price_of(model, query):
    """(status, answer) for the part of the address after the question mark."""
    given = dict(parse_qsl(query))
    house = {}
    for name in FEATURES:
        house[name], reason = check_value(name, given.get(name))
        if reason:
            return 400, {"error": f"{name}: {reason}"}
    # The line may cross zero for a small, old house far away.
    return 200, {"price": max(round(predict(model, house)), 0)}


def health(model):
    """Healthy means that a plain house gets a plausible price, not just that we answer."""
    lowest, highest = PRICE_RANGE
    try:
        good = lowest <= predict(model, EXAMPLE) <= highest
    except Exception:  # whatever is wrong with the model, the answer is the same
        good = False
    return (200, {"status": "ok"}) if good else (500, {"status": "broken"})


def first_page():
    """Where this is and which version. TinyForge sets the environment and the commit."""
    stage = os.environ.get("TINYFORGE_ENV", "no environment")
    commit = os.environ.get("TINYFORGE_COMMIT", "unknown")[:7]
    greeting = os.environ.get("GREETING", "What may a house cost?")
    example = "&".join(f"{name}={number}" for name, number in EXAMPLE.items())
    return f"{greeting}\n\nRunning in {stage}, version {commit}.\nTry /predict?{example}\n"


def make_server(model, host, port):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # seconds for a silent visitor

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/predict":
                self.answer(*price_of(model, query))
            elif path == "/health":
                self.answer(*health(model))
            elif path == "/":
                self.answer(200, first_page())
            else:
                self.answer(404, {"error": "not found"})

        def answer(self, status, content):
            is_text = isinstance(content, str)
            body = (content if is_text else json.dumps(content)).encode()
            self.send_response(status)
            self.send_header(
                "Content-Type", "text/plain; charset=utf-8" if is_text else "application/json"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), Handler)


def address(environ):
    """(host, port). Everybody may connect only inside a deployment's closed network."""
    host = "0.0.0.0" if "TINYFORGE_ENV" in environ else "127.0.0.1"
    return host, int(environ.get("PORT", 8000))


def main():
    houses, _ = load()
    learn, _ = split(houses)
    server = make_server(train(learn), *address(os.environ))
    print(f"listening on port {server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
