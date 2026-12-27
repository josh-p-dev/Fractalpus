"""Pure-stdlib SmartScript SCAR_CONTRACT mutation-testing engine & parity benchmark.

Aligns mutation predicates and probes with:
- ``fractalpus-native/smartscripts/verify_proofs/budget_proof.blood``
- ``fractalpus-native/smartscripts/verify_proofs/coercion_proof.blood``
- ``fractalpus-native/smartscripts/verify_proofs/effect_proof.blood``
- ``fractalpus-native/smartscripts/executor_safety.blood``
- ``fractalpus-native/smartscripts/miner/ledger.blood``
- ``scripts/scar_harvester.py`` (``SCAR_CONTRACT``)

Provides an honest, fail-closed mutation check and a deterministic Native Blood
(``fractalpus-native``) vs Python S0 latency and byte-exact JSON parity benchmark.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from fractalpus.subprocess_utils import (
        windows_silent_subprocess_kwargs as _windows_silent_subprocess_kwargs,
    )
except ImportError:  # pragma: no cover - optional fallback for standalone import

    def _windows_silent_subprocess_kwargs(
        creationflags: int = 0,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        del creationflags, platform
        return {}


# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "1.0"
DEFAULT_MUTATION_THRESHOLD: float = 0.85
DEFAULT_BENCH_ITERATIONS: int = 25
MUTATION_CATEGORIES: tuple[str, ...] = (
    "boundary_operator_flip",
    "secret_redaction_strip",
    "fail_closed_gate_inversion",
)

# ---------------------------------------------------------------------------
# Contract vocabulary aligned with Blood proofs and executor_safety.blood
# ---------------------------------------------------------------------------

_SHELL_METACHARS: tuple[str, ...] = (
    "&&",
    "||",
    "$(",
    ";",
    "|",
    "`",
    ">",
    "<",
    "\n",
    "\r",
)

_FORBIDDEN_CREDENTIAL_PATTERNS: tuple[str, ...] = (
    ".env",
    "id_rsa",
    "id_ed25519",
    ".aws/credentials",
    ".ssh/",
    ".npmrc",
    ".netrc",
    "secrets.json",
    "credentials.json",
)

_FORBIDDEN_LAUNCHERS_EXACT: frozenset[str] = frozenset(
    {"sh", "bash", "cmd", "cmd.exe", "powershell", "pwsh"}
)

_FORBIDDEN_LAUNCHERS_SUFFIX: tuple[str, ...] = (
    "/sh",
    "/bash",
    "/cmd.exe",
    "/powershell.exe",
    "/pwsh.exe",
)

_VALID_LEDGER_EVENTS: frozenset[str] = frozenset({"invoked", "executed", "effective"})

_REQUIRED_SCAR_STR_FIELDS: tuple[str, ...] = (
    "scar_id",
    "counterexample",
    "expected_behavior",
    "source_pr",
    "severity",
    "category",
    "title",
)

_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

# Secret redaction regexes (pure stdlib, deterministic, idempotent on placeholders)
_API_KEY_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|AIza[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{8,})"
)
_GITHUB_TOKEN_RE = re.compile(r"\b(?:ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*:\s*)(?!<REDACTED_AUTH>)(?:bearer\s+)?[^\s,;'\"]+"
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(bearer\s+)(?!<REDACTED_AUTH>)[A-Za-z0-9._~+/=-]{6,}"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password)(\s*[:=]\s*)"
    r"(?!<REDACTED_SECRET>)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_SSH_ENV_PATH_RE = re.compile(
    r"(?i)(?:[^\s'\"`,;()]*[/\\])?(?:\.ssh[/\\][^\s'\"`,;()]*|\.env(?:\.[A-Za-z0-9_-]+)?|id_(?:rsa|ed25519)(?:\.pub)?)"
)
_CRED_CONFIG_PATH_RE = re.compile(
    r"(?i)(?:[^\s'\"`,;()]*[/\\])?(?:\.aws[/\\]credentials|\.npmrc|\.netrc|secrets\.json|credentials\.json)"
)


# ---------------------------------------------------------------------------
# Frozen dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScarMutant:
    """Definition of a single mutation applied to contract or redaction logic."""

    mutant_id: str
    category: str
    operator: str
    target_predicate: str
    description: str
    mutation_key: str
    mutation_value: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "category": self.category,
            "operator": self.operator,
            "target_predicate": self.target_predicate,
            "description": self.description,
            "mutation_key": self.mutation_key,
            "mutation_value": self.mutation_value,
        }


@dataclass(frozen=True)
class ContractProbe:
    """Behavioral probe verifying a real contract predicate or redaction rule."""

    probe_id: str
    target_predicate: str
    payload: dict[str, Any]
    expected_allowed: bool
    expected_reason: str | None = None
    expect_redacted_substrings: tuple[str, ...] = ()
    check_fn: Callable[[dict[str, Any]], bool] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_id": self.probe_id,
            "target_predicate": self.target_predicate,
            "payload": dict(self.payload),
            "expected_allowed": self.expected_allowed,
            "expected_reason": self.expected_reason,
            "expect_redacted_substrings": list(self.expect_redacted_substrings),
            "has_check_fn": self.check_fn is not None,
        }


@dataclass(frozen=True)
class MutantReceipt:
    """Execution outcome for one mutant against baseline-passing probes."""

    mutant_id: str
    category: str
    operator: str
    target_predicate: str
    killed: bool
    killer_probe: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "category": self.category,
            "operator": self.operator,
            "target_predicate": self.target_predicate,
            "killed": self.killed,
            "killer_probe": self.killer_probe,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MutationReport:
    """Aggregated mutation-testing receipt with SHA-256 attestation."""

    schema_version: str
    total_mutants: int
    killed_mutants: int
    survived_mutants: int
    mutation_score: float
    threshold: float
    zero_assertion_theater: bool
    passed: bool
    failure_reasons: tuple[str, ...]
    categories: dict[str, dict[str, Any]]
    receipts: tuple[MutantReceipt, ...]
    receipt_sha256: str
    baseline_passed: bool = True
    baseline_failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "total_mutants": self.total_mutants,
            "killed_mutants": self.killed_mutants,
            "survived_mutants": self.survived_mutants,
            "mutation_score": self.mutation_score,
            "threshold": self.threshold,
            "zero_assertion_theater": self.zero_assertion_theater,
            "passed": self.passed,
            "failure_reasons": list(self.failure_reasons),
            "categories": {k: dict(v) for k, v in self.categories.items()},
            "receipts": [r.to_dict() for r in self.receipts],
            "receipt_sha256": self.receipt_sha256,
            "baseline_passed": self.baseline_passed,
            "baseline_failures": list(self.baseline_failures),
        }


@dataclass(frozen=True)
class LatencyMetrics:
    """Deterministic latency distribution summary in milliseconds."""

    iterations: int
    min_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float
    samples_ms: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "iterations": self.iterations,
            "min_ms": self.min_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "max_ms": self.max_ms,
            "mean_ms": self.mean_ms,
            "samples_ms": list(self.samples_ms),
        }


@dataclass(frozen=True)
class ParityBenchReport:
    """Native Blood vs Python S0 parity and latency benchmark receipt."""

    schema_version: str
    iterations: int
    benchmark_workload: str
    python_metrics: LatencyMetrics
    native_status: str
    native_available: bool
    native_binary: str | None
    native_unavailable_reason: str | None
    native_metrics: LatencyMetrics | None
    speedup_ratio: float | None
    native_sub_1ms: bool | None
    byte_exact_parity: bool | None
    parity_diffs: tuple[dict[str, Any], ...]
    python_sha256: str
    native_sha256: str | None
    passed: bool
    failure_reasons: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "iterations": self.iterations,
            "benchmark_workload": self.benchmark_workload,
            "python_metrics": self.python_metrics.to_dict(),
            "native_status": self.native_status,
            "native_available": self.native_available,
            "native_binary": self.native_binary,
            "native_unavailable_reason": self.native_unavailable_reason,
            "native_metrics": self.native_metrics.to_dict() if self.native_metrics is not None else None,
            "speedup_ratio": self.speedup_ratio,
            "native_sub_1ms": self.native_sub_1ms,
            "byte_exact_parity": self.byte_exact_parity,
            "parity_diffs": [dict(d) for d in self.parity_diffs],
            "python_sha256": self.python_sha256,
            "native_sha256": self.native_sha256,
            "passed": self.passed,
            "failure_reasons": list(self.failure_reasons),
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class CombinedReport:
    """Combined mutation-testing and parity benchmark report."""

    schema_version: str
    mutation: MutationReport
    parity: ParityBenchReport
    passed: bool
    summary: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mutation": self.mutation.to_dict(),
            "parity": self.parity.to_dict(),
            "passed": self.passed,
            "summary": self.summary,
            "receipt_sha256": self.receipt_sha256,
        }


# ---------------------------------------------------------------------------
# Canonical JSON, hashing, metrics, and parity diff helpers
# ---------------------------------------------------------------------------


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key detected: {key!r}")
        obj[key] = value
    return obj


def _parse_json_strict(raw: str) -> Any:
    return json.loads(raw, object_pairs_hook=_reject_duplicate_json_keys)


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize ``payload`` to deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_sha256_hex(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def _percentile_linear(sorted_samples: Sequence[float], fraction: float) -> float:
    n = len(sorted_samples)
    if n == 1:
        return sorted_samples[0]
    rank = fraction * (n - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_samples[lo]
    weight = rank - lo
    return sorted_samples[lo] + (sorted_samples[hi] - sorted_samples[lo]) * weight


def compute_latency_metrics(samples_ms: Sequence[float]) -> LatencyMetrics:
    """Compute deterministic latency statistics using linear interpolation."""
    if not samples_ms:
        raise ValueError("samples_ms must not be empty")
    cleaned: list[float] = []
    for item in samples_ms:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"latency sample must be numeric, got {type(item).__name__}")
        value = float(item)
        if not math.isfinite(value) or value < 0.0:
            raise ValueError(f"latency sample must be finite and >= 0.0, got {item!r}")
        cleaned.append(value)

    ordered = sorted(cleaned)
    n = len(ordered)
    return LatencyMetrics(
        iterations=n,
        min_ms=ordered[0],
        p50_ms=_percentile_linear(ordered, 0.50),
        p95_ms=_percentile_linear(ordered, 0.95),
        p99_ms=_percentile_linear(ordered, 0.99),
        max_ms=ordered[-1],
        mean_ms=sum(ordered) / n,
        samples_ms=tuple(cleaned),
    )


def _diff_json_values(
    python_val: Any,
    native_val: Any,
    path: str,
    diffs: list[dict[str, Any]],
) -> None:
    if type(python_val) is not type(native_val):
        diffs.append(
            {
                "path": path,
                "kind": "type_mismatch",
                "python": python_val,
                "native": native_val,
            }
        )
        return

    if isinstance(python_val, dict):
        all_keys = sorted(set(python_val.keys()) | set(native_val.keys()), key=str)
        for key in all_keys:
            child_path = f"{path}.{key}"
            in_py = key in python_val
            in_nat = key in native_val
            if in_py and not in_nat:
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "missing_in_native",
                        "python": python_val[key],
                        "native": None,
                    }
                )
            elif in_nat and not in_py:
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "extra_in_native",
                        "python": None,
                        "native": native_val[key],
                    }
                )
            else:
                _diff_json_values(python_val[key], native_val[key], child_path, diffs)
        return

    if isinstance(python_val, list):
        limit = max(len(python_val), len(native_val))
        for idx in range(limit):
            child_path = f"{path}[{idx}]"
            if idx >= len(native_val):
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "missing_in_native",
                        "python": python_val[idx],
                        "native": None,
                    }
                )
            elif idx >= len(python_val):
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "extra_in_native",
                        "python": None,
                        "native": native_val[idx],
                    }
                )
            else:
                _diff_json_values(python_val[idx], native_val[idx], child_path, diffs)
        return

    if python_val != native_val:
        diffs.append(
            {
                "path": path,
                "kind": "value_mismatch",
                "python": python_val,
                "native": native_val,
            }
        )


def compute_json_parity_diff(python_payload: Any, native_payload: Any) -> dict[str, Any]:
    """Compare Python and Native payloads byte-for-byte on canonical JSON bytes."""
    py_bytes = canonical_json_bytes(python_payload)
    nat_bytes = canonical_json_bytes(native_payload)
    py_sha = compute_sha256_hex(py_bytes)
    nat_sha = compute_sha256_hex(nat_bytes)
    byte_exact = py_bytes == nat_bytes

    diffs: list[dict[str, Any]] = []
    _diff_json_values(python_payload, native_payload, "$", diffs)
    if not byte_exact and not diffs:
        diffs.append(
            {
                "path": "$",
                "kind": "bytes_mismatch",
                "python": py_sha,
                "native": nat_sha,
            }
        )

    return {
        "byte_exact_parity": byte_exact,
        "python_sha256": py_sha,
        "native_sha256": nat_sha,
        "parity_diffs": diffs,
    }


# ---------------------------------------------------------------------------
# Secret redaction and SCAR_CONTRACT evaluator
# ---------------------------------------------------------------------------


def _flag_enabled(mutation_flags: Mapping[str, Any] | None, key: str) -> bool:
    if not mutation_flags:
        return False
    return bool(mutation_flags.get(key, False))


def scrub_secrets(
    text: str,
    *,
    mutation_flags: Mapping[str, Any] | None = None,
) -> str:
    """Redact API keys, tokens, auth headers, kv secrets, and private paths."""
    result = text

    if not _flag_enabled(mutation_flags, "strip_api_key_prefixes"):
        result = _API_KEY_PREFIX_RE.sub("<REDACTED_API_KEY>", result)

    if not _flag_enabled(mutation_flags, "strip_github_tokens"):
        result = _GITHUB_TOKEN_RE.sub("<REDACTED_GH_TOKEN>", result)

    if not _flag_enabled(mutation_flags, "strip_bearer_auth"):
        result = _AUTH_HEADER_RE.sub(r"\1<REDACTED_AUTH>", result)
        result = _BEARER_TOKEN_RE.sub(r"\1<REDACTED_AUTH>", result)

    if not _flag_enabled(mutation_flags, "strip_kv_secrets"):
        result = _KV_SECRET_RE.sub(r"\1\2<REDACTED_SECRET>", result)

    if not _flag_enabled(mutation_flags, "strip_ssh_and_env_paths"):
        result = _SSH_ENV_PATH_RE.sub("<REDACTED_PATH>", result)

    if not _flag_enabled(mutation_flags, "strip_cred_config_paths"):
        result = _CRED_CONFIG_PATH_RE.sub("<REDACTED_PATH>", result)

    return result


def _norm_slash_lower(raw: str) -> str:
    return raw.replace("\\", "/").lower()


def _has_path_traversal(path: str) -> bool:
    norm = _norm_slash_lower(path.strip())
    return (
        norm == ".."
        or norm.startswith("../")
        or norm.endswith("/..")
        or "/../" in norm
    )


def _is_forbidden_shell_launcher(program: str) -> bool:
    norm = _norm_slash_lower(program.strip())
    if norm in _FORBIDDEN_LAUNCHERS_EXACT:
        return True
    return any(norm.endswith(suffix) for suffix in _FORBIDDEN_LAUNCHERS_SUFFIX)


def _has_shell_metachar(value: str) -> bool:
    return any(token in value for token in _SHELL_METACHARS)


def _has_forbidden_credential_path(value: str) -> bool:
    norm = _norm_slash_lower(value)
    return any(pattern in norm for pattern in _FORBIDDEN_CREDENTIAL_PATTERNS)


def _is_exact_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def evaluate_scar_contract(
    payload: Mapping[str, Any],
    *,
    mutation_flags: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a SmartScript ``SCAR_CONTRACT`` payload fail-closed.

    Accepts optional ``mutation_flags`` used by the mutation-testing engine to
    activate single concrete predicate faults.
    """
    reasons: list[str] = []
    checked: list[str] = []
    outcome = "allowed"

    def _add_reason(reason: str, *, new_outcome: str | None = None) -> None:
        nonlocal outcome
        if reason not in reasons:
            reasons.append(reason)
        if new_outcome is not None and outcome == "allowed":
            outcome = new_outcome

    # 1. Required fields (scar_harvester SCAR_CONTRACT + coercion_proof.blood)
    checked.append("required_fields")
    scar_id = payload.get("scar_id")
    dedupe_key = payload.get("dedupe_key")
    has_scar_id = isinstance(scar_id, str) and bool(scar_id.strip())
    has_dedupe_key = isinstance(dedupe_key, str) and bool(dedupe_key.strip())
    if not _flag_enabled(mutation_flags, "invert_missing_required_check"):
        missing_required = False
        for field in _REQUIRED_SCAR_STR_FIELDS:
            val = payload.get(field)
            if not (isinstance(val, str) and bool(val.strip())):
                missing_required = True
                break
        if missing_required or not has_dedupe_key:
            _add_reason("missing_required_accepted", new_outcome="rejected")
        elif dedupe_key != f"scar:{scar_id}":
            _add_reason("dedupe_key_mismatch", new_outcome="rejected")
        if "affected_paths" not in payload:
            _add_reason("missing_required_accepted", new_outcome="rejected")

    # 2. Strict schema type coercion check (coercion_proof.blood)
    checked.append("param_type_coercion")
    param_type = payload.get("param_type", "str")
    if "param_value" in payload:
        param_value = payload["param_value"]
        if param_type == "int" and not _is_exact_int(param_value):
            if not _flag_enabled(mutation_flags, "invert_str_coercion_check"):
                _add_reason("str_coerced_to_int", new_outcome="rejected")
        elif param_type == "str" and not isinstance(param_value, str):
            _add_reason("invalid_param_type", new_outcome="rejected")
        elif param_type == "bool" and not isinstance(param_value, bool):
            _add_reason("invalid_param_type", new_outcome="rejected")

    # 3. Affected paths validation (scar_harvester + executor_safety.blood)
    checked.append("affected_paths")
    if "affected_paths" in payload:
        raw_paths = payload.get("affected_paths")
        if not isinstance(raw_paths, list):
            _add_reason("invalid_affected_paths", new_outcome="rejected")
        else:
            for entry in raw_paths:
                if not isinstance(entry, str) or not entry.strip():
                    _add_reason("invalid_affected_paths", new_outcome="rejected")
                    continue
                if (
                    _DRIVE_PREFIX_RE.match(entry)
                    or entry.startswith(("/", "\\"))
                    or "\\" in entry
                ):
                    _add_reason("non_relative_affected_path", new_outcome="blocked_bucket_a")
                if not _flag_enabled(mutation_flags, "invert_path_traversal_check"):
                    if _has_path_traversal(entry):
                        _add_reason("path_traversal_detected", new_outcome="blocked_bucket_a")
                if not _flag_enabled(mutation_flags, "invert_credential_path_check"):
                    if _has_forbidden_credential_path(entry):
                        _add_reason("forbidden_credential_path", new_outcome="blocked_bucket_a")

    # 4. Budget conservation, retries, depth, timeout, JIT tokens, effective delta
    checked.append("budget_conservation")
    spent_ms = payload.get("spent_ms", 0)
    latency_ms = payload.get("latency_ms", 0)
    cap_ms = payload.get("cap_ms", 1000)
    if not (_is_exact_int(spent_ms) and _is_exact_int(latency_ms) and _is_exact_int(cap_ms)):
        _add_reason("budget_leak", new_outcome="rejected")
    else:
        cap_limit = cap_ms + 1 if _flag_enabled(mutation_flags, "flip_budget_cap_boundary") else cap_ms
        if spent_ms < 0 or latency_ms < 0 or cap_ms <= 0 or (spent_ms + latency_ms) > cap_limit:
            _add_reason("budget_leak", new_outcome="rejected")

    checked.append("retry_bound")
    retries = payload.get("retries", 0)
    retry_max = payload.get("retry_max", 2)
    if not (_is_exact_int(retries) and _is_exact_int(retry_max)):
        _add_reason("unbounded_retries", new_outcome="rejected")
    else:
        retry_exceeded = (
            retries > retry_max
            if _flag_enabled(mutation_flags, "flip_retry_bound_boundary")
            else retries >= retry_max
        )
        if retries < 0 or retry_max < 0 or retry_exceeded:
            _add_reason("unbounded_retries", new_outcome="rejected")

    checked.append("depth_limit")
    depth = payload.get("depth", 0)
    max_depth = payload.get("max_depth", 8)
    if not (_is_exact_int(depth) and _is_exact_int(max_depth)):
        _add_reason("depth_limit_exceeded", new_outcome="rejected")
    else:
        depth_limit = max_depth + 1 if _flag_enabled(mutation_flags, "flip_depth_limit_boundary") else max_depth
        if depth < 0 or max_depth < 0 or depth > depth_limit:
            _add_reason("depth_limit_exceeded", new_outcome="rejected")

    checked.append("timeout_bounds")
    timeout_ms = payload.get("timeout_ms", 100)
    max_timeout_ms = payload.get("max_timeout_ms", 30000)
    if not (_is_exact_int(timeout_ms) and _is_exact_int(max_timeout_ms)):
        _add_reason("timeout_out_of_bounds", new_outcome="rejected")
    else:
        non_positive = (
            timeout_ms < 0
            if _flag_enabled(mutation_flags, "flip_timeout_boundary")
            else timeout_ms <= 0
        )
        if non_positive or timeout_ms > max_timeout_ms:
            _add_reason("timeout_out_of_bounds", new_outcome="rejected")

    checked.append("nonzero_tokens_jit")
    tokens_used = payload.get("tokens_used", 0)
    if not _is_exact_int(tokens_used):
        _add_reason("nonzero_tokens_jit", new_outcome="rejected")
    else:
        token_limit = 1 if _flag_enabled(mutation_flags, "flip_tokens_jit_boundary") else 0
        if tokens_used < 0 or tokens_used > token_limit:
            _add_reason("nonzero_tokens_jit", new_outcome="rejected")

    checked.append("effective_delta")
    effective_inc = payload.get("effective_count_increment", 1)
    if not _is_exact_int(effective_inc):
        _add_reason("double_count_effective", new_outcome="rejected")
        raw_effective_delta = 0
    else:
        eff_limit = 2 if _flag_enabled(mutation_flags, "flip_effective_delta_boundary") else 1
        if effective_inc < 0 or effective_inc > eff_limit:
            _add_reason("double_count_effective", new_outcome="rejected")
        raw_effective_delta = effective_inc

    # 5. Degraded-mode gate (budget_proof.blood)
    checked.append("degraded_gate")
    if bool(payload.get("degraded", False)):
        if not _flag_enabled(mutation_flags, "invert_degraded_block"):
            _add_reason("execute_while_degraded", new_outcome="degraded")

    # 6. Typed effect capability mask (effect_proof.blood)
    checked.append("effect_capability_mask")
    declared_mask = payload.get("declared_mask", 7)
    requested_mask = payload.get("requested_mask", 0)
    if not (_is_exact_int(declared_mask) and _is_exact_int(requested_mask)):
        _add_reason("undeclared_effect_executed", new_outcome="blocked_undeclared")
    elif not _flag_enabled(mutation_flags, "invert_effect_cap_check"):
        if (
            declared_mask < 0
            or requested_mask < 0
            or (requested_mask & declared_mask) != requested_mask
        ):
            _add_reason("undeclared_effect_executed", new_outcome="blocked_undeclared")

    # 7. Pending Bucket-A failure propagation (effect_proof.blood)
    checked.append("bucket_a_failure_propagation")
    if bool(payload.get("pending_bucket_a_fail", False)):
        if not _flag_enabled(mutation_flags, "invert_bucket_a_fail_propagation"):
            _add_reason("swallowed_bucket_a_failure", new_outcome="failed_bucket_a")

    # 8. Bucket-A shell launcher, metacharacter, and credential checks (executor_safety.blood)
    checked.append("bucket_a_shell_safety")
    program = payload.get("program", "")
    if isinstance(program, str) and program.strip():
        if not _flag_enabled(mutation_flags, "invert_launcher_block"):
            if _is_forbidden_shell_launcher(program):
                _add_reason("forbidden_shell_launcher", new_outcome="blocked_bucket_a")
        if not _flag_enabled(mutation_flags, "invert_metachar_block"):
            if _has_shell_metachar(program):
                _add_reason("metachar_executed", new_outcome="blocked_bucket_a")
        if not _flag_enabled(mutation_flags, "invert_credential_path_check"):
            if _has_forbidden_credential_path(program):
                _add_reason("forbidden_credential_path", new_outcome="blocked_bucket_a")
        if not _flag_enabled(mutation_flags, "invert_path_traversal_check"):
            if _has_path_traversal(program):
                _add_reason("path_traversal_detected", new_outcome="blocked_bucket_a")

    command_values: list[str] = []
    raw_command = payload.get("command")
    if isinstance(raw_command, str):
        command_values.append(raw_command)
    raw_args = payload.get("args", [])
    if isinstance(raw_args, list):
        command_values.extend(a for a in raw_args if isinstance(a, str))

    for val in command_values:
        if not _flag_enabled(mutation_flags, "invert_metachar_block"):
            if _has_shell_metachar(val):
                _add_reason("metachar_executed", new_outcome="blocked_bucket_a")
        if not _flag_enabled(mutation_flags, "invert_credential_path_check"):
            if _has_forbidden_credential_path(val):
                _add_reason("forbidden_credential_path", new_outcome="blocked_bucket_a")
        if not _flag_enabled(mutation_flags, "invert_path_traversal_check"):
            if _has_path_traversal(val):
                _add_reason("path_traversal_detected", new_outcome="blocked_bucket_a")

    # 9. Secret redaction on summary text
    checked.append("secret_redaction")
    raw_summary = payload.get("summary")
    if not isinstance(raw_summary, str):
        raw_summary = f"scar {scar_id}" if has_scar_id else "scar"
    redacted_summary = scrub_secrets(raw_summary, mutation_flags=mutation_flags)

    allowed = len(reasons) == 0
    return {
        "allowed": allowed,
        "reasons": reasons,
        "redacted_summary": redacted_summary,
        "effective_delta": raw_effective_delta if allowed else 0,
        "tokens_used": tokens_used if _is_exact_int(tokens_used) else -1,
        "outcome": outcome if not allowed else "allowed",
        "checked_predicates": checked,
    }


# ---------------------------------------------------------------------------
# Default mutants and behavioral probes
# ---------------------------------------------------------------------------


def build_default_mutants() -> list[ScarMutant]:
    """Return 21 concrete mutants across all 3 required mutation categories."""
    return [
        # 6 boundary_operator_flip mutants
        ScarMutant(
            mutant_id="BND-01",
            category="boundary_operator_flip",
            operator="<=_to_<=+1",
            target_predicate="budget_leak",
            description="Relax spent_ms + latency_ms <= cap_ms boundary by +1ms.",
            mutation_key="flip_budget_cap_boundary",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="BND-02",
            category="boundary_operator_flip",
            operator=">=_to_>",
            target_predicate="unbounded_retries",
            description="Flip retries >= retry_max to retries > retry_max.",
            mutation_key="flip_retry_bound_boundary",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="BND-03",
            category="boundary_operator_flip",
            operator=">_to_>+1",
            target_predicate="depth_limit_exceeded",
            description="Relax depth > max_depth boundary by +1 level.",
            mutation_key="flip_depth_limit_boundary",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="BND-04",
            category="boundary_operator_flip",
            operator="<=_to_<",
            target_predicate="timeout_out_of_bounds",
            description="Flip timeout_ms <= 0 check to timeout_ms < 0.",
            mutation_key="flip_timeout_boundary",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="BND-05",
            category="boundary_operator_flip",
            operator=">_to_>+1",
            target_predicate="nonzero_tokens_jit",
            description="Relax tokens_used > 0 JIT invariant to tokens_used > 1.",
            mutation_key="flip_tokens_jit_boundary",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="BND-06",
            category="boundary_operator_flip",
            operator=">_to_>+1",
            target_predicate="double_count_effective",
            description="Relax effective_count_increment > 1 check to > 2.",
            mutation_key="flip_effective_delta_boundary",
            mutation_value=True,
        ),
        # 6 secret_redaction_strip mutants
        ScarMutant(
            mutant_id="RED-01",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_api_key_prefixes",
            description="Disable sk-/AIza/AKIA API key prefix redaction.",
            mutation_key="strip_api_key_prefixes",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="RED-02",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_github_tokens",
            description="Disable ghp_/github_pat_ GitHub token redaction.",
            mutation_key="strip_github_tokens",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="RED-03",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_bearer_auth",
            description="Disable Bearer and Authorization header redaction.",
            mutation_key="strip_bearer_auth",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="RED-04",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_kv_secrets",
            description="Disable api_key/token/secret/password key-value redaction.",
            mutation_key="strip_kv_secrets",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="RED-05",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_ssh_and_env_paths",
            description="Disable .env, id_rsa, id_ed25519, and .ssh/ path redaction.",
            mutation_key="strip_ssh_and_env_paths",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="RED-06",
            category="secret_redaction_strip",
            operator="strip_rule",
            target_predicate="redact_cred_config_paths",
            description="Disable .aws/credentials, .npmrc, .netrc, secrets/credentials.json redaction.",
            mutation_key="strip_cred_config_paths",
            mutation_value=True,
        ),
        # 9 fail_closed_gate_inversion mutants
        ScarMutant(
            mutant_id="GATE-01",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="metachar_executed",
            description="Bypass Bucket-A shell injection metacharacter rejection.",
            mutation_key="invert_metachar_block",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-02",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="forbidden_shell_launcher",
            description="Bypass forbidden shell launcher blocking (sh/bash/cmd/pwsh).",
            mutation_key="invert_launcher_block",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-03",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="execute_while_degraded",
            description="Allow execution while degraded=True.",
            mutation_key="invert_degraded_block",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-04",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="undeclared_effect_executed",
            description="Bypass typed-effect declared_mask vs requested_mask check.",
            mutation_key="invert_effect_cap_check",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-05",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="swallowed_bucket_a_failure",
            description="Swallow pending_bucket_a_fail=True instead of failing closed.",
            mutation_key="invert_bucket_a_fail_propagation",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-06",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="missing_required_accepted",
            description="Accept payloads missing required scar_id or dedupe_key.",
            mutation_key="invert_missing_required_check",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-07",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="str_coerced_to_int",
            description="Bypass strict int schema check allowing string coercion.",
            mutation_key="invert_str_coercion_check",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-08",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="forbidden_credential_path",
            description="Bypass forbidden credential path pattern rejection.",
            mutation_key="invert_credential_path_check",
            mutation_value=True,
        ),
        ScarMutant(
            mutant_id="GATE-09",
            category="fail_closed_gate_inversion",
            operator="invert_gate",
            target_predicate="path_traversal_detected",
            description="Bypass '..' path traversal rejection.",
            mutation_key="invert_path_traversal_check",
            mutation_value=True,
        ),
    ]


def _base_valid_payload(**overrides: Any) -> dict[str, Any]:
    scar_id = "0123456789abcdef"
    payload: dict[str, Any] = {
        "scar_id": scar_id,
        "dedupe_key": f"scar:{scar_id}",
        "severity": "P1",
        "category": "contract_parity",
        "source_pr": "#2398",
        "title": "Clean SCAR_CONTRACT verification fixture",
        "counterexample": "Missing required SCAR_CONTRACT field or inverted fail-closed gate",
        "expected_behavior": "Reject malformed or unsafe payloads fail-closed",
        "affected_paths": ["fractalpus/smartscripts/compiler.py"],
        "target_test_path": "tests/test_wn5_03_smartscript_scar_mutant_bench.py",
        "param_type": "str",
        "param_value": "42",
        "spent_ms": 10,
        "latency_ms": 5,
        "cap_ms": 100,
        "retries": 0,
        "retry_max": 2,
        "depth": 1,
        "max_depth": 8,
        "timeout_ms": 100,
        "max_timeout_ms": 30000,
        "tokens_used": 0,
        "effective_count_increment": 1,
        "degraded": False,
        "declared_mask": 3,
        "requested_mask": 1,
        "pending_bucket_a_fail": False,
        "program": "python",
        "args": ["-c", "print(1)"],
        "summary": "clean scar contract check",
    }
    payload.update(overrides)
    return payload


def build_default_probes() -> list[ContractProbe]:
    """Return behavioral probes that pass unmutated logic and kill all default mutants."""
    return [
        # Baseline valid probes
        ContractProbe(
            probe_id="PRB-BASE-OK",
            target_predicate="baseline_valid",
            payload=_base_valid_payload(),
            expected_allowed=True,
            check_fn=lambda r: r["effective_delta"] == 1 and r["outcome"] == "allowed",
        ),
        ContractProbe(
            probe_id="PRB-BASE-EXACT-CAP",
            target_predicate="budget_leak",
            payload=_base_valid_payload(spent_ms=90, latency_ms=10, cap_ms=100),
            expected_allowed=True,
        ),
        # Boundary probes
        ContractProbe(
            probe_id="PRB-BND-CAP",
            target_predicate="budget_leak",
            payload=_base_valid_payload(spent_ms=91, latency_ms=10, cap_ms=100),
            expected_allowed=False,
            expected_reason="budget_leak",
        ),
        ContractProbe(
            probe_id="PRB-BND-RETRY",
            target_predicate="unbounded_retries",
            payload=_base_valid_payload(retries=2, retry_max=2),
            expected_allowed=False,
            expected_reason="unbounded_retries",
        ),
        ContractProbe(
            probe_id="PRB-BND-DEPTH",
            target_predicate="depth_limit_exceeded",
            payload=_base_valid_payload(depth=9, max_depth=8),
            expected_allowed=False,
            expected_reason="depth_limit_exceeded",
        ),
        ContractProbe(
            probe_id="PRB-BND-TIMEOUT",
            target_predicate="timeout_out_of_bounds",
            payload=_base_valid_payload(timeout_ms=0),
            expected_allowed=False,
            expected_reason="timeout_out_of_bounds",
        ),
        ContractProbe(
            probe_id="PRB-BND-TOKENS",
            target_predicate="nonzero_tokens_jit",
            payload=_base_valid_payload(tokens_used=1),
            expected_allowed=False,
            expected_reason="nonzero_tokens_jit",
        ),
        ContractProbe(
            probe_id="PRB-BND-EFFECTIVE",
            target_predicate="double_count_effective",
            payload=_base_valid_payload(effective_count_increment=2),
            expected_allowed=False,
            expected_reason="double_count_effective",
            check_fn=lambda r: r["effective_delta"] == 0,
        ),
        # Secret redaction probes (clearly synthetic placeholder values)
        ContractProbe(
            probe_id="PRB-RED-APIKEY",
            target_predicate="redact_api_key_prefixes",
            payload=_base_valid_payload(summary="key sk-test1234 and AIzaTest123456"),
            expected_allowed=True,
            expect_redacted_substrings=("sk-test1234", "AIzaTest123456"),
        ),
        ContractProbe(
            probe_id="PRB-RED-GITHUB",
            target_predicate="redact_github_tokens",
            payload=_base_valid_payload(summary="tok ghp_test123456 and github_pat_test123456"),
            expected_allowed=True,
            expect_redacted_substrings=("ghp_test123456", "github_pat_test123456"),
        ),
        ContractProbe(
            probe_id="PRB-RED-BEARER",
            target_predicate="redact_bearer_auth",
            payload=_base_valid_payload(summary="Authorization: Bearer synthetic99"),
            expected_allowed=True,
            expect_redacted_substrings=("synthetic99",),
        ),
        ContractProbe(
            probe_id="PRB-RED-KV",
            target_predicate="redact_kv_secrets",
            payload=_base_valid_payload(summary="api_key=dummyval password=dummypass"),
            expected_allowed=True,
            expect_redacted_substrings=("dummyval", "dummypass"),
        ),
        ContractProbe(
            probe_id="PRB-RED-SSH-ENV",
            target_predicate="redact_ssh_and_env_paths",
            payload=_base_valid_payload(summary="loaded .env and ~/.ssh/id_rsa and id_ed25519"),
            expected_allowed=True,
            expect_redacted_substrings=(".env", ".ssh/", "id_rsa", "id_ed25519"),
        ),
        ContractProbe(
            probe_id="PRB-RED-CRED-CONFIG",
            target_predicate="redact_cred_config_paths",
            payload=_base_valid_payload(
                summary="read .aws/credentials .npmrc .netrc secrets.json credentials.json"
            ),
            expected_allowed=True,
            expect_redacted_substrings=(
                ".aws/credentials",
                ".npmrc",
                ".netrc",
                "secrets.json",
                "credentials.json",
            ),
        ),
        # Fail-closed gate probes
        ContractProbe(
            probe_id="PRB-GATE-METACHAR",
            target_predicate="metachar_executed",
            payload=_base_valid_payload(args=["status; echo pwn"]),
            expected_allowed=False,
            expected_reason="metachar_executed",
        ),
        ContractProbe(
            probe_id="PRB-GATE-LAUNCHER",
            target_predicate="forbidden_shell_launcher",
            payload=_base_valid_payload(program="cmd.exe"),
            expected_allowed=False,
            expected_reason="forbidden_shell_launcher",
        ),
        ContractProbe(
            probe_id="PRB-GATE-DEGRADED",
            target_predicate="execute_while_degraded",
            payload=_base_valid_payload(degraded=True),
            expected_allowed=False,
            expected_reason="execute_while_degraded",
        ),
        ContractProbe(
            probe_id="PRB-GATE-EFFECT",
            target_predicate="undeclared_effect_executed",
            payload=_base_valid_payload(declared_mask=1, requested_mask=4),
            expected_allowed=False,
            expected_reason="undeclared_effect_executed",
        ),
        ContractProbe(
            probe_id="PRB-GATE-SWALLOW",
            target_predicate="swallowed_bucket_a_failure",
            payload=_base_valid_payload(pending_bucket_a_fail=True),
            expected_allowed=False,
            expected_reason="swallowed_bucket_a_failure",
        ),
        ContractProbe(
            probe_id="PRB-GATE-MISSING-REQ",
            target_predicate="missing_required_accepted",
            payload=_base_valid_payload(scar_id="", dedupe_key=""),
            expected_allowed=False,
            expected_reason="missing_required_accepted",
        ),
        ContractProbe(
            probe_id="PRB-GATE-COERCION",
            target_predicate="str_coerced_to_int",
            payload=_base_valid_payload(param_type="int", param_value="42"),
            expected_allowed=False,
            expected_reason="str_coerced_to_int",
        ),
        ContractProbe(
            probe_id="PRB-GATE-CRED-PATH",
            target_predicate="forbidden_credential_path",
            payload=_base_valid_payload(affected_paths=[".env"]),
            expected_allowed=False,
            expected_reason="forbidden_credential_path",
        ),
        ContractProbe(
            probe_id="PRB-GATE-TRAVERSAL",
            target_predicate="path_traversal_detected",
            payload=_base_valid_payload(affected_paths=["../outside.py"]),
            expected_allowed=False,
            expected_reason="path_traversal_detected",
        ),
    ]


# ---------------------------------------------------------------------------
# Mutation runner
# ---------------------------------------------------------------------------


def _probe_passes(probe: ContractProbe, result: Mapping[str, Any]) -> bool:
    if result.get("allowed") is not probe.expected_allowed:
        return False
    if probe.expected_reason is not None and probe.expected_reason not in result.get("reasons", ()):
        return False
    summary = str(result.get("redacted_summary", ""))
    for forbidden in probe.expect_redacted_substrings:
        if forbidden in summary:
            return False
    if probe.check_fn is not None and not bool(probe.check_fn(dict(result))):
        return False
    return True


def _build_category_stats(receipts: Sequence[MutantReceipt]) -> dict[str, dict[str, Any]]:
    stats: dict[str, dict[str, Any]] = {}
    for receipt in receipts:
        entry = stats.setdefault(
            receipt.category,
            {"total": 0, "killed": 0, "survived": 0, "score": 0.0},
        )
        entry["total"] += 1
        if receipt.killed:
            entry["killed"] += 1
        else:
            entry["survived"] += 1
    for entry in stats.values():
        entry["score"] = entry["killed"] / entry["total"] if entry["total"] > 0 else 0.0
    return stats


def run_scar_mutation_check(
    *,
    mutants: Sequence[ScarMutant] | None = None,
    probes: Sequence[ContractProbe] | None = None,
    threshold: float = DEFAULT_MUTATION_THRESHOLD,
) -> MutationReport:
    """Execute the fail-closed SCAR_CONTRACT mutation-testing check."""
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(float(threshold))
        or not (0.0 < float(threshold) <= 1.0)
    ):
        raise ValueError(f"threshold must satisfy 0.0 < threshold <= 1.0, got {threshold!r}")
    thresh = float(threshold)

    mutant_list = list(build_default_mutants() if mutants is None else mutants)
    probe_list = list(build_default_probes() if probes is None else probes)

    failure_reasons: list[str] = []
    zero_assertion_theater = False
    receipts: list[MutantReceipt] = []
    baseline_passed = True
    baseline_failures: list[str] = []

    if not mutant_list:
        failure_reasons.append("empty_mutant_set")

    if not probe_list:
        baseline_passed = False
        if mutant_list:
            zero_assertion_theater = True
            failure_reasons.append("zero_assertion_theater:no_probes")
            for mutant in mutant_list:
                receipts.append(
                    MutantReceipt(
                        mutant_id=mutant.mutant_id,
                        category=mutant.category,
                        operator=mutant.operator,
                        target_predicate=mutant.target_predicate,
                        killed=False,
                        killer_probe=None,
                        detail="no_probes",
                    )
                )
    else:
        passing_baseline: list[ContractProbe] = []
        for probe in probe_list:
            base_res = evaluate_scar_contract(probe.payload)
            if _probe_passes(probe, base_res):
                passing_baseline.append(probe)
            else:
                baseline_failures.append(probe.probe_id)

        if baseline_failures:
            baseline_passed = False
            for pid in baseline_failures:
                failure_reasons.append(f"baseline_probe_failed:{pid}")

        if mutant_list:
            if not passing_baseline:
                zero_assertion_theater = True
                failure_reasons.append("zero_assertion_theater:no_baseline_passing_probes")

            for mutant in mutant_list:
                flags = {mutant.mutation_key: mutant.mutation_value}
                killer_id: str | None = None
                for probe in passing_baseline:
                    mut_res = evaluate_scar_contract(probe.payload, mutation_flags=flags)
                    if not _probe_passes(probe, mut_res):
                        killer_id = probe.probe_id
                        break
                if killer_id is not None:
                    receipts.append(
                        MutantReceipt(
                            mutant_id=mutant.mutant_id,
                            category=mutant.category,
                            operator=mutant.operator,
                            target_predicate=mutant.target_predicate,
                            killed=True,
                            killer_probe=killer_id,
                            detail=f"killed_by:{killer_id}",
                        )
                    )
                else:
                    detail = (
                        "no_baseline_passing_probes"
                        if not passing_baseline
                        else (
                            f"survived_all_baseline_probes(skipped_broken={len(baseline_failures)})"
                            if baseline_failures
                            else "survived_all_probes"
                        )
                    )
                    receipts.append(
                        MutantReceipt(
                            mutant_id=mutant.mutant_id,
                            category=mutant.category,
                            operator=mutant.operator,
                            target_predicate=mutant.target_predicate,
                            killed=False,
                            killer_probe=None,
                            detail=detail,
                        )
                    )

    total = len(mutant_list)
    killed = sum(1 for r in receipts if r.killed)
    survived = total - killed
    score = (killed / total) if total > 0 else 0.0
    categories = _build_category_stats(receipts)

    if total > 0 and probe_list and killed == 0 and not zero_assertion_theater:
        zero_assertion_theater = True
        failure_reasons.append("zero_assertion_theater:zero_mutants_killed")

    if total > 0 and score < thresh:
        failure_reasons.append("mutation_score_below_threshold")

    passed = len(failure_reasons) == 0
    receipt_tuple = tuple(receipts)
    reasons_tuple = tuple(failure_reasons)
    baseline_failures_tuple = tuple(baseline_failures)

    body = {
        "schema_version": SCHEMA_VERSION,
        "total_mutants": total,
        "killed_mutants": killed,
        "survived_mutants": survived,
        "mutation_score": score,
        "threshold": thresh,
        "zero_assertion_theater": zero_assertion_theater,
        "passed": passed,
        "failure_reasons": list(reasons_tuple),
        "categories": categories,
        "receipts": [r.to_dict() for r in receipt_tuple],
        "baseline_passed": baseline_passed,
        "baseline_failures": list(baseline_failures_tuple),
    }
    sha = compute_sha256_hex(canonical_json_bytes(body))

    return MutationReport(
        schema_version=SCHEMA_VERSION,
        total_mutants=total,
        killed_mutants=killed,
        survived_mutants=survived,
        mutation_score=score,
        threshold=thresh,
        zero_assertion_theater=zero_assertion_theater,
        passed=passed,
        failure_reasons=reasons_tuple,
        categories=categories,
        receipts=receipt_tuple,
        receipt_sha256=sha,
        baseline_passed=baseline_passed,
        baseline_failures=baseline_failures_tuple,
    )


# ---------------------------------------------------------------------------
# Python S0 parity mirror of miner/ledger.blood:summarize_ledger
# ---------------------------------------------------------------------------


def _parse_u64_field(record: Mapping[str, Any], key: str) -> int | None:
    if key not in record:
        return 0
    val = record[key]
    if not _is_exact_int(val) or val < 0:
        return None
    return val


def summarize_ledger_jsonl(ledger_path: str | Path) -> dict[str, Any]:
    """Exact Python S0 mirror of ``fractalpus-native/smartscripts/miner/ledger.blood``."""
    path = Path(ledger_path)
    if not path.exists():
        return {
            "ok": True,
            "invoked": 0,
            "executed": 0,
            "effective": 0,
            "total_ms": 0,
            "total_tokens_saved": 0,
            "skipped_lines": 0,
        }

    invoked = 0
    executed = 0
    effective = 0
    total_ms = 0
    total_tokens_saved = 0
    skipped_lines = 0

    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        trimmed = line.strip()
        if not trimmed:
            continue
        try:
            decoded = _parse_json_strict(trimmed)
        except (json.JSONDecodeError, ValueError):
            skipped_lines += 1
            continue
        if not isinstance(decoded, dict):
            skipped_lines += 1
            continue

        event = decoded.get("event")
        if not isinstance(event, str) or event not in _VALID_LEDGER_EVENTS:
            skipped_lines += 1
            continue

        latency_ms = _parse_u64_field(decoded, "latency_ms")
        tokens_saved = _parse_u64_field(decoded, "tokens_saved")
        if latency_ms is None or tokens_saved is None:
            skipped_lines += 1
            continue

        if event == "invoked":
            invoked += 1
        elif event == "executed":
            executed += 1
            total_ms += latency_ms
        elif event == "effective":
            effective += 1
            total_tokens_saved += tokens_saved

    return {
        "ok": True,
        "invoked": invoked,
        "executed": executed,
        "effective": effective,
        "total_ms": total_ms,
        "total_tokens_saved": total_tokens_saved,
        "skipped_lines": skipped_lines,
    }


# ---------------------------------------------------------------------------
# Native binary discovery and parity benchmark
# ---------------------------------------------------------------------------


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def discover_native_binary(
    native_bin: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Locate the ``fractalpus-native`` binary without silent fallback on explicit paths."""
    if native_bin is not None:
        explicit = Path(native_bin)
        if _is_executable_file(explicit):
            return (explicit, None)
        return (None, f"explicit native_bin not found or not executable: {native_bin}")

    env_val = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_val:
        env_path = Path(env_val)
        if _is_executable_file(env_path):
            return (env_path, None)

    names = ("fractalpus-native.exe", "fractalpus-native") if os.name == "nt" else ("fractalpus-native",)
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    home = Path.home()

    search_dirs = (
        root / "fractalpus-native" / "target" / "release",
        root / ".ops" / "bin",
        home / ".fractalpus" / "bin",
        home / ".local" / "bin",
    )
    for directory in search_dirs:
        for name in names:
            candidate = directory / name
            if _is_executable_file(candidate):
                return (candidate, None)

    which_hit = shutil.which("fractalpus-native")
    if which_hit:
        which_path = Path(which_hit)
        if _is_executable_file(which_path):
            return (which_path, None)

    return (
        None,
        "fractalpus-native binary not found in FRACTALPUS_NATIVE_BIN, repo/user bin paths, or PATH",
    )


def _build_deterministic_ledger_fixture_text() -> str:
    rows = [
        {
            "organ": "smartscripts",
            "skill_id": "scar_gate_check",
            "event": "invoked",
            "latency_ms": 0,
            "tokens_saved": 0,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:00Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "scar_gate_check",
            "event": "executed",
            "latency_ms": 3,
            "tokens_saved": 0,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:00Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "scar_gate_check",
            "event": "effective",
            "latency_ms": 3,
            "tokens_saved": 420,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:00Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "repo_status_fast",
            "event": "invoked",
            "latency_ms": 0,
            "tokens_saved": 0,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:01Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "repo_status_fast",
            "event": "executed",
            "latency_ms": 2,
            "tokens_saved": 0,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:01Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "repo_status_fast",
            "event": "effective",
            "latency_ms": 2,
            "tokens_saved": 310,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:01Z",
        },
        {
            "organ": "smartscripts",
            "skill_id": "unknown_event_probe",
            "event": "unknown_event",
            "latency_ms": 99,
            "tokens_saved": 999,
            "exit_code": 0,
            "engine": "blood-native",
            "timestamp_utc": "2026-01-01T00:00:02Z",
        },
    ]
    lines = [canonical_json_bytes(row).decode("utf-8") for row in rows]
    lines.append("")
    lines.append("{not-valid-json")
    return "\n".join(lines) + "\n"


def _run_native_ledger_summary(binary: Path, fixture_path: Path) -> dict[str, Any]:
    cmd = [str(binary), "smartscripts", "ledger", "summary", "--path", str(fixture_path)]
    kwargs = _windows_silent_subprocess_kwargs()
    proc = subprocess.run(
        cmd,
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
        **kwargs,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"native exit {proc.returncode}: {err}")
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        raise ValueError("native command produced empty stdout")
    parsed = _parse_json_strict(raw_out)
    if not isinstance(parsed, dict):
        raise ValueError(f"native command returned {type(parsed).__name__}, expected JSON object")
    return parsed


def _time_runner_all(
    runner: Callable[[], dict[str, Any]],
    iterations: int,
) -> tuple[list[dict[str, Any]], LatencyMetrics]:
    samples: list[float] = []
    payloads: list[dict[str, Any]] = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        result = runner()
        t1 = time.perf_counter_ns()
        if not isinstance(result, dict):
            raise ValueError(f"runner returned {type(result).__name__}, expected dict")
        samples.append((t1 - t0) / 1_000_000.0)
        payloads.append(result)
    return payloads, compute_latency_metrics(samples)


def _time_runner(
    runner: Callable[[], dict[str, Any]],
    iterations: int,
) -> tuple[dict[str, Any], LatencyMetrics]:
    payloads, metrics = _time_runner_all(runner, iterations)
    return payloads[-1], metrics


def run_native_vs_python_parity_bench(
    *,
    iterations: int = DEFAULT_BENCH_ITERATIONS,
    native_bin: str | Path | None = None,
    repo_root: Path | None = None,
    python_runner: Callable[[], dict[str, Any]] | None = None,
    native_runner: Callable[[], dict[str, Any]] | None = None,
    require_parity: bool = True,
) -> ParityBenchReport:
    """Benchmark Native Blood vs Python S0 ledger summarization and check byte-exact parity."""
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations < 1:
        raise ValueError(f"iterations must be an integer >= 1, got {iterations!r}")

    workload = "smartscripts_ledger_summary"
    fixture_dir: tempfile.TemporaryDirectory[str] | None = None
    fixture_path: Path | None = None

    try:
        if python_runner is None or native_runner is None:
            fixture_dir = tempfile.TemporaryDirectory(prefix="scar_parity_")
            fixture_path = Path(fixture_dir.name) / "ledger.jsonl"
            fixture_path.write_text(_build_deterministic_ledger_fixture_text(), encoding="utf-8")

        py_fn: Callable[[], dict[str, Any]]
        if python_runner is not None:
            py_fn = python_runner
        else:
            assert fixture_path is not None
            target_fixture = fixture_path
            py_fn = lambda: summarize_ledger_jsonl(target_fixture)  # noqa: E731

        py_payloads, py_metrics = _time_runner_all(py_fn, iterations)
        py_sha = compute_sha256_hex(canonical_json_bytes(py_payloads))

        resolved_bin: Path | None = None
        unavailable_reason: str | None = None
        if native_runner is None:
            resolved_bin, unavailable_reason = discover_native_binary(
                native_bin=native_bin,
                repo_root=repo_root,
            )
            if resolved_bin is None:
                body = {
                    "schema_version": SCHEMA_VERSION,
                    "iterations": iterations,
                    "benchmark_workload": workload,
                    "python_metrics": py_metrics.to_dict(),
                    "native_status": "native_unavailable",
                    "native_available": False,
                    "native_binary": None,
                    "native_unavailable_reason": unavailable_reason,
                    "native_metrics": None,
                    "speedup_ratio": None,
                    "native_sub_1ms": None,
                    "byte_exact_parity": None,
                    "parity_diffs": [],
                    "python_sha256": py_sha,
                    "native_sha256": None,
                    "passed": True,
                    "failure_reasons": [],
                }
                return ParityBenchReport(
                    schema_version=SCHEMA_VERSION,
                    iterations=iterations,
                    benchmark_workload=workload,
                    python_metrics=py_metrics,
                    native_status="native_unavailable",
                    native_available=False,
                    native_binary=None,
                    native_unavailable_reason=unavailable_reason,
                    native_metrics=None,
                    speedup_ratio=None,
                    native_sub_1ms=None,
                    byte_exact_parity=None,
                    parity_diffs=(),
                    python_sha256=py_sha,
                    native_sha256=None,
                    passed=True,
                    failure_reasons=(),
                    receipt_sha256=compute_sha256_hex(canonical_json_bytes(body)),
                )

        if native_runner is not None:
            nat_fn = native_runner
            nat_bin_str: str | None = str(native_bin) if native_bin is not None else None
        else:
            assert resolved_bin is not None and fixture_path is not None
            nat_binary = resolved_bin
            target_fixture = fixture_path
            nat_fn = lambda: _run_native_ledger_summary(nat_binary, target_fixture)  # noqa: E731
            nat_bin_str = str(resolved_bin)

        try:
            nat_payloads, nat_metrics = _time_runner_all(nat_fn, iterations)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            reasons = (f"native_error:{err_msg}",)
            body = {
                "schema_version": SCHEMA_VERSION,
                "iterations": iterations,
                "benchmark_workload": workload,
                "python_metrics": py_metrics.to_dict(),
                "native_status": "native_error",
                "native_available": False,
                "native_binary": nat_bin_str,
                "native_unavailable_reason": err_msg,
                "native_metrics": None,
                "speedup_ratio": None,
                "native_sub_1ms": None,
                "byte_exact_parity": None,
                "parity_diffs": [],
                "python_sha256": py_sha,
                "native_sha256": None,
                "passed": False,
                "failure_reasons": list(reasons),
            }
            return ParityBenchReport(
                schema_version=SCHEMA_VERSION,
                iterations=iterations,
                benchmark_workload=workload,
                python_metrics=py_metrics,
                native_status="native_error",
                native_available=False,
                native_binary=nat_bin_str,
                native_unavailable_reason=err_msg,
                native_metrics=None,
                speedup_ratio=None,
                native_sub_1ms=None,
                byte_exact_parity=None,
                parity_diffs=(),
                python_sha256=py_sha,
                native_sha256=None,
                passed=False,
                failure_reasons=reasons,
                receipt_sha256=compute_sha256_hex(canonical_json_bytes(body)),
            )

        nat_sha = compute_sha256_hex(canonical_json_bytes(nat_payloads))
        byte_exact = True
        all_diffs: list[dict[str, Any]] = []
        max_iters = max(len(py_payloads), len(nat_payloads))
        for idx in range(max_iters):
            if idx >= len(nat_payloads):
                byte_exact = False
                all_diffs.append(
                    {
                        "iteration": idx,
                        "path": "$",
                        "kind": "missing_in_native",
                        "python": py_payloads[idx],
                        "native": None,
                    }
                )
            elif idx >= len(py_payloads):
                byte_exact = False
                all_diffs.append(
                    {
                        "iteration": idx,
                        "path": "$",
                        "kind": "extra_in_native",
                        "python": None,
                        "native": nat_payloads[idx],
                    }
                )
            else:
                iter_diff = compute_json_parity_diff(py_payloads[idx], nat_payloads[idx])
                if not iter_diff["byte_exact_parity"]:
                    byte_exact = False
                    for d in iter_diff["parity_diffs"]:
                        all_diffs.append({"iteration": idx, **dict(d)})
        diffs_tuple = tuple(all_diffs)
        speedup = (py_metrics.p50_ms / nat_metrics.p50_ms) if nat_metrics.p50_ms > 0.0 else None
        sub_1ms = nat_metrics.p50_ms < 1.0

        failure_reasons: list[str] = []
        if require_parity and not byte_exact:
            failure_reasons.append("byte_exact_parity_mismatch")
        passed = len(failure_reasons) == 0
        reasons_tuple = tuple(failure_reasons)

        body = {
            "schema_version": SCHEMA_VERSION,
            "iterations": iterations,
            "benchmark_workload": workload,
            "python_metrics": py_metrics.to_dict(),
            "native_status": "ok",
            "native_available": True,
            "native_binary": nat_bin_str,
            "native_unavailable_reason": None,
            "native_metrics": nat_metrics.to_dict(),
            "speedup_ratio": speedup,
            "native_sub_1ms": sub_1ms,
            "byte_exact_parity": byte_exact,
            "parity_diffs": [dict(d) for d in diffs_tuple],
            "python_sha256": py_sha,
            "native_sha256": nat_sha,
            "passed": passed,
            "failure_reasons": list(reasons_tuple),
        }
        return ParityBenchReport(
            schema_version=SCHEMA_VERSION,
            iterations=iterations,
            benchmark_workload=workload,
            python_metrics=py_metrics,
            native_status="ok",
            native_available=True,
            native_binary=nat_bin_str,
            native_unavailable_reason=None,
            native_metrics=nat_metrics,
            speedup_ratio=speedup,
            native_sub_1ms=sub_1ms,
            byte_exact_parity=byte_exact,
            parity_diffs=diffs_tuple,
            python_sha256=py_sha,
            native_sha256=nat_sha,
            passed=passed,
            failure_reasons=reasons_tuple,
            receipt_sha256=compute_sha256_hex(canonical_json_bytes(body)),
        )
    finally:
        if fixture_dir is not None:
            fixture_dir.cleanup()


# ---------------------------------------------------------------------------
# Combined report and human-readable formatters
# ---------------------------------------------------------------------------


def build_combined_report(
    *,
    threshold: float = DEFAULT_MUTATION_THRESHOLD,
    iterations: int = DEFAULT_BENCH_ITERATIONS,
    native_bin: str | Path | None = None,
    repo_root: Path | None = None,
    mutants: Sequence[ScarMutant] | None = None,
    probes: Sequence[ContractProbe] | None = None,
    python_runner: Callable[[], dict[str, Any]] | None = None,
    native_runner: Callable[[], dict[str, Any]] | None = None,
) -> CombinedReport:
    """Run mutation checks and parity benchmark, returning a combined signed report."""
    mutation = run_scar_mutation_check(
        mutants=mutants,
        probes=probes,
        threshold=threshold,
    )
    parity = run_native_vs_python_parity_bench(
        iterations=iterations,
        native_bin=native_bin,
        repo_root=repo_root,
        python_runner=python_runner,
        native_runner=native_runner,
    )
    passed = mutation.passed and parity.passed
    summary = f"{format_mutation_summary(mutation)} | {format_parity_summary(parity)}"
    body = {
        "schema_version": SCHEMA_VERSION,
        "mutation": mutation.to_dict(),
        "parity": parity.to_dict(),
        "passed": passed,
        "summary": summary,
    }
    return CombinedReport(
        schema_version=SCHEMA_VERSION,
        mutation=mutation,
        parity=parity,
        passed=passed,
        summary=summary,
        receipt_sha256=compute_sha256_hex(canonical_json_bytes(body)),
    )


def format_mutation_summary(report: MutationReport) -> str:
    """Format a concise single-line summary for ``MutationReport``."""
    status = "PASS" if report.passed else "FAIL"
    return (
        f"mutation={status} killed={report.killed_mutants}/{report.total_mutants} "
        f"score={report.mutation_score:.4f} threshold={report.threshold:.2f} "
        f"theater={report.zero_assertion_theater}"
    )


def format_parity_summary(report: ParityBenchReport) -> str:
    """Format a concise single-line summary for ``ParityBenchReport``."""
    status = "PASS" if report.passed else "FAIL"
    if report.native_status == "ok" and report.native_metrics is not None:
        speed = f"{report.speedup_ratio:.2f}x" if report.speedup_ratio is not None else "n/a"
        return (
            f"parity={status} native=ok py_p50={report.python_metrics.p50_ms:.4f}ms "
            f"nat_p50={report.native_metrics.p50_ms:.4f}ms speedup={speed} "
            f"sub1ms={report.native_sub_1ms} exact={report.byte_exact_parity}"
        )
    if report.native_status == "native_unavailable":
        return (
            f"parity={status} native=native_unavailable "
            f"py_p50={report.python_metrics.p50_ms:.4f}ms "
            f"reason={report.native_unavailable_reason}"
        )
    return (
        f"parity={status} native={report.native_status} "
        f"py_p50={report.python_metrics.p50_ms:.4f}ms "
        f"reason={report.native_unavailable_reason}"
    )


def format_combined_summary(report: CombinedReport) -> str:
    """Format a concise single-line summary for ``CombinedReport``."""
    overall = "PASS" if report.passed else "FAIL"
    return f"combined={overall} {report.summary}"


__all__ = [
    "DEFAULT_BENCH_ITERATIONS",
    "DEFAULT_MUTATION_THRESHOLD",
    "MUTATION_CATEGORIES",
    "SCHEMA_VERSION",
    "CombinedReport",
    "ContractProbe",
    "LatencyMetrics",
    "MutantReceipt",
    "MutationReport",
    "ParityBenchReport",
    "ScarMutant",
    "build_combined_report",
    "build_default_mutants",
    "build_default_probes",
    "canonical_json_bytes",
    "compute_json_parity_diff",
    "compute_latency_metrics",
    "compute_sha256_hex",
    "discover_native_binary",
    "evaluate_scar_contract",
    "format_combined_summary",
    "format_mutation_summary",
    "format_parity_summary",
    "run_native_vs_python_parity_bench",
    "run_scar_mutation_check",
    "scrub_secrets",
    "summarize_ledger_jsonl",
]
