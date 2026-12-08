#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${ROOT}/.venv-linux/bin/python3"
[[ -x "$PY" ]] || PY="python3"
exec "$PY" "$ROOT/scripts/deploy_ha.py" "$@"
