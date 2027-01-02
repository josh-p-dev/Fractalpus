"""Live cross-project SmartScript v2 compounding pipeline.

Provides deterministic export, sanitization, SHA-256 integrity verification,
import, execution, and delta measurement for SmartScript v2 packs transferred
across repositories.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.sandbox_replay_verifier import (
    REASON_DETERMINISTIC,
    ReplayVerdictReceipt,
    compute_normalized_replay_sha256,
    normalize_line_endings_text,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

TRANSFER_SCHEMA_VERSION = "smartscript.v2.transfer"
SMARTSCRIPT_V2_SCHEMA = "smartscript.v2"
REPLAY_PROVENANCE_SCHEMA = "smartscript.v2.replay_provenance"
DEFAULT_STORE_RELPATH = ".ops/smartscripts"
REPO_ROOT_PLACEHOLDER = "<REPO_ROOT>"
REDACTED_SECRET_PLACEHOLDER = "<REDACTED_SECRET>"
REDACTED_PATH_PLACEHOLDER = "<LOCAL_PATH>"
DEFAULT_BASELINE_TOKENS_PER_PACK = 2500
DEFAULT_BASELINE_WALL_MS_PER_PACK = 1200.0
DEFAULT_USD_PER_1K_TOKENS = 0.003

_GRADUATED_STATUSES = frozenset({"graduated", "active", "verified"})

_SECRET_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "auth_token",
        "bearer_token",
        "secret",
        "client_secret",
        "secret_key",
        "password",
        "passwd",
        "authorization",
        "auth_header",
        "private_key",
        "credentials",
        "credential",
        "cookie",
        "set_cookie",
        "local_path",
        "user_home",
    }
)

_SECRET_KEY_SUBSTRINGS = (
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "auth_token",
    "client_secret",
    "secret_key",
    "private_key",
    "password",
    "passwd",
    "authorization",
)

# Regex patterns constructed cleanly without literal example secrets or user paths.
_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")),
    ("basic_auth", re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}")),
    ("prefixed_api_key", re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|glpat|xoxb|xoxp|AIza)[-_]?[A-Za-z0-9_\-]{16,}\b")),
    ("url_credentials", re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s:@]+:[^/\s@]+)@")),
    ("env_secret_assignment", re.compile(r"(?i)\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY)[A-Z0-9_]*)\s*=\s*([^\s\"';,]+|\"[^\"]*\"|'[^']*')")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
)

_WINDOWS_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|*?]+")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])(?:/Users|/home|/root|/srv)/[^\s\"'<>|*?]+")
_OPS_VAULT_RE = re.compile(
    r"(?:\.ops[\\/](?:founder_horcrux|vault|captures)|\.[a-z0-9_-]+-capture\.)",
    re.IGNORECASE,
)
_PRIVATE_NAMESPACE_RE = re.compile(r"\bPrivateEngine[A-Za-z0-9_]*\b")
_BASE64_MEDIA_URI_RE = re.compile(
    r"data:(?:image|video)/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{16,}",
    re.IGNORECASE,
)


class CompoundingError(Exception):
    """Base error for cross-project SmartScript v2 compounding."""


class BundleIntegrityError(CompoundingError):
    """Raised when a transfer bundle fails schema or SHA-256 verification."""


class SanitizationLeakError(CompoundingError):
    """Raised when a transfer bundle contains unsanitized secrets or local paths."""


class OutboundShareConsentError(CompoundingError, PermissionError):
    """Raised when outbound compounding export lacks valid verbatim human consent."""


class SandboxReplayGateError(CompoundingError):
    """Raised when a cross-project bundle fails the cross-OS sandbox replay gate."""


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


_CONSENT_PHRASE_TEMPLATE = "I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
_FORBIDDEN_BYPASS_ENV_VARS: tuple[str, ...] = (
    "FRACTALPUS_AUTO_APPROVE_SHARE",
    "FRACTALPUS_SKIP_CONSENT",
    "SMARTSCRIPT_SHARE_BYPASS",
    "SMARTSCRIPT_AUTO_PUBLISH",
)
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_SAFE_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _is_safe_pack_id(pack_id: str) -> bool:
    if not pack_id or not pack_id.strip():
        return False
    if "\x00" in pack_id or "/" in pack_id or "\\" in pack_id:
        return False
    if any(part == ".." for part in re.split(r"[\\/]+", pack_id)):
        return False
    return _SAFE_PACK_ID_RE.match(pack_id) is not None


def _fallback_require_verbatim_smartscript_share_consent(
    *,
    consent_receipt: Mapping[str, Any] | None,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Fail-closed fallback verifier matching SL-1 (#5944) consent contract."""
    if yes or force or auto_approve:
        raise OutboundShareConsentError(
            "Outbound SmartScript sharing forbids bypass flags (--yes/--force/--auto-approve)."
        )
    for env_name in _FORBIDDEN_BYPASS_ENV_VARS:
        if os.environ.get(env_name, "").strip().lower() in _TRUTHY_ENV_VALUES:
            raise OutboundShareConsentError(
                f"Outbound SmartScript sharing forbids bypass env var: {env_name}"
            )
    if not isinstance(consent_receipt, Mapping) or not consent_receipt:
        raise OutboundShareConsentError(
            "Outbound SmartScript sharing is default-OFF and requires a verbatim human consent receipt."
        )
    for bypass_key in ("yes", "force", "auto_approve", "bypass", "skip_consent"):
        if consent_receipt.get(bypass_key):
            raise OutboundShareConsentError(
                f"Outbound SmartScript consent receipt forbids bypass field: {bypass_key}"
            )
    src = str(source_repo_name or "").strip()
    if not src:
        raise OutboundShareConsentError("Missing required source_repo_name.")
    tgt = str(target_repo or "").strip()
    if not tgt:
        raise OutboundShareConsentError("Missing required target_repo.")
    receipt_src = str(consent_receipt.get("source_repo_name") or "").strip()
    if receipt_src != src:
        raise OutboundShareConsentError(
            f"Consent receipt source_repo_name mismatch: expected {src!r}, got {receipt_src!r}."
        )
    receipt_tgt = str(consent_receipt.get("target_repo") or "").strip()
    if receipt_tgt != tgt:
        raise OutboundShareConsentError(
            f"Consent receipt target_repo mismatch: expected {tgt!r}, got {receipt_tgt!r}."
        )
    if consent_receipt.get("preview_shown") is not True:
        raise OutboundShareConsentError("Outbound SmartScript sharing requires preview_shown=True.")
    if consent_receipt.get("bucket_a_redacted") is not True:
        raise OutboundShareConsentError("Outbound SmartScript sharing requires bucket_a_redacted=True.")
    expected_sha = str(pack_sha256 or "").strip().lower()
    receipt_sha = str(consent_receipt.get("pack_sha256") or "").strip().lower()
    if not expected_sha or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise OutboundShareConsentError("Invalid or missing expected pack_sha256 hex digest.")
    if not receipt_sha or not hmac.compare_digest(receipt_sha, expected_sha):
        raise OutboundShareConsentError(
            f"Consent receipt pack_sha256 mismatch: expected {expected_sha!r}, got {receipt_sha!r}."
        )
    expected_phrase = _CONSENT_PHRASE_TEMPLATE.format(source_repo_name=src, target_repo=tgt)
    typed_phrase = str(
        consent_receipt.get("typed_phrase")
        or consent_receipt.get("consent_phrase")
        or ""
    ).strip()
    if typed_phrase != expected_phrase:
        raise OutboundShareConsentError(
            f"Outbound SmartScript sharing requires exact verbatim phrase: {expected_phrase!r}"
        )
    if payload is not None:
        leaks = detect_unsanitized_leaks(payload)
        if leaks:
            raise SanitizationLeakError("; ".join(f"unsanitized_leak:{leak}" for leak in leaks))
    return {
        "ok": True,
        "source_repo_name": src,
        "target_repo": tgt,
        "pack_sha256": expected_sha,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": expected_phrase,
    }


def _verify_outbound_share_consent(
    *,
    consent_receipt: Mapping[str, Any] | None,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Delegate to SL-1 (#5944) consent gate when present, else fail-closed fallback."""
    if yes or force or auto_approve:
        raise OutboundShareConsentError(
            "Outbound SmartScript sharing forbids bypass flags (--yes/--force/--auto-approve)."
        )
    try:
        from fractalpus.security.smartscript_share_consent import (
            require_verbatim_smartscript_share_consent,
        )
    except ImportError:
        return _fallback_require_verbatim_smartscript_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
            payload=payload,
            yes=yes,
            force=force,
            auto_approve=auto_approve,
        )
    try:
        result = require_verbatim_smartscript_share_consent(
            consent_receipt=consent_receipt,
            source_repo_name=source_repo_name,
            target_repo=target_repo,
            pack_sha256=pack_sha256,
            payload=payload,
        )
    except CompoundingError:
        raise
    except Exception as exc:
        raise OutboundShareConsentError(str(exc)) from exc
    return dict(result) if isinstance(result, Mapping) else {"ok": True}


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` deterministically as UTF-8 canonical JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _require_finite_float(
    value: Any,
    name: str,
    *,
    default: float = 0.0,
    allow_negative: bool = False,
) -> float:
    """Validate a numeric value as a finite float; fail closed on NaN/Inf/bool."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise CompoundingError(f"Invalid boolean value for {name}: {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CompoundingError(f"Invalid numeric value for {name}: {value!r}") from exc
    if not math.isfinite(parsed):
        raise CompoundingError(f"Non-finite numeric value for {name}: {value!r}")
    if not allow_negative and parsed < 0.0:
        return 0.0
    return parsed


def _require_non_negative_int(
    value: Any,
    name: str,
    *,
    default: int = 0,
) -> int:
    """Validate a numeric value as a non-negative integer; fail closed on NaN/Inf/bool."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise CompoundingError(f"Invalid boolean value for {name}: {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise CompoundingError(f"Non-finite numeric value for {name}: {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CompoundingError(f"Invalid integer value for {name}: {value!r}") from exc
    return max(0, parsed)


def compute_sha256_digest(payload: Any) -> str:
    """Return the hex SHA-256 digest of ``payload``'s canonical JSON representation."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _normalize_line_endings_recursive(value: Any) -> Any:
    """Recursively normalize CRLF/CR line endings to LF across JSON-like values."""
    if isinstance(value, str):
        return normalize_line_endings_text(value)
    if isinstance(value, Mapping):
        return {
            normalize_line_endings_text(str(k)): _normalize_line_endings_recursive(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_normalize_line_endings_recursive(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_line_endings_recursive(item) for item in value]
    return value


def compute_normalized_sha256_digest(payload: Any) -> str:
    """Return SHA-256 hex digest after cross-OS line-ending normalization."""
    return compute_sha256_digest(_normalize_line_endings_recursive(payload))


def verify_replay_verdict_receipt(
    replay_receipt: ReplayVerdictReceipt | Mapping[str, Any] | None,
    *,
    expected_skill_id: str | None = None,
    packs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fail-closed verifier requiring a passing cross-OS ``ReplayVerdictReceipt``."""
    if replay_receipt is None:
        raise SandboxReplayGateError(
            "missing_replay_verdict_receipt: cross-project export requires a passed ReplayVerdictReceipt."
        )

    if isinstance(replay_receipt, ReplayVerdictReceipt):
        if not replay_receipt.passed:
            detail = ", ".join(replay_receipt.drift_details) or replay_receipt.reason_code
            raise SandboxReplayGateError(
                f"failed_replay_verdict_receipt:{replay_receipt.skill_id}:{detail}"
            )
        skill_id = normalize_line_endings_text(replay_receipt.skill_id).strip()
        schema_version = normalize_line_endings_text(replay_receipt.schema_version).strip()
        timestamp_utc = normalize_line_endings_text(replay_receipt.timestamp_utc).strip()
        normalize_le = bool(replay_receipt.normalize_line_endings)
        baseline_sha384 = replay_receipt.baseline_sha384.strip().lower()
        replay_sha384 = replay_receipt.replay_sha384.strip().lower()
        reason_code = replay_receipt.reason_code
        drift_details: list[str] = list(replay_receipt.drift_details)
        replay_sha256 = compute_normalized_replay_sha256(replay_receipt)
    elif isinstance(replay_receipt, Mapping):
        deterministic = replay_receipt.get("deterministic")
        reason_code = str(replay_receipt.get("reason_code") or "")
        raw_drift = replay_receipt.get("drift_details", ())
        if not isinstance(raw_drift, (list, tuple)):
            raise SandboxReplayGateError(
                "invalid_replay_verdict_receipt:drift_details_not_sequence"
            )
        drift_details = [str(item) for item in raw_drift]
        baseline_sha384 = str(replay_receipt.get("baseline_sha384") or "").strip().lower()
        replay_sha384 = str(replay_receipt.get("replay_sha384") or "").strip().lower()
        skill_id = normalize_line_endings_text(str(replay_receipt.get("skill_id") or "")).strip()
        schema_version = normalize_line_endings_text(
            str(replay_receipt.get("schema_version") or "")
        ).strip()
        timestamp_utc = normalize_line_endings_text(
            str(replay_receipt.get("timestamp_utc") or "")
        ).strip()
        normalize_le = bool(replay_receipt.get("normalize_line_endings", False))
        if (
            deterministic is not True
            or reason_code != REASON_DETERMINISTIC
            or len(drift_details) > 0
            or not baseline_sha384
            or not hmac.compare_digest(baseline_sha384, replay_sha384)
        ):
            detail = ", ".join(drift_details) or reason_code or "non_deterministic"
            raise SandboxReplayGateError(f"failed_replay_verdict_receipt:{skill_id}:{detail}")
        replay_sha256 = compute_normalized_sha256_digest(
            {
                "schema_version": schema_version,
                "skill_id": skill_id,
                "deterministic": True,
                "reason_code": REASON_DETERMINISTIC,
                "normalize_line_endings": normalize_le,
                "baseline_sha384": baseline_sha384,
                "replay_sha384": replay_sha384,
            }
        )
    else:
        raise SandboxReplayGateError(
            "invalid_replay_verdict_receipt:"
            f"expected ReplayVerdictReceipt or mapping, got {type(replay_receipt).__name__}"
        )

    if not skill_id:
        raise SandboxReplayGateError("invalid_replay_verdict_receipt:missing_skill_id")
    if expected_skill_id is not None and skill_id != normalize_line_endings_text(expected_skill_id).strip():
        raise SandboxReplayGateError(
            f"replay_skill_id_mismatch:expected={expected_skill_id!r},got={skill_id!r}"
        )
    if not _SHA384_HEX_RE.fullmatch(baseline_sha384) or not _SHA384_HEX_RE.fullmatch(replay_sha384):
        raise SandboxReplayGateError("invalid_replay_verdict_receipt:invalid_sha384_digest")
    if not hmac.compare_digest(baseline_sha384, replay_sha384):
        raise SandboxReplayGateError(
            "failed_replay_verdict_receipt:baseline_replay_sha384_mismatch"
        )

    provenance: dict[str, Any] = {
        "provenance_schema": REPLAY_PROVENANCE_SCHEMA,
        "schema_version": schema_version,
        "skill_id": skill_id,
        "timestamp_utc": timestamp_utc,
        "deterministic": True,
        "passed": True,
        "reason_code": reason_code,
        "normalize_line_endings": normalize_le,
        "baseline_sha384": baseline_sha384,
        "replay_sha384": replay_sha384,
        "replay_sha256": replay_sha256,
        "drift_details": drift_details,
    }
    if packs is not None:
        provenance["normalized_packs_sha256"] = compute_normalized_sha256_digest(list(packs))
    return provenance


def verify_bundle_replay_provenance(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """Verify embedded ``replay_provenance`` on a transfer bundle (zero-trust import)."""
    provenance = bundle.get("replay_provenance")
    if not isinstance(provenance, Mapping):
        raise SandboxReplayGateError("missing_replay_provenance")

    if provenance.get("provenance_schema") != REPLAY_PROVENANCE_SCHEMA:
        raise SandboxReplayGateError(
            f"invalid_replay_provenance_schema:{provenance.get('provenance_schema')!r}"
        )
    if provenance.get("passed") is not True or provenance.get("deterministic") is not True:
        raise SandboxReplayGateError("failed_replay_provenance:not_passed")
    if provenance.get("reason_code") != REASON_DETERMINISTIC:
        raise SandboxReplayGateError(
            f"failed_replay_provenance:reason_code={provenance.get('reason_code')!r}"
        )
    raw_drift = provenance.get("drift_details", [])
    if not isinstance(raw_drift, (list, tuple)) or len(raw_drift) > 0:
        raise SandboxReplayGateError("failed_replay_provenance:non_empty_drift_details")

    baseline_sha384 = str(provenance.get("baseline_sha384") or "").strip().lower()
    replay_sha384 = str(provenance.get("replay_sha384") or "").strip().lower()
    if not _SHA384_HEX_RE.fullmatch(baseline_sha384) or not _SHA384_HEX_RE.fullmatch(replay_sha384):
        raise SandboxReplayGateError("invalid_replay_provenance:invalid_sha384_digest")
    if not hmac.compare_digest(baseline_sha384, replay_sha384):
        raise SandboxReplayGateError("failed_replay_provenance:baseline_replay_sha384_mismatch")

    schema_version = normalize_line_endings_text(str(provenance.get("schema_version") or "")).strip()
    skill_id = normalize_line_endings_text(str(provenance.get("skill_id") or "")).strip()
    if not skill_id:
        raise SandboxReplayGateError("invalid_replay_provenance:missing_skill_id")
    normalize_le = bool(provenance.get("normalize_line_endings", False))

    recorded_replay_sha256 = str(provenance.get("replay_sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(recorded_replay_sha256):
        raise SandboxReplayGateError("invalid_replay_provenance:invalid_replay_sha256")
    expected_replay_sha256 = compute_normalized_sha256_digest(
        {
            "schema_version": schema_version,
            "skill_id": skill_id,
            "deterministic": True,
            "reason_code": REASON_DETERMINISTIC,
            "normalize_line_endings": normalize_le,
            "baseline_sha384": baseline_sha384,
            "replay_sha384": replay_sha384,
        }
    )
    if not hmac.compare_digest(recorded_replay_sha256, expected_replay_sha256):
        raise SandboxReplayGateError(
            f"replay_provenance_sha256_mismatch:expected={expected_replay_sha256},got={recorded_replay_sha256}"
        )

    recorded_packs_sha256 = provenance.get("normalized_packs_sha256")
    if recorded_packs_sha256 is not None:
        recorded_packs_str = str(recorded_packs_sha256).strip().lower()
        if not _SHA256_HEX_RE.fullmatch(recorded_packs_str):
            raise SandboxReplayGateError("invalid_replay_provenance:invalid_normalized_packs_sha256")
        entries = bundle.get("packs")
        pack_payloads = [
            entry["pack"]
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, Mapping) and isinstance(entry.get("pack"), Mapping)
        ]
        expected_packs_sha256 = compute_normalized_sha256_digest(pack_payloads)
        if not hmac.compare_digest(recorded_packs_str, expected_packs_sha256):
            raise SandboxReplayGateError(
                "replay_provenance_packs_sha256_mismatch:"
                f"expected={expected_packs_sha256},got={recorded_packs_str}"
            )

    return dict(provenance)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_store_dir(repo: Path | str, store_dir: Path | str | None = None) -> Path:
    if store_dir is not None:
        return Path(store_dir)
    return Path(repo) / DEFAULT_STORE_RELPATH


def _is_secret_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SECRET_KEY_NAMES:
        return True
    if normalized.endswith(("_token", "_secret", "_password", "_apikey", "_api_key", "_private_key")):
        return True
    return any(sub in normalized for sub in _SECRET_KEY_SUBSTRINGS)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _extract_pack_id(pack: Mapping[str, Any], fallback: str | None = None) -> str:
    for key in ("pack_id", "skill_id", "id", "name"):
        value = pack.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if fallback:
        return fallback
    raise CompoundingError("SmartScript v2 pack is missing pack_id/skill_id")


def _is_graduated_pack(pack: Mapping[str, Any]) -> bool:
    if pack.get("graduated") is True:
        return True
    status = pack.get("status")
    return isinstance(status, str) and status.strip().lower() in _GRADUATED_STATUSES


def _build_repo_root_variants(repo_root: Path | str | None) -> list[str]:
    if repo_root is None:
        return []
    raw = str(repo_root).strip()
    if not raw:
        return []
    variants: list[str] = []
    candidates = [
        raw,
        raw.replace("\\", "/"),
        raw.replace("/", "\\"),
    ]
    try:
        resolved = str(Path(repo_root).resolve())
        candidates.extend(
            [
                resolved,
                resolved.replace("\\", "/"),
                resolved.replace("/", "\\"),
            ]
        )
    except OSError:
        pass
    seen: set[str] = set()
    for candidate in candidates:
        trimmed = candidate.rstrip("/\\")
        if trimmed and trimmed not in seen:
            seen.add(trimmed)
            variants.append(trimmed)
    variants.sort(key=len, reverse=True)
    return variants


def _sanitize_string(
    value: str,
    repo_variants: Sequence[str],
    counters: dict[str, int],
) -> str:
    result = value

    # 1. Scrub secrets inside free-form strings.
    for name, pattern in _SECRET_VALUE_PATTERNS:
        if name == "url_credentials":
            def _replace_url(match: re.Match[str]) -> str:
                counters["secrets_redacted"] += 1
                return f"{match.group(1)}{REDACTED_SECRET_PLACEHOLDER}@"

            result = pattern.sub(_replace_url, result)
        elif name == "env_secret_assignment":
            def _replace_env(match: re.Match[str]) -> str:
                assigned = match.group(2)
                if assigned.strip("\"'") == REDACTED_SECRET_PLACEHOLDER:
                    return match.group(0)
                counters["secrets_redacted"] += 1
                return f"{match.group(1)}={REDACTED_SECRET_PLACEHOLDER}"

            result = pattern.sub(_replace_env, result)
        else:
            def _replace_secret(match: re.Match[str]) -> str:
                counters["secrets_redacted"] += 1
                return REDACTED_SECRET_PLACEHOLDER

            result = pattern.sub(_replace_secret, result)

    # 2. Replace repo_root variants (both POSIX and Windows slashes) first.
    for variant in repo_variants:
        if variant in result:
            count = result.count(variant)
            result = result.replace(variant, REPO_ROOT_PLACEHOLDER)
            counters["paths_normalized"] += count

    # 3. Normalize any remaining machine-local absolute paths.
    def _replace_local_path(match: re.Match[str]) -> str:
        counters["paths_normalized"] += 1
        return REDACTED_PATH_PLACEHOLDER

    result = _WINDOWS_ABS_PATH_RE.sub(_replace_local_path, result)
    result = _POSIX_HOME_PATH_RE.sub(_replace_local_path, result)
    return result


def _sanitize_value(
    value: Any,
    repo_variants: Sequence[str],
    counters: dict[str, int],
    *,
    key_name: str | None = None,
) -> Any:
    if key_name is not None and _is_secret_key(key_name):
        if value is None or value == "" or value == REDACTED_SECRET_PLACEHOLDER:
            return value
        counters["secrets_redacted"] += 1
        return REDACTED_SECRET_PLACEHOLDER

    if isinstance(value, str):
        return _sanitize_string(value, repo_variants, counters)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            sk = str(k)
            sanitized[sk] = _sanitize_value(v, repo_variants, counters, key_name=sk)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_value(item, repo_variants, counters) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item, repo_variants, counters) for item in value]
    return value


def sanitize_pack_payload(
    pack: Mapping[str, Any],
    repo_root: Path | str | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a sanitized copy of ``pack`` and redaction/normalization counters."""
    counters = {"secrets_redacted": 0, "paths_normalized": 0}
    repo_variants = _build_repo_root_variants(repo_root)
    sanitized = _sanitize_value(dict(pack), repo_variants, counters)
    return sanitized, counters


def _scan_leaks(value: Any, path: str, leaks: list[str], *, key_name: str | None = None) -> None:
    if (
        key_name is not None
        and _is_secret_key(key_name)
        and value not in (None, "", REDACTED_SECRET_PLACEHOLDER)
    ):
        leaks.append(f"secret_key:{path}")
        return

    if isinstance(value, str):
        for name, pattern in _SECRET_VALUE_PATTERNS:
            if name == "env_secret_assignment":
                for match in pattern.finditer(value):
                    if match.group(2).strip("\"'") != REDACTED_SECRET_PLACEHOLDER:
                        leaks.append(f"{name}:{path}")
            elif name == "url_credentials":
                for match in pattern.finditer(value):
                    if match.group(2) != REDACTED_SECRET_PLACEHOLDER:
                        leaks.append(f"{name}:{path}")
            elif pattern.search(value):
                leaks.append(f"{name}:{path}")

        if _WINDOWS_ABS_PATH_RE.search(value):
            leaks.append(f"windows_abs_path:{path}")
        if _POSIX_HOME_PATH_RE.search(value):
            leaks.append(f"posix_home_path:{path}")
        if _OPS_VAULT_RE.search(value):
            leaks.append(f"ops_vault_path:{path}")
        if _PRIVATE_NAMESPACE_RE.search(value):
            leaks.append(f"private_identifier:{path}")
        if _BASE64_MEDIA_URI_RE.search(value):
            leaks.append(f"base64_media_uri:{path}")
        return

    if isinstance(value, Mapping):
        for k, v in value.items():
            sk = str(k)
            child = f"{path}.{sk}" if path else sk
            _scan_leaks(v, child, leaks, key_name=sk)
        return

    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _scan_leaks(item, f"{path}[{idx}]", leaks)


def detect_unsanitized_leaks(payload: Any) -> list[str]:
    """Recursively scan ``payload`` for remaining secrets or machine-local paths."""
    leaks: list[str] = []
    _scan_leaks(payload, "$", leaks)
    return leaks


def load_graduated_packs(
    source_repo: Path | str,
    *,
    store_dir: Path | str | None = None,
    include_ungraduated: bool = False,
) -> list[dict[str, Any]]:
    """Discover and load SmartScript v2 packs from ``source_repo``."""
    resolved_store = _resolve_store_dir(source_repo, store_dir)
    if not resolved_store.exists():
        return []

    candidate_files: list[Path] = []
    for entry in sorted(resolved_store.iterdir(), key=lambda p: p.name):
        if entry.is_file() and entry.suffix == ".json":
            candidate_files.append(entry)
        elif entry.is_dir():
            manifest = entry / "manifest.json"
            if manifest.is_file():
                candidate_files.append(manifest)

    packs: list[dict[str, Any]] = []
    for file_path in candidate_files:
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CompoundingError(f"Failed to read SmartScript pack {file_path}: {exc}") from exc
        if not isinstance(raw, dict):
            continue
        schema = raw.get("schema_version")
        if schema is not None and schema != SMARTSCRIPT_V2_SCHEMA:
            continue
        if not include_ungraduated and not _is_graduated_pack(raw):
            continue
        if "pack_id" not in raw and "skill_id" not in raw:
            fallback_id = file_path.parent.name if file_path.name == "manifest.json" else file_path.stem
            raw["pack_id"] = fallback_id
        packs.append(raw)

    packs.sort(key=lambda p: _extract_pack_id(p, fallback=""))
    return packs


def _bundle_without_manifest_sha(bundle: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in bundle.items() if k != "manifest_sha256"}


def export_compounding_bundle(
    source_repo: Path | str,
    output_path: Path | str | None = None,
    *,
    packs: Sequence[Mapping[str, Any]] | None = None,
    store_dir: Path | str | None = None,
    source_label: str | None = None,
    target_repo: str | None = None,
    consent_receipt: Mapping[str, Any] | None = None,
    replay_receipt: ReplayVerdictReceipt | Mapping[str, Any] | None = None,
    require_replay_receipt: bool = True,
    created_at: str | None = None,
    include_ungraduated: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Export sanitized, SHA-256-sealed SmartScript v2 packs into a transfer bundle.

    P0 Security Contract (#5945): default-OFF fail-closed. Requires a valid verbatim
    human consent receipt matching ``source_repo_name``, ``target_repo``,
    ``pack_sha256`` (``manifest_sha256``), ``preview_shown=True``, and
    ``bucket_a_redacted=True``.
    """
    if yes or force or auto_approve:
        raise OutboundShareConsentError(
            "Outbound SmartScript sharing forbids bypass flags (--yes/--force/--auto-approve)."
        )
    source_root = Path(source_repo)
    raw_packs = (
        list(packs)
        if packs is not None
        else load_graduated_packs(
            source_root,
            store_dir=store_dir,
            include_ungraduated=include_ungraduated,
        )
    )

    total_secrets = 0
    total_paths = 0
    exported_entries: list[dict[str, Any]] = []
    for raw_pack in raw_packs:
        pack_id = _extract_pack_id(raw_pack)
        sanitized, counters = sanitize_pack_payload(raw_pack, repo_root=source_root)
        sanitized.setdefault("schema_version", SMARTSCRIPT_V2_SCHEMA)
        sanitized.setdefault("pack_id", pack_id)
        pack_sha = compute_sha256_digest(sanitized)
        total_secrets += counters["secrets_redacted"]
        total_paths += counters["paths_normalized"]
        exported_entries.append(
            {
                "pack_id": pack_id,
                "sha256": pack_sha,
                "sanitization": counters,
                "pack": sanitized,
            }
        )

    exported_entries.sort(key=lambda item: item["pack_id"])

    bundle: dict[str, Any] = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "created_at": created_at if created_at is not None else _utc_now_iso(),
        "source_label": source_label or source_root.name or "source",
        "pack_count": len(exported_entries),
        "sanitization_summary": {
            "secrets_redacted": total_secrets,
            "paths_normalized": total_paths,
        },
        "packs": exported_entries,
    }

    if replay_receipt is not None:
        pack_payloads = [entry["pack"] for entry in exported_entries]
        bundle["replay_provenance"] = verify_replay_verdict_receipt(
            replay_receipt,
            packs=pack_payloads,
        )

    bundle["manifest_sha256"] = compute_sha256_digest(_bundle_without_manifest_sha(bundle))

    # Double airlock: verify final serialized bytes BEFORE any disk write.
    leaks = detect_unsanitized_leaks(bundle)
    if leaks:
        raise SanitizationLeakError("; ".join(f"unsanitized_leak:{leak}" for leak in leaks))

    resolved_source_name = str(bundle["source_label"]).strip()
    resolved_target_repo = (
        str(target_repo).strip()
        if target_repo is not None
        else str((consent_receipt or {}).get("target_repo") or "").strip()
    )
    _verify_outbound_share_consent(
        consent_receipt=consent_receipt,
        source_repo_name=resolved_source_name,
        target_repo=resolved_target_repo,
        pack_sha256=bundle["manifest_sha256"],
        payload=bundle,
        yes=yes,
        force=force,
        auto_approve=auto_approve,
    )

    if require_replay_receipt and replay_receipt is None:
        raise SandboxReplayGateError(
            "missing_replay_verdict_receipt: cross-project export requires a passed ReplayVerdictReceipt."
        )

    if output_path is not None and not dry_run:
        _atomic_write_json(Path(output_path), bundle)

    return bundle


def _load_bundle_input(bundle: Mapping[str, Any] | Path | str) -> dict[str, Any]:
    if isinstance(bundle, Mapping):
        return dict(bundle)
    bundle_path = Path(bundle)
    try:
        loaded = json.loads(bundle_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BundleIntegrityError(f"Failed to load bundle from {bundle_path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise BundleIntegrityError("Bundle payload must be a JSON object")
    return loaded


def verify_bundle_integrity(
    bundle: Mapping[str, Any] | Path | str,
    *,
    check_sanitization: bool = True,
    require_replay_provenance: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """Verify transfer bundle schema, manifest SHA-256, per-pack SHA-256, and sanitization."""
    data = _load_bundle_input(bundle)
    errors: list[str] = []
    leak_errors: list[str] = []
    verified_pack_ids: list[str] = []

    schema = data.get("schema_version")
    if schema != TRANSFER_SCHEMA_VERSION:
        errors.append(f"invalid_schema_version:{schema!r}")

    raw_manifest_sha = data.get("manifest_sha256")
    if not isinstance(raw_manifest_sha, str):
        recorded_manifest_sha = ""
        errors.append(f"invalid_manifest_sha256:{raw_manifest_sha!r}")
    else:
        recorded_manifest_sha = raw_manifest_sha
    try:
        expected_manifest_sha = compute_sha256_digest(_bundle_without_manifest_sha(data))
    except (TypeError, ValueError) as exc:
        expected_manifest_sha = ""
        errors.append(f"unserializable_manifest:{exc}")
    if expected_manifest_sha and (
        not recorded_manifest_sha
        or not hmac.compare_digest(recorded_manifest_sha, expected_manifest_sha)
    ):
        errors.append(
            f"manifest_sha256_mismatch:expected={expected_manifest_sha},got={recorded_manifest_sha}"
        )

    entries = data.get("packs")
    if not isinstance(entries, list):
        errors.append("invalid_packs_list")
        entries = []
    elif "pack_count" in data:
        raw_count = data.get("pack_count")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int):
            errors.append(f"invalid_pack_count:{raw_count!r}")
        elif raw_count != len(entries):
            errors.append(f"pack_count_mismatch:recorded={raw_count},actual={len(entries)}")

    if "sanitization_summary" in data and not isinstance(data.get("sanitization_summary"), Mapping):
        errors.append("invalid_sanitization_summary")

    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            errors.append(f"invalid_pack_entry:{idx}")
            continue
        pack_obj = entry.get("pack")
        if not isinstance(pack_obj, Mapping):
            errors.append(f"missing_pack_payload:{idx}")
            continue
        raw_entry_id = entry.get("pack_id")
        if raw_entry_id is not None and not isinstance(raw_entry_id, str):
            errors.append(f"invalid_pack_id:non_string:{raw_entry_id!r}")
            continue
        entry_id = raw_entry_id.strip() if isinstance(raw_entry_id, str) else ""
        raw_obj_pack_id = pack_obj.get("pack_id")
        if raw_obj_pack_id is not None and not isinstance(raw_obj_pack_id, str):
            errors.append(f"invalid_pack_id:non_string:{raw_obj_pack_id!r}")
            continue
        obj_pack_id = raw_obj_pack_id.strip() if isinstance(raw_obj_pack_id, str) else ""
        if entry_id and obj_pack_id and entry_id != obj_pack_id:
            errors.append(f"pack_id_mismatch:{entry_id}!={obj_pack_id}")
            continue
        pack_id = str(entry_id or obj_pack_id or pack_obj.get("skill_id") or f"pack_{idx}")
        if not _is_safe_pack_id(pack_id):
            errors.append(f"unsafe_pack_id:{pack_id!r}")
            continue
        raw_recorded_sha = entry.get("sha256")
        if not isinstance(raw_recorded_sha, str):
            errors.append(f"invalid_pack_sha256:{pack_id}:{raw_recorded_sha!r}")
            continue
        recorded_sha = raw_recorded_sha
        try:
            computed_sha = compute_sha256_digest(pack_obj)
        except (TypeError, ValueError) as exc:
            errors.append(f"unserializable_pack:{pack_id}:{exc}")
            continue
        if not recorded_sha or not hmac.compare_digest(recorded_sha, computed_sha):
            errors.append(f"pack_sha256_mismatch:{pack_id}:expected={computed_sha},got={recorded_sha}")
            continue
        verified_pack_ids.append(pack_id)

    if check_sanitization:
        leaks = detect_unsanitized_leaks(data)
        if leaks:
            leak_errors.extend(f"unsanitized_leak:{leak}" for leak in leaks)

    replay_errors: list[str] = []
    replay_verified = False
    if "replay_provenance" in data or require_replay_provenance:
        try:
            verify_bundle_replay_provenance(data)
            replay_verified = True
        except SandboxReplayGateError as exc:
            replay_errors.append(str(exc))

    all_errors = errors + leak_errors + replay_errors
    result = {
        "ok": len(all_errors) == 0,
        "errors": all_errors,
        "pack_count": len(entries),
        "manifest_sha256": recorded_manifest_sha or expected_manifest_sha,
        "verified_pack_ids": verified_pack_ids,
        "replay_verified": replay_verified,
    }

    if strict:
        if errors:
            raise BundleIntegrityError("; ".join(errors))
        if leak_errors:
            raise SanitizationLeakError("; ".join(leak_errors))
        if replay_errors:
            raise SandboxReplayGateError("; ".join(replay_errors))

    return result


def import_compounding_bundle(
    bundle: Mapping[str, Any] | Path | str,
    target_repo: Path | str,
    *,
    store_dir: Path | str | None = None,
    require_replay_provenance: bool = False,
) -> dict[str, Any]:
    """Verify and materialize a compounding transfer bundle into ``target_repo``."""
    data = _load_bundle_input(bundle)
    verification = verify_bundle_integrity(
        data,
        check_sanitization=True,
        require_replay_provenance=require_replay_provenance,
        strict=True,
    )

    target_root = Path(target_repo)
    resolved_store = _resolve_store_dir(target_root, store_dir)
    resolved_store.mkdir(parents=True, exist_ok=True)

    store_resolved = resolved_store.resolve()
    imported_pack_ids: list[str] = []
    for entry in data.get("packs", []):
        pack_obj = dict(entry["pack"])
        pack_id = _extract_pack_id(pack_obj, fallback=entry.get("pack_id"))
        if not _is_safe_pack_id(pack_id):
            raise BundleIntegrityError(f"unsafe_pack_id:{pack_id!r}")
        dest = (store_resolved / f"{pack_id}.json").resolve()
        if not dest.is_relative_to(store_resolved):
            raise BundleIntegrityError(f"dest_path_escapes_store:{pack_id!r}")
        _atomic_write_json(dest, pack_obj)
        imported_pack_ids.append(pack_id)

    return {
        "ok": True,
        "target_repo": str(target_root),
        "store_dir": str(resolved_store),
        "imported_count": len(imported_pack_ids),
        "imported_pack_ids": imported_pack_ids,
        "manifest_sha256": verification["manifest_sha256"],
        "replay_verified": verification["replay_verified"],
    }


def _default_step_runner(pack: dict[str, Any], target_root: Path) -> dict[str, Any]:
    command = pack.get("command")
    shell_cmd = pack.get("shell")
    action = str(pack.get("action") or "").strip().lower()
    repo_str = str(target_root)

    if isinstance(command, list) and command:
        resolved_cmd = [str(part).replace(REPO_ROOT_PLACEHOLDER, repo_str) for part in command]
        proc = subprocess.run(
            resolved_cmd,
            cwd=repo_str,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "tokens_used": 0,
        }

    if isinstance(command, str) and command.strip():
        resolved_str = command.replace(REPO_ROOT_PLACEHOLDER, repo_str)
        proc = subprocess.run(
            resolved_str,
            cwd=repo_str,
            shell=True,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "tokens_used": 0,
        }

    if isinstance(shell_cmd, str) and shell_cmd.strip():
        resolved_str = shell_cmd.replace(REPO_ROOT_PLACEHOLDER, repo_str)
        proc = subprocess.run(
            resolved_str,
            cwd=repo_str,
            shell=True,
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "tokens_used": 0,
        }

    if action == "echo":
        message = str(pack.get("message") or "").replace(REPO_ROOT_PLACEHOLDER, repo_str)
        return {"ok": True, "returncode": 0, "stdout": message, "stderr": "", "tokens_used": 0}

    return {"ok": True, "returncode": 0, "stdout": "", "stderr": "", "tokens_used": 0}


def execute_transferred_packs(
    target_repo: Path | str,
    pack_ids: Sequence[str] | None = None,
    *,
    store_dir: Path | str | None = None,
    step_runner: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute materialized SmartScript v2 packs in ``target_repo`` and record receipts."""
    target_root = Path(target_repo)
    resolved_store = _resolve_store_dir(target_root, store_dir)
    runner = step_runner or _default_step_runner

    if not resolved_store.exists():
        return {
            "ok": True,
            "executed_count": 0,
            "zero_dollar_hits": 0,
            "total_wall_ms": 0.0,
            "total_tokens": 0,
            "receipts": [],
        }

    available: dict[str, dict[str, Any]] = {}
    for entry in sorted(resolved_store.iterdir(), key=lambda p: p.name):
        if entry.is_file() and entry.suffix == ".json":
            try:
                pack = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CompoundingError(f"Failed to read SmartScript pack {entry}: {exc}") from exc
            if isinstance(pack, dict):
                pid = _extract_pack_id(pack, fallback=entry.stem)
                available[pid] = pack
        elif entry.is_dir() and (entry / "manifest.json").is_file():
            manifest_path = entry / "manifest.json"
            try:
                pack = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CompoundingError(f"Failed to read SmartScript pack {manifest_path}: {exc}") from exc
            if isinstance(pack, dict):
                pid = _extract_pack_id(pack, fallback=entry.name)
                available[pid] = pack

    selected_ids = list(pack_ids) if pack_ids is not None else sorted(available.keys())
    receipts: list[dict[str, Any]] = []
    zero_dollar_hits = 0
    total_wall_ms = 0.0
    total_tokens = 0
    all_ok = True

    for pid in selected_ids:
        if pid not in available:
            raise CompoundingError(f"Pack not found in target store: {pid}")
        pack = available[pid]
        t0 = time.perf_counter()
        outcome = runner(pack, target_root)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(outcome, Mapping):
            raise CompoundingError(
                f"step_runner returned non-mapping outcome for pack {pid}: {type(outcome).__name__}"
            )
        if not math.isfinite(elapsed_ms) or elapsed_ms < 0.0:
            elapsed_ms = 0.0
        ok = bool(outcome.get("ok", True))
        tokens = _require_non_negative_int(outcome.get("tokens_used", 0), "tokens_used")
        is_zero_dollar = ok and tokens == 0
        if is_zero_dollar:
            zero_dollar_hits += 1
        if not ok:
            all_ok = False
        total_wall_ms += elapsed_ms
        total_tokens += tokens
        receipts.append(
            {
                "pack_id": pid,
                "ok": ok,
                "zero_dollar_hit": is_zero_dollar,
                "wall_ms": round(elapsed_ms, 4),
                "tokens_used": tokens,
                "outcome": outcome,
            }
        )

    return {
        "ok": all_ok,
        "executed_count": len(receipts),
        "zero_dollar_hits": zero_dollar_hits,
        "total_wall_ms": round(total_wall_ms, 4),
        "total_tokens": total_tokens,
        "receipts": receipts,
    }


def measure_compounding_delta(
    baseline: Mapping[str, Any],
    execution_result: Mapping[str, Any],
    *,
    usd_per_1k_tokens: float = DEFAULT_USD_PER_1K_TOKENS,
) -> dict[str, Any]:
    """Compute compounding savings and speedup relative to ``baseline``."""
    if not isinstance(baseline, Mapping):
        raise CompoundingError(f"baseline must be a mapping, got {type(baseline).__name__}")
    if not isinstance(execution_result, Mapping):
        raise CompoundingError(
            f"execution_result must be a mapping, got {type(execution_result).__name__}"
        )
    safe_usd_rate = _require_finite_float(usd_per_1k_tokens, "usd_per_1k_tokens", default=DEFAULT_USD_PER_1K_TOKENS)
    executed_count = _require_non_negative_int(execution_result.get("executed_count", 0), "executed_count")
    zero_dollar_hits = _require_non_negative_int(execution_result.get("zero_dollar_hits", 0), "zero_dollar_hits")

    baseline_total = _require_non_negative_int(baseline.get("total_count", executed_count), "total_count")
    baseline_hits = _require_non_negative_int(baseline.get("zero_dollar_hits", 0), "baseline.zero_dollar_hits")
    ratio_before = (
        _require_finite_float(baseline["zero_dollar_hit_ratio"], "zero_dollar_hit_ratio")
        if "zero_dollar_hit_ratio" in baseline
        else (baseline_hits / baseline_total if baseline_total > 0 else 0.0)
    )
    ratio_after = zero_dollar_hits / executed_count if executed_count > 0 else 0.0

    baseline_wall_ms = _require_finite_float(
        baseline.get("wall_ms", executed_count * DEFAULT_BASELINE_WALL_MS_PER_PACK),
        "baseline.wall_ms",
    )
    compounded_wall_ms = _require_finite_float(
        execution_result.get("total_wall_ms", 0.0),
        "execution_result.total_wall_ms",
    )
    wall_ms_saved = max(0.0, baseline_wall_ms - compounded_wall_ms)
    if compounded_wall_ms > 0.0:
        speedup_factor = baseline_wall_ms / compounded_wall_ms
    elif baseline_wall_ms > 0.0:
        speedup_factor = baseline_wall_ms
    else:
        speedup_factor = 1.0
    if not math.isfinite(speedup_factor) or speedup_factor < 0.0:
        speedup_factor = 1.0

    baseline_tokens = _require_non_negative_int(
        baseline.get("tokens", executed_count * DEFAULT_BASELINE_TOKENS_PER_PACK),
        "baseline.tokens",
    )
    compounded_tokens = _require_non_negative_int(
        execution_result.get("total_tokens", 0),
        "execution_result.total_tokens",
    )
    tokens_saved = max(0, baseline_tokens - compounded_tokens)
    cost_usd_saved = max(0.0, (tokens_saved / 1000.0) * safe_usd_rate)

    return {
        "zero_dollar_hit_ratio_before": round(ratio_before, 6),
        "zero_dollar_hit_ratio_after": round(ratio_after, 6),
        "zero_dollar_hit_delta": round(ratio_after - ratio_before, 6),
        "baseline_wall_ms": round(baseline_wall_ms, 4),
        "compounded_wall_ms": round(compounded_wall_ms, 4),
        "wall_ms_saved": round(wall_ms_saved, 4),
        "speedup_factor": round(speedup_factor, 4),
        "baseline_tokens": baseline_tokens,
        "compounded_tokens": compounded_tokens,
        "tokens_saved": tokens_saved,
        "cost_usd_saved": round(cost_usd_saved, 6),
    }


def run_cross_project_compounding(
    source_repo: Path | str,
    target_repo: Path | str,
    *,
    bundle_path: Path | str | None = None,
    source_store_dir: Path | str | None = None,
    target_store_dir: Path | str | None = None,
    step_runner: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None,
    baseline_metrics: Mapping[str, Any] | None = None,
    report_path: Path | str | None = None,
    include_ungraduated: bool = False,
    consent_receipt: Mapping[str, Any] | None = None,
    replay_receipt: ReplayVerdictReceipt | Mapping[str, Any] | None = None,
    require_replay_receipt: bool = True,
    yes: bool = False,
    force: bool = False,
    auto_approve: bool = False,
) -> dict[str, Any]:
    """Run export -> verify -> import -> execute -> measure_compounding_delta end-to-end."""
    target_repo_name = Path(target_repo).name or str(target_repo)
    bundle = export_compounding_bundle(
        source_repo,
        output_path=bundle_path,
        store_dir=source_store_dir,
        target_repo=target_repo_name,
        consent_receipt=consent_receipt,
        replay_receipt=replay_receipt,
        require_replay_receipt=require_replay_receipt,
        include_ungraduated=include_ungraduated,
        yes=yes,
        force=force,
        auto_approve=auto_approve,
    )
    verification = verify_bundle_integrity(
        bundle,
        check_sanitization=True,
        require_replay_provenance=require_replay_receipt,
        strict=True,
    )
    import_result = import_compounding_bundle(
        bundle,
        target_repo,
        store_dir=target_store_dir,
        require_replay_provenance=require_replay_receipt,
    )
    execution_result = execute_transferred_packs(
        target_repo,
        pack_ids=import_result["imported_pack_ids"],
        store_dir=target_store_dir,
        step_runner=step_runner,
    )
    effective_baseline = dict(baseline_metrics) if baseline_metrics is not None else {
        "total_count": execution_result["executed_count"],
        "zero_dollar_hits": 0,
        "wall_ms": execution_result["executed_count"] * DEFAULT_BASELINE_WALL_MS_PER_PACK,
        "tokens": execution_result["executed_count"] * DEFAULT_BASELINE_TOKENS_PER_PACK,
    }
    delta = measure_compounding_delta(effective_baseline, execution_result)

    report = {
        "ok": bool(verification["ok"] and import_result["ok"] and execution_result["ok"]),
        "bundle": bundle,
        "verification": verification,
        "import": import_result,
        "execution": execution_result,
        "delta": delta,
    }

    if report_path is not None:
        _atomic_write_json(Path(report_path), report)

    return report
