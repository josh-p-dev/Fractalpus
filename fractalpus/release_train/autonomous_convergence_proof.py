"""End-to-end autonomous release-train convergence verifier (P37-4, #5208).

Verifies the zero-human release-train convergence pipeline across 6 stages:
1. Micro-release trigger readiness (commit count / age threshold + green main CI).
2. 3-OS build parity (Windows / Linux / macOS wheel + Pure-Blood native asset SHA-256).
3. Host self-upgrade verification (version parity + isolated wheel import canary).
4. N-repo downstream sync convergence (arbitrary N repos, zero invented caps).
5. Live telemetry non-regression check (latency / error-rate / health ratchet).
6. Strict public/private airlock enforcement (fail closed on secrets, personal paths, horcrux).

Produces a canonically sealed SHA-256 proof bundle with structured rollback receipts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0.0"
REQUIRED_PLATFORMS: tuple[str, ...] = ("windows", "linux", "macos")
STAGE_ORDER: tuple[str, ...] = (
    "micro_release_trigger",
    "build_parity_3os",
    "host_self_upgrade",
    "downstream_sync_convergence",
    "live_telemetry_non_regression",
    "public_private_airlock",
)

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_AIRLOCK_VIOLATION = 2

_AIRLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE)),
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"'`]+")),
    ("posix_user_path", re.compile(r"(?:/home/|/Users/)[^\\/\s\"'`]+")),
    ("horcrux_path", re.compile(r"\.ops[/\\]horcrux", re.IGNORECASE)),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Serialize a mapping to canonical JSON for deterministic SHA-256 hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _strip_proof_digest(bundle: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in bundle.items() if k != "proof_sha256"}


def compute_proof_sha256(bundle: Mapping[str, Any]) -> str:
    """Compute the SHA-256 hex digest of a proof bundle (excluding proof_sha256)."""
    raw = canonical_json(_strip_proof_digest(bundle)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def seal_proof_bundle(bundle: Mapping[str, Any] | ConvergenceProofReport) -> dict[str, Any]:
    """Return a copy of the proof bundle sealed with a deterministic proof_sha256."""
    data = bundle.to_dict() if isinstance(bundle, ConvergenceProofReport) else dict(bundle)
    digest = compute_proof_sha256(data)
    data["proof_sha256"] = digest
    return data


def _strict_bool(value: Any) -> bool:
    """Return True only for an actual boolean True (never truthy strings like 'false')."""
    return isinstance(value, bool) and value


def _safe_int(value: Any) -> int | None:
    """Parse a non-boolean integer, returning None on corrupt/invalid values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _safe_float(value: Any) -> float | None:
    """Parse a finite non-boolean float, returning None on NaN/Inf/corrupt values."""
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _is_timed_out(spec: Mapping[str, Any]) -> bool:
    """Fail-closed check for explicit timeout flags or status strings."""
    if _strict_bool(spec.get("timed_out")):
        return True
    status = str(spec.get("status", "")).strip().lower()
    return status in {"timeout", "timed_out"}


def verify_proof_bundle(bundle: Mapping[str, Any] | ConvergenceProofReport) -> bool:
    """Verify that a proof bundle's proof_sha256 matches its canonical JSON payload."""
    if isinstance(bundle, ConvergenceProofReport):
        data = bundle.to_dict()
    elif isinstance(bundle, Mapping):
        data = dict(bundle)
    else:
        return False
    recorded = data.get("proof_sha256")
    if not isinstance(recorded, str) or not _SHA256_RE.match(recorded):
        return False
    expected = compute_proof_sha256(data)
    return hmac.compare_digest(recorded.lower(), expected.lower())


@dataclass
class StageReceipt:
    """Receipt for a single convergence verification stage."""

    stage: str
    passed: bool
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    failure_reasons: list[str] = field(default_factory=list)
    airlock_violation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "passed": bool(self.passed),
            "summary": self.summary,
            "details": dict(self.details),
            "failure_reasons": list(self.failure_reasons),
            "airlock_violation": bool(self.airlock_violation),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageReceipt:
        return cls(
            stage=str(data.get("stage", "")),
            passed=bool(data.get("passed", False)),
            summary=str(data.get("summary", "")),
            details=dict(data.get("details") or {}),
            failure_reasons=[str(r) for r in (data.get("failure_reasons") or [])],
            airlock_violation=bool(data.get("airlock_violation", False)),
        )


@dataclass
class RollbackReceipt:
    """Structured rollback / non-regression receipt emitted on convergence evaluation."""

    required: bool
    reason: str
    failed_stages: list[str] = field(default_factory=list)
    recommended_action: str = "none"
    target_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "required": bool(self.required),
            "reason": self.reason,
            "failed_stages": list(self.failed_stages),
            "recommended_action": self.recommended_action,
            "target_version": self.target_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RollbackReceipt:
        target = data.get("target_version")
        return cls(
            required=bool(data.get("required", False)),
            reason=str(data.get("reason", "")),
            failed_stages=[str(s) for s in (data.get("failed_stages") or [])],
            recommended_action=str(data.get("recommended_action", "none")),
            target_version=str(target) if target is not None else None,
        )


@dataclass
class ConvergenceProofReport:
    """Sealed end-to-end proof bundle covering all 6 autonomous release-train stages."""

    schema_version: str
    release_version: str
    passed: bool
    rollback_required: bool
    rollback_reason: str
    rollback_receipt: RollbackReceipt
    failed_stages: list[str]
    stage_receipts: list[StageReceipt]
    airlock_violated: bool = False
    proof_sha256: str = ""
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "release_version": self.release_version,
            "passed": bool(self.passed),
            "rollback_required": bool(self.rollback_required),
            "rollback_reason": self.rollback_reason,
            "rollback_receipt": self.rollback_receipt.to_dict(),
            "failed_stages": list(self.failed_stages),
            "stage_receipts": [r.to_dict() for r in self.stage_receipts],
            "airlock_violated": bool(self.airlock_violated),
            "proof_sha256": self.proof_sha256,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConvergenceProofReport:
        rb_raw = data.get("rollback_receipt")
        rb = (
            RollbackReceipt.from_dict(rb_raw)
            if isinstance(rb_raw, Mapping)
            else RollbackReceipt(
                required=bool(data.get("rollback_required", False)),
                reason=str(data.get("rollback_reason", "")),
                failed_stages=[str(s) for s in (data.get("failed_stages") or [])],
            )
        )
        receipts = [
            StageReceipt.from_dict(item)
            for item in (data.get("stage_receipts") or [])
            if isinstance(item, Mapping)
        ]
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            release_version=str(data.get("release_version", "")),
            passed=bool(data.get("passed", False)),
            rollback_required=bool(data.get("rollback_required", False)),
            rollback_reason=str(data.get("rollback_reason", "")),
            rollback_receipt=rb,
            failed_stages=[str(s) for s in (data.get("failed_stages") or [])],
            stage_receipts=receipts,
            airlock_violated=bool(data.get("airlock_violated", False)),
            proof_sha256=str(data.get("proof_sha256", "")),
            created_at=str(data.get("created_at", "")),
        )


def verify_micro_release_trigger(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 1: Verify commit count / age threshold and green main CI."""
    if not isinstance(spec, Mapping):
        return StageReceipt(
            stage="micro_release_trigger",
            passed=False,
            summary="invalid micro_release_trigger spec (expected mapping)",
            failure_reasons=["invalid micro_release_trigger spec (expected mapping)"],
        )

    reasons: list[str] = []
    if _is_timed_out(spec):
        reasons.append("micro-release trigger check timed out")

    commit_count = _safe_int(spec.get("commit_count", 0))
    min_commits = _safe_int(spec.get("min_commits", 1))
    age_minutes = _safe_float(spec.get("age_minutes", 0.0))
    max_age_minutes = _safe_float(spec.get("max_age_minutes", 60.0))
    main_ci_green = _strict_bool(spec.get("main_ci_green", False))

    if commit_count is None or commit_count < 0:
        reasons.append(f"invalid commit_count: {spec.get('commit_count')!r}")
    if min_commits is None or min_commits < 1:
        reasons.append(f"invalid min_commits: {spec.get('min_commits')!r}")
    if age_minutes is None or age_minutes < 0:
        reasons.append(f"invalid age_minutes: {spec.get('age_minutes')!r}")
    if max_age_minutes is None or max_age_minutes < 0:
        reasons.append(f"invalid max_age_minutes: {spec.get('max_age_minutes')!r}")

    threshold_met = False
    if (
        commit_count is not None
        and min_commits is not None
        and age_minutes is not None
        and max_age_minutes is not None
        and commit_count >= 0
        and min_commits >= 1
        and age_minutes >= 0
        and max_age_minutes >= 0
    ):
        threshold_met = commit_count >= min_commits or age_minutes >= max_age_minutes
        if not threshold_met:
            reasons.append(
                f"trigger threshold not met (commits={commit_count}<{min_commits} "
                f"and age_minutes={age_minutes}<{max_age_minutes})"
            )
    if not main_ci_green:
        reasons.append("main CI is not green")

    passed = not reasons
    return StageReceipt(
        stage="micro_release_trigger",
        passed=passed,
        summary=(
            "micro-release trigger ready"
            if passed
            else "; ".join(reasons)
        ),
        details={
            "commit_count": commit_count,
            "min_commits": min_commits,
            "age_minutes": age_minutes,
            "max_age_minutes": max_age_minutes,
            "main_ci_green": main_ci_green,
            "threshold_met": threshold_met,
        },
        failure_reasons=reasons,
    )


def verify_3os_build_parity(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 2: Verify Windows/Linux/macOS wheel & Pure-Blood native asset SHA-256 parity."""
    platforms_raw = spec.get("platforms")
    platforms: Mapping[str, Any] = platforms_raw if isinstance(platforms_raw, Mapping) else {}
    require_native = spec.get("require_native_asset", True) is not False

    reasons: list[str] = []
    if _is_timed_out(spec):
        reasons.append("3-OS build parity check timed out")
    platform_summary: dict[str, dict[str, Any]] = {}
    wheel_versions: dict[str, str] = {}

    for plat in REQUIRED_PLATFORMS:
        entry = platforms.get(plat)
        if not isinstance(entry, Mapping):
            reasons.append(f"missing build parity entry for platform '{plat}'")
            continue

        if _is_timed_out(entry):
            reasons.append(f"build parity timed out for platform '{plat}'")

        entry_status = str(entry.get("status", "")).strip().lower()
        if entry_status and entry_status not in {"passed", "ok", "success", "verified"}:
            reasons.append(f"platform '{plat}' build parity status is {entry_status!r}")

        wheel_sha = str(entry.get("wheel_sha256", "")).strip().lower()
        native_sha = str(entry.get("native_asset_sha256", "")).strip().lower()
        version = str(entry.get("version", "")).strip()

        if not _SHA256_RE.match(wheel_sha):
            reasons.append(f"invalid or missing wheel_sha256 for '{plat}'")
        if require_native and not _SHA256_RE.match(native_sha):
            reasons.append(f"invalid or missing native_asset_sha256 for '{plat}'")
        if version:
            wheel_versions[plat] = version

        platform_summary[plat] = {
            "wheel_sha256": wheel_sha,
            "native_asset_sha256": native_sha,
            "version": version,
        }

    if wheel_versions and len(wheel_versions) < len(platform_summary):
        missing_ver = sorted(set(platform_summary) - set(wheel_versions))
        reasons.append(f"missing wheel version for platform(s): {missing_ver}")
    unique_versions = sorted(set(wheel_versions.values()))
    if len(unique_versions) > 1:
        reasons.append(f"3-OS wheel version mismatch: {wheel_versions}")

    passed = not reasons
    return StageReceipt(
        stage="build_parity_3os",
        passed=passed,
        summary=(
            "3-OS build parity verified (windows/linux/macos)"
            if passed
            else "; ".join(reasons)
        ),
        details={
            "required_platforms": list(REQUIRED_PLATFORMS),
            "platforms": platform_summary,
            "unique_versions": unique_versions,
            "require_native_asset": require_native,
        },
        failure_reasons=reasons,
    )


def verify_host_self_upgrade(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 3: Verify host version parity and isolated wheel import canary."""
    expected_version = str(spec.get("expected_version", "")).strip()
    installed_version = str(spec.get("installed_version", "")).strip()
    canary_passed = _strict_bool(spec.get("import_canary_passed", False))
    canary_error = str(spec.get("import_canary_error", "")).strip()

    reasons: list[str] = []
    if _is_timed_out(spec):
        reasons.append("host self-upgrade verification timed out")
    if not expected_version:
        reasons.append("missing expected_version")
    if not installed_version:
        reasons.append("missing installed_version")
    if expected_version and installed_version and expected_version != installed_version:
        reasons.append(
            f"host version mismatch: expected={expected_version} installed={installed_version}"
        )
    if not canary_passed:
        detail = f": {canary_error}" if canary_error else ""
        reasons.append(f"isolated wheel import canary failed{detail}")

    passed = not reasons
    return StageReceipt(
        stage="host_self_upgrade",
        passed=passed,
        summary=(
            f"host self-upgrade verified at {installed_version}"
            if passed
            else "; ".join(reasons)
        ),
        details={
            "expected_version": expected_version,
            "installed_version": installed_version,
            "import_canary_passed": canary_passed,
            "import_canary_error": canary_error,
        },
        failure_reasons=reasons,
    )


def verify_downstream_sync_convergence(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 4: Verify N-repo downstream sync convergence with ZERO invented caps."""
    repos_raw = spec.get("repos")
    repos: list[Any] = list(repos_raw) if isinstance(repos_raw, Sequence) and not isinstance(repos_raw, (str, bytes)) else []
    target_version = str(spec.get("target_version", "")).strip()

    reasons: list[str] = []
    if _is_timed_out(spec):
        reasons.append("downstream sync convergence check timed out")
    synced: list[str] = []
    drifted: list[dict[str, str]] = []

    if not repos:
        reasons.append("no downstream repositories provided for sync verification")

    for idx, entry in enumerate(repos):
        if not isinstance(entry, Mapping):
            reasons.append(f"invalid downstream repo entry at index {idx}")
            continue
        name = str(entry.get("repo", entry.get("name", f"repo-{idx}"))).strip()
        repo_version = str(entry.get("version", "")).strip()
        repo_synced = _strict_bool(entry.get("synced", False))
        expected = target_version or str(entry.get("expected_version", "")).strip()

        if _is_timed_out(entry):
            drifted.append(
                {
                    "repo": name,
                    "version": repo_version,
                    "expected": expected,
                }
            )
            reasons.append(f"downstream repo '{name}' sync timed out")
        elif not repo_synced or (expected and repo_version != expected):
            drifted.append(
                {
                    "repo": name,
                    "version": repo_version,
                    "expected": expected,
                }
            )
            reasons.append(
                f"downstream repo '{name}' out of sync "
                f"(synced={repo_synced}, version={repo_version!r}, expected={expected!r})"
            )
        else:
            synced.append(name)

    passed = not reasons
    return StageReceipt(
        stage="downstream_sync_convergence",
        passed=passed,
        summary=(
            f"all {len(synced)} downstream repo(s) converged"
            if passed
            else "; ".join(reasons)
        ),
        details={
            "total_repos": len(repos),
            "synced_count": len(synced),
            "synced_repos": synced,
            "drifted_repos": drifted,
            "target_version": target_version,
        },
        failure_reasons=reasons,
    )


def verify_live_telemetry_non_regression(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 5: Verify live telemetry latency / error-rate / health ratchet."""
    baseline = spec.get("baseline") if isinstance(spec.get("baseline"), Mapping) else {}
    candidate = spec.get("candidate") if isinstance(spec.get("candidate"), Mapping) else {}
    max_latency_regression_pct = _safe_float(spec.get("max_latency_regression_pct", 10.0))
    max_error_rate_delta = _safe_float(spec.get("max_error_rate_delta", 0.01))
    min_health_score = _safe_float(spec.get("min_health_score", 0.95))

    reasons: list[str] = []
    if _is_timed_out(spec):
        reasons.append("live telemetry non-regression check timed out")
    if not baseline:
        reasons.append("missing baseline telemetry metrics")
    if not candidate:
        reasons.append("missing candidate telemetry metrics")

    base_latency = _safe_float(baseline.get("latency_p95_ms", 0.0))
    cand_latency = _safe_float(candidate.get("latency_p95_ms", 0.0))
    base_err = _safe_float(baseline.get("error_rate", 0.0))
    cand_err = _safe_float(candidate.get("error_rate", 0.0))
    cand_health = _safe_float(candidate.get("health_score", 1.0))

    if max_latency_regression_pct is None or max_latency_regression_pct < 0:
        reasons.append(f"invalid max_latency_regression_pct: {spec.get('max_latency_regression_pct')!r}")
    if max_error_rate_delta is None or max_error_rate_delta < 0:
        reasons.append(f"invalid max_error_rate_delta: {spec.get('max_error_rate_delta')!r}")
    if min_health_score is None or min_health_score < 0 or min_health_score > 1.0:
        reasons.append(f"invalid min_health_score: {spec.get('min_health_score')!r}")
    if base_latency is None or base_latency < 0:
        reasons.append(f"invalid baseline latency_p95_ms: {baseline.get('latency_p95_ms')!r}")
    if cand_latency is None or cand_latency < 0:
        reasons.append(f"invalid candidate latency_p95_ms: {candidate.get('latency_p95_ms')!r}")
    if base_err is None or base_err < 0:
        reasons.append(f"invalid baseline error_rate: {baseline.get('error_rate')!r}")
    if cand_err is None or cand_err < 0:
        reasons.append(f"invalid candidate error_rate: {candidate.get('error_rate')!r}")
    if cand_health is None or cand_health < 0 or cand_health > 1.0:
        reasons.append(f"invalid candidate health_score: {candidate.get('health_score')!r}")

    latency_regression_pct = 0.0
    if (
        base_latency is not None
        and cand_latency is not None
        and max_latency_regression_pct is not None
        and base_latency > 0
        and cand_latency >= 0
    ):
        latency_regression_pct = ((cand_latency - base_latency) / base_latency) * 100.0
        if latency_regression_pct > max_latency_regression_pct:
            reasons.append(
                f"latency p95 regressed by {latency_regression_pct:.2f}% "
                f"(limit {max_latency_regression_pct:.2f}%)"
            )
    error_rate_delta = 0.0
    if (
        base_err is not None
        and cand_err is not None
        and max_error_rate_delta is not None
        and base_err >= 0
        and cand_err >= 0
    ):
        error_rate_delta = cand_err - base_err
        if error_rate_delta > max_error_rate_delta:
            reasons.append(
                f"error rate regressed by {error_rate_delta:.4f} "
                f"(limit {max_error_rate_delta:.4f})"
            )
    if (
        cand_health is not None
        and min_health_score is not None
        and cand_health < min_health_score
    ):
        reasons.append(
            f"health score {cand_health:.4f} below minimum {min_health_score:.4f}"
        )

    passed = not reasons
    return StageReceipt(
        stage="live_telemetry_non_regression",
        passed=passed,
        summary=(
            "live telemetry non-regression ratchet passed"
            if passed
            else "; ".join(reasons)
        ),
        details={
            "baseline_latency_p95_ms": base_latency,
            "candidate_latency_p95_ms": cand_latency,
            "latency_regression_pct": round(latency_regression_pct, 4),
            "baseline_error_rate": base_err,
            "candidate_error_rate": cand_err,
            "error_rate_delta": round(error_rate_delta, 6),
            "candidate_health_score": cand_health,
            "min_health_score": min_health_score,
        },
        failure_reasons=reasons,
    )


def _iter_strings(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((path, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            found.extend(_iter_strings(v, f"{path}.{k}"))
    elif isinstance(obj, Sequence) and not isinstance(obj, (bytes, bytearray)):
        for i, item in enumerate(obj):
            found.extend(_iter_strings(item, f"{path}[{i}]"))
    return found


def verify_public_private_airlock(spec: Mapping[str, Any]) -> StageReceipt:
    """Stage 6: Fail closed on any secret, personal path, horcrux, or private repo leak."""
    private_repos = [
        str(r).strip()
        for r in (spec.get("private_repos") or [])
        if str(r).strip()
    ]
    payload = spec.get("public_artifacts", spec)

    violations: list[dict[str, str]] = []
    for loc, text in _iter_strings(payload):
        for rule_name, pattern in _AIRLOCK_PATTERNS:
            if pattern.search(text):
                violations.append({"location": loc, "rule": rule_name})
        for priv in private_repos:
            if priv in text:
                violations.append({"location": loc, "rule": f"private_repo:{priv}"})

    passed = not violations
    reasons = [
        f"airlock violation ({v['rule']}) at {v['location']}"
        for v in violations
    ]
    return StageReceipt(
        stage="public_private_airlock",
        passed=passed,
        summary=(
            "public/private airlock clean"
            if passed
            else f"{len(violations)} airlock violation(s) detected"
        ),
        details={
            "violation_count": len(violations),
            "violations": violations,
            "private_repos_checked": private_repos,
        },
        failure_reasons=reasons,
        airlock_violation=not passed,
    )


def verify_autonomous_convergence(spec: Mapping[str, Any]) -> ConvergenceProofReport:
    """Run all 6 autonomous release-train convergence stages and seal the proof bundle."""
    release_version = str(spec.get("release_version", "0.0.0")).strip()
    rollback_target = spec.get("rollback_target_version")

    trigger_spec = spec.get("micro_release_trigger") if isinstance(spec.get("micro_release_trigger"), Mapping) else {}
    parity_spec = spec.get("build_parity_3os") if isinstance(spec.get("build_parity_3os"), Mapping) else {}
    upgrade_spec = spec.get("host_self_upgrade") if isinstance(spec.get("host_self_upgrade"), Mapping) else {}
    sync_spec = spec.get("downstream_sync_convergence") if isinstance(spec.get("downstream_sync_convergence"), Mapping) else {}
    telemetry_spec = spec.get("live_telemetry_non_regression") if isinstance(spec.get("live_telemetry_non_regression"), Mapping) else {}
    airlock_spec = spec.get("public_private_airlock") if isinstance(spec.get("public_private_airlock"), Mapping) else {}

    stage_receipts = [
        verify_micro_release_trigger(trigger_spec),
        verify_3os_build_parity(parity_spec),
        verify_host_self_upgrade(upgrade_spec),
        verify_downstream_sync_convergence(sync_spec),
        verify_live_telemetry_non_regression(telemetry_spec),
        verify_public_private_airlock(airlock_spec),
    ]

    failed_stages = [r.stage for r in stage_receipts if not r.passed]
    airlock_violated = any(r.airlock_violation for r in stage_receipts)
    passed = not failed_stages
    rollback_required = not passed

    if passed:
        rollback_reason = ""
        recommended_action = "none"
    elif airlock_violated:
        rollback_reason = f"airlock violation; failed stages: {', '.join(failed_stages)}"
        recommended_action = "halt_publish_and_quarantine"
    else:
        rollback_reason = f"convergence failed in stage(s): {', '.join(failed_stages)}"
        recommended_action = "rollback_to_previous_version"

    rollback_receipt = RollbackReceipt(
        required=rollback_required,
        reason=rollback_reason,
        failed_stages=failed_stages,
        recommended_action=recommended_action,
        target_version=str(rollback_target) if rollback_target is not None else None,
    )

    report = ConvergenceProofReport(
        schema_version=SCHEMA_VERSION,
        release_version=release_version,
        passed=passed,
        rollback_required=rollback_required,
        rollback_reason=rollback_reason,
        rollback_receipt=rollback_receipt,
        failed_stages=failed_stages,
        stage_receipts=stage_receipts,
        airlock_violated=airlock_violated,
    )
    sealed = seal_proof_bundle(report)
    report.proof_sha256 = sealed["proof_sha256"]
    return report


__all__ = [
    "EXIT_AIRLOCK_VIOLATION",
    "EXIT_FAIL",
    "EXIT_PASS",
    "REQUIRED_PLATFORMS",
    "SCHEMA_VERSION",
    "STAGE_ORDER",
    "ConvergenceProofReport",
    "RollbackReceipt",
    "StageReceipt",
    "canonical_json",
    "compute_proof_sha256",
    "seal_proof_bundle",
    "verify_3os_build_parity",
    "verify_autonomous_convergence",
    "verify_downstream_sync_convergence",
    "verify_host_self_upgrade",
    "verify_live_telemetry_non_regression",
    "verify_micro_release_trigger",
    "verify_proof_bundle",
    "verify_public_private_airlock",
]
