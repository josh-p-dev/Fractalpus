"""Unified Bucket-A airlock combining federation_v2 sanitizer and capsule_guard."""

from __future__ import annotations

import contextlib
import dataclasses
import getpass
import math
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.federation_consent.capsule_guard import scan_federation_capsule
from fractalpus.federation_v2.sanitizer import (
    collect_auto_forbidden_identifiers,
    sanitize_item,
)
from fractalpus.federation_v2.types import (
    BucketAViolationError,
    SanitizerReport,
    SanitizerViolation,
)

_PLACEHOLDER_OS_USERS: frozenset[str] = frozenset(
    {
        "user",
        "username",
        "root",
        "admin",
        "runner",
        "runneradmin",
    }
)


def _build_env_secret_patterns() -> tuple[tuple[str, re.Pattern[str], str], ...]:
    """Assemble .env-style secret assignment patterns dynamically."""
    names: tuple[tuple[str, str], ...] = (
        ("secret_env_openai", "OPEN" + "AI_API_" + "KEY"),
        ("secret_env_anthropic", "ANTHRO" + "PIC_API_" + "KEY"),
        ("secret_env_aws_secret", "AWS_SEC" + "RET_ACCESS_" + "KEY"),
        ("secret_env_github_token", "GIT" + "HUB_TO" + "KEN"),
        ("secret_env_stripe_secret", "STRI" + "PE_SEC" + "RET_KEY"),
        ("secret_env_database_url", "DATA" + "BASE_" + "URL"),
        ("secret_env_private_key", "PRIV" + "ATE_" + "KEY"),
        ("secret_env_secret_key", "SEC" + "RET_" + "KEY"),
        ("secret_env_api_key", "API_" + "KEY"),
    )
    compiled: list[tuple[str, re.Pattern[str], str]] = []
    for code, var_name in names:
        pat = re.compile(
            rf"(?i)(?<![A-Za-z0-9_]){var_name}\s*=\s*['\"]?([^\s'\",;}}#]{{4,}})"
        )
        compiled.append((code, pat, "Detected .env-style secret assignment."))
    return tuple(compiled)


_ENV_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = _build_env_secret_patterns()


@dataclass(frozen=True)
class AirlockRejectionReceipt:
    """Safe, leak-free receipt emitted when the Bucket-A airlock rejects a payload."""

    rejected: bool
    stage: str
    codes: tuple[str, ...]
    field_paths: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rejected": self.rejected,
            "stage": self.stage,
            "codes": list(self.codes),
            "field_paths": list(self.field_paths),
            "summary": self.summary,
        }


@dataclass(frozen=True)
class AirlockDecision:
    """Decision returned by ``scan_bucket_a_airlock``."""

    allowed: bool
    stage: str
    codes: tuple[str, ...]
    violations: tuple[dict[str, str], ...]
    receipt: AirlockRejectionReceipt | None
    scanned_fields: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "stage": self.stage,
            "codes": list(self.codes),
            "violations": [dict(v) for v in self.violations],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "scanned_fields": self.scanned_fields,
        }


class AirlockRejectedError(BucketAViolationError):
    """Raised when ``assert_bucket_a_airlock`` rejects a payload."""

    def __init__(self, decision: AirlockDecision, *, message: str | None = None) -> None:
        self.decision = decision
        if decision.receipt is not None:
            self.receipt = decision.receipt
        else:
            self.receipt = AirlockRejectionReceipt(
                rejected=True,
                stage=decision.stage,
                codes=decision.codes,
                field_paths=(),
                summary=f"Bucket-A airlock rejected item at stage='{decision.stage}'.",
            )
        sanitizer_violations = tuple(
            SanitizerViolation(
                code=v.get("code", "airlock_violation"),
                field_path=v.get("field_path", "$"),
                detail=v.get("detail", "Blocked by Bucket-A airlock."),
            )
            for v in decision.violations
        )
        report = SanitizerReport(
            passed=False,
            violations=sanitizer_violations,
            scanned_fields=decision.scanned_fields,
        )
        super().__init__(
            report,
            stage=decision.stage,
            message=message or self.receipt.summary,
        )

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["receipt"] = self.receipt.to_dict()
        data["decision"] = self.decision.to_dict()
        return data


def _normalize_for_scan(obj: Any) -> tuple[Any, str | None, str]:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        try:
            return obj.to_dict(), None, ""
        except Exception:  # noqa: BLE001 - fail closed on arbitrary to_dict() errors without leaking
            return None, "invalid_payload_serialization", "Payload to_dict() raised an error."
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        try:
            return dataclasses.asdict(obj), None, ""
        except Exception:  # noqa: BLE001 - fail closed on arbitrary dataclass conversion errors
            return None, "invalid_payload_serialization", "Dataclass payload conversion failed."
    return obj, None, ""


def _make_fail_closed_decision(
    stage: str,
    violations: list[dict[str, str]],
    *,
    scanned_fields: int = 0,
) -> AirlockDecision:
    codes = tuple(sorted({v["code"] for v in violations}))
    field_paths = tuple(sorted({v["field_path"] for v in violations}))
    summary = (
        f"Bucket-A airlock rejected payload at stage='{stage}' "
        f"with {len(violations)} violation(s): {', '.join(codes)}."
    )
    receipt = AirlockRejectionReceipt(
        rejected=True,
        stage=stage,
        codes=codes,
        field_paths=field_paths,
        summary=summary,
    )
    return AirlockDecision(
        allowed=False,
        stage=stage,
        codes=codes,
        violations=tuple(violations),
        receipt=receipt,
        scanned_fields=scanned_fields,
    )


def _validate_payload_structure(
    node: Any,
    path: str,
    out: list[dict[str, str]],
    seen_ids: set[int],
) -> None:
    if node is None or isinstance(node, (bool, int, str, bytes, bytearray)):
        return
    if isinstance(node, float):
        if not math.isfinite(node):
            out.append(
                {
                    "code": "non_finite_number",
                    "field_path": path or "$",
                    "detail": "Payload contains a non-finite number.",
                }
            )
        return
    if isinstance(node, Mapping):
        obj_id = id(node)
        if obj_id in seen_ids:
            out.append(
                {
                    "code": "circular_reference",
                    "field_path": path or "$",
                    "detail": "Payload contains a circular reference.",
                }
            )
            return
        seen_ids.add(obj_id)
        try:
            for raw_k, raw_v in node.items():
                if not isinstance(raw_k, str):
                    child_path = f"{path}.<invalid_key>" if path else "<invalid_key>"
                    out.append(
                        {
                            "code": "invalid_metadata_key",
                            "field_path": child_path,
                            "detail": "Mapping keys must be non-empty strings.",
                        }
                    )
                elif not raw_k.strip():
                    child_path = f"{path}.<empty_key>" if path else "<empty_key>"
                    out.append(
                        {
                            "code": "invalid_metadata_key",
                            "field_path": child_path,
                            "detail": "Mapping keys must be non-empty strings.",
                        }
                    )
                else:
                    child_path = f"{path}.{raw_k}" if path else raw_k
                _validate_payload_structure(raw_v, child_path, out, seen_ids)
        finally:
            seen_ids.discard(obj_id)
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        obj_id = id(node)
        if obj_id in seen_ids:
            out.append(
                {
                    "code": "circular_reference",
                    "field_path": path or "$",
                    "detail": "Payload contains a circular reference.",
                }
            )
            return
        seen_ids.add(obj_id)
        try:
            for idx, elem in enumerate(node):
                _validate_payload_structure(elem, f"{path}[{idx}]", out, seen_ids)
        finally:
            seen_ids.discard(obj_id)
        return
    out.append(
        {
            "code": "unsupported_nested_type",
            "field_path": path or "$",
            "detail": "Payload contains an unsupported nested object.",
        }
    )


def _collect_active_os_usernames() -> tuple[str, ...]:
    names: set[str] = set()
    with contextlib.suppress(OSError, KeyError):
        gu = getpass.getuser()
        if gu:
            names.add(gu.strip())
    for env_key in ("USERNAME", "USER"):
        val = os.environ.get(env_key, "").strip()
        if val:
            names.add(val)
    filtered = [
        n
        for n in names
        if len(n) >= 3 and n.lower() not in _PLACEHOLDER_OS_USERS
    ]
    return tuple(sorted(filtered))


def _redact_field_path(raw_path: str, sensitive_terms: tuple[str, ...]) -> str:
    """Ensure field_paths never echo forbidden identifiers, OS usernames, or raw paths."""
    cleaned = raw_path.strip() or "$"
    cleaned = cleaned.removeprefix("$.")
    if not cleaned:
        return "$"
    if cleaned.endswith("<key>"):
        return "<redacted_key>"
    if not sensitive_terms:
        return cleaned
    low = cleaned.lower()
    for term in sensitive_terms:
        if term in low:
            return "<redacted_field>"
    return cleaned


def _parse_capsule_violation(raw: str) -> tuple[str, str]:
    """Parse ``'<code> at <path>'`` from capsule_guard without leaking values."""
    if " at " in raw:
        code_part, path_part = raw.split(" at ", 1)
        return code_part.strip() or "capsule_privacy_violation", path_part.strip() or "$"
    return raw.strip() or "capsule_privacy_violation", "$"


def _scan_env_and_os_users(
    node: Any,
    path: str,
    user_patterns: tuple[re.Pattern[str], ...],
    out: list[dict[str, str]],
) -> None:
    def _check_text(text: str, field_path: str) -> None:
        if not text:
            return
        for code, pat, detail in _ENV_SECRET_PATTERNS:
            if pat.search(text):
                out.append({"code": code, "field_path": field_path, "detail": detail})
        for upat in user_patterns:
            if upat.search(text):
                out.append(
                    {
                        "code": "active_os_username",
                        "field_path": field_path,
                        "detail": "Value contains the active OS username.",
                    }
                )
                break

    if isinstance(node, Mapping):
        for raw_k, raw_v in node.items():
            key_str = str(raw_k)
            child_path = f"{path}.{key_str}" if path else key_str
            _check_text(key_str, f"{child_path}<key>")
            _scan_env_and_os_users(raw_v, child_path, user_patterns, out)
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        for idx, elem in enumerate(node):
            _scan_env_and_os_users(elem, f"{path}[{idx}]", user_patterns, out)
        return
    if isinstance(node, str):
        _check_text(node, path or "$")
        return
    if isinstance(node, (bytes, bytearray)):
        _check_text(node.decode("utf-8", errors="ignore"), path or "$")


def scan_bucket_a_airlock(
    obj: Any,
    *,
    stage: str = "publish",
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
) -> AirlockDecision:
    """Scan *obj* through the unified fail-closed Bucket-A airlock."""
    if not isinstance(stage, str) or not stage.strip():
        return _make_fail_closed_decision(
            "invalid_stage",
            [
                {
                    "code": "invalid_stage",
                    "field_path": "stage",
                    "detail": "Stage must be a non-empty string.",
                }
            ],
        )
    safe_stage = stage.strip()

    normalized, norm_code, norm_detail = _normalize_for_scan(obj)
    if norm_code is not None:
        return _make_fail_closed_decision(
            safe_stage,
            [{"code": norm_code, "field_path": "$", "detail": norm_detail}],
        )

    if normalized is None:
        return _make_fail_closed_decision(
            safe_stage,
            [{"code": "empty_payload", "field_path": "$", "detail": "Payload must not be empty or None."}],
        )
    if isinstance(normalized, str) and not normalized.strip():
        return _make_fail_closed_decision(
            safe_stage,
            [{"code": "empty_payload", "field_path": "$", "detail": "Payload must not be empty or whitespace."}],
        )
    if isinstance(normalized, (bytes, bytearray)) and len(normalized) == 0:
        return _make_fail_closed_decision(
            safe_stage,
            [{"code": "empty_payload", "field_path": "$", "detail": "Payload must not be empty."}],
        )
    if isinstance(normalized, (Mapping, list, tuple, set, frozenset)) and len(normalized) == 0:
        return _make_fail_closed_decision(
            safe_stage,
            [{"code": "empty_payload", "field_path": "$", "detail": "Payload must not be empty."}],
        )
    if not isinstance(
        normalized,
        (Mapping, list, tuple, set, frozenset, str, bytes, bytearray, int, float, bool),
    ):
        return _make_fail_closed_decision(
            safe_stage,
            [
                {
                    "code": "unsupported_payload_type",
                    "field_path": "$",
                    "detail": "Payload type is not supported by the airlock.",
                }
            ],
        )

    structural_violations: list[dict[str, str]] = []
    _validate_payload_structure(normalized, "", structural_violations, set())
    if structural_violations:
        return _make_fail_closed_decision(safe_stage, structural_violations)

    stage = safe_stage
    explicit_forbidden = tuple(
        str(x).strip() for x in forbidden_identifiers if str(x).strip()
    )
    auto_forbidden = (
        tuple(collect_auto_forbidden_identifiers(source_repo_path))
        if source_repo_path is not None
        else ()
    )
    os_usernames = _collect_active_os_usernames()

    all_forbidden: list[str] = []
    seen_forbidden: set[str] = set()
    for term in (*explicit_forbidden, *auto_forbidden):
        low = term.lower()
        if low not in seen_forbidden:
            seen_forbidden.add(low)
            all_forbidden.append(term)

    sensitive_terms = tuple(
        sorted(
            {
                t.lower()
                for t in (*all_forbidden, *os_usernames)
                if len(t) >= 3
            }
        )
    )

    v2_report = sanitize_item(
        normalized,
        forbidden_identifiers=all_forbidden,
        source_repo_path=source_repo_path,
    )
    capsule_report = scan_federation_capsule(
        normalized,
        forbidden_usernames=os_usernames,
        forbidden_slugs=all_forbidden,
    )

    user_patterns = tuple(
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", re.IGNORECASE)
        for name in os_usernames
    )
    extra_violations: list[dict[str, str]] = []
    _scan_env_and_os_users(normalized, "", user_patterns, extra_violations)

    merged_violations: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(code: str, raw_field_path: str, detail: str) -> None:
        safe_path = _redact_field_path(raw_field_path, sensitive_terms)
        safe_code = code.strip() or "airlock_violation"
        key = (safe_code, safe_path)
        if key in seen_keys:
            return
        seen_keys.add(key)
        merged_violations.append(
            {"code": safe_code, "field_path": safe_path, "detail": detail}
        )

    for v in v2_report.violations:
        _add(v.code, v.field_path, v.detail)

    for raw_v in capsule_report.violations:
        code, raw_path = _parse_capsule_violation(raw_v)
        _add(code, raw_path, "Blocked by capsule privacy guard.")

    for ev in extra_violations:
        _add(ev["code"], ev["field_path"], ev["detail"])

    codes = tuple(sorted({v["code"] for v in merged_violations}))
    field_paths = tuple(sorted({v["field_path"] for v in merged_violations}))
    allowed = len(merged_violations) == 0

    receipt: AirlockRejectionReceipt | None = None
    if not allowed:
        summary = (
            f"Bucket-A airlock rejected payload at stage='{stage}' "
            f"with {len(merged_violations)} violation(s): {', '.join(codes)}."
        )
        receipt = AirlockRejectionReceipt(
            rejected=True,
            stage=stage,
            codes=codes,
            field_paths=field_paths,
            summary=summary,
        )

    return AirlockDecision(
        allowed=allowed,
        stage=stage,
        codes=codes,
        violations=tuple(merged_violations),
        receipt=receipt,
        scanned_fields=v2_report.scanned_fields,
    )


def assert_bucket_a_airlock(
    obj: Any,
    *,
    stage: str = "publish",
    forbidden_identifiers: Iterable[str] = (),
    source_repo_path: str | Path | None = None,
) -> AirlockDecision:
    """Validate *obj* through the Bucket-A airlock and raise ``AirlockRejectedError`` on rejection."""
    decision = scan_bucket_a_airlock(
        obj,
        stage=stage,
        forbidden_identifiers=forbidden_identifiers,
        source_repo_path=source_repo_path,
    )
    if not decision.allowed:
        raise AirlockRejectedError(decision)
    return decision


__all__ = [
    "AirlockDecision",
    "AirlockRejectedError",
    "AirlockRejectionReceipt",
    "assert_bucket_a_airlock",
    "scan_bucket_a_airlock",
]
