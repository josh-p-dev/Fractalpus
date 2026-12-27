#!/usr/bin/env bash
set -euo pipefail
# Recount Git commits and Blood/Python LOC, require fractalpus self-test --json.
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python_bin=python3
command -v python3 >/dev/null || python_bin=python
exec "$python_bin" "$here/build_foom_receipt.py" --strict-privacy --verify-native "$@"
