"""Transport, retry/backoff, config loading, and API key resolution for Jev."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import http.client
import importlib.util as _importlib_util
import json
import logging
import math
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Literal
import urllib.error
import urllib.parse
import urllib.request

from ._facade import _facade_attr, _resolve_scripts_dir


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path` or adding non-stdlib imports."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = _resolve_scripts_dir() / "_sibling_loader.py"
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
_se_mod = _load_sibling_module("summary_emitter", base_dir=_resolve_scripts_dir())
_emit_summary = _se_mod.emit_summary
_receipts_mod = _load_sibling_module("jev_receipts", base_dir=_resolve_scripts_dir())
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
        cfg_mod = _load_sibling_module("config_loader", base_dir=_resolve_scripts_dir())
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
    ledger_path = _resolve_scripts_dir().parent / "fractalpus" / "budget" / "ledger.py"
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
        from .cache_keys import _redact_secrets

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
    if local_config_path is LOCAL_CONFIG_PATH:
        local_config_path = _facade_attr("LOCAL_CONFIG_PATH", LOCAL_CONFIG_PATH)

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

    reg_key = _facade_attr("_read_winreg_key", _read_winreg_key)("JEV_API_KEY")
    if reg_key:
        return reg_key, "winreg"

    return None, "none"


def _get_api_key() -> str:
    """Read and sanitize the resolved API key without printing or logging."""
    resolve_fn = _facade_attr("resolve_api_key", resolve_api_key)
    key, _source = resolve_fn()
    return key or ""


def is_configured(local_config_path: str | os.PathLike[str] | None = None) -> bool:
    """Return True if JEV_API_KEY resolves to a non-empty value."""
    resolve_fn = _facade_attr("resolve_api_key", resolve_api_key)
    if local_config_path is None:
        key, _source = resolve_fn()
    else:
        key, _source = resolve_fn(local_config_path=local_config_path)
    return key is not None


def _normalize_endpoint(base_url: str) -> str:
    """Return normalized scheme://host[:port]/v1/systemone without credentials or query."""
    parsed = urllib.parse.urlsplit(base_url.strip())
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.hostname or "").lower()
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return f"{scheme}://{netloc}/v1/systemone"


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
    redact_fn = _facade_attr("redact_error_summary", redact_error_summary)
    return redact_fn(text, max_len=240, extra_secrets=extra_secrets)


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


def _send_json_request_raw(
    req: urllib.request.Request,
    *,
    timeout_s: float,
    opener: Callable[..., Any] | None,
) -> tuple[dict[str, Any], Any, bytes]:
    """Execute an HTTP request, parse UTF-8 JSON without BOM, and return raw bytes."""
    urllib_mod = _facade_attr("urllib", urllib)
    open_fn = opener if opener is not None else urllib_mod.request.urlopen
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
    send_raw = _facade_attr("_send_json_request_raw", _send_json_request_raw)
    parsed, headers, _raw_bytes = send_raw(req, timeout_s=timeout_s, opener=opener)
    return parsed, headers


def _resolve_validate_response_payload() -> Callable[[Any], dict[str, Any]]:
    """Resolve validate_response_payload from the facade or validation cell."""
    fn = _facade_attr("validate_response_payload", None)
    if callable(fn):
        return fn
    from .validation import validate_response_payload  # type: ignore[import-not-found]

    return validate_response_payload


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
    from .cache_keys import _redact_secrets

    attempts = 0
    max_attempts = max(1, max(0, int(max_retries)) + 1)
    extra = (secret,) if secret else ()
    send_raw = _facade_attr("_send_json_request_raw", _send_json_request_raw)
    validate_fn = _resolve_validate_response_payload()
    read_err_fn = _facade_attr("_read_http_error_summary", _read_http_error_summary)
    parse_retry_fn = _facade_attr("_parse_retry_after", _parse_retry_after)
    time_mod = _facade_attr("time", time)

    while attempts < max_attempts:
        attempts += 1
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
        try:
            parsed, _resp_headers, raw_bytes = send_raw(req, timeout_s=timeout_s, opener=opener)
            validated = validate_fn(parsed)
            return validated, attempts, "ok", None, None, hashlib.sha256(raw_bytes).hexdigest()
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", 0)
            if code in _NON_RETRYABLE_INVALID_STATUSES:
                err_summary = read_err_fn(exc, extra_secrets=extra)
                return None, attempts, "invalid", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
            if code == 401:
                err_summary = read_err_fn(exc, extra_secrets=extra)
                return None, attempts, "unavailable", "auth_failed", err_summary, None
            if code in _RETRYABLE_STATUSES:
                if attempts < max_attempts:
                    retry_after = parse_retry_fn(getattr(exc, "headers", None))
                    backoff = retry_after if retry_after is not None else min(4.0, 0.25 * (2 ** (attempts - 1)))
                    if backoff > 0:
                        time_mod.sleep(backoff)
                    continue
                err_summary = read_err_fn(exc, extra_secrets=extra)
                return None, attempts, "unavailable", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
            err_summary = read_err_fn(exc, extra_secrets=extra)
            return None, attempts, "unavailable", _redact_secrets(f"http_{code}", extra_secrets=extra), err_summary, None
        except (TimeoutError, http.client.IncompleteRead):
            return None, attempts, "unavailable", "network_error", None, None
        except (urllib.error.URLError, ConnectionError, OSError, http.client.RemoteDisconnected):
            if attempts < max_attempts:
                backoff = min(4.0, 0.25 * (2 ** (attempts - 1)))
                if backoff > 0:
                    time_mod.sleep(backoff)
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


def list_models(
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Query GET {base_url}/v1/models and return parsed JSON."""
    from .cache_keys import _check_depth_and_finiteness

    if base_url == DEFAULT_BASE_URL:
        base_url = _facade_attr("DEFAULT_BASE_URL", DEFAULT_BASE_URL)
    url = f"{base_url.rstrip('/')}/v1/models"
    headers: dict[str, str] = {}
    is_cfg_fn = _facade_attr("is_configured", is_configured)
    get_key_fn = _facade_attr("_get_api_key", _get_api_key)
    send_fn = _facade_attr("_send_json_request", _send_json_request)
    if is_cfg_fn():
        headers["Authorization"] = f"Bearer {get_key_fn()}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    parsed, _resp_headers = send_fn(req, timeout_s=timeout_s, opener=opener)
    if not isinstance(parsed, Mapping):
        raise ValueError("models response must be a JSON object")
    _check_depth_and_finiteness(parsed, depth=0)
    return dict(parsed)
