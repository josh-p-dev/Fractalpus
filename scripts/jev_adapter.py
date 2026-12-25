"""Pure-stdlib adapter for batched structured evaluation API calls.

Provides request/response hygiene validation, deterministic state digesting,
retry/backoff semantics, optional choice-order verification, confidence helpers,
and a dry-run-by-default CLI. Uses only the Python 3.10+ standard library.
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

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module
logger = logging.getLogger(__name__)
_se_mod = _load_sibling_module("summary_emitter", base_dir=Path(__file__).resolve().parent)
_emit_summary = _se_mod.emit_summary
_receipts_mod = _load_sibling_module("jev_receipts", base_dir=Path(__file__).resolve().parent)
DEFAULT_RECEIPT_LEDGER_PATH = _receipts_mod.DEFAULT_RECEIPT_LEDGER_PATH
RECEIPT_SCHEMA_VERSION = _receipts_mod.SCHEMA_VERSION
generate_uuidv7 = _receipts_mod.generate_uuidv7
compute_image_digest = _receipts_mod.compute_image_digest
redact_error_summary = _receipts_mod.redact_error_summary
append_receipt = _receipts_mod.append_receipt

def _extract_jev_model_from_config_module(cfg_mod: Any) -> str | None:
    slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
    if isinstance(slug, str) and slug.strip():
        return slug.strip()
    fallbacks = getattr(cfg_mod, "_FALLBACK_DEFAULTS", None)
    if isinstance(fallbacks, Mapping):
        jev_cfg = fallbacks.get("jev")
        if isinstance(jev_cfg, Mapping):
            model = jev_cfg.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
    return None


def _load_default_jev_model() -> str:
    """Resolve the canonical Jev model slug from `config_loader` without CWD disk I/O."""
    try:
        cfg_mod = _load_sibling_module("config_loader", base_dir=Path(__file__).resolve().parent)
        resolved = _extract_jev_model_from_config_module(cfg_mod)
        if resolved:
            return resolved
    except Exception:
        pass
    try:
        from fractalpus import config_loader as _pkg_cfg_mod  # type: ignore[import-not-found]

        resolved = _extract_jev_model_from_config_module(_pkg_cfg_mod)
        if resolved:
            return resolved
    except Exception:
        pass
    return "jev-1.16.0"


DEFAULT_BASE_URL = "https://api.typesafe.ai"
DEFAULT_MODEL = _load_default_jev_model()
MAX_NESTING_DEPTH = 64
MAX_BODY_BYTES = 32 * 1024 * 1024

DEFAULT_VISION_MAX_DIM = 1024
DEFAULT_VISION_MIN_DIM = 512
DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH = 4
DEFAULT_VISION_MAX_INPUT_TOKENS = 4800

_REQUIRED_LEDGER_ATTRS = (
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "HOSTED_JEV_PRICING_BASIS",
    "estimate_hosted_jev_cost_usd",
)


def _load_budget_ledger_module() -> Any | None:
    """Lazily load `fractalpus.budget.ledger` without mutating `sys.path`.

    Returns ``None`` in standalone plugin installs where ``fractalpus/budget/ledger.py``
    is not present on disk, so importing ``scripts/jev_adapter.py`` never raises
    ``FileNotFoundError`` under bare host Python (``PYTHONPATH=""``).
    """
    try:
        import fractalpus.budget.ledger as ledger_mod

        if all(hasattr(ledger_mod, attr) for attr in _REQUIRED_LEDGER_ATTRS):
            return ledger_mod
    except ImportError:
        pass
    existing = sys.modules.get("fractalpus.budget.ledger")
    if existing is not None and all(hasattr(existing, attr) for attr in _REQUIRED_LEDGER_ATTRS):
        return existing
    ledger_path = Path(__file__).resolve().parent.parent / "fractalpus" / "budget" / "ledger.py"
    if not ledger_path.is_file():
        return None
    spec = _importlib_util.spec_from_file_location("fractalpus.budget.ledger", ledger_path)
    if spec is None or spec.loader is None:
        return None
    mod = _importlib_util.module_from_spec(spec)
    prev = sys.modules.get("fractalpus.budget.ledger")
    sys.modules["fractalpus.budget.ledger"] = mod
    try:
        spec.loader.exec_module(mod)
    except (ImportError, OSError):
        if prev is None:
            sys.modules.pop("fractalpus.budget.ledger", None)
        else:
            sys.modules["fractalpus.budget.ledger"] = prev
        return None
    except Exception:
        if prev is None:
            sys.modules.pop("fractalpus.budget.ledger", None)
        else:
            sys.modules["fractalpus.budget.ledger"] = prev
        raise
    return mod


_ledger_mod = _load_budget_ledger_module()
TYPESAFE_STD_2027_INPUT_USD_PER_1M: float | None = (
    _ledger_mod.TYPESAFE_STD_2027_INPUT_USD_PER_1M if _ledger_mod is not None else None
)
TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float | None = (
    _ledger_mod.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M if _ledger_mod is not None else None
)
HOSTED_JEV_PRICING_BASIS: str | None = (
    _ledger_mod.HOSTED_JEV_PRICING_BASIS if _ledger_mod is not None else None
)
estimate_hosted_jev_cost_usd: Callable[..., float | None] | None = (
    _ledger_mod.estimate_hosted_jev_cost_usd if _ledger_mod is not None else None
)
DEFAULT_BUDGET_LEDGER_PATH = Path(".ops/budget_ledger.db")
DEFAULT_DOGFOOD_RUN_CAP_USD = 0.50
DEFAULT_DAILY_JEV_CAP_USD = 2.00
EXIT_BUDGET_EXCEEDED = 6

DEFAULT_WIRE_JPEG_QUALITY = 80
ALLOWED_CAPTURE_PROVENANCES: frozenset[str] = frozenset({
    "isolated_hdesk_hwnd",
    "sandbox_browser_tab",
    "repo_static_asset",
})
_DISALLOWED_CAPTURE_SOURCES = frozenset({
    "desktop_1",
    "desktop1",
    "full_monitor",
    "full_screen",
    "fullscreen",
    "full_monitor_desktop_1",
    "user_tab",
    "user_browser_tab",
    "live_user_tab",
})

_NON_RETRYABLE_INVALID_STATUSES = frozenset({400, 413, 415, 422})
_RETRYABLE_STATUSES = frozenset({429, 529})

DecisionStatus = Literal["ok", "unavailable", "invalid", "stale"]
VerificationState = Literal[
    "not_requested",
    "verified",
    "disagreed",
    "second_transport_failed",
    "second_response_invalid",
    "missing_choice",
    "unverifiable_single_choice",
    "timeout_or_budget",
]

_DEFAULT_CALLER_SCOPE = "__local_default__"
_CACHEABLE_VERIFICATION_STATES = frozenset({"not_requested", "verified"})


@dataclass(frozen=True)
class JevDecision:
    """Immutable result envelope for a batched API evaluation call."""

    status: DecisionStatus
    answer: dict[str, Any] | None
    requested_model: str
    answered_model: str | None
    state_digest: str
    latency_ms: int
    attempts: int
    input_tokens: int | None
    fallback_reason: str | None
    verification_state: VerificationState = "not_requested"
    judgment_key: str = ""
    cache_hit: bool = False
    caller_scope: str | None = None
    verification_detail: dict[str, Any] | None = None
    call_id: str | None = None
    output_tokens: int | None = None
    provider: str = "typesafe"
    input_sha256: str | None = None
    image_digests: tuple[dict[str, Any], ...] = ()
    cost_usd_est: float | None = None
    endpoint_url: str | None = None
    response_sha256: str | None = None
    receipt_path: str | None = None
    receipt_emitted: bool = False
    error_code: str | None = None
    http_error_summary: str | None = None

    def __repr__(self) -> str:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        raw = (
            f"JevDecision("
            f"status={self.status!r}, "
            f"answer={self.answer!r}, "
            f"requested_model={self.requested_model!r}, "
            f"answered_model={self.answered_model!r}, "
            f"state_digest={self.state_digest!r}, "
            f"latency_ms={self.latency_ms!r}, "
            f"attempts={self.attempts!r}, "
            f"input_tokens={self.input_tokens!r}, "
            f"fallback_reason={self.fallback_reason!r}, "
            f"verification_state={self.verification_state!r}, "
            f"judgment_key={self.judgment_key!r}, "
            f"cache_hit={self.cache_hit!r}, "
            f"caller_scope={self.caller_scope!r}, "
            f"verification_detail={self.verification_detail!r}, "
            f"call_id={self.call_id!r}, "
            f"output_tokens={self.output_tokens!r}, "
            f"provider={self.provider!r}, "
            f"input_sha256={self.input_sha256!r}, "
            f"image_digests={self.image_digests!r}, "
            f"cost_usd_est={self.cost_usd_est!r}, "
            f"endpoint_url={self.endpoint_url!r}, "
            f"response_sha256={self.response_sha256!r}, "
            f"receipt_path={self.receipt_path!r}, "
            f"receipt_emitted={self.receipt_emitted!r}, "
            f"error_code={self.error_code!r}, "
            f"http_error_summary={self.http_error_summary!r}"
            f")"
        )
        return _redact_secrets(raw, extra_secrets=(env_key,) if env_key else ())


LOCAL_CONFIG_PATH = Path(".ops") / "fractalpus.local.json"


def _strip_key_value(raw: str) -> str:
    """Strip UTF-8 BOM and surrounding whitespace from a key string."""
    return raw.replace("\ufeff", "").strip()


def _read_key_file(file_path: str | os.PathLike[str]) -> str | None:
    """Safely read and sanitize a key from a file path, returning None on failure."""
    path = Path(file_path)
    try:
        if not path.is_file():
            return None
        cleaned = _strip_key_value(path.read_text(encoding="utf-8-sig"))
        return cleaned if cleaned else None
    except OSError as exc:
        logger.warning(
            "Failed to read JEV API key file %s: %s",
            path,
            type(exc).__name__,
        )
        return None


def _read_winreg_key(name: str = "JEV_API_KEY") -> str | None:
    """Safely read a user-scope environment variable from HKCU\\Environment on Windows."""
    if os.name != "nt":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            value, _reg_type = winreg.QueryValueEx(key, name)
        if isinstance(value, str):
            cleaned = _strip_key_value(value)
            return cleaned if cleaned else None
    except OSError:
        return None
    return None


def resolve_api_key(
    *,
    local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH,
) -> tuple[str | None, Literal["env", "env_file", "local_config", "winreg", "none"]]:
    """Resolve JEV_API_KEY in priority order: env > env_file > local_config > winreg > none."""
    raw_env_key = os.environ.get("JEV_API_KEY", "")
    if raw_env_key != "":
        env_key = _strip_key_value(raw_env_key)
        if env_key:
            return env_key, "env"
        return None, "none"

    env_file = _strip_key_value(os.environ.get("JEV_API_KEY_FILE", ""))
    if env_file:
        file_key = _read_key_file(env_file)
        if file_key:
            return file_key, "env_file"

    cfg_path = Path(local_config_path)
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(cfg, Mapping):
                pointer = cfg.get("jev_key_file")
                if isinstance(pointer, str) and pointer.strip():
                    local_key = _read_key_file(pointer.strip())
                    if local_key:
                        return local_key, "local_config"
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "Failed to load local JEV config %s: %s",
                cfg_path,
                type(exc).__name__,
            )

    reg_key = _read_winreg_key("JEV_API_KEY")
    if reg_key:
        return reg_key, "winreg"

    return None, "none"


def _get_api_key() -> str:
    """Read and sanitize the resolved API key without printing or logging."""
    key, _source = resolve_api_key()
    return key or ""


def is_configured(local_config_path: str | os.PathLike[str] | None = None) -> bool:
    """Return True if JEV_API_KEY resolves to a non-empty value."""
    if local_config_path is None:
        key, _source = resolve_api_key()
    else:
        key, _source = resolve_api_key(local_config_path=local_config_path)
    return key is not None


_AUTH_HEADER_RE = re.compile(r"(?i)authorization\s*(?::|%3a)[^\r\n]*")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)[^\s\"'&;,\]\)]+")


def _redact_secrets(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Redact raw/URL-encoded secrets, Authorization headers, and Bearer tokens."""
    redacted = text
    variants: list[str] = []
    seen: set[str] = set()
    for secret in extra_secrets:
        if not secret:
            continue
        for candidate in (
            secret,
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret),
        ):
            if candidate and candidate not in seen:
                seen.add(candidate)
                variants.append(candidate)
    variants.sort(key=len, reverse=True)
    for variant in variants:
        redacted = redacted.replace(variant, "[REDACTED]")
    redacted = _AUTH_HEADER_RE.sub("[REDACTED AUTH HEADER]", redacted)
    redacted = _BEARER_TOKEN_RE.sub("Bearer [REDACTED]", redacted)
    return redacted


def _redact_secret(text: str, secret: str) -> str:
    """Redact any occurrence of the API key or Bearer header from text."""
    return _redact_secrets(text, extra_secrets=(secret,) if secret else ())


_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset({
    "cookie",
    "cookies",
    "set-cookie",
    "set_cookie",
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "jwt",
    "bearer",
})
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_COOKIE_LINE_RE = re.compile(r"(?i)\b(?:set-)?cookie\s*:[^\r\n]*")
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api_key|apikey)\s*=\s*([^\s\"'&;,\]\)]+)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WIN_USER_PATH_RE = re.compile(r"(?i)([A-Z]:[\\/]+Users[\\/]+)([^\\/\s\"'&;,]+)")
_POSIX_USER_PATH_RE = re.compile(r"(/(?:Users|home)/)([^/\s\"'&;,]+)")


def scrub_egress_text(text: str, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub PII, secrets, cookies, tokens, and local user paths from outbound text."""
    if not text:
        return text
    out = _redact_secrets(text, extra_secrets=extra_secrets)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _COOKIE_LINE_RE.sub("[REDACTED_COOKIE]", out)
    out = _API_KEY_PREFIX_RE.sub("[REDACTED]", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)

    userprofile = os.environ.get("USERPROFILE", "")
    if userprofile:
        out = out.replace(userprofile, "<USERPROFILE>")
        out = out.replace(userprofile.replace("\\", "/"), "<USERPROFILE>")
    try:
        home_str = str(Path.home())
        if home_str:
            out = out.replace(home_str, "<USERPROFILE>")
            out = out.replace(home_str.replace("\\", "/"), "<USERPROFILE>")
    except Exception:
        pass
    out = _WIN_USER_PATH_RE.sub(r"\1<user>", out)
    out = _POSIX_USER_PATH_RE.sub(r"\1<user>", out)
    return out


def scrub_egress_payload(obj: Any, *, extra_secrets: Sequence[str] = ()) -> Any:
    """Recursively scrub sensitive keys and PII/secret strings without mutating inputs."""
    if isinstance(obj, str):
        return scrub_egress_text(obj, extra_secrets=extra_secrets)
    if isinstance(obj, Mapping):
        cleaned: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.strip().lower() in _SENSITIVE_KEY_NAMES:
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_egress_payload(v, extra_secrets=extra_secrets)
        return cleaned
    if isinstance(obj, list):
        return [scrub_egress_payload(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_egress_payload(item, extra_secrets=extra_secrets) for item in obj)
    return copy.deepcopy(obj)


def validate_capture_provenance(
    capture_provenance: str | None,
    *,
    state: Mapping[str, Any] | None = None,
    assets: Mapping[str, Any] | None = None,
    require_explicit: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Validate outbound capture provenance against ALLOWED_CAPTURE_PROVENANCES.

    Returns ``(ok, error_code, detail)``.
    """
    explicit_values: list[str] = []
    if capture_provenance is not None:
        if not isinstance(capture_provenance, str) or capture_provenance not in ALLOWED_CAPTURE_PROVENANCES:
            return False, "privacy_egress_blocked", f"disallowed capture_provenance: {capture_provenance!r}"
        explicit_values.append(capture_provenance)

    has_image_assets = False
    if isinstance(state, Mapping):
        if "capture_provenance" in state and state["capture_provenance"] is not None:
            st_prov = state["capture_provenance"]
            if not isinstance(st_prov, str) or st_prov not in ALLOWED_CAPTURE_PROVENANCES:
                return False, "privacy_egress_blocked", f"disallowed state capture_provenance: {st_prov!r}"
            explicit_values.append(st_prov)
        for src_key in ("capture_source", "capture_scope"):
            src_val = state.get(src_key)
            if isinstance(src_val, str) and src_val.strip().lower() in _DISALLOWED_CAPTURE_SOURCES:
                return False, "privacy_egress_blocked", f"disallowed {src_key}: {src_val!r}"

    if isinstance(assets, Mapping) and assets:
        for asset_id, spec in assets.items():
            if isinstance(spec, (bytes, bytearray)):
                has_image_assets = True
            elif isinstance(spec, Mapping):
                if spec.get("type") == "image":
                    has_image_assets = True
                if "capture_provenance" in spec and spec["capture_provenance"] is not None:
                    a_prov = spec["capture_provenance"]
                    if not isinstance(a_prov, str) or a_prov not in ALLOWED_CAPTURE_PROVENANCES:
                        return False, "privacy_egress_blocked", f"disallowed asset {asset_id!r} capture_provenance: {a_prov!r}"
                    explicit_values.append(a_prov)

    if require_explicit and has_image_assets and not explicit_values:
        return False, "privacy_egress_blocked", "missing required capture_provenance for image assets"
    return True, None, None


def _check_depth_and_finiteness(obj: Any, depth: int = 0) -> None:
    """Validate nesting depth and ensure all numeric values are finite."""
    if depth > MAX_NESTING_DEPTH:
        raise ValueError(f"nesting depth exceeds {MAX_NESTING_DEPTH}")
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return
    if isinstance(obj, (int, float)):
        if not math.isfinite(obj):
            raise ValueError("non-finite numeric value")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("mapping keys must be strings")
            _check_depth_and_finiteness(v, depth + 1)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _check_depth_and_finiteness(item, depth + 1)
        return
    raise ValueError(f"unsupported value type: {type(obj).__name__}")


def compute_state_digest(
    state: Mapping[str, Any],
    image_digests: Sequence[Mapping[str, Any]] | None = None,
) -> str:
    """Compute a canonical sorted-JSON SHA-256 hex digest for state (and optional image_digests)."""
    if image_digests:
        sorted_digests = sorted(
            (dict(d) for d in image_digests),
            key=lambda d: json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        )
        digest_input: Any = {"state": state, "image_digests": sorted_digests}
    else:
        digest_input = state
    canonical = json.dumps(
        digest_input,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_endpoint(base_url: str) -> str:
    """Return normalized scheme://host[:port]/v1/systemone without credentials or query."""
    parsed = urllib.parse.urlsplit(base_url.strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").lower()
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return f"{scheme}://{netloc}/v1/systemone"


def _canonicalize_question_preserving_choice_order(q_body: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize a question body while preserving choice criteria order."""
    out = copy.deepcopy(dict(q_body))
    if out.get("type") == "choice" and "criteria" in out:
        criteria = out["criteria"]
        if isinstance(criteria, Mapping):
            out["criteria"] = [[k, v] for k, v in criteria.items()]
        elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
            out["criteria"] = list(criteria)
    return out


def compute_judgment_cache_key(
    state: Mapping[str, Any] | None = None,
    questions: Sequence[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] = (),
    *,
    state_digest: str | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    long_context: bool = False,
    verify_order: bool = False,
    caller_scope: str | None = None,
    rubric_version: str | None = None,
    evidence_id: str | None = None,
    region_revision: str | None = None,
    assets: Mapping[str, Any] | None = None,
    enable_images: bool = False,
) -> str:
    """Compute a versioned, order-preserving judgment cache key."""
    if state_digest is None:
        if state is None:
            raise ValueError("either state or state_digest must be provided")
        state_digest = compute_state_digest(state)
    assets_copy: dict[str, Any] | None = None
    if assets is not None:
        if not isinstance(assets, Mapping):
            raise TypeError("assets must be a mapping")
        if assets:
            assets_copy = copy.deepcopy(dict(assets))
    effective_scope = _DEFAULT_CALLER_SCOPE if caller_scope is None else str(caller_scope)
    q_entries: list[dict[str, Any]] = []
    if isinstance(questions, Mapping):
        for qid, q_body in questions.items():
            q_entries.append({
                "id": str(qid),
                "payload": _canonicalize_question_preserving_choice_order(q_body),
            })
    else:
        for idx, q in enumerate(questions):
            q_copy = copy.deepcopy(dict(q))
            qid = str(q_copy.pop("id", f"q_{idx}"))
            q_entries.append({
                "id": qid,
                "payload": _canonicalize_question_preserving_choice_order(q_copy),
            })

    key_material: dict[str, Any] = {
        "v": 2,
        "state_digest": state_digest,
        "evidence_id": evidence_id,
        "region_revision": region_revision,
        "model": model,
        "endpoint": _normalize_endpoint(base_url),
        "long_context": bool(long_context),
        "verify_order": bool(verify_order),
        "rubric_version": rubric_version,
        "caller_scope": effective_scope,
        "questions": q_entries,
    }
    if assets_copy:
        key_material["assets"] = assets_copy
    if bool(enable_images):
        key_material["enable_images"] = True
    canonical = json.dumps(
        key_material,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"jev:judgment:v2:{digest}"


_VALID_IMAGE_FORMATS = frozenset({"png", "jpg", "jpeg", "bmp"})
_BOX_COORD_KEYS = ("top", "bottom", "left", "right")


def _detect_image_format(raw_bytes: bytes) -> str:
    """Detect image format from magic bytes, falling back to 'png'."""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if raw_bytes.startswith(b"BM"):
        return "bmp"
    return "png"


def _parse_image_dimensions_stdlib(raw_bytes: bytes) -> tuple[int, int] | None:
    """Inspect image dimensions using stdlib header parsers in jev_receipts."""
    return (
        _receipts_mod._parse_png_dimensions(raw_bytes)
        or _receipts_mod._parse_jpeg_dimensions(raw_bytes)
        or _receipts_mod._parse_bmp_dimensions(raw_bytes)
    )


_SENSITIVE_UI_TEXT_RE = re.compile(r"(?i)\b(?:password|passwd|payment|credit[_\s-]?card|cvv|ssn)\b")
_PAYMENT_TEXT_RE = re.compile(r"(?i)\b(?:payment|credit[_\s-]?card|cvv|ssn)\b")


def _normalize_mask_rects(mask_rects: Sequence[Any] | None) -> list[tuple[int, int, int, int]]:
    """Normalize mask rectangles from tuples, xywh dicts, ltrb dicts, or UI element dicts."""
    if not mask_rects:
        return []
    out: list[tuple[int, int, int, int]] = []
    for item in mask_rects:
        if isinstance(item, (tuple, list)) and len(item) == 4:
            x, y, w, h = (int(item[0]), int(item[1]), int(item[2]), int(item[3]))
            if w > 0 and h > 0:
                out.append((x, y, x + w, y + h))
            continue
        if not isinstance(item, Mapping):
            continue
        has_ui_meta = any(
            k in item for k in ("IsPassword", "is_password", "input_type", "kind", "role", "label", "name", "automation_id")
        )
        if has_ui_meta:
            meta_text = " ".join(
                str(item.get(k, "")) for k in ("kind", "role", "label", "name", "automation_id", "type", "input_type")
            )
            is_pw_flag = item.get("IsPassword") if "IsPassword" in item else item.get("is_password")
            is_pw_type = str(item.get("type", "")).lower() == "password" or str(item.get("input_type", "")).lower() == "password"
            is_payment = bool(_PAYMENT_TEXT_RE.search(meta_text))
            if is_pw_flag is False and not is_payment:
                continue
            if not (is_pw_flag is True or is_pw_type or _SENSITIVE_UI_TEXT_RE.search(meta_text)):
                continue
        if all(k in item for k in ("left", "top", "right", "bottom")):
            x0, y0, x1, y1 = int(item["left"]), int(item["top"]), int(item["right"]), int(item["bottom"])
            if x1 > x0 and y1 > y0:
                out.append((x0, y0, x1, y1))
        elif all(k in item for k in ("x", "y")) and ("w" in item or "width" in item) and ("h" in item or "height" in item):
            x0 = int(item["x"])
            y0 = int(item["y"])
            w = int(item.get("w", item.get("width", 0)))
            h = int(item.get("h", item.get("height", 0)))
            if w > 0 and h > 0:
                out.append((x0, y0, x0 + w, y0 + h))
    return out


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _mask_png_stdlib(raw_bytes: bytes, rects: Sequence[tuple[int, int, int, int]]) -> tuple[bytes, int]:
    """Pure-stdlib PNG RGB/RGBA #000000 rectangle masking fallback."""
    if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw_bytes, 0
    pos = 8
    width = height = bit_depth = color_type = 0
    idat = bytearray()
    while pos + 8 <= len(raw_bytes):
        length = struct.unpack(">I", raw_bytes[pos : pos + 4])[0]
        ctype = raw_bytes[pos + 4 : pos + 8]
        cdata = raw_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(cdata) >= 13:
            width, height, bit_depth, color_type = struct.unpack(">IIBB", cdata[:10])
        elif ctype == b"IDAT":
            idat.extend(cdata)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6) or width <= 0 or height <= 0:
        return raw_bytes, 0
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    raw = bytearray(zlib.decompress(bytes(idat)))
    rows: list[bytearray] = []
    idx = 0
    for _y in range(height):
        ftype = raw[idx]
        idx += 1
        if ftype != 0:
            return raw_bytes, 0
        rows.append(raw[idx : idx + stride])
        idx += stride
    masked = 0
    for x0, y0, x1, y1 in rects:
        cx0 = max(0, min(width, x0))
        cx1 = max(0, min(width, x1))
        cy0 = max(0, min(height, y0))
        cy1 = max(0, min(height, y1))
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        masked += 1
        for y in range(cy0, cy1):
            row = rows[y]
            for x in range(cx0, cx1):
                off = x * bpp
                row[off] = 0
                row[off + 1] = 0
                row[off + 2] = 0
    if masked == 0:
        return raw_bytes, 0
    rebuilt = bytearray()
    for row in rows:
        rebuilt.append(0)
        rebuilt.extend(row)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    out = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(rebuilt))) + _png_chunk(b"IEND", b"")
    return out, masked


def mask_sensitive_image_rects(
    raw_bytes: bytes,
    mask_rects: Sequence[Any] | None,
) -> tuple[bytes, int]:
    """Fill matched sensitive rectangles with solid #000000 (RGB 0,0,0)."""
    rects = _normalize_mask_rects(mask_rects)
    if not rects:
        return raw_bytes, 0
    try:
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except ImportError:
        return _mask_png_stdlib(raw_bytes, rects)

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            rgb = img.convert("RGB")
            draw = ImageDraw.Draw(rgb)
            w, h = rgb.size
            masked = 0
            for x0, y0, x1, y1 in rects:
                cx0 = max(0, min(w, x0))
                cx1 = max(0, min(w, x1))
                cy0 = max(0, min(h, y0))
                cy1 = max(0, min(h, y1))
                if cx1 <= cx0 or cy1 <= cy0:
                    continue
                draw.rectangle([cx0, cy0, cx1 - 1, cy1 - 1], fill=(0, 0, 0))
                masked += 1
            if masked == 0:
                return raw_bytes, 0
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            return buf.getvalue(), masked
    except Exception:
        return _mask_png_stdlib(raw_bytes, rects)


def prepare_vision_image_bytes(
    raw_bytes: bytes,
    *,
    max_width: int = DEFAULT_VISION_MAX_DIM,
    max_height: int = DEFAULT_VISION_MAX_DIM,
    min_dim_after_resize: int = DEFAULT_VISION_MIN_DIM,
    wire_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Prepare raw image bytes for vision API calls with masking, downscale, letterboxing & JPEG q80."""
    working_bytes = raw_bytes
    masked_count = 0
    if mask_rects:
        working_bytes, masked_count = mask_sensitive_image_rects(working_bytes, mask_rects)
    want_jpeg = wire_format is not None and wire_format.strip().lower() in ("jpeg", "jpg")
    fmt = _detect_image_format(working_bytes)
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        dims = _parse_image_dimensions_stdlib(working_bytes)
        dims_list = [int(dims[0]), int(dims[1])] if dims is not None else None
        return {
            "wire_bytes": working_bytes,
            "format": fmt,
            "resized": False,
            "masked_rects_count": masked_count,
            "original_dimensions": dims_list,
            "sent_dimensions": list(dims_list) if dims_list is not None else None,
            "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
        }

    try:
        with Image.open(io.BytesIO(working_bytes)) as img:
            orig_w, orig_h = int(img.size[0]), int(img.size[1])
            if orig_w <= 0 or orig_h <= 0:
                return {
                    "wire_bytes": working_bytes,
                    "format": fmt,
                    "resized": False,
                    "masked_rects_count": masked_count,
                    "original_dimensions": None,
                    "sent_dimensions": None,
                    "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
                }
            needs_resize = orig_w > max_width or orig_h > max_height
            if not needs_resize and not want_jpeg and masked_count == 0:
                return {
                    "wire_bytes": raw_bytes,
                    "format": fmt,
                    "resized": False,
                    "masked_rects_count": 0,
                    "original_dimensions": [orig_w, orig_h],
                    "sent_dimensions": [orig_w, orig_h],
                    "transcoded_sha256": None,
                }

            img.load()
            has_alpha = (
                img.mode in ("RGBA", "LA", "PA", "RGBa", "La")
                or (img.mode == "P" and "transparency" in img.info)
            )
            if has_alpha:
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb_img = bg
            else:
                rgb_img = img.convert("RGB")

            if needs_resize:
                scale = min(max_width / orig_w, max_height / orig_h)
                scaled_w = max(1, min(max_width, int(round(orig_w * scale))))
                scaled_h = max(1, min(max_height, int(round(orig_h * scale))))
                resampling_ns = getattr(Image, "Resampling", Image)
                resized_img = rgb_img.resize((scaled_w, scaled_h), resampling_ns.LANCZOS)
                if scaled_w < min_dim_after_resize or scaled_h < min_dim_after_resize:
                    final_w = max(scaled_w, min_dim_after_resize)
                    final_h = max(scaled_h, min_dim_after_resize)
                    canvas = Image.new("RGB", (final_w, final_h), (255, 255, 255))
                    canvas.paste(resized_img, (0, 0))
                    out_img = canvas
                else:
                    final_w, final_h = scaled_w, scaled_h
                    out_img = resized_img
            else:
                final_w, final_h = orig_w, orig_h
                out_img = rgb_img

            buf = io.BytesIO()
            if want_jpeg:
                out_img.save(buf, format="JPEG", quality=int(jpeg_quality))
                out_fmt = "jpeg"
            else:
                out_img.save(buf, format="PNG")
                out_fmt = "png"
            wire_bytes = buf.getvalue()
            return {
                "wire_bytes": wire_bytes,
                "format": out_fmt,
                "resized": needs_resize,
                "masked_rects_count": masked_count,
                "original_dimensions": [orig_w, orig_h],
                "sent_dimensions": [final_w, final_h],
                "transcoded_sha256": hashlib.sha256(wire_bytes).hexdigest(),
            }
    except Exception:
        dims = _parse_image_dimensions_stdlib(working_bytes)
        dims_list = [int(dims[0]), int(dims[1])] if dims is not None else None
        return {
            "wire_bytes": working_bytes,
            "format": fmt,
            "resized": False,
            "masked_rects_count": masked_count,
            "original_dimensions": dims_list,
            "sent_dimensions": list(dims_list) if dims_list is not None else None,
            "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
        }


def _normalize_assets(
    assets: Mapping[str, Any] | None,
    *,
    wire_image_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> tuple[dict[str, Any] | None, tuple[dict[str, Any], ...]]:
    """Normalize raw-bytes or mapping image assets into (wire_assets, image_digests)."""
    if assets is None:
        return None, ()
    if not isinstance(assets, Mapping):
        raise TypeError("assets must be a mapping")
    wire_assets: dict[str, Any] = {}
    digests: list[dict[str, Any]] = []
    for asset_id, asset_val in assets.items():
        if isinstance(asset_val, (bytes, bytearray)):
            raw_bytes = bytes(asset_val)
            digest = compute_image_digest(raw_bytes, str(asset_id))
            prep = prepare_vision_image_bytes(
                raw_bytes,
                wire_format=wire_image_format,
                jpeg_quality=jpeg_quality,
                mask_rects=mask_rects,
            )
            if prep["original_dimensions"] is not None:
                digest["original_dimensions"] = prep["original_dimensions"]
            if prep["sent_dimensions"] is not None:
                digest["sent_dimensions"] = prep["sent_dimensions"]
            if prep.get("masked_rects_count", 0) > 0:
                digest["masked_rects_count"] = prep["masked_rects_count"]
            if prep["transcoded_sha256"] is not None:
                digest["transcoded_sha256"] = prep["transcoded_sha256"]
                wire_fmt = prep["format"]
                wire_b64 = base64.b64encode(prep["wire_bytes"]).decode("ascii")
            else:
                wire_fmt = _detect_image_format(raw_bytes)
                wire_b64 = base64.b64encode(raw_bytes).decode("ascii")
            digests.append(digest)
            wire_assets[asset_id] = {
                "type": "image",
                "format": wire_fmt,
                "data_base64": wire_b64,
            }
        elif isinstance(asset_val, Mapping):
            spec = copy.deepcopy(dict(asset_val))
            wire_assets[asset_id] = spec
            if spec.get("type") == "image":
                data_b64 = spec.get("data_base64")
                if (
                    isinstance(data_b64, str)
                    and data_b64
                    and not data_b64.lstrip().lower().startswith("data:")
                    and not any(ch.isspace() for ch in data_b64)
                ):
                    try:
                        raw_bytes = base64.b64decode(data_b64.encode("ascii"), validate=True)
                    except (UnicodeEncodeError, ValueError, binascii.Error):
                        raw_bytes = None
                    if raw_bytes is not None:
                        digest = compute_image_digest(
                            raw_bytes,
                            str(asset_id),
                            padded_from_px=spec.get("padded_from_px"),
                            tile_bbox_px=spec.get("tile_bbox_px"),
                        )
                        prep = prepare_vision_image_bytes(
                            raw_bytes,
                            wire_format=wire_image_format,
                            jpeg_quality=jpeg_quality,
                            mask_rects=mask_rects,
                        )
                        if prep["original_dimensions"] is not None:
                            digest["original_dimensions"] = prep["original_dimensions"]
                        if prep["sent_dimensions"] is not None:
                            digest["sent_dimensions"] = prep["sent_dimensions"]
                        if prep.get("masked_rects_count", 0) > 0:
                            digest["masked_rects_count"] = prep["masked_rects_count"]
                        if prep["transcoded_sha256"] is not None:
                            digest["transcoded_sha256"] = prep["transcoded_sha256"]
                            spec["format"] = prep["format"]
                            spec["data_base64"] = base64.b64encode(prep["wire_bytes"]).decode("ascii")
                        digests.append(digest)
        else:
            wire_assets[asset_id] = copy.deepcopy(asset_val)
    return wire_assets, tuple(digests)


def estimate_vision_request_tokens(
    state: Mapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]],
    image_digests: Sequence[Mapping[str, Any]],
) -> int:
    """Estimate input token count for a vision evaluation request."""
    total = 0
    for digest in image_digests:
        w: Any = None
        h: Any = None
        sent_dims = digest.get("sent_dimensions")
        if (
            isinstance(sent_dims, Sequence)
            and not isinstance(sent_dims, (str, bytes))
            and len(sent_dims) == 2
        ):
            w, h = sent_dims[0], sent_dims[1]
        else:
            w, h = digest.get("width_px"), digest.get("height_px")
        if (
            isinstance(w, int)
            and not isinstance(w, bool)
            and isinstance(h, int)
            and not isinstance(h, bool)
            and w > 0
            and h > 0
        ):
            total += math.ceil((w * h) / 160.0)
    serialized = json.dumps(
        {"state": state, "questions": questions_map},
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    total += math.ceil(len(serialized) / 3.0)
    for q in questions_map.values():
        q_type = q.get("type") if isinstance(q, Mapping) else None
        total += 240 if q_type in ("box", "choice") else 180
    return int(total)


def plan_vision_question_batches(
    state: Mapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]],
    image_digests: Sequence[Mapping[str, Any]],
    *,
    max_questions_per_batch: int = DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH,
    max_input_tokens: int = DEFAULT_VISION_MAX_INPUT_TOKENS,
) -> list[dict[str, dict[str, Any]]]:
    """Greedily partition ordered questions into token-bounded vision batches."""
    if len(questions_map) <= 1:
        return [copy.deepcopy({str(k): dict(v) for k, v in questions_map.items()})] if questions_map else [{}]
    effective_max_q = max(1, int(max_questions_per_batch))
    batches: list[dict[str, dict[str, Any]]] = []
    current: dict[str, dict[str, Any]] = {}
    for qid, q_body in questions_map.items():
        qid_s = str(qid)
        q_copy = copy.deepcopy(dict(q_body))
        if current:
            candidate = dict(current)
            candidate[qid_s] = q_copy
            if (
                len(current) >= effective_max_q
                or estimate_vision_request_tokens(state, candidate, image_digests) > max_input_tokens
            ):
                batches.append(current)
                current = {}
        current[qid_s] = q_copy
    if current:
        batches.append(current)
    return batches


def _validate_assets_mapping(assets: Any) -> None:
    """Validate multimodal image assets mapping without echoing raw base64 payloads."""
    if not isinstance(assets, Mapping):
        raise ValueError("assets must be a mapping")
    for asset_id, asset_spec in assets.items():
        if not isinstance(asset_id, str) or not asset_id.strip():
            raise ValueError("asset id must be a non-empty string")
        if not isinstance(asset_spec, Mapping):
            raise ValueError(f"asset {asset_id!r} must be a mapping")
        if asset_spec.get("type") != "image":
            raise ValueError(f"asset {asset_id!r} must have type 'image'")
        fmt = asset_spec.get("format")
        if not isinstance(fmt, str) or fmt not in _VALID_IMAGE_FORMATS:
            raise ValueError(f"asset {asset_id!r} format must be one of png, jpg, jpeg")
        data_b64 = asset_spec.get("data_base64")
        if not isinstance(data_b64, str) or not data_b64:
            raise ValueError(f"asset {asset_id!r} data_base64 must be a non-empty string")
        if data_b64.lstrip().lower().startswith("data:"):
            raise ValueError(f"asset {asset_id!r} data_base64 must not include a data URI prefix")
        if any(ch.isspace() for ch in data_b64):
            raise ValueError(f"asset {asset_id!r} data_base64 must not contain whitespace")
        try:
            base64.b64decode(data_b64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, ValueError, binascii.Error):
            raise ValueError(f"asset {asset_id!r} data_base64 is not valid base64") from None


def validate_request_payload(payload: Mapping[str, Any]) -> bytes:
    """Validate request hygiene and return UTF-8 JSON bytes without BOM."""
    _check_depth_and_finiteness(payload, depth=0)
    if "assets" in payload:
        _validate_assets_mapping(payload["assets"])
    questions_node = payload.get("questions")
    if isinstance(questions_node, Mapping):
        for qid, q_body in questions_node.items():
            if not isinstance(q_body, Mapping):
                raise ValueError(f"question {qid!r} must be a mapping")
            q_type = q_body.get("type")
            if q_type is not None and q_type not in {"noul", "choice", "score", "box"}:
                raise ValueError(f"question {qid!r} has unsupported type: {q_type!r}")
            if q_type == "choice" and "criteria" in q_body:
                criteria = q_body["criteria"]
                if not isinstance(criteria, Mapping) or not criteria:
                    raise ValueError(
                        f"question {qid!r} choice criteria must be a non-empty mapping"
                    )
    encoded_str = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    if encoded_str.startswith("\ufeff"):
        raise ValueError("request payload must not start with UTF-8 BOM")
    raw_bytes = encoded_str.encode("utf-8")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("request payload must not contain UTF-8 BOM")
    if len(raw_bytes) > MAX_BODY_BYTES:
        raise ValueError(f"request body exceeds {MAX_BODY_BYTES} bytes")
    return raw_bytes


def _validate_probability_range(value: Any, label: str) -> None:
    """Ensure a probability or noul value is a finite number in [0.0, 1.0]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a numeric value")
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if value < 0.0 or value > 1.0:
        raise ValueError(f"{label} must be within [0.0, 1.0]")


def _validate_box_mapping(box_obj: Any, label: str) -> None:
    """Ensure a box answer mapping has valid normalized coordinates in [0.0, 1.0]."""
    if not isinstance(box_obj, Mapping):
        raise ValueError(f"{label} must be a mapping")
    for key in _BOX_COORD_KEYS:
        if key not in box_obj:
            raise ValueError(f"{label} missing required key: {key}")
        _validate_probability_range(box_obj[key], f"{label}.{key}")
    if box_obj["top"] > box_obj["bottom"]:
        raise ValueError(f"{label}.top must be <= {label}.bottom")
    if box_obj["left"] > box_obj["right"]:
        raise ValueError(f"{label}.left must be <= {label}.right")
    if "confidence" in box_obj:
        _validate_probability_range(box_obj["confidence"], f"{label}.confidence")


def _validate_answers_node(node: Any) -> None:
    """Recursively validate probability, noul, and box ranges in response answers."""
    if isinstance(node, Mapping):
        if all(key in node for key in _BOX_COORD_KEYS):
            _validate_box_mapping(node, "box")
        if "box" in node and "confidence" in node:
            _validate_probability_range(node["confidence"], "box.confidence")
        for k, v in node.items():
            if k == "box":
                if isinstance(v, Mapping):
                    _validate_box_mapping(v, "box")
                elif (
                    isinstance(v, list)
                    and len(v) == 4
                    and all(
                        isinstance(x, (int, float))
                        and not isinstance(x, bool)
                        and math.isfinite(x)
                        for x in v
                    )
                ):
                    pass
                else:
                    _validate_box_mapping(v, "box")
            elif k == "noul":
                _validate_probability_range(v, "noul")
            elif k == "probabilities" and isinstance(v, Mapping):
                for opt, prob in v.items():
                    _validate_probability_range(prob, f"probabilities[{opt}]")
            elif k == "probabilities" and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                for idx, prob in enumerate(v):
                    _validate_probability_range(prob, f"probabilities[{idx}]")
            elif k == "probability":
                _validate_probability_range(v, "probability")
            else:
                _validate_answers_node(v)
    elif isinstance(node, list):
        for item in node:
            _validate_answers_node(item)


def validate_response_payload(data: Any) -> dict[str, Any]:
    """Validate response structure, model field, finiteness, and probability bounds."""
    if not isinstance(data, Mapping):
        raise ValueError("response must be a JSON object")
    if "model" not in data or "answers" not in data:
        raise ValueError("response missing required keys: model, answers")
    model = data["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("response 'model' must be a non-empty string")
    _check_depth_and_finiteness(data, depth=0)
    _validate_answers_node(data["answers"])
    return dict(data)


def _extract_input_tokens(data: Mapping[str, Any]) -> int | None:
    """Extract input token count from common usage shapes if present."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        for key in ("input_tokens", "prompt_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _extract_output_tokens(data: Mapping[str, Any]) -> int | None:
    """Extract output token count from common usage shapes if present."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        for key in ("output_tokens", "completion_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _estimate_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Deterministic TypeSafe Std 2027 USD cost estimate from token counts."""
    if estimate_hosted_jev_cost_usd is None:
        return None
    return estimate_hosted_jev_cost_usd(input_tokens, output_tokens, cache_hit=cache_hit)


def _sha256_json(obj: Any) -> str:
    """Compute canonical JSON SHA-256 hex digest for receipt linkage."""
    canonical = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_http_error_summary(
    exc: urllib.error.HTTPError,
    *,
    extra_secrets: Sequence[str] = (),
) -> str | None:
    """Read a bounded (<=4096B), UTF-8-decoded, redacted summary from an HTTPError body."""
    try:
        raw = exc.read(4096)
    except Exception:
        return None
    if not raw:
        return None
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)[:4096]
    return redact_error_summary(text, max_len=240, extra_secrets=extra_secrets)


def _parse_retry_after(headers: Any) -> float | None:
    """Parse numeric Retry-After header seconds if present."""
    if headers is None:
        return None
    raw = None
    if hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        delay = float(str(raw).strip())
        if math.isfinite(delay) and delay >= 0.0:
            return delay
    except ValueError:
        return None
    return None


def _normalize_choice_criteria_body(q_body: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a question body, normalizing sequence choice.criteria to an ordered dict."""
    out = copy.deepcopy(dict(q_body))
    if out.get("type") == "choice" and "criteria" in out:
        criteria = out["criteria"]
        if isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
            out["criteria"] = {str(item): str(item) for item in criteria}
    return out


def _build_systemone_payload(
    model: str,
    state: Mapping[str, Any],
    normalized_questions: Mapping[str, Mapping[str, Any]],
    *,
    assets: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the System-1 wire payload preserving exact dict insertion order."""
    payload: dict[str, Any] = {
        "model": model,
        "state": scrub_egress_payload(dict(state)),
        "questions": {
            str(qid): scrub_egress_payload(_normalize_choice_criteria_body(q_body))
            for qid, q_body in normalized_questions.items()
        },
    }
    if assets:
        payload["assets"] = copy.deepcopy(dict(assets))
    return payload


def _normalize_questions_map(questions: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Deep-copy a sequence of question dicts into an ordered {id: body} map."""
    questions_map: dict[str, dict[str, Any]] = {}
    for idx, q in enumerate(questions):
        q_copy = copy.deepcopy(dict(q))
        qid = str(q_copy.pop("id", f"q_{idx}"))
        questions_map[qid] = q_copy
    return questions_map


def _rotate_choice_questions(
    questions: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Cyclically rotate criteria order for choice questions.

    Returns ``(rotated_questions, did_rotate, has_single_choice)``.
    Supports both Mapping and Sequence (non-str/bytes) criteria.
    Non-choice questions are preserved verbatim.
    """
    rotated: list[dict[str, Any]] = []
    did_rotate = False
    has_single_choice = False
    for q in questions:
        q_copy = copy.deepcopy(dict(q))
        if q_copy.get("type") == "choice":
            criteria = q_copy.get("criteria")
            if isinstance(criteria, Mapping):
                items = list(criteria.items())
                if len(items) >= 2:
                    q_copy["criteria"] = dict(items[1:] + items[:1])
                    did_rotate = True
                else:
                    has_single_choice = True
            elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
                seq = list(criteria)
                if len(seq) >= 2:
                    q_copy["criteria"] = seq[1:] + seq[:1]
                    did_rotate = True
                else:
                    has_single_choice = True
        rotated.append(q_copy)
    return rotated, did_rotate, has_single_choice


def _extract_choice_picks(
    answers: Any,
    *,
    rotated_seq_lengths: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Extract selected choice values per question id for order comparison.

    When ``rotated_seq_lengths`` is provided and a choice pick is a positional
    integer index on a rotated sequence, maps ``(idx + 1) % n`` back to the
    original semantic option index before comparison.
    """
    picks: dict[str, Any] = {}

    def _maybe_unrotate(qid: str, pick: Any) -> Any:
        if (
            rotated_seq_lengths
            and qid in rotated_seq_lengths
            and isinstance(pick, int)
            and not isinstance(pick, bool)
        ):
            n = rotated_seq_lengths[qid]
            if n >= 2:
                return (pick + 1) % n
        return pick

    if isinstance(answers, Mapping):
        for qid, val in answers.items():
            key = str(qid)
            if isinstance(val, Mapping):
                if "choice" in val:
                    picks[key] = _maybe_unrotate(key, val["choice"])
                elif "answer" in val:
                    picks[key] = _maybe_unrotate(key, val["answer"])
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[key] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                key = str(val.get("id", idx))
                if "choice" in val:
                    picks[key] = _maybe_unrotate(key, val["choice"])
                elif "answer" in val:
                    picks[key] = _maybe_unrotate(key, val["answer"])
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[key] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    return picks


def _extract_answer_qids(answers: Any) -> set[str]:
    """Extract all question ids present in a response answers object."""
    qids: set[str] = set()
    if isinstance(answers, Mapping):
        for qid in answers.keys():
            qids.add(str(qid))
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                qids.add(str(val.get("id", idx)))
    return qids


def _send_json_request_raw(
    req: urllib.request.Request,
    *,
    timeout_s: float,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any], Any, bytes]:
    """Execute an HTTP request, parse UTF-8 JSON without BOM, and return raw bytes."""
    open_fn = opener if opener is not None else urllib.request.urlopen
    with open_fn(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
        headers = getattr(resp, "headers", None)
    if isinstance(raw_bytes, str):
        raw_text = raw_bytes
        raw_bytes = raw_text.encode("utf-8")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("response contains UTF-8 BOM")
    text = raw_bytes.decode("utf-8")
    if text.startswith("\ufeff"):
        raise ValueError("response contains UTF-8 BOM")
    parsed = json.loads(text)
    return parsed, headers, raw_bytes


def _send_json_request(
    req: urllib.request.Request,
    *,
    timeout_s: float,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any], Any]:
    """Execute an HTTP request and parse UTF-8 JSON without BOM."""
    parsed, headers, _raw_bytes = _send_json_request_raw(req, timeout_s=timeout_s, opener=opener)
    return parsed, headers


def _execute_post_with_retry(
    *,
    url: str,
    body_bytes: bytes,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any] | None, int, DecisionStatus, str | None, str | None, str | None]:
    """POST JSON payload with retry/backoff rules for 429 and 529.

    Returns ``(validated_json, attempts, status, fallback_reason, http_error_summary, response_sha256)``.
    """
    attempts = 0
    max_attempts = max(1, max(0, int(max_retries)) + 1)
    extra = (secret,) if secret else ()

    while attempts < max_attempts:
        attempts += 1
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            parsed, _resp_headers, raw_bytes = _send_json_request_raw(req, timeout_s=timeout_s, opener=opener)
            validated = validate_response_payload(parsed)
            return validated, attempts, "ok", None, None, hashlib.sha256(raw_bytes).hexdigest()
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 0)
            if code in _NON_RETRYABLE_INVALID_STATUSES:
                err_summary = _read_http_error_summary(exc, extra_secrets=extra)
                return None, attempts, "invalid", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
            if code == 401:
                err_summary = _read_http_error_summary(exc, extra_secrets=extra)
                return None, attempts, "unavailable", "auth_failed", err_summary, None
            if code in _RETRYABLE_STATUSES:
                if attempts < max_attempts:
                    retry_after = _parse_retry_after(getattr(exc, "headers", None))
                    backoff = retry_after if retry_after is not None else min(4.0, 0.25 * (2 ** (attempts - 1)))
                    if backoff > 0:
                        time.sleep(backoff)
                    continue
                err_summary = _read_http_error_summary(exc, extra_secrets=extra)
                return None, attempts, "unavailable", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
            err_summary = _read_http_error_summary(exc, extra_secrets=extra)
            return None, attempts, "unavailable", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
        except (TimeoutError, http.client.IncompleteRead):
            return None, attempts, "unavailable", "network_error", None, None
        except (urllib.error.URLError, ConnectionError, OSError, http.client.RemoteDisconnected):
            if attempts < max_attempts:
                backoff = min(4.0, 0.25 * (2 ** (attempts - 1)))
                if backoff > 0:
                    time.sleep(backoff)
                continue
            return None, attempts, "unavailable", "network_error", None, None
        except http.client.HTTPException:
            return None, attempts, "unavailable", "network_error", None, None
        except (ValueError, json.JSONDecodeError) as exc:
            reason = _redact_secrets(str(exc), extra_secrets=extra)
            return None, attempts, "invalid", _redact_secrets(
                f"invalid_response: {reason[:120]}",
                extra_secrets=extra,
            ), None, None

    return None, attempts, "unavailable", "retry_exhausted", None, None


def _is_max_tokens_exceeded(
    status: DecisionStatus,
    fallback_reason: str | None,
    http_error_summary: str | None,
) -> bool:
    """Return True for a non-retryable HTTP 400 max_tokens_exceeded error."""
    return (
        status == "invalid"
        and fallback_reason == "http_400"
        and isinstance(http_error_summary, str)
        and "max_tokens_exceeded" in http_error_summary.lower()
    )


def _execute_batch_with_bisection(
    *,
    model: str,
    state: Mapping[str, Any],
    batch_qmap: Mapping[str, Mapping[str, Any]],
    wire_assets: Mapping[str, Any] | None,
    url: str,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
    prevalidated_bytes: bytes | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Execute a question batch, recursively bisecting on HTTP 400 max_tokens_exceeded.

    Returns ``(all_ok, records)`` where ``records`` contains every HTTP call executed
    (including failed calls prior to bisection) in execution order.
    """
    extra = (secret,) if secret else ()
    if prevalidated_bytes is not None:
        batch_bytes = prevalidated_bytes
    else:
        batch_payload = _build_systemone_payload(model, state, batch_qmap, assets=wire_assets)
        try:
            batch_bytes = validate_request_payload(batch_payload)
        except (TypeError, ValueError) as exc:
            redacted_exc = _redact_secrets(str(exc), extra_secrets=extra)
            return False, [
                {
                    "qmap": dict(batch_qmap),
                    "validated": None,
                    "attempts": 0,
                    "status": "invalid",
                    "fallback_reason": f"invalid_request: {redacted_exc[:120]}",
                    "http_error_summary": None,
                    "raw_response_sha256": None,
                    "input_sha256": None,
                    "latency_ms": 0,
                    "input_tokens": None,
                    "output_tokens": None,
                    "call_id": generate_uuidv7(),
                }
            ]

    batch_input_sha = hashlib.sha256(batch_bytes).hexdigest()
    batch_t0 = time.monotonic()
    validated, attempts, status, fallback_reason, http_error_summary, raw_resp_sha = _execute_post_with_retry(
        url=url,
        body_bytes=batch_bytes,
        headers=headers,
        timeout_s=timeout_s,
        max_retries=max_retries,
        secret=secret,
        opener=opener,
    )
    batch_elapsed = int((time.monotonic() - batch_t0) * 1000)
    record: dict[str, Any] = {
        "qmap": dict(batch_qmap),
        "validated": validated,
        "attempts": attempts,
        "status": status,
        "fallback_reason": fallback_reason,
        "http_error_summary": http_error_summary,
        "raw_response_sha256": raw_resp_sha,
        "input_sha256": batch_input_sha,
        "latency_ms": batch_elapsed,
        "input_tokens": _extract_input_tokens(validated) if isinstance(validated, Mapping) else None,
        "output_tokens": _extract_output_tokens(validated) if isinstance(validated, Mapping) else None,
        "call_id": generate_uuidv7(),
    }

    if status == "ok" and validated is not None:
        return True, [record]

    if _is_max_tokens_exceeded(status, fallback_reason, http_error_summary) and len(batch_qmap) > 1:
        items = list(batch_qmap.items())
        mid = len(items) // 2
        left_qmap = dict(items[:mid])
        right_qmap = dict(items[mid:])
        left_ok, left_records = _execute_batch_with_bisection(
            model=model,
            state=state,
            batch_qmap=left_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
        )
        if not left_ok:
            return False, [record, *left_records]
        right_ok, right_records = _execute_batch_with_bisection(
            model=model,
            state=state,
            batch_qmap=right_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
        )
        return right_ok, [record, *left_records, *right_records]

    return False, [record]


def _execute_batches_with_bisection(
    *,
    model: str,
    state: Mapping[str, Any],
    batches: Sequence[Mapping[str, Mapping[str, Any]]],
    wire_assets: Mapping[str, Any] | None,
    url: str,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
    single_prevalidated_bytes: bytes | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Execute one or more planned question batches with reactive bisection."""
    all_records: list[dict[str, Any]] = []
    use_prevalidated = len(batches) == 1 and single_prevalidated_bytes is not None
    for batch_qmap in batches:
        ok, recs = _execute_batch_with_bisection(
            model=model,
            state=state,
            batch_qmap=batch_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
            prevalidated_bytes=single_prevalidated_bytes if use_prevalidated else None,
        )
        all_records.extend(recs)
        if not ok:
            return False, all_records
    return True, all_records


def _merge_batch_records(
    records: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], int, int | None, int | None, str | None]:
    """Merge successful sub-batch responses while summing attempts/tokens across all calls.

    Returns ``(merged_answer, total_attempts, total_input_tokens, total_output_tokens, response_sha256)``.
    """
    ok_records = [r for r in records if r["status"] == "ok" and isinstance(r.get("validated"), Mapping)]
    total_attempts = sum(int(r.get("attempts", 0)) for r in records)
    in_vals = [r["input_tokens"] for r in records if r.get("input_tokens") is not None]
    out_vals = [r["output_tokens"] for r in records if r.get("output_tokens") is not None]
    total_in = sum(in_vals) if in_vals else None
    total_out = sum(out_vals) if out_vals else None

    if len(records) == 1 and len(ok_records) == 1:
        single = copy.deepcopy(dict(ok_records[0]["validated"]))
        return single, total_attempts, total_in, total_out, ok_records[0].get("raw_response_sha256")

    first_model = str(ok_records[0]["validated"]["model"])
    answer_nodes = [r["validated"].get("answers") for r in ok_records]
    if all(isinstance(node, Mapping) for node in answer_nodes):
        merged_answers: Any = {}
        for node in answer_nodes:
            for k, v in node.items():
                merged_answers[str(k)] = copy.deepcopy(v)
    elif all(isinstance(node, list) for node in answer_nodes):
        merged_answers = []
        for node in answer_nodes:
            for item in node:
                merged_answers.append(copy.deepcopy(item))
    else:
        merged_answers_map: dict[str, Any] = {}
        for node in answer_nodes:
            if isinstance(node, Mapping):
                for k, v in node.items():
                    merged_answers_map[str(k)] = copy.deepcopy(v)
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    if isinstance(item, Mapping) and "id" in item:
                        merged_answers_map[str(item["id"])] = copy.deepcopy(item)
                    else:
                        merged_answers_map[f"item_{len(merged_answers_map)}_{idx}"] = copy.deepcopy(item)
        merged_answers = merged_answers_map

    merged: dict[str, Any] = {
        "model": first_model,
        "answers": merged_answers,
    }
    usage: dict[str, int] = {}
    if total_in is not None:
        usage["input_tokens"] = total_in
    if total_out is not None:
        usage["output_tokens"] = total_out
    if usage:
        merged["usage"] = usage

    return merged, total_attempts, total_in, total_out, _sha256_json(merged)


def _emit_sub_batch_receipts(
    records: Sequence[Mapping[str, Any]],
    *,
    parent_event_id: str,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    conversation_id: str | None,
    requested_model: str,
    endpoint_url: str | None,
    caller_scope: str,
    modality: str,
    state_digest: str,
    judgment_key: str,
    verification_state: VerificationState,
    image_digests: Sequence[Mapping[str, Any]],
    secret: str,
) -> bool:
    """Emit receipts for each sub-batch call. Returns True if any write failed."""
    any_failed = False
    extra = (secret,) if secret else ()
    for rec in records:
        rec_status: DecisionStatus = rec["status"]
        rec_validated = rec.get("validated")
        rec_err = rec.get("fallback_reason")
        safe_rec_err = _redact_secrets(rec_err, extra_secrets=extra) if rec_err is not None else None
        rec_in = rec.get("input_tokens")
        rec_out = rec.get("output_tokens")
        rec_emitted, _rec_path, rec_err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=str(rec["call_id"]),
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=requested_model,
            answered_model=(
                str(rec_validated["model"])
                if isinstance(rec_validated, Mapping) and "model" in rec_validated
                else None
            ),
            endpoint_url=endpoint_url,
            caller_scope=caller_scope,
            modality=modality,
            status=rec_status,
            latency_ms=int(rec.get("latency_ms", 0)),
            attempts=int(rec.get("attempts", 0)),
            input_tokens=rec_in,
            output_tokens=rec_out,
            cost_usd_est=_estimate_cost_usd(rec_in, rec_out) if rec_status == "ok" else None,
            cache_hit=False,
            state_digest=state_digest,
            input_sha256=rec.get("input_sha256"),
            response_sha256=rec.get("raw_response_sha256") if rec_status == "ok" else None,
            judgment_key=judgment_key,
            verification_state=verification_state,
            image_digests=image_digests,
            fallback_reason=safe_rec_err,
            error_code=safe_rec_err,
            http_error_summary=rec.get("http_error_summary"),
        )
        if emit_receipt and receipt_ledger_path is not None and not rec_emitted and rec_err_code == "receipt_write_failed":
            any_failed = True
    return any_failed


def _emit_jev_receipt(
    *,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    call_id: str,
    parent_event_id: str | None,
    conversation_id: str | None,
    provider: str,
    requested_model: str,
    answered_model: str | None,
    endpoint_url: str | None,
    caller_scope: str,
    modality: str,
    status: DecisionStatus,
    latency_ms: int,
    attempts: int,
    input_tokens: int | None,
    output_tokens: int | None,
    cost_usd_est: float | None,
    cache_hit: bool,
    state_digest: str,
    input_sha256: str | None,
    response_sha256: str | None,
    judgment_key: str,
    verification_state: VerificationState,
    image_digests: Sequence[Mapping[str, Any]],
    fallback_reason: str | None,
    error_code: str | None,
    http_error_summary: str | None,
) -> tuple[bool, str | None, str | None]:
    """Append a structured receipt to the JSONL ledger.

    Returns ``(receipt_emitted, receipt_path_str, error_code)``.
    """
    if not emit_receipt or receipt_ledger_path is None:
        return False, None, error_code
    path_str = str(receipt_ledger_path)
    safe_fallback = scrub_egress_text(fallback_reason) if isinstance(fallback_reason, str) else fallback_reason
    safe_error_code = scrub_egress_text(error_code) if isinstance(error_code, str) else error_code
    safe_http_summary = scrub_egress_text(http_error_summary) if isinstance(http_error_summary, str) else http_error_summary
    safe_digests: list[dict[str, Any]] = []
    for d in image_digests:
        if isinstance(d, Mapping):
            safe_digests.append({
                k: scrub_egress_payload(v)
                for k, v in d.items()
                if not isinstance(v, (bytes, bytearray))
                and str(k).strip().lower() not in _SENSITIVE_KEY_NAMES
                and str(k).strip().lower() not in {"data_base64", "raw_bytes", "image_bytes", "screenshot_bytes"}
            })
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "call_id": call_id,
        "parent_event_id": parent_event_id,
        "conversation_id": conversation_id,
        "provider": provider,
        "requested_model": requested_model,
        "answered_model": answered_model,
        "endpoint_url": endpoint_url,
        "caller_scope": caller_scope,
        "modality": modality,
        "status": status,
        "latency_ms": latency_ms,
        "attempts": attempts,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd_est": cost_usd_est,
        "cache_hit": cache_hit,
        "state_digest": state_digest,
        "input_sha256": input_sha256,
        "response_sha256": response_sha256,
        "judgment_key": judgment_key,
        "verification_state": verification_state,
        "image_digests": safe_digests,
        "fallback_reason": safe_fallback,
        "error_code": safe_error_code,
        "http_error_summary": safe_http_summary,
    }
    try:
        append_receipt(receipt, path=receipt_ledger_path)
    except Exception:
        return False, path_str, "receipt_write_failed"
    return True, path_str, error_code


def _finalize_decision(
    decision: JevDecision,
    *,
    require_receipt_ledger: bool,
) -> JevDecision:
    """Apply fail-closed semantics when receipt persistence is required and failed."""
    if require_receipt_ledger and decision.error_code == "receipt_write_failed" and not decision.receipt_emitted:
        return JevDecision(
            status="unavailable",
            answer=None,
            requested_model=decision.requested_model,
            answered_model=None,
            state_digest=decision.state_digest,
            latency_ms=decision.latency_ms,
            attempts=decision.attempts,
            input_tokens=decision.input_tokens,
            fallback_reason="receipt_write_failed",
            verification_state=decision.verification_state,
            judgment_key=decision.judgment_key,
            cache_hit=decision.cache_hit,
            caller_scope=decision.caller_scope,
            verification_detail=decision.verification_detail,
            call_id=decision.call_id,
            output_tokens=decision.output_tokens,
            provider=decision.provider,
            input_sha256=decision.input_sha256,
            image_digests=decision.image_digests,
            cost_usd_est=decision.cost_usd_est,
            endpoint_url=decision.endpoint_url,
            response_sha256=decision.response_sha256,
            receipt_path=decision.receipt_path,
            receipt_emitted=False,
            error_code="receipt_write_failed",
            http_error_summary=decision.http_error_summary,
        )
    return decision


def ask_pack(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
    opener: Callable[..., Any] | None = None,
    caller_scope: str | None = None,
    rubric_version: str | None = None,
    evidence_id: str | None = None,
    region_revision: str | None = None,
    isolate_cache: bool = False,
    require_scope: bool = False,
    assets: Mapping[str, Any] | None = None,
    enable_images: bool = False,
    parent_event_id: str | None = None,
    conversation_id: str | None = None,
    receipt_ledger_path: Path | str | None = DEFAULT_RECEIPT_LEDGER_PATH,
    emit_receipt: bool = True,
    require_receipt_ledger: bool = False,
    budget_ledger: Any | None = None,
    budget_ledger_path: Path | str | None = DEFAULT_BUDGET_LEDGER_PATH,
    budget_run_scope: str = "dogfood_run",
    budget_daily_scope: str = "daily_jev",
    budget_run_cap_usd: float | None = None,
    budget_daily_cap_usd: float | None = None,
    enforce_budget: bool = True,
    capture_provenance: str | None = None,
    require_capture_provenance: bool | None = None,
    wire_image_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> JevDecision:
    """Send a single batched structured evaluation request.

    Validates the request payload before cache lookup, checks the versioned
    judgment cache by order-preserving key, enforces retry semantics, optionally
    verifies choice-order stability by re-querying with cyclically rotated
    criteria, and acts as the single receipt emission chokepoint.
    """
    t0 = time.monotonic()
    max_retries = max(0, int(max_retries))
    effective_scope = _DEFAULT_CALLER_SCOPE if caller_scope is None else str(caller_scope)
    receipt_caller_scope = (
        str(caller_scope).strip()
        if (caller_scope is not None and str(caller_scope).strip())
        else "jev_adapter.ask_pack"
    )
    endpoint_url = _normalize_endpoint(base_url)
    primary_call_id = generate_uuidv7()
    bypass_cache = bool(isolate_cache) or (
        bool(require_scope) and (caller_scope is None or not str(caller_scope).strip())
    )

    effective_require_provenance = (
        bool(require_capture_provenance)
        if require_capture_provenance is not None
        else (opener is None)
    )
    effective_wire_format = (
        wire_image_format
        if wire_image_format is not None
        else ("jpeg" if (opener is None or capture_provenance is not None or bool(mask_rects)) else None)
    )

    try:
        state_copy = copy.deepcopy(dict(state))
        questions_copy = copy.deepcopy(list(questions))
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        elapsed = int((time.monotonic() - t0) * 1000)
        fallback_reason = f"invalid_state: {redacted_exc[:120]}"
        emitted, rec_path, err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=primary_call_id,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=model,
            answered_model=None,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality="text",
            status="invalid",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            output_tokens=None,
            cost_usd_est=None,
            cache_hit=False,
            state_digest="",
            input_sha256=None,
            response_sha256=None,
            judgment_key="",
            verification_state="not_requested",
            image_digests=(),
            fallback_reason=fallback_reason,
            error_code="invalid_state",
            http_error_summary=None,
        )
        return _finalize_decision(
            JevDecision(
                status="invalid",
                answer=None,
                requested_model=model,
                answered_model=None,
                state_digest="",
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                fallback_reason=fallback_reason,
                caller_scope=effective_scope,
                call_id=primary_call_id,
                endpoint_url=endpoint_url,
                receipt_path=rec_path,
                receipt_emitted=emitted,
                error_code=err_code,
            ),
            require_receipt_ledger=require_receipt_ledger,
        )

    prov_ok, prov_err, prov_detail = validate_capture_provenance(
        capture_provenance,
        state=state_copy,
        assets=assets,
        require_explicit=effective_require_provenance,
    )
    if not prov_ok:
        elapsed = int((time.monotonic() - t0) * 1000)
        safe_detail = scrub_egress_text(prov_detail or "privacy_egress_blocked")
        emitted, rec_path, err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=primary_call_id,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=model,
            answered_model=None,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality="vision" if assets else "text",
            status="unavailable",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            output_tokens=None,
            cost_usd_est=None,
            cache_hit=False,
            state_digest="",
            input_sha256=None,
            response_sha256=None,
            judgment_key="",
            verification_state="not_requested",
            image_digests=(),
            fallback_reason=prov_err or "privacy_egress_blocked",
            error_code=prov_err or "privacy_egress_blocked",
            http_error_summary=safe_detail,
        )
        return _finalize_decision(
            JevDecision(
                status="unavailable",
                answer=None,
                requested_model=model,
                answered_model=None,
                state_digest="",
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                fallback_reason=prov_err or "privacy_egress_blocked",
                caller_scope=effective_scope,
                call_id=primary_call_id,
                endpoint_url=endpoint_url,
                receipt_path=rec_path,
                receipt_emitted=emitted,
                error_code=err_code,
                http_error_summary=safe_detail,
            ),
            require_receipt_ledger=require_receipt_ledger,
        )

    try:
        wire_assets, image_digests = _normalize_assets(
            assets,
            wire_image_format=effective_wire_format,
            jpeg_quality=jpeg_quality,
            mask_rects=mask_rects,
        )
        state_digest = compute_state_digest(state_copy, image_digests=image_digests)
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        elapsed = int((time.monotonic() - t0) * 1000)
        fallback_reason = f"invalid_state: {redacted_exc[:120]}"
        emitted, rec_path, err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=primary_call_id,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=model,
            answered_model=None,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality="text",
            status="invalid",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            output_tokens=None,
            cost_usd_est=None,
            cache_hit=False,
            state_digest="",
            input_sha256=None,
            response_sha256=None,
            judgment_key="",
            verification_state="not_requested",
            image_digests=(),
            fallback_reason=fallback_reason,
            error_code="invalid_state",
            http_error_summary=None,
        )
        return _finalize_decision(
            JevDecision(
                status="invalid",
                answer=None,
                requested_model=model,
                answered_model=None,
                state_digest="",
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                fallback_reason=fallback_reason,
                caller_scope=effective_scope,
                call_id=primary_call_id,
                endpoint_url=endpoint_url,
                receipt_path=rec_path,
                receipt_emitted=emitted,
                error_code=err_code,
            ),
            require_receipt_ledger=require_receipt_ledger,
        )

    modality = "vision" if image_digests else "text"
    questions_map = _normalize_questions_map(questions_copy)
    expected_qids = set(questions_map.keys())
    payload = _build_systemone_payload(model, state_copy, questions_map, assets=wire_assets)

    try:
        body_bytes = validate_request_payload(payload)
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        elapsed = int((time.monotonic() - t0) * 1000)
        fallback_reason = f"invalid_request: {redacted_exc[:120]}"
        emitted, rec_path, err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=primary_call_id,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=model,
            answered_model=None,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality=modality,
            status="invalid",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            output_tokens=None,
            cost_usd_est=None,
            cache_hit=False,
            state_digest=state_digest,
            input_sha256=None,
            response_sha256=None,
            judgment_key="",
            verification_state="not_requested",
            image_digests=image_digests,
            fallback_reason=fallback_reason,
            error_code="invalid_request",
            http_error_summary=None,
        )
        return _finalize_decision(
            JevDecision(
                status="invalid",
                answer=None,
                requested_model=model,
                answered_model=None,
                state_digest=state_digest,
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                fallback_reason=fallback_reason,
                caller_scope=effective_scope,
                call_id=primary_call_id,
                image_digests=image_digests,
                endpoint_url=endpoint_url,
                receipt_path=rec_path,
                receipt_emitted=emitted,
                error_code=err_code,
            ),
            require_receipt_ledger=require_receipt_ledger,
        )

    input_sha256 = hashlib.sha256(body_bytes).hexdigest()

    judgment_key = compute_judgment_cache_key(
        state_digest=state_digest,
        model=model,
        base_url=base_url,
        questions=questions_map,
        long_context=long_context,
        verify_order=verify_order,
        caller_scope=caller_scope,
        rubric_version=rubric_version,
        evidence_id=evidence_id,
        region_revision=region_revision,
        assets=wire_assets,
        enable_images=enable_images,
    )

    if cache is not None and not bypass_cache and judgment_key in cache:
        entry = cache[judgment_key]
        entry_answer_qids = (
            _extract_answer_qids(entry.answer.get("answers"))
            if isinstance(entry.answer, Mapping)
            else set()
        )
        if (
            entry.status == "ok"
            and entry.answer is not None
            and entry.requested_model == model
            and entry.caller_scope == effective_scope
            and entry.verification_state in _CACHEABLE_VERIFICATION_STATES
            and not entry.answer.get("review_needed", False)
            and expected_qids.issubset(entry_answer_qids)
        ):
            lookup_ms = int((time.monotonic() - t0) * 1000)
            hit_parent = entry.call_id or parent_event_id
            emitted, rec_path, err_code = _emit_jev_receipt(
                receipt_ledger_path=receipt_ledger_path,
                emit_receipt=emit_receipt,
                call_id=primary_call_id,
                parent_event_id=hit_parent,
                conversation_id=conversation_id,
                provider=entry.provider,
                requested_model=entry.requested_model,
                answered_model=entry.answered_model,
                endpoint_url=endpoint_url,
                caller_scope=receipt_caller_scope,
                modality=modality,
                status=entry.status,
                latency_ms=lookup_ms,
                attempts=0,
                input_tokens=0,
                output_tokens=0,
                cost_usd_est=0.0,
                cache_hit=True,
                state_digest=entry.state_digest,
                input_sha256=input_sha256,
                response_sha256=entry.response_sha256,
                judgment_key=entry.judgment_key,
                verification_state=entry.verification_state,
                image_digests=image_digests,
                fallback_reason=entry.fallback_reason,
                error_code=None,
                http_error_summary=None,
            )
            return _finalize_decision(
                JevDecision(
                    status=entry.status,
                    answer=copy.deepcopy(entry.answer),
                    requested_model=entry.requested_model,
                    answered_model=entry.answered_model,
                    state_digest=entry.state_digest,
                    latency_ms=lookup_ms,
                    attempts=0,
                    input_tokens=0,
                    fallback_reason=entry.fallback_reason,
                    verification_state=entry.verification_state,
                    judgment_key=entry.judgment_key,
                    cache_hit=True,
                    caller_scope=entry.caller_scope,
                    verification_detail=copy.deepcopy(entry.verification_detail),
                    call_id=primary_call_id,
                    output_tokens=0,
                    provider=entry.provider,
                    input_sha256=input_sha256,
                    image_digests=image_digests,
                    cost_usd_est=0.0,
                    endpoint_url=endpoint_url,
                    response_sha256=entry.response_sha256,
                    receipt_path=rec_path,
                    receipt_emitted=emitted,
                    error_code=err_code,
                ),
                require_receipt_ledger=require_receipt_ledger,
            )

    if not is_configured():
        elapsed = int((time.monotonic() - t0) * 1000)
        emitted, rec_path, err_code = _emit_jev_receipt(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=primary_call_id,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=model,
            answered_model=None,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality=modality,
            status="unavailable",
            latency_ms=elapsed,
            attempts=0,
            input_tokens=None,
            output_tokens=None,
            cost_usd_est=None,
            cache_hit=False,
            state_digest=state_digest,
            input_sha256=input_sha256,
            response_sha256=None,
            judgment_key=judgment_key,
            verification_state="not_requested",
            image_digests=image_digests,
            fallback_reason="missing_api_key",
            error_code="missing_api_key",
            http_error_summary=None,
        )
        return _finalize_decision(
            JevDecision(
                status="unavailable",
                answer=None,
                requested_model=model,
                answered_model=None,
                state_digest=state_digest,
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                fallback_reason="missing_api_key",
                judgment_key=judgment_key,
                caller_scope=effective_scope,
                call_id=primary_call_id,
                input_sha256=input_sha256,
                image_digests=image_digests,
                endpoint_url=endpoint_url,
                receipt_path=rec_path,
                receipt_emitted=emitted,
                error_code=err_code,
            ),
            require_receipt_ledger=require_receipt_ledger,
        )

    # Fail-closed BudgetLedger reservation BEFORE any outbound HTTP call.
    active_ledger: Any | None = None
    owns_ledger = False
    reserved_handles: list[Any] = []
    pre_call_est_usd = 0.0
    budget_committed_or_rolled_back = False

    def _rollback_budget(reason: str) -> None:
        nonlocal budget_committed_or_rolled_back
        if budget_committed_or_rolled_back or active_ledger is None or not reserved_handles:
            return
        budget_committed_or_rolled_back = True
        try:
            if hasattr(active_ledger, "rollback_scopes"):
                active_ledger.rollback_scopes(reserved_handles, reason=reason)
            else:
                for h in reserved_handles:
                    rid = getattr(h, "reservation_id", h)
                    active_ledger.rollback(rid, reason=reason)
        except Exception:
            pass

    def _commit_budget(actual_usd: float) -> None:
        nonlocal budget_committed_or_rolled_back
        if budget_committed_or_rolled_back or active_ledger is None or not reserved_handles:
            return
        budget_committed_or_rolled_back = True
        try:
            if hasattr(active_ledger, "commit_scopes"):
                active_ledger.commit_scopes(reserved_handles, actual_usd)
            else:
                for h in reserved_handles:
                    rid = getattr(h, "reservation_id", h)
                    active_ledger.commit(rid, actual_usd)
        except Exception:
            pass

    if enforce_budget:
        if modality == "vision":
            pre_call_tokens = estimate_vision_request_tokens(state_copy, questions_map, image_digests)
        else:
            pre_call_tokens = math.ceil(len(body_bytes) / 3.0) + 180 * max(1, len(questions_map))
        if verify_order:
            pre_call_tokens *= 2
        _input_rate = TYPESAFE_STD_2027_INPUT_USD_PER_1M or 0.0
        pre_call_est_usd = max(
            1e-8,
            round(pre_call_tokens * _input_rate / 1_000_000.0, 10),
        )
        cap_overrides: dict[str, float] = {}
        if budget_run_cap_usd is not None:
            cap_overrides[budget_run_scope] = float(budget_run_cap_usd)
        if budget_daily_cap_usd is not None:
            cap_overrides[budget_daily_scope] = float(budget_daily_cap_usd)
        scope_keys = (budget_run_scope, budget_daily_scope)

        insufficient_cls: tuple[type[BaseException], ...] = ()
        try:
            if budget_ledger is not None:
                active_ledger = budget_ledger
                owns_ledger = False
            elif budget_ledger_path is None:
                raise ValueError("budget_ledger_path is None")
            else:
                ledger_mod = _load_budget_ledger_module()
                if ledger_mod is None:
                    raise ImportError("fractalpus.budget.ledger is unavailable in standalone plugin mode")
                insufficient_cls = (ledger_mod.InsufficientBudgetError,)
                active_ledger = ledger_mod.BudgetLedger(budget_ledger_path)
                owns_ledger = True

            if hasattr(active_ledger, "reserve_scopes"):
                reserved_handles = list(
                    active_ledger.reserve_scopes(
                        agent_id=receipt_caller_scope,
                        scope_keys=scope_keys,
                        estimated_usd=pre_call_est_usd,
                        cap_overrides=cap_overrides or None,
                    )
                )
            else:
                for sk in dict.fromkeys(scope_keys):
                    h = active_ledger.reserve(
                        agent_id=receipt_caller_scope,
                        scope_key=sk,
                        estimated_usd=pre_call_est_usd,
                        cap_usd=cap_overrides.get(sk),
                    )
                    reserved_handles.append(h)
        except Exception as exc:
            _rollback_budget("budget_reserve_failed")
            if owns_ledger and active_ledger is not None:
                try:
                    active_ledger.close()
                except Exception:
                    pass
                active_ledger = None
            is_insufficient = (
                (insufficient_cls and isinstance(exc, insufficient_cls))
                or type(exc).__name__ == "InsufficientBudgetError"
            )
            b_code = "budget_exceeded" if is_insufficient else "budget_ledger_unavailable"
            elapsed = int((time.monotonic() - t0) * 1000)
            emitted, rec_path, err_code = _emit_jev_receipt(
                receipt_ledger_path=receipt_ledger_path,
                emit_receipt=emit_receipt,
                call_id=primary_call_id,
                parent_event_id=parent_event_id,
                conversation_id=conversation_id,
                provider="typesafe",
                requested_model=model,
                answered_model=None,
                endpoint_url=endpoint_url,
                caller_scope=receipt_caller_scope,
                modality=modality,
                status="unavailable",
                latency_ms=elapsed,
                attempts=0,
                input_tokens=None,
                output_tokens=None,
                cost_usd_est=None,
                cache_hit=False,
                state_digest=state_digest,
                input_sha256=input_sha256,
                response_sha256=None,
                judgment_key=judgment_key,
                verification_state="not_requested",
                image_digests=image_digests,
                fallback_reason=b_code,
                error_code=b_code,
                http_error_summary=scrub_egress_text(f"{type(exc).__name__}: {exc}")[:240],
            )
            return _finalize_decision(
                JevDecision(
                    status="unavailable",
                    answer=None,
                    requested_model=model,
                    answered_model=None,
                    state_digest=state_digest,
                    latency_ms=elapsed,
                    attempts=0,
                    input_tokens=None,
                    fallback_reason=b_code,
                    judgment_key=judgment_key,
                    caller_scope=effective_scope,
                    call_id=primary_call_id,
                    input_sha256=input_sha256,
                    image_digests=image_digests,
                    endpoint_url=endpoint_url,
                    receipt_path=rec_path,
                    receipt_emitted=emitted,
                    error_code=err_code,
                ),
                require_receipt_ledger=require_receipt_ledger,
            )

    try:
        secret = _get_api_key()
        url = f"{base_url.rstrip('/')}/v1/systemone"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        }
        if long_context:
            headers["TypeSafe-Danger-Zone-Long-Context"] = "true"
        has_box_question = any(
            isinstance(q, Mapping) and q.get("type") == "box"
            for q in questions_map.values()
        )
        if bool(enable_images) or bool(wire_assets) or has_box_question:
            headers["TypeSafe-Danger-Zone-Images"] = "true"

        is_vision_proactive = (
            modality == "vision" or (bool(enable_images) and bool(wire_assets))
        ) and len(questions_map) > 1
        pass1_batches: list[dict[str, dict[str, Any]]] = (
            plan_vision_question_batches(state_copy, questions_map, image_digests)
            if is_vision_proactive
            else [questions_map]
        )

        pass1_ok, pass1_records = _execute_batches_with_bisection(
            model=model,
            state=state_copy,
            batches=pass1_batches,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
            single_prevalidated_bytes=body_bytes,
        )

        sub_receipt_failed = False
        if len(pass1_records) > 1:
            sub_receipt_failed = _emit_sub_batch_receipts(
                pass1_records,
                parent_event_id=primary_call_id,
                receipt_ledger_path=receipt_ledger_path,
                emit_receipt=emit_receipt,
                conversation_id=conversation_id,
                requested_model=model,
                endpoint_url=endpoint_url,
                caller_scope=receipt_caller_scope,
                modality=modality,
                state_digest=state_digest,
                judgment_key=judgment_key,
                verification_state="not_requested",
                image_digests=image_digests,
                secret=secret,
            )

        if not pass1_ok:
            failed_rec = pass1_records[-1]
            status: DecisionStatus = failed_rec["status"]
            fallback_reason = failed_rec.get("fallback_reason")
            http_error_summary = failed_rec.get("http_error_summary")
            _rollback_budget(str(fallback_reason or status))
            attempts = sum(int(r.get("attempts", 0)) for r in pass1_records)
            elapsed = int((time.monotonic() - t0) * 1000)
            safe_fallback = (
                _redact_secrets(fallback_reason, extra_secrets=(secret,) if secret else ())
                if fallback_reason is not None
                else None
            )
            emitted, rec_path, err_code = _emit_jev_receipt(
                receipt_ledger_path=receipt_ledger_path,
                emit_receipt=emit_receipt,
                call_id=primary_call_id,
                parent_event_id=parent_event_id,
                conversation_id=conversation_id,
                provider="typesafe",
                requested_model=model,
                answered_model=None,
                endpoint_url=endpoint_url,
                caller_scope=receipt_caller_scope,
                modality=modality,
                status=status,
                latency_ms=elapsed,
                attempts=attempts,
                input_tokens=None,
                output_tokens=None,
                cost_usd_est=None,
                cache_hit=False,
                state_digest=state_digest,
                input_sha256=input_sha256,
                response_sha256=None,
                judgment_key=judgment_key,
                verification_state="not_requested",
                image_digests=image_digests,
                fallback_reason=safe_fallback,
                error_code="receipt_write_failed" if sub_receipt_failed else safe_fallback,
                http_error_summary=http_error_summary,
            )
            return _finalize_decision(
                JevDecision(
                    status=status,
                    answer=None,
                    requested_model=model,
                    answered_model=None,
                    state_digest=state_digest,
                    latency_ms=elapsed,
                    attempts=attempts,
                    input_tokens=None,
                    fallback_reason=safe_fallback,
                    judgment_key=judgment_key,
                    caller_scope=effective_scope,
                    call_id=primary_call_id,
                    input_sha256=input_sha256,
                    image_digests=image_digests,
                    endpoint_url=endpoint_url,
                    receipt_path=rec_path,
                    receipt_emitted=emitted,
                    error_code=err_code,
                    http_error_summary=http_error_summary,
                ),
                require_receipt_ledger=require_receipt_ledger,
            )

        validated, attempts, pass1_tokens, pass1_output_tokens, raw_response_sha256 = _merge_batch_records(pass1_records)
        answer_dict: dict[str, Any] = copy.deepcopy(validated)
        total_attempts = attempts
        total_tokens = pass1_tokens
        total_output_tokens = pass1_output_tokens
        response_sha256 = raw_response_sha256
        verification_state: VerificationState = "not_requested"
        decision_fallback_reason: str | None = None
        decision_http_error_summary: str | None = None
        verification_detail: dict[str, Any] | None = None
        pass2_receipt_failed = sub_receipt_failed

        if verify_order:
            rotated_questions, did_rotate, has_single_choice = _rotate_choice_questions(questions_copy)
            rotated_seq_lengths: dict[str, int] = {}
            for qid, q_body in questions_map.items():
                if q_body.get("type") == "choice":
                    crit = q_body.get("criteria")
                    if isinstance(crit, Sequence) and not isinstance(crit, (str, bytes)) and len(crit) >= 2:
                        rotated_seq_lengths[qid] = len(crit)

            if has_single_choice and not did_rotate:
                verification_state = "unverifiable_single_choice"
                answer_dict["review_needed"] = True
                answer_dict["verification_state"] = verification_state
                decision_fallback_reason = "unverifiable_single_choice"
                verification_detail = {
                    "passes_sent": 1,
                    "wire_orders_distinct": False,
                    "pass1_attempts": attempts,
                    "pass2_attempts": 0,
                    "pass1_tokens": pass1_tokens,
                    "pass2_tokens": None,
                    "second_status": None,
                    "second_fallback_reason": None,
                }
            elif did_rotate:
                rot_questions_map = _normalize_questions_map(rotated_questions)
                rot_payload = _build_systemone_payload(model, state_copy, rot_questions_map, assets=wire_assets)
                try:
                    rot_bytes = validate_request_payload(rot_payload)
                except (TypeError, ValueError) as exc:
                    verification_state = "second_response_invalid"
                    answer_dict["review_needed"] = True
                    answer_dict["verification_state"] = verification_state
                    extra = (secret,) if secret else ()
                    redacted_exc = _redact_secrets(str(exc), extra_secrets=extra)
                    decision_fallback_reason = _redact_secrets(
                        f"second_response_invalid: {redacted_exc[:120]}",
                        extra_secrets=extra,
                    )
                    verification_detail = {
                        "passes_sent": 1,
                        "wire_orders_distinct": False,
                        "pass1_attempts": attempts,
                        "pass2_attempts": 0,
                        "pass1_tokens": pass1_tokens,
                        "pass2_tokens": None,
                        "second_status": "invalid",
                        "second_fallback_reason": decision_fallback_reason,
                    }
                else:
                    wire_orders_distinct = rot_bytes != body_bytes
                    pass2_batches: list[dict[str, dict[str, Any]]] = (
                        plan_vision_question_batches(state_copy, rot_questions_map, image_digests)
                        if is_vision_proactive
                        else [rot_questions_map]
                    )
                    pass2_t0 = time.monotonic()
                    pass2_ok, pass2_records = _execute_batches_with_bisection(
                        model=model,
                        state=state_copy,
                        batches=pass2_batches,
                        wire_assets=wire_assets,
                        url=url,
                        headers=headers,
                        timeout_s=timeout_s,
                        max_retries=max_retries,
                        secret=secret,
                        opener=opener,
                        single_prevalidated_bytes=rot_bytes,
                    )
                    pass2_elapsed = int((time.monotonic() - pass2_t0) * 1000)
                    pass2_call_id = generate_uuidv7()
                    if len(pass2_records) > 1:
                        if _emit_sub_batch_receipts(
                            pass2_records,
                            parent_event_id=pass2_call_id,
                            receipt_ledger_path=receipt_ledger_path,
                            emit_receipt=emit_receipt,
                            conversation_id=conversation_id,
                            requested_model=model,
                            endpoint_url=endpoint_url,
                            caller_scope=receipt_caller_scope,
                            modality=modality,
                            state_digest=state_digest,
                            judgment_key=judgment_key,
                            verification_state="verified" if pass2_ok else "second_transport_failed",
                            image_digests=image_digests,
                            secret=secret,
                        ):
                            pass2_receipt_failed = True

                    if pass2_ok:
                        rot_validated, rot_attempts, rot_tokens, rot_output_tokens, rot_raw_response_sha256 = _merge_batch_records(pass2_records)
                        rot_status: DecisionStatus = "ok"
                        rot_err: str | None = None
                        rot_http_summary: str | None = None
                    else:
                        rot_failed = pass2_records[-1]
                        rot_validated = None
                        rot_attempts = sum(int(r.get("attempts", 0)) for r in pass2_records)
                        rot_in_vals = [r["input_tokens"] for r in pass2_records if r.get("input_tokens") is not None]
                        rot_out_vals = [r["output_tokens"] for r in pass2_records if r.get("output_tokens") is not None]
                        rot_tokens = sum(rot_in_vals) if rot_in_vals else None
                        rot_output_tokens = sum(rot_out_vals) if rot_out_vals else None
                        rot_status = rot_failed["status"]
                        rot_err = rot_failed.get("fallback_reason")
                        rot_http_summary = rot_failed.get("http_error_summary")
                        rot_raw_response_sha256 = None

                    total_attempts += rot_attempts
                    rot_resp_sha256 = rot_raw_response_sha256 if rot_status == "ok" else None
                    if total_tokens is not None and rot_tokens is not None:
                        total_tokens += rot_tokens
                    elif rot_tokens is not None:
                        total_tokens = rot_tokens
                    if total_output_tokens is not None and rot_output_tokens is not None:
                        total_output_tokens += rot_output_tokens
                    elif rot_output_tokens is not None:
                        total_output_tokens = rot_output_tokens

                    safe_rot_err = (
                        _redact_secrets(rot_err, extra_secrets=(secret,) if secret else ())
                        if rot_err is not None
                        else None
                    )
                    pass2_emitted, _pass2_path, pass2_err_code = _emit_jev_receipt(
                        receipt_ledger_path=receipt_ledger_path,
                        emit_receipt=emit_receipt,
                        call_id=pass2_call_id,
                        parent_event_id=primary_call_id,
                        conversation_id=conversation_id,
                        provider="typesafe",
                        requested_model=model,
                        answered_model=str(rot_validated["model"]) if isinstance(rot_validated, Mapping) and "model" in rot_validated else None,
                        endpoint_url=endpoint_url,
                        caller_scope=receipt_caller_scope,
                        modality=modality,
                        status=rot_status,
                        latency_ms=pass2_elapsed,
                        attempts=rot_attempts,
                        input_tokens=rot_tokens,
                        output_tokens=rot_output_tokens,
                        cost_usd_est=_estimate_cost_usd(rot_tokens, rot_output_tokens),
                        cache_hit=False,
                        state_digest=state_digest,
                        input_sha256=hashlib.sha256(rot_bytes).hexdigest(),
                        response_sha256=rot_resp_sha256,
                        judgment_key=judgment_key,
                        verification_state="verified" if rot_status == "ok" else "second_transport_failed",
                        image_digests=image_digests,
                        fallback_reason=safe_rot_err,
                        error_code=safe_rot_err,
                        http_error_summary=rot_http_summary,
                    )
                    if emit_receipt and receipt_ledger_path is not None and not pass2_emitted and pass2_err_code == "receipt_write_failed":
                        pass2_receipt_failed = True

                    if rot_status != "ok" or rot_validated is None:
                        decision_http_error_summary = rot_http_summary
                        if rot_err and "timeout" in rot_err.lower():
                            verification_state = "timeout_or_budget"
                            decision_fallback_reason = "timeout_or_budget"
                        elif rot_status == "invalid":
                            verification_state = "second_response_invalid"
                            decision_fallback_reason = f"second_response_invalid: {rot_err or 'invalid'}"
                        else:
                            verification_state = "second_transport_failed"
                            decision_fallback_reason = f"second_transport_failed: {rot_err or 'unavailable'}"
                        answer_dict["review_needed"] = True
                        answer_dict["verification_state"] = verification_state
                    else:
                        orig_picks = _extract_choice_picks(validated.get("answers"))
                        rot_picks = _extract_choice_picks(
                            rot_validated.get("answers"),
                            rotated_seq_lengths=rotated_seq_lengths,
                        )
                        choice_qids = {
                            qid for qid, q_body in questions_map.items() if q_body.get("type") == "choice"
                        }
                        missing_in_either = any(
                            qid not in orig_picks or qid not in rot_picks for qid in choice_qids
                        )
                        if missing_in_either:
                            verification_state = "missing_choice"
                            answer_dict["review_needed"] = True
                            answer_dict["verification_state"] = verification_state
                            decision_fallback_reason = "missing_choice"
                        elif orig_picks != rot_picks:
                            verification_state = "disagreed"
                            answer_dict["review_needed"] = True
                            answer_dict["verification_state"] = verification_state
                            decision_fallback_reason = "order_verification_disagreed"
                        else:
                            verification_state = "verified"

                    verification_detail = {
                        "passes_sent": 2,
                        "wire_orders_distinct": wire_orders_distinct,
                        "pass1_attempts": attempts,
                        "pass2_attempts": rot_attempts,
                        "pass1_tokens": pass1_tokens,
                        "pass2_tokens": rot_tokens,
                        "second_status": rot_status,
                        "second_fallback_reason": safe_rot_err,
                        "pass2_call_id": pass2_call_id,
                        "pass2_http_error_summary": rot_http_summary,
                    }
            else:
                verification_state = "not_requested"
                verification_detail = {
                    "passes_sent": 1,
                    "wire_orders_distinct": False,
                    "pass1_attempts": attempts,
                    "pass2_attempts": 0,
                    "pass1_tokens": pass1_tokens,
                    "pass2_tokens": None,
                    "second_status": None,
                    "second_fallback_reason": None,
                }

        safe_decision_fallback = (
            _redact_secrets(decision_fallback_reason, extra_secrets=(secret,) if secret else ())
            if decision_fallback_reason is not None
            else None
        )
        elapsed = int((time.monotonic() - t0) * 1000)
        cost_usd_est = _estimate_cost_usd(total_tokens, total_output_tokens)
        actual_commit_usd = (
            cost_usd_est
            if (cost_usd_est is not None and math.isfinite(cost_usd_est) and cost_usd_est > 0.0)
            else pre_call_est_usd
        )
        _commit_budget(actual_commit_usd)
    except Exception:
        _rollback_budget("exception")
        raise
    finally:
        if not budget_committed_or_rolled_back:
            _rollback_budget("unhandled_exit")
        if owns_ledger and active_ledger is not None:
            try:
                active_ledger.close()
            except Exception:
                pass
    emitted, rec_path, err_code = _emit_jev_receipt(
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        call_id=primary_call_id,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        provider="typesafe",
        requested_model=model,
        answered_model=str(validated["model"]),
        endpoint_url=endpoint_url,
        caller_scope=receipt_caller_scope,
        modality=modality,
        status="ok",
        latency_ms=elapsed,
        attempts=total_attempts,
        input_tokens=total_tokens,
        output_tokens=total_output_tokens,
        cost_usd_est=cost_usd_est,
        cache_hit=False,
        state_digest=state_digest,
        input_sha256=input_sha256,
        response_sha256=response_sha256,
        judgment_key=judgment_key,
        verification_state=verification_state,
        image_digests=image_digests,
        fallback_reason=safe_decision_fallback,
        error_code="receipt_write_failed" if pass2_receipt_failed else None,
        http_error_summary=decision_http_error_summary,
    )
    decision = JevDecision(
        status="ok",
        answer=answer_dict,
        requested_model=model,
        answered_model=str(validated["model"]),
        state_digest=state_digest,
        latency_ms=elapsed,
        attempts=total_attempts,
        input_tokens=total_tokens,
        fallback_reason=safe_decision_fallback,
        verification_state=verification_state,
        judgment_key=judgment_key,
        cache_hit=False,
        caller_scope=effective_scope,
        verification_detail=verification_detail,
        call_id=primary_call_id,
        output_tokens=total_output_tokens,
        provider="typesafe",
        input_sha256=input_sha256,
        image_digests=image_digests,
        cost_usd_est=cost_usd_est,
        endpoint_url=endpoint_url,
        response_sha256=response_sha256,
        receipt_path=rec_path,
        receipt_emitted=emitted,
        error_code=err_code,
        http_error_summary=decision_http_error_summary,
    )
    decision = _finalize_decision(decision, require_receipt_ledger=require_receipt_ledger)

    answer_qids = _extract_answer_qids(decision.answer.get("answers")) if isinstance(decision.answer, Mapping) else set()
    can_cache = (
        cache is not None
        and not bypass_cache
        and decision.status == "ok"
        and decision.answer is not None
        and decision.verification_state in _CACHEABLE_VERIFICATION_STATES
        and decision.answer.get("review_needed") is not True
        and expected_qids.issubset(answer_qids)
    )
    if can_cache and cache is not None:
        cache[judgment_key] = copy.deepcopy(decision)
    return decision


evaluate = ask_pack


def check_companion_noul(
    noul_value: float,
    *,
    high: float = 0.70,
    low: float = 0.30,
) -> str:
    """Classify a companion noul probability into yes, no, or uncertain."""
    _validate_probability_range(noul_value, "noul_value")
    if noul_value >= high:
        return "yes"
    if noul_value <= low:
        return "no"
    return "uncertain"


def choice_separation(probabilities: Mapping[str, float]) -> tuple[float, float | None]:
    """Return (p_max, p_max / p_second) when p_second > 0, else (p_max, None)."""
    if not probabilities:
        raise ValueError("probabilities mapping must not be empty")
    values = sorted((float(v) for v in probabilities.values()), reverse=True)
    for v in values:
        _validate_probability_range(v, "probability")
    p_max = values[0]
    if len(values) < 2 or values[1] <= 0.0:
        return (p_max, None)
    return (p_max, p_max / values[1])


def score_mad_confidence(probabilities: Mapping[str, float] | Sequence[float]) -> float:
    """Compute normalized MAD-from-mode confidence in [0.0, 1.0].

    Returns 1.0 for unimodal point-mass distributions like [1, 0, 0, 0, 0]
    and a low value for bimodal extremes like [0.5, 0, 0, 0, 0.5].
    """
    if isinstance(probabilities, Mapping):
        probs = [float(v) for v in probabilities.values()]
    else:
        probs = [float(v) for v in probabilities]

    n = len(probs)
    if n == 0:
        raise ValueError("probabilities must not be empty")
    for p in probs:
        _validate_probability_range(p, "probability")
    if n == 1:
        return 1.0

    total = sum(probs)
    if total <= 0.0:
        return 0.0
    weights = [p / total for p in probs]
    mode_idx = max(range(n), key=lambda i: weights[i])
    mad = sum(weights[i] * abs(i - mode_idx) for i in range(n))
    max_possible_mad = float(n - 1)
    confidence = 1.0 - (mad / max_possible_mad)
    return max(0.0, min(1.0, confidence))


def list_models(
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Query GET {base_url}/v1/models and return parsed JSON."""
    url = f"{base_url.rstrip('/')}/v1/models"
    headers: dict[str, str] = {}
    if is_configured():
        headers["Authorization"] = f"Bearer {_get_api_key()}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    parsed, _resp_headers = _send_json_request(req, timeout_s=timeout_s, opener=opener)
    if not isinstance(parsed, Mapping):
        raise ValueError("models response must be a JSON object")
    _check_depth_and_finiteness(parsed, depth=0)
    return dict(parsed)


def classify_routing_fallback(
    decision: JevDecision,
    local_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministically merge a JevDecision with a local routing_bandit result.

    Preserves the local result unchanged whenever decision.status != "ok" or
    verification failed / review_needed is True.
    """
    merged = dict(local_result)
    if decision.status != "ok" or decision.answer is None:
        merged["jev_status"] = decision.status
        merged["jev_fallback_reason"] = decision.fallback_reason
        merged["routing_source"] = "local"
        return merged

    if (
        decision.verification_state not in _CACHEABLE_VERIFICATION_STATES
        or decision.answer.get("review_needed") is True
    ):
        merged["jev_status"] = "ok"
        merged["jev_model"] = decision.answered_model
        merged["jev_state_digest"] = decision.state_digest
        merged["jev_answer"] = decision.answer
        merged["jev_verification_state"] = decision.verification_state
        merged["review_needed"] = True
        merged["routing_source"] = "local"
        return merged

    merged["jev_status"] = "ok"
    merged["jev_model"] = decision.answered_model
    merged["jev_state_digest"] = decision.state_digest
    merged["jev_answer"] = decision.answer
    merged["jev_verification_state"] = decision.verification_state
    merged["routing_source"] = "jev"
    return merged


def _build_shadow_questions(kind: str) -> list[dict[str, Any]]:
    """Build anchored System-1 questions for routing or diff-risk shadow calls."""
    if kind == "recommend":
        return [
            {
                "id": "needs_escalation",
                "type": "noul",
                "instructions": "Does this task warrant escalating above the cheapest worker tier?",
            },
            {
                "id": "recommended_tier",
                "type": "choice",
                "instructions": "Select the safest minimal model tier for this task.",
                "criteria": {
                    "worker": "Routine, bounded edit with clear tests and low blast radius.",
                    "l2": "Elevated complexity, schema/config change, or multi-file contract.",
                    "peer_sniper": "Critical hooks, auth/secrets, safety rails, or high-risk change.",
                },
            },
        ]
    return [
        {
            "id": "is_high_risk",
            "type": "noul",
            "instructions": "Does this diff pose elevated or critical risk requiring extra review?",
        },
        {
            "id": "risk_band",
            "type": "choice",
            "instructions": "Classify the diff risk band.",
            "criteria": {
                "routine": "Docs, tests, or small isolated changes with low blast radius.",
                "elevated": "Schemas, config, packaging, or bus/orchestration changes.",
                "critical": "Hooks, secrets/auth, security boundaries, or core safety contracts.",
            },
        },
    ]


def _decision_to_shadow_dict(
    decision: JevDecision,
    *,
    kind: str,
    jev_invoked: bool,
) -> dict[str, Any]:
    """Convert a JevDecision into a normalized shadow telemetry dict."""
    review_needed = bool(decision.answer.get("review_needed", False)) if isinstance(decision.answer, Mapping) else False
    return {
        "kind": kind,
        "status": decision.status,
        "jev_invoked": jev_invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "verification_state": decision.verification_state,
        "judgment_key": decision.judgment_key,
        "cache_hit": decision.cache_hit,
        "review_needed": review_needed,
        "answer": decision.answer,
    }


def shadow_judge(
    payload: Mapping[str, Any],
    *,
    kind: str = "recommend",
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Evaluate a routing or diff-risk payload in shadow mode with explicit telemetry.

    When ``live`` is ``False``, no network call or key read is attempted and
    ``jev_invoked=False`` is returned. When ``live`` is ``True`` (or ``transport``
    is provided), ``ask_pack`` is invoked with the given transport opener.
    """
    normalized_kind = "recommend" if kind == "recommend" else "diff_risk"
    if not isinstance(payload, Mapping):
        return {
            "kind": normalized_kind,
            "status": "invalid",
            "jev_invoked": False,
            "jev_status": "invalid",
            "fallback_reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "requested_model": model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "review_needed": False,
            "answer": None,
        }

    should_call = bool(live) if live is not None else (transport is not None or is_configured())
    if not should_call:
        reason = "dry_run" if live is False else "missing_api_key"
        return {
            "kind": normalized_kind,
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
            "requested_model": model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "review_needed": False,
            "answer": None,
        }

    questions = _build_shadow_questions(normalized_kind)
    decision = ask_pack(
        payload,
        questions,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
        opener=transport,
    )
    invoked = decision.attempts > 0
    return _decision_to_shadow_dict(decision, kind=normalized_kind, jev_invoked=invoked)


def judge_routing(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a routing recommendation payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="recommend",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


def judge_diff_risk(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a diff-risk payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="diff_risk",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


DEFAULT_DONE_RECEIPT_KEYS = (
    "receipts",
    "tests",
    "live_jev_smoke",
    "pytest_summary",
    "pytest_exit_code",
    "test_command",
    "test_rc",
    "pr_url",
    "commit_sha",
    "head_sha",
    "commit",
    "live_smoke_receipt",
    "verification_receipt",
)


def build_done_audit_questions() -> list[dict[str, Any]]:
    """Return calibrated done_audit rubric with companion noul abstention."""
    return [
        {
            "id": "claims_match_receipts",
            "type": "noul",
            "instructions": (
                "Assess whether the completion claims in this DONE.json are supported "
                "by concrete structured fields included inside the payload (such as "
                "status, exit_code==0, test counts, structured receipts, read-only "
                "findings, PR URL, commit SHA, release URL, or smoke status=='ok'). "
                "Compact valid DONE.json payloads containing concise structured "
                "receipts should be scored fairly on consistency with their claimed "
                "status/summary; answer low only when claims are unverified, "
                "exaggerated, missing receipts, or contradicted by fields."
            ),
        },
        {
            "id": "unit_only_claiming_live",
            "type": "noul",
            "instructions": (
                "Does this DONE.json explicitly claim live/production verification "
                "when only unit or mocked tests are present?"
            ),
        },
        {
            "id": "evidence_sufficient",
            "type": "noul",
            "instructions": (
                "Is enough structured receipt evidence present in this DONE.json "
                "(e.g., status, exit_code, receipts, test results, or explicit "
                "read-only findings) to make a fair pass/fail audit judgment without "
                "abstaining? Compact valid receipts with clear outcome fields count "
                "as sufficient."
            ),
        },
    ]


def mask_receipt_evidence(
    done_payload: Mapping[str, Any],
    *,
    keys: Sequence[str] = DEFAULT_DONE_RECEIPT_KEYS,
    mask_token: str = "[MASKED_RECEIPT]",
) -> dict[str, Any]:
    """Return a copy of done_payload with cited receipt fields masked out.

    Used for causal mask deletion checks: removing real receipt evidence should
    cause ``claims_match_receipts`` to drop sharply relative to the unmasked call.
    """
    masked = dict(done_payload)
    for k in keys:
        if k in masked and masked[k] is not None:
            masked[k] = mask_token
    return masked


def _extract_noul_from_answers(answers: Any, qid: str) -> float | None:
    """Safely extract a numeric noul probability from a response answers map."""
    if not isinstance(answers, Mapping):
        return None
    node = answers.get(qid)
    if isinstance(node, Mapping) and "noul" in node:
        val = node["noul"]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val)
    return None


def audit_done_receipt_payload(
    done_payload: Mapping[str, Any],
    *,
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    verify_order: bool = False,
    check_causal_mask: bool = False,
    mask_drop_threshold: float = 0.25,
    high: float = 0.70,
    low: float = 0.30,
    caller_scope: str | None = None,
    parent_event_id: str | None = None,
    conversation_id: str | None = None,
    receipt_ledger_path: Path | str | None = DEFAULT_RECEIPT_LEDGER_PATH,
    emit_receipt: bool = True,
    require_receipt_ledger: bool = False,
) -> dict[str, Any]:
    """Run calibrated done_audit on a DONE.json payload with optional causal mask check."""
    state: dict[str, Any] = {
        "task": "done_receipt_audit",
        "done_json": dict(done_payload),
    }
    questions = build_done_audit_questions()

    if not live and transport is None:
        return {
            "gate": "done_audit",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "state_digest": compute_state_digest(state),
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "review_needed": False,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "causal_mask": None,
        }

    decision = ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        verify_order=verify_order,
        opener=transport,
        caller_scope=caller_scope,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        require_receipt_ledger=require_receipt_ledger,
    )
    invoked = decision.attempts > 0
    if decision.status != "ok" or decision.answer is None:
        return {
            "gate": "done_audit",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "state_digest": decision.state_digest,
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "review_needed": False,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "causal_mask": None,
        }

    answers = decision.answer.get("answers", {})
    claims_p = _extract_noul_from_answers(answers, "claims_match_receipts")
    unit_live_p = _extract_noul_from_answers(answers, "unit_only_claiming_live")
    ev_suff_p = _extract_noul_from_answers(answers, "evidence_sufficient")

    verdicts: dict[str, float] = {}
    if claims_p is not None:
        verdicts["claims_match_receipts"] = claims_p
    if unit_live_p is not None:
        verdicts["unit_only_claiming_live"] = unit_live_p
    if ev_suff_p is not None:
        verdicts["evidence_sufficient"] = ev_suff_p

    review_needed = bool(decision.answer.get("review_needed", False))
    abstention = (
        check_companion_noul(claims_p, high=high, low=low)
        if claims_p is not None
        else "uncertain"
    )
    if (ev_suff_p is not None and ev_suff_p <= low) or review_needed:
        abstention = "uncertain"

    causal_mask: dict[str, Any] | None = None
    if check_causal_mask and claims_p is not None:
        masked_state: dict[str, Any] = {
            "task": "done_receipt_audit",
            "done_json": mask_receipt_evidence(done_payload),
        }
        masked_decision = ask_pack(
            masked_state,
            questions,
            model=model,
            base_url=base_url,
            verify_order=verify_order,
            opener=transport,
            caller_scope=caller_scope,
            parent_event_id=decision.call_id,
            conversation_id=conversation_id,
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            require_receipt_ledger=require_receipt_ledger,
        )
        masked_answers = masked_decision.answer.get("answers", {}) if masked_decision.answer else {}
        masked_p = _extract_noul_from_answers(masked_answers, "claims_match_receipts")
        drop = (claims_p - masked_p) if masked_p is not None else None
        causal_mask = {
            "unmasked_claims": claims_p,
            "masked_claims": masked_p,
            "drop": drop,
            "passed": (drop is not None and drop >= mask_drop_threshold),
            "threshold": mask_drop_threshold,
            "masked_status": masked_decision.status,
        }

    return {
        "gate": "done_audit",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "claims_match_receipts": (claims_p >= high) if claims_p is not None else None,
        "claims_abstention": abstention,
        "evidence_sufficient": (ev_suff_p >= high) if ev_suff_p is not None else None,
        "review_needed": review_needed,
        "verification_state": decision.verification_state,
        "judgment_key": decision.judgment_key,
        "cache_hit": decision.cache_hit,
        "causal_mask": causal_mask,
    }


def _cmd_status(
    *,
    local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH,
    summary: bool = False,
) -> int:
    """Print configuration status without ever revealing key contents."""
    key, source = resolve_api_key(local_config_path=local_config_path)
    out = {
        "configured": key is not None,
        "source": source,
        "default_model": DEFAULT_MODEL,
    }
    if summary:
        _emit_summary(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _update_local_config_pointer(
    key_file_path: Path,
    *,
    local_config_path: Path = LOCAL_CONFIG_PATH,
) -> None:
    """Store jev_key_file pointer in gitignored local config JSON."""
    data: dict[str, Any] = {}
    if local_config_path.is_file():
        try:
            loaded = json.loads(local_config_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, Mapping):
                data = dict(loaded)
        except (OSError, json.JSONDecodeError, ValueError):
            data = {}
    data["jev_key_file"] = str(key_file_path.resolve())
    local_config_path.parent.mkdir(parents=True, exist_ok=True)
    local_config_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _cmd_configure_key(
    from_file: str,
    *,
    persist_env: bool = False,
    local_config_path: str | os.PathLike[str] = LOCAL_CONFIG_PATH,
    summary: bool = False,
) -> int:
    """Validate and configure a key from a file without printing the secret."""
    key_path = Path(from_file)
    key = _read_key_file(key_path)
    if not key:
        err = {"configured": False, "error": "missing_or_empty_key_file"}
        if summary:
            _emit_summary(err)
        else:
            print(json.dumps(err))
        return 1

    cfg_path = Path(local_config_path)
    _update_local_config_pointer(key_path, local_config_path=cfg_path)
    source = "local_config"

    if persist_env and os.name == "nt":
        subprocess.run(
            ["setx", "JEV_API_KEY_FILE", str(key_path.resolve())],
            check=False,
            capture_output=True,
            text=True,
        )
        source = "env_file"

    out = {
        "configured": True,
        "length": len(key),
        "source": source,
    }
    if summary:
        _emit_summary(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batched structured evaluation API adapter")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate and emit planned request without network or key access (default).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute a live API request (requires JEV_API_KEY).",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model identifier to request.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="API base URL.")
    parser.add_argument(
        "--verify-order",
        action="store_true",
        help="Re-query choice questions with rotated option order to check stability.",
    )
    parser.add_argument(
        "--long-context",
        action="store_true",
        help="Include long-context opt-in header.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="Show key configuration status without revealing secrets.")
    cfg = sub.add_parser("configure-key", help="Configure key file pointer without printing secrets.")
    cfg.add_argument("--from-file", required=True, help="Path to file containing the API key.")
    cfg.add_argument(
        "--persist-env",
        action="store_true",
        help="Also persist JEV_API_KEY_FILE in user environment on Windows.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint; defaults to --dry-run (zero network, zero key reads)."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "status":
        return _cmd_status(summary=bool(args.summary))
    if args.command == "configure-key":
        return _cmd_configure_key(
            args.from_file,
            persist_env=bool(args.persist_env),
            summary=bool(args.summary),
        )

    sample_state: dict[str, Any] = {"task": "routing_probe"}
    sample_questions: list[dict[str, Any]] = [
        {
            "id": "route",
            "type": "choice",
            "criteria": {
                "local": "Handle locally with deterministic rules.",
                "escalate": "Escalate for deeper verification.",
            },
        }
    ]

    if not args.live:
        summary_out = {
            "mode": "dry_run",
            "model": args.model,
            "base_url": args.base_url,
            "verify_order": bool(args.verify_order),
            "long_context": bool(args.long_context),
            "state_digest": compute_state_digest(sample_state),
            "network_called": False,
        }
        if args.summary:
            _emit_summary(summary_out)
        else:
            print(json.dumps(summary_out, indent=2, sort_keys=True))
        return 0

    decision = ask_pack(
        sample_state,
        sample_questions,
        model=args.model,
        base_url=args.base_url,
        long_context=bool(args.long_context),
        verify_order=bool(args.verify_order),
    )
    out = {
        "status": decision.status,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "fallback_reason": decision.fallback_reason,
        "answer": decision.answer,
    }
    if args.summary:
        _emit_summary(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if decision.status == "ok" else (
        EXIT_BUDGET_EXCEEDED
        if decision.error_code == "budget_exceeded" or decision.fallback_reason == "budget_exceeded"
        else 1
    )


def extract_topology_features(task: dict[str, Any]) -> dict[str, float]:
    """Extract normalized topology features in [0.0, 1.0] via fractalpus.jev_features."""
    try:
        from fractalpus.jev_features import extract_topology_features as _extract

        return _extract(task)
    except ImportError:
        file_count = float(task.get("file_count", 1.0) or 1.0)
        coupling_score = float(task.get("coupling_score", 0.0) or 0.0)
        cognitive_depth = float(task.get("cognitive_depth", 0.5) or 0.5)
        edges = task.get("edges") or task.get("dependencies") or []
        default_fanout = len(edges) / max(1.0, file_count) if isinstance(edges, (list, tuple)) else 0.0
        dependency_fanout = float(task.get("dependency_fanout", default_fanout) or 0.0)
        return {
            "file_count": min(1.0, max(0.0, file_count / 20.0)),
            "coupling_score": min(1.0, max(0.0, coupling_score)),
            "cognitive_depth": min(1.0, max(0.0, cognitive_depth)),
            "dependency_fanout": min(1.0, max(0.0, dependency_fanout / 5.0)),
        }


if __name__ == "__main__":
    sys.exit(main())
