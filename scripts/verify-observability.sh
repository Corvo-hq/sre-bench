#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
source scripts/gcp.env.sh
exec python3 infra/verify_observability.py "$@"
