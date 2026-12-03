#!/bin/bash
# Run the tests in a Linux container (Docker): builds the image once, then runs pytest on this checkout.
# Extra arguments go to pytest, e.g. scripts/test.sh tests/test_driver.py -k set_state
set -e
cd "$(dirname "$0")/.."
docker build -q -t winix-test:py314 -f Dockerfile.test . >/dev/null
if [ $# -gt 0 ]; then
  exec docker run --rm -v "$PWD":/src winix-test:py314 python -m pytest -q -p no:cacheprovider -o asyncio_mode=auto -o asyncio_default_fixture_loop_scope=function "$@"
fi
exec docker run --rm -v "$PWD":/src winix-test:py314
