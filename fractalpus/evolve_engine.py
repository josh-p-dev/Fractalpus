# WAVE2-DELETE-SHIM: consolidated into fractalpus.rsi.lineage
from __future__ import annotations

from typing import Any

from fractalpus.rsi import lineage as _lineage
from fractalpus.rsi.lineage import *  # noqa: F401,F403
from fractalpus.rsi.lineage import (  # noqa: F401
    __all__,
    _append_jsonl,
    _load_active_rules_state,
    _read_jsonl,
    _write_active_rules_state,
)


def __getattr__(name: str) -> Any:
    return getattr(_lineage, name)
