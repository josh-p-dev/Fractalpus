#!/usr/bin/env python3
"""Thin CLI entrypoint for fractalpus.ci_local."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from fractalpus.ci_local import main

if __name__ == "__main__":
    raise SystemExit(main())
