# WAVE2-DELETE-SHIM: redirect to scripts.scar_harvester.
from __future__ import annotations
import importlib.util, pathlib, sys

_MOD_NAME = "scripts.scar_harvester"
_mod = sys.modules.get(_MOD_NAME)
if _mod is None:
    _spec = importlib.util.spec_from_file_location(_MOD_NAME, pathlib.Path(__file__).resolve().parent / "scar_harvester.py")
    assert _spec is not None and _spec.loader is not None
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules[_MOD_NAME] = _mod
    _spec.loader.exec_module(_mod)
if "scripts" in sys.modules:
    setattr(sys.modules["scripts"], "scar_harvester", _mod)
globals().update({k: v for k, v in vars(_mod).items() if not k.startswith("_")})
_infer_category, subprocess, main = _mod._infer_category, _mod.subprocess, _mod.harvester_main
if __name__ == "__main__":
    raise SystemExit(main())
