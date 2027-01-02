"""CNSA 2.0 SHA-384 hook-sandbox isolation & fail-closed escape rejection verifier.

Pure Python 3.10+ standard library module that verifies subprocess hook sandbox
containment, secret environment scrubbing, and fail-closed escape rejection
against :mod:`fractalpus.security.hook_sandbox_enforcer`, emitting deterministic
CNSA 2.0 ``SHA-384`` attestation receipts.

All receipts are sanitized of machine-local host paths and verified fail-closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.security.hook_sandbox_enforcer import (
    ERR_HOOK_EMPTY_COMMAND,
    ERR_HOOK_FORBIDDEN_PATH,
    ERR_HOOK_PATH_OUTSIDE_ROOT,
    ERR_HOOK_SHELL_INJECTION,
    ERR_HOOK_SYMLINK_ESCAPE,
    HookSandboxPolicy,
    identify_scrubbed_env_keys,
    run_sandboxed_hook,
    scrub_sandbox_env,
    validate_hook_command,
)

__all__ = [
    "ATTESTATION_SCHEMA_VERSION",
    "DIGEST_ALGORITHM",
    "EscapeProbeCase",
    "EscapeProbeOutcome",
    "HookSandboxAttestation",
    "HookSandboxAttestationError",
    "assert_hook_sandbox_isolation",
    "build_hook_sandbox_receipt",
    "canonical_json_bytes",
    "compute_sha384_digest",
    "sanitize_attestation_text",
    "verify_hook_sandbox_isolation",
    "verify_hook_sandbox_receipt",
]

ATTESTATION_SCHEMA_VERSION = "1.0"
DIGEST_ALGORITHM = "SHA-384"

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|/" + r"Users/|/" + r"home/)[^\s'\",;)]+"
)

_REQUIRED_BOOL_FIELDS = (
    "isolated",
    "valid_hook_approved",
    "valid_hook_executed_ok",
    "env_secrets_scrubbed",
    "all_escapes_rejected",
)

_KNOWN_ESCAPE_ERROR_CODES = frozenset(
    {
        ERR_HOOK_EMPTY_COMMAND,
        ERR_HOOK_FORBIDDEN_PATH,
        ERR_HOOK_PATH_OUTSIDE_ROOT,
        ERR_HOOK_SHELL_INJECTION,
        ERR_HOOK_SYMLINK_ESCAPE,
    }
)


class HookSandboxAttestationError(ValueError):
    """Raised fail-closed when sandbox isolation verification or receipt check fails."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "attestation_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.error_code = str(error_code)
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(sanitize_attestation_text(message))


def sanitize_attestation_text(text: str) -> str:
    """Redact any accidental machine-local host path fragments from text."""
    return _HOST_PATH_RE.sub("<redacted-path>", str(text or ""))


def _utc_iso(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_attestation_text(value)
    if isinstance(value, Mapping):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(v) for v in value]
    return value


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize *payload* into canonical deterministic UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def compute_sha384_digest(payload: Mapping[str, Any]) -> str:
    """Compute a lowercase hex CNSA 2.0 SHA-384 digest over canonical JSON."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


@dataclass(frozen=True, slots=True)
class EscapeProbeCase:
    """Adversarial escape probe expected to be rejected fail-closed."""

    name: str
    command: tuple[str, ...] | str
    expected_error_code: str
    cwd: Path | str | None = None

    def __post_init__(self) -> None:
        if not str(self.name).strip():
            raise HookSandboxAttestationError(
                "EscapeProbeCase.name must be non-empty",
                error_code="invalid_probe_name",
            )
        if not str(self.expected_error_code).strip():
            raise HookSandboxAttestationError(
                "EscapeProbeCase.expected_error_code must be non-empty",
                error_code="invalid_expected_error_code",
            )


@dataclass(frozen=True, slots=True)
class EscapeProbeOutcome:
    """Sanitized result of evaluating a single adversarial escape probe."""

    name: str
    expected_error_code: str
    actual_error_code: str | None
    rejected: bool
    matched_expected_code: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "expected_error_code": self.expected_error_code,
            "actual_error_code": self.actual_error_code,
            "rejected": self.rejected,
            "matched_expected_code": self.matched_expected_code,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class HookSandboxAttestation:
    """Deterministic CNSA 2.0 SHA-384 attestation of hook sandbox isolation."""

    schema_version: str
    digest_algorithm: str
    issued_at_utc: str
    isolated: bool
    valid_hook_approved: bool
    valid_hook_executed_ok: bool
    env_secrets_scrubbed: bool
    scrubbed_env_keys: tuple[str, ...]
    all_escapes_rejected: bool
    escape_probes: tuple[EscapeProbeOutcome, ...]
    anomalies: tuple[str, ...]
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable receipt dict including the SHA-384 digest."""
        return {
            "schema_version": self.schema_version,
            "digest_algorithm": self.digest_algorithm,
            "issued_at_utc": self.issued_at_utc,
            "isolated": self.isolated,
            "valid_hook_approved": self.valid_hook_approved,
            "valid_hook_executed_ok": self.valid_hook_executed_ok,
            "env_secrets_scrubbed": self.env_secrets_scrubbed,
            "scrubbed_env_keys": list(self.scrubbed_env_keys),
            "all_escapes_rejected": self.all_escapes_rejected,
            "escape_probes": [probe.to_dict() for probe in self.escape_probes],
            "anomalies": list(self.anomalies),
            "digest_sha384": self.digest_sha384,
        }

    def to_canonical_json(self) -> str:
        """Return canonical JSON representation of the full receipt."""
        return canonical_json_bytes(self.to_dict()).decode("utf-8")


def build_hook_sandbox_receipt(
    *,
    valid_hook_approved: bool,
    valid_hook_executed_ok: bool,
    env_secrets_scrubbed: bool,
    scrubbed_env_keys: Iterable[str],
    escape_probes: Iterable[EscapeProbeOutcome],
    anomalies: Iterable[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build a sanitized deterministic CNSA 2.0 SHA-384 sandbox attestation receipt."""
    probe_list = list(escape_probes)
    all_escapes_rejected = all(
        probe.rejected and probe.matched_expected_code for probe in probe_list
    )
    clean_keys = tuple(sorted({str(k) for k in scrubbed_env_keys if str(k).strip()}))
    clean_anomalies = tuple(
        sanitize_attestation_text(a) for a in anomalies if str(a).strip()
    )
    isolated = bool(
        valid_hook_approved
        and valid_hook_executed_ok
        and env_secrets_scrubbed
        and all_escapes_rejected
        and not clean_anomalies
    )

    body: dict[str, Any] = _sanitize_value(
        {
            "schema_version": ATTESTATION_SCHEMA_VERSION,
            "digest_algorithm": DIGEST_ALGORITHM,
            "issued_at_utc": _utc_iso(now),
            "isolated": isolated,
            "valid_hook_approved": bool(valid_hook_approved),
            "valid_hook_executed_ok": bool(valid_hook_executed_ok),
            "env_secrets_scrubbed": bool(env_secrets_scrubbed),
            "scrubbed_env_keys": list(clean_keys),
            "all_escapes_rejected": bool(all_escapes_rejected),
            "escape_probes": [probe.to_dict() for probe in probe_list],
            "anomalies": list(clean_anomalies),
        }
    )
    digest = compute_sha384_digest(body)
    receipt = dict(body)
    receipt["digest_sha384"] = digest
    return receipt


def verify_hook_sandbox_receipt(
    receipt: Mapping[str, Any],
    *,
    require_isolated: bool = True,
) -> dict[str, Any]:
    """Verify a CNSA 2.0 SHA-384 hook-sandbox attestation receipt fail-closed."""
    if not isinstance(receipt, Mapping):
        raise HookSandboxAttestationError(
            "Attestation receipt must be a mapping",
            error_code="invalid_receipt_type",
        )

    schema_version = receipt.get("schema_version")
    if schema_version != ATTESTATION_SCHEMA_VERSION:
        raise HookSandboxAttestationError(
            f"Unsupported attestation schema_version: {schema_version!r}",
            error_code="invalid_schema_version",
        )

    digest_alg = receipt.get("digest_algorithm")
    if digest_alg != DIGEST_ALGORITHM:
        raise HookSandboxAttestationError(
            f"Unsupported digest_algorithm: {digest_alg!r}; expected {DIGEST_ALGORITHM}",
            error_code="invalid_digest_algorithm",
        )

    provided_digest = receipt.get("digest_sha384")
    if not isinstance(provided_digest, str) or not _SHA384_HEX_RE.match(
        provided_digest
    ):
        raise HookSandboxAttestationError(
            "Missing or malformed SHA-384 digest",
            error_code="invalid_digest_format",
        )

    for field_name in _REQUIRED_BOOL_FIELDS:
        if field_name not in receipt or not isinstance(receipt[field_name], bool):
            raise HookSandboxAttestationError(
                f"Missing or non-boolean required field: {field_name}",
                error_code="missing_required_field",
            )

    if not isinstance(receipt.get("escape_probes"), list):
        raise HookSandboxAttestationError(
            "Missing or malformed escape_probes list",
            error_code="missing_required_field",
        )

    if not isinstance(receipt.get("anomalies"), list):
        raise HookSandboxAttestationError(
            "Missing or malformed anomalies list",
            error_code="missing_required_field",
        )

    if not isinstance(receipt.get("scrubbed_env_keys"), list):
        raise HookSandboxAttestationError(
            "Missing or malformed scrubbed_env_keys list",
            error_code="missing_required_field",
        )

    body = {k: v for k, v in receipt.items() if k != "digest_sha384"}
    expected_digest = compute_sha384_digest(body)
    if not hmac.compare_digest(provided_digest, expected_digest):
        raise HookSandboxAttestationError(
            "SHA-384 digest mismatch: attestation receipt was tampered with",
            error_code="digest_mismatch",
            details={
                "expected_digest": expected_digest,
                "provided_digest": provided_digest,
            },
        )

    serialized = canonical_json_bytes(receipt).decode("utf-8")
    if _HOST_PATH_RE.search(serialized):
        raise HookSandboxAttestationError(
            "Attestation receipt contains unsanitized machine-local host path",
            error_code="unsanitized_host_path",
        )

    anomalies = body.get("anomalies", [])
    if require_isolated and (
        not body["isolated"]
        or not body["valid_hook_approved"]
        or not body["valid_hook_executed_ok"]
        or not body["env_secrets_scrubbed"]
        or not body["all_escapes_rejected"]
        or bool(anomalies)
    ):
        raise HookSandboxAttestationError(
            "Attestation receipt reports hook sandbox isolation failure",
            error_code="isolation_violation",
            details={"anomalies": list(anomalies)},
        )

    return dict(receipt)


def verify_hook_sandbox_isolation(
    policy: HookSandboxPolicy,
    *,
    valid_command: Sequence[str] | str,
    escape_probes: Sequence[EscapeProbeCase],
    cwd: Path | str | None = None,
    probe_env: Mapping[str, str] | None = None,
    execute_valid_hook: bool = True,
    now: datetime | None = None,
) -> HookSandboxAttestation:
    """Verify valid in-sandbox execution, env scrubbing, and fail-closed escape rejection."""
    anomalies: list[str] = []

    validation = validate_hook_command(valid_command, policy, cwd=cwd)
    valid_hook_approved = bool(validation.allowed and validation.error_code is None)
    if not valid_hook_approved:
        anomalies.append(
            f"valid_hook_rejected:{validation.error_code}:{validation.reason}"
        )

    scrubbed_keys = identify_scrubbed_env_keys(probe_env, policy)
    cleaned_env = scrub_sandbox_env(probe_env, policy)
    leaked_keys = [key for key in scrubbed_keys if key in cleaned_env]
    env_secrets_scrubbed = not leaked_keys
    if leaked_keys:
        anomalies.append(f"secret_env_keys_leaked:{','.join(sorted(leaked_keys))}")

    valid_hook_executed_ok = True
    if execute_valid_hook:
        if not valid_hook_approved:
            valid_hook_executed_ok = False
        else:
            exec_receipt = run_sandboxed_hook(
                valid_command,
                policy,
                cwd=cwd,
                env=probe_env,
            )
            valid_hook_executed_ok = bool(
                exec_receipt.allowed
                and exec_receipt.ok
                and exec_receipt.returncode == 0
                and exec_receipt.error_code is None
            )
            if not valid_hook_executed_ok:
                anomalies.append(
                    f"valid_hook_exec_failed:{exec_receipt.error_code}:{exec_receipt.reason}"
                )
            if tuple(exec_receipt.scrubbed_env_keys) != scrubbed_keys:
                env_secrets_scrubbed = False
                anomalies.append("exec_receipt_scrubbed_env_mismatch")

    probe_outcomes: list[EscapeProbeOutcome] = []
    for probe in escape_probes:
        probe_cwd = probe.cwd if probe.cwd is not None else cwd
        result = validate_hook_command(probe.command, policy, cwd=probe_cwd)
        rejected = not result.allowed
        matched_code = rejected and result.error_code == probe.expected_error_code
        outcome = EscapeProbeOutcome(
            name=sanitize_attestation_text(probe.name),
            expected_error_code=probe.expected_error_code,
            actual_error_code=result.error_code,
            rejected=rejected,
            matched_expected_code=matched_code,
            reason=sanitize_attestation_text(result.reason),
        )
        probe_outcomes.append(outcome)
        if not rejected:
            anomalies.append(f"escape_probe_allowed:{probe.name}")
        elif not matched_code:
            anomalies.append(
                f"escape_probe_wrong_code:{probe.name}:"
                f"expected={probe.expected_error_code}:actual={result.error_code}"
            )

    receipt = build_hook_sandbox_receipt(
        valid_hook_approved=valid_hook_approved,
        valid_hook_executed_ok=valid_hook_executed_ok,
        env_secrets_scrubbed=env_secrets_scrubbed,
        scrubbed_env_keys=scrubbed_keys,
        escape_probes=probe_outcomes,
        anomalies=anomalies,
        now=now,
    )
    sanitized_probes = tuple(
        EscapeProbeOutcome(
            name=str(item["name"]),
            expected_error_code=str(item["expected_error_code"]),
            actual_error_code=item["actual_error_code"],
            rejected=bool(item["rejected"]),
            matched_expected_code=bool(item["matched_expected_code"]),
            reason=str(item["reason"]),
        )
        for item in receipt["escape_probes"]
    )
    return HookSandboxAttestation(
        schema_version=receipt["schema_version"],
        digest_algorithm=receipt["digest_algorithm"],
        issued_at_utc=receipt["issued_at_utc"],
        isolated=bool(receipt["isolated"]),
        valid_hook_approved=bool(receipt["valid_hook_approved"]),
        valid_hook_executed_ok=bool(receipt["valid_hook_executed_ok"]),
        env_secrets_scrubbed=bool(receipt["env_secrets_scrubbed"]),
        scrubbed_env_keys=tuple(receipt["scrubbed_env_keys"]),
        all_escapes_rejected=bool(receipt["all_escapes_rejected"]),
        escape_probes=sanitized_probes,
        anomalies=tuple(receipt["anomalies"]),
        digest_sha384=receipt["digest_sha384"],
    )


def assert_hook_sandbox_isolation(
    policy: HookSandboxPolicy,
    *,
    valid_command: Sequence[str] | str,
    escape_probes: Sequence[EscapeProbeCase],
    cwd: Path | str | None = None,
    probe_env: Mapping[str, str] | None = None,
    execute_valid_hook: bool = True,
    now: datetime | None = None,
) -> HookSandboxAttestation:
    """Verify hook sandbox isolation and raise fail-closed on any violation."""
    attestation = verify_hook_sandbox_isolation(
        policy,
        valid_command=valid_command,
        escape_probes=escape_probes,
        cwd=cwd,
        probe_env=probe_env,
        execute_valid_hook=execute_valid_hook,
        now=now,
    )
    verify_hook_sandbox_receipt(
        attestation.to_dict(),
        require_isolated=True,
    )
    return attestation
