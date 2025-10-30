#!/usr/bin/env bash
set -euo pipefail

cd /app

if [[ $# -gt 0 ]]; then
  exec "$@"
else
  exec python controller.py
fi
