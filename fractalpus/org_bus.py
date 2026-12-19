"""Single-instance proxy for `<plugin_root>/scripts/org_bus.py`."""
from __future__ import annotations

from ._paths import load_plugin_script

_mod = load_plugin_script("org_bus", alias=__name__ if __name__ != "__main__" else None)

if __name__ == "__main__":
    raise SystemExit(_mod.main())
