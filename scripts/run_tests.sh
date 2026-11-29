#!/usr/bin/env bash
# Run the unit/isolation test suite inside the same Python 3.12 + ChromaDB image Lambda uses.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
docker build -q -t mt-sched-test "$ROOT/lambda" >/dev/null
docker run --rm --entrypoint /bin/bash -v "$ROOT":/repo -w /repo -e HOME=/tmp mt-sched-test \
  -c "pip install -q pytest 'moto[dynamodb]' >/dev/null 2>&1 && python -m pytest tests -v -p no:cacheprovider"
