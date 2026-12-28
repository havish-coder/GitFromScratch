# prices

A tiny data-science project: clean a CSV of made-up houses, then learn to guess a price.

- `prices/clean.py` drops rows with missing, non-numeric, negative or absurd values.
- `prices/model.py` trains a linear regression with a fixed split and seed.
- Try it: `python -m prices.report`
- Test it: `pytest -q`, and lint it: `ruff check .` and `ruff format --check .`
- On TinyForge, `.tinyforge/workflows/` runs these on every push and each night.
- Needs pytest, ruff and scikit-learn; the image `tinyforge/job` has them.
