# The image for jobs. A job has no network, so every tool it needs is in here.
FROM python:3.13-slim

# Wheels only: a missing one fails the build instead of compiling. The second and third
# lines are what the tools bring along, pinned so a rebuild gives the same versions.
RUN pip install --no-cache-dir --only-binary=:all: --disable-pip-version-check \
    pytest==9.2.0 ruff==0.17.8 scikit-learn==1.10.0 \
    numpy==2.5.5 scipy==1.18.1 joblib==1.5.3 threadpoolctl==3.6.0 narwhals==2.31.0 \
    iniconfig==2.3.1 packaging==26.4 pluggy==1.7.0 Pygments==2.21.1
