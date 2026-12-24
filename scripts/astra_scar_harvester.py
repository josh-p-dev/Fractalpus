# WAVE2-DELETE-SHIM: redirect to scripts.scar_harvester.
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from scripts.scar_harvester import *  # noqa: F401,F403
from scripts.scar_harvester import _infer_category, subprocess  # noqa: E402,F401
from scripts.scar_harvester import harvester_main as main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
