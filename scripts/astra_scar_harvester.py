# WAVE2-DELETE-SHIM: redirect to scripts.scar_harvester.
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_TARGET = Path(__file__).resolve().parent / "scar_harvester.py"
_MOD_NAME = "scripts.scar_harvester"
_mod = sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = importlib.util.spec_from_file_location(_MOD_NAME, _TARGET)
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)

for _k, _v in vars(_mod).items():
    if not _k.startswith("_"):
        globals()[_k] = _v

_infer_category = _mod._infer_category  # noqa: F401
subprocess = _mod.subprocess  # noqa: F401
main = _mod.harvester_main

if __name__ == "__main__":
    raise SystemExit(main())
