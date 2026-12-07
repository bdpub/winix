#!/bin/bash
# Run the tests in a Linux container (Docker): builds the image once, then runs pytest on this checkout.
# pytest's settings are in pyproject.toml. Extra arguments go to pytest, e.g. scripts/test.sh tests/test_driver.py -k set_state
set -e
cd "$(dirname "$0")/.."
scripts/check-paths.sh
scripts/check-private.sh --all
docker build -q -t winix-test:py314 -f Dockerfile.test . >/dev/null
exec docker run --rm -v "$PWD":/src winix-test:py314 python -m pytest -q -p no:cacheprovider "$@"
