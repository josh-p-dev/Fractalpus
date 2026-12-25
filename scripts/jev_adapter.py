# ruff: noqa: F401
"""Pure-stdlib adapter for batched structured evaluation API calls.

Thin facade delegating to ``fractalpus.jev_cells`` while preserving 100%
symbol and monkeypatch compatibility across all import modes.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from collections.abc import Mapping, MutableMapping, Sequence
import copy
from dataclasses import dataclass
import hashlib
import http.client
import importlib.util as _importlib_util
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import sys
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.parse
import urllib.request
import zlib

# Ensure fractalpus.jev_cells is importable in all 4 modes:
# 1. import scripts.jev_adapter (repo root on sys.path)
# 2. import jev_adapter (scripts/ on sys.path)
# 3. python scripts/jev_adapter.py ... (direct CLI execution)
# 4. installed wheel share/fractalpus/scripts/jev_adapter.py with PYTHONPATH=""
# Only prepend repo root to sys.path as a fallback if fractalpus.jev_cells is not already importable.
_repo_root_path = Path(__file__).resolve().parents[1]
if (_repo_root_path / "fractalpus" / "jev_cells").is_dir():
    _existing_pkg = sys.modules.get("fractalpus")
    _local_pkg_dir = str(_repo_root_path / "fractalpus")
    if _existing_pkg is not None and hasattr(_existing_pkg, "__path__"):
        if _local_pkg_dir not in _existing_pkg.__path__:
            _existing_pkg.__path__.insert(0, _local_pkg_dir)

_STANDALONE_FALLBACK = False
try:
    import fractalpus.jev_cells._facade as _jev_facade
except ModuleNotFoundError:
    _pkg_init = _repo_root_path / "fractalpus" / "__init__.py"
    _cells_init = _repo_root_path / "fractalpus" / "jev_cells" / "__init__.py"
    if _pkg_init.is_file() and _cells_init.is_file():
        try:
            if "fractalpus" not in sys.modules:
                _pkg_spec = _importlib_util.spec_from_file_location(
                    "fractalpus",
                    _pkg_init,
                    submodule_search_locations=[str(_repo_root_path / "fractalpus")],
                )
                if _pkg_spec is not None and _pkg_spec.loader is not None:
                    _pkg_mod = _importlib_util.module_from_spec(_pkg_spec)
                    sys.modules["fractalpus"] = _pkg_mod
                    _pkg_spec.loader.exec_module(_pkg_mod)
            else:
                _existing_pkg = sys.modules["fractalpus"]
                _local_pkg_dir = str(_repo_root_path / "fractalpus")
                if (
                    hasattr(_existing_pkg, "__path__")
                    and _local_pkg_dir not in _existing_pkg.__path__
                ):
                    _existing_pkg.__path__.insert(0, _local_pkg_dir)
            import fractalpus.jev_cells._facade as _jev_facade
            import fractalpus.jev_cells as _jev_cells_preload  # noqa: F401
        except ModuleNotFoundError:
            _STANDALONE_FALLBACK = True
    else:
        _STANDALONE_FALLBACK = True

if _STANDALONE_FALLBACK:
    DEFAULT_BASE_URL = "https://api.typesafe.ai"
    def _load_default_jev_model() -> str:
        try:
            loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
            spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
            if spec is not None and spec.loader is not None:
                loader_mod = _importlib_util.module_from_spec(spec)
                spec.loader.exec_module(loader_mod)
                cfg_mod = loader_mod.load_sibling_module("config_loader", base_dir=Path(__file__).resolve().parent)
                slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
                if isinstance(slug, str) and slug.strip():
                    return slug.strip()
        except Exception:
            pass
        return "jev-1.16.0"

    DEFAULT_MODEL = _load_default_jev_model()

    def _estimate_cost_usd(input_tokens: int | None, output_tokens: int | None) -> float | None:
        return None

    def is_configured() -> bool:
        return bool(
            (os.environ.get("JEV_API_KEY") or "").strip()
            or (os.environ.get("SYSTEMONE_API_KEY") or "").strip()
        )

    def main(argv: Sequence[str] | None = None) -> int:
        raise ModuleNotFoundError("fractalpus.jev_cells is required for full jev_adapter CLI")
else:
    _jev_facade.register_facade_file(__file__)

    from fractalpus.jev_cells import (  # noqa: E402
        ALLOWED_CAPTURE_PROVENANCES,
        DEFAULT_BASE_URL,
        DEFAULT_BUDGET_LEDGER_PATH,
        DEFAULT_DAILY_JEV_CAP_USD,
        DEFAULT_DOGFOOD_RUN_CAP_USD,
        DEFAULT_DONE_RECEIPT_KEYS,
        DEFAULT_MODEL,
        DEFAULT_RECEIPT_LEDGER_PATH,
        DEFAULT_VISION_MAX_DIM,
        DEFAULT_VISION_MAX_INPUT_TOKENS,
        DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH,
        DEFAULT_VISION_MIN_DIM,
        DEFAULT_WIRE_JPEG_QUALITY,
        DecisionStatus,
        EXIT_BUDGET_EXCEEDED,
        HOSTED_JEV_PRICING_BASIS,
        JevDecision,
        LOCAL_CONFIG_PATH,
        MAX_BODY_BYTES,
        MAX_NESTING_DEPTH,
        RECEIPT_SCHEMA_VERSION,
        TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        VerificationState,
        _API_KEY_PREFIX_RE,
        _AUTH_HEADER_RE,
        _BEARER_TOKEN_RE,
        _BOX_COORD_KEYS,
        _CACHEABLE_VERIFICATION_STATES,
        _COOKIE_LINE_RE,
        _DEFAULT_CALLER_SCOPE,
        _DISALLOWED_CAPTURE_SOURCES,
        _EMAIL_RE,
        _JWT_RE,
        _KV_SECRET_RE,
        _NON_RETRYABLE_INVALID_STATUSES,
        _PAYMENT_TEXT_RE,
        _POSIX_USER_PATH_RE,
        _REQUIRED_LEDGER_ATTRS,
        _RETRYABLE_STATUSES,
        _SENSITIVE_KEY_NAMES,
        _SENSITIVE_UI_TEXT_RE,
        _VALID_IMAGE_FORMATS,
        _WIN_USER_PATH_RE,
        _build_arg_parser,
        _build_shadow_questions,
        _build_systemone_payload,
        _canonicalize_question_preserving_choice_order,
        _check_depth_and_finiteness,
        _cmd_configure_key,
        _cmd_status,
        _decision_to_shadow_dict,
        _detect_image_format,
        _emit_jev_receipt,
        _emit_sub_batch_receipts,
        _emit_summary,
        _estimate_cost_usd,
        _execute_batch_with_bisection,
        _execute_batches_with_bisection,
        _execute_post_with_retry,
        _extract_answer_qids,
        _extract_choice_picks,
        _extract_input_tokens,
        _extract_jev_model_from_config_module,
        _extract_noul_from_answers,
        _extract_output_tokens,
        _finalize_decision,
        _get_api_key,
        _is_max_tokens_exceeded,
        _ledger_mod,
        _load_budget_ledger_module,
        _load_default_jev_model,
        _load_sibling_loader,
        _load_sibling_module,
        _mask_png_stdlib,
        _merge_batch_records,
        _normalize_assets,
        _normalize_choice_criteria_body,
        _normalize_endpoint,
        _normalize_mask_rects,
        _normalize_questions_map,
        _parse_image_dimensions_stdlib,
        _parse_retry_after,
        _png_chunk,
        _read_http_error_summary,
        _read_key_file,
        _read_winreg_key,
        _receipts_mod,
        _redact_secret,
        _redact_secrets,
        _rotate_choice_questions,
        _se_mod,
        _send_json_request,
        _send_json_request_raw,
        _sha256_json,
        _strip_key_value,
        _update_local_config_pointer,
        _validate_answers_node,
        _validate_assets_mapping,
        _validate_box_mapping,
        _validate_probability_range,
        append_receipt,
        ask_pack,
        audit_done_receipt_payload,
        build_done_audit_questions,
        check_companion_noul,
        choice_separation,
        classify_routing_fallback,
        compute_image_digest,
        compute_judgment_cache_key,
        compute_state_digest,
        estimate_hosted_jev_cost_usd,
        estimate_vision_request_tokens,
        evaluate,
        extract_topology_features,
        generate_uuidv7,
        is_configured,
        judge_diff_risk,
        judge_routing,
        list_models,
        logger,
        main,
        mask_receipt_evidence,
        mask_sensitive_image_rects,
        plan_vision_question_batches,
        prepare_vision_image_bytes,
        redact_error_summary,
        resolve_api_key,
        score_mad_confidence,
        scrub_egress_payload,
        scrub_egress_text,
        shadow_judge,
        validate_capture_provenance,
        validate_request_payload,
        validate_response_payload,
    )

if __name__ == "__main__":
    raise SystemExit(main())
