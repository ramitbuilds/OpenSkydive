#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -f ".env" && -f ".env.example" ]]; then
  cp ".env.example" ".env"
  echo "Created .env from .env.example (defaulting to safe dry-run + demo:scripted)."
fi

exec python3 -m openskydive app "$@"
