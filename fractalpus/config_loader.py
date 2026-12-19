"""Single-instance proxy for `<plugin_root>/scripts/config_loader.py`."""
from __future__ import annotations

from ._paths import load_plugin_script

load_plugin_script("config_loader", alias=__name__ if __name__ != "__main__" else None)
