"""Package marker and monkeypatch-safe facade resolver for bus launch cells."""
from __future__ import annotations

from typing import Any


def launch_facade() -> Any:
    """Return the live ``fractalpus.bus.launch`` module so monkeypatches apply."""
    import fractalpus.bus.launch as _launch

    return _launch
