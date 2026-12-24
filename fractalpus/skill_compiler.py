# WAVE2-DELETE-SHIM
"""Backward-compat re-export shim for fractalpus.smartscripts._primitives."""
from __future__ import annotations

from fractalpus.smartscripts._primitives import *  # noqa: F401,F403
from fractalpus.smartscripts._primitives import (  # noqa: F401
    _append_jsonl,
    _canonical_json,
    _evaluate_condition,
    _infer_type_name,
    _is_strict_number,
    _matches_param_type,
    _parameterize_string,
    _parameterize_value,
    _rejection_reason,
    _render_value,
    _resolve_dot_path,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
)
