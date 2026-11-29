#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
docker build -q -t mt-sched-test "$ROOT/lambda" >/dev/null
docker run --rm --entrypoint /bin/bash -v "$ROOT":/repo -w /repo -e HOME=/tmp mt-sched-test \
  -c "pip install -q pytest 'moto[dynamodb]' >/dev/null 2>&1 && python scripts/adversarial_local.py" \
  | tee "$ROOT/evidence/adversarial-local.txt"
