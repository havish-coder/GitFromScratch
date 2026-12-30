# prices

A tiny data-science project: clean a CSV of made-up houses, then learn to guess a price.

- `prices/clean.py` drops rows with missing, non-numeric, negative or absurd values.
- `prices/model.py` trains a linear regression with a fixed split and seed.
- `prices/serve.py` answers over HTTP, with Python's own web server: `/predict` and `/health`.
- Try it: `python -m prices.report`, or `python -m prices.serve` and then
  <http://127.0.0.1:8000/predict?area=90&rooms=3&age=20&distance=5>
- Test it: `pytest -q`, and lint it: `ruff check .` and `ruff format --check .`
- On TinyForge, `.tinyforge/workflows/` runs these on every push and each night, and
  `.tinyforge/deploy.yml` says how the server is deployed.
- Needs pytest, ruff and scikit-learn; the image `tinyforge/job` has them.
