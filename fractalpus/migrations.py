"""Single-instance proxy for `<plugin_root>/scripts/migrations.py`."""
from __future__ import annotations

from ._paths import load_plugin_script

load_plugin_script("migrations", alias=__name__ if __name__ != "__main__" else None)
