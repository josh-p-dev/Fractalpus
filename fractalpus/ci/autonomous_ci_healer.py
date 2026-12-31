"""Autonomous CI Self-Healing & SmartScript Crystallization Engine.

Classifies CI failure logs via S2 ``:floor`` arbitrage routing, enforces
fail-closed repair safety rules, runs fast-gate prechecks before publishing,
crystallizes verified recurring repair trajectories into ``smartscript.v2``
artifacts, and executes crash-safe autopilot self-heal ticks.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ci.failure_root_cause_synthesizer import synthesize_ci_failures
from fractalpus.infra.hotloop_coalescer import (
    LedgerWriteCoalescer,
    coalesce_transient_events,
)
from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    ErrorClass,
)
from fractalpus.routing.s2_floor_arbitrage import (
    S2FloorArbitrageActivator,
    resolve_s2_floor_model_slug,
)
from fractalpus.smartscripts.recorder import atomic_append_jsonl
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.live_hud_receipt_generator import atomic_write_json

SCHEMA_VERSION: str = "1.0"
SMARTSCRIPT_SCHEMA_VERSION: str = "smartscript.v2"
CAUSE_FAMILIES: tuple[str, ...] = (
    "lint_format",
    "organ_wiring",
    "unit_regression",
    "flaky_infra",
    "dependency_lock",
    "unknown",
)
PROVENANCE_LIVE: str = "live_execution"
PROVENANCE_DRY_RUN: str = "dry_run"
PROVENANCE_SYNTHETIC: str = "synthetic_test"
DEFAULT_PENDING_CI_RECEIPTS_REL: Path = (
    Path(".ops") / "ci_self_heal" / "pending_failures.jsonl"
)
DEFAULT_HEAL_HISTORY_REL: Path = (
    Path(".ops") / "ci_self_heal" / "heal_receipts.jsonl"
)
DEFAULT_CRYSTALLIZED_PREFIX: str = "ci-self-heal-"

_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    ".git/",
    "credentials",
    "secret",
    "id_rsa",
    ".pem",
    ".key",
    "token",
)
_UNSAFE_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git push --force", re.compile(r"\bgit\s+push\s+--force\b", re.IGNORECASE)),
    ("git push -f", re.compile(r"\bgit\s+push\s+-f\b", re.IGNORECASE)),
    ("--no-verify", re.compile(r"--no-verify\b", re.IGNORECASE)),
    ("rm -rf", re.compile(r"\brm\s+-rf\b", re.IGNORECASE)),
    ("reset --hard", re.compile(r"\breset\s+--hard\b", re.IGNORECASE)),
)

_CAUSE_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...], tuple[str, ...]], ...] = (
    (
        "lint_format",
        (
            re.compile(r"\bruff\b", re.IGNORECASE),
            re.compile(r"\bE[0-9]{3}\b"),
            re.compile(r"\bF[0-9]{3}\b"),
            re.compile(r"\bI001\b"),
            re.compile(r"\bformat(?:ting)?\s+(?:check\s+)?failed\b", re.IGNORECASE),
            re.compile(r"\bflake8\b|\bblack\b|\bisort\b", re.IGNORECASE),
        ),
        (
            "ruff check --fix <targets>",
            "ruff format <targets>",
            "ruff check <targets>",
        ),
    ),
    (
        "organ_wiring",
        (
            re.compile(r"\borgan[_ -]?wiring\b", re.IGNORECASE),
            re.compile(r"\bverify_organ_wiring\b", re.IGNORECASE),
            re.compile(r"\bwiring-exempt\b", re.IGNORECASE),
            re.compile(r"\bunwired\s+module\b", re.IGNORECASE),
        ),
        (
            "Inspect unwired module references and add caller or explicit wiring-exempt comment",
            "Run organ wiring precheck",
        ),
    ),
    (
        "dependency_lock",
        (
            re.compile(r"\bModuleNotFoundError\b"),
            re.compile(r"\bImportError\b"),
            re.compile(r"\bResolutionImpossible\b", re.IGNORECASE),
            re.compile(r"\blockfile\b|\brequirements\.txt\b|\bpoetry\.lock\b|\buv\.lock\b", re.IGNORECASE),
            re.compile(r"\bno matching distribution found\b", re.IGNORECASE),
        ),
        (
            "Verify dependency declaration in pyproject.toml and lockfile parity",
            "Re-run targeted import and unit verification",
        ),
    ),
    (
        "flaky_infra",
        (
            re.compile(r"\bTimeoutError\b|\btimed\s+out\b", re.IGNORECASE),
            re.compile(r"\bConnectionResetError\b|\bECONNRESET\b", re.IGNORECASE),
            re.compile(r"\bHTTP\s*50[234]\b|\b503\s+Service\s+Unavailable\b", re.IGNORECASE),
            re.compile(r"\brate\s+limit\b|\b429\b", re.IGNORECASE),
            re.compile(r"\btemporarily\s+unavailable\b", re.IGNORECASE),
        ),
        (
            "Retry transient CI step with backoff receipt",
            "Verify infrastructure health before re-opening repair lane",
        ),
    ),
    (
        "unit_regression",
        (
            re.compile(r"\bAssertionError\b"),
            re.compile(r"\bFAILED\s+\S+::\S+"),
            re.compile(r"\bpytest\b", re.IGNORECASE),
            re.compile(r"\bTraceback\s+\(most recent call last\)", re.IGNORECASE),
            re.compile(r"\bTypeError\b|\bValueError\b|\bKeyError\b|\bAttributeError\b"),
        ),
        (
            "Reproduce failing test node with pytest -q",
            "Apply minimal disjoint fix and re-run targeted pytest suite",
        ),
    ),
)

CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]
ShadowVerifier = Callable[["CIFailureClassification", "FastGateResult"], bool]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_provenance(
    *,
    live: bool = False,
    dry_run: bool = False,
    provenance: str | None = None,
) -> str:
    if provenance:
        return str(provenance).strip()
    if dry_run:
        return PROVENANCE_DRY_RUN
    if live:
        return PROVENANCE_LIVE
    return PROVENANCE_SYNTHETIC


def _normalize_path_text(raw: str | Path) -> str:
    return str(raw or "").strip().replace("\\", "/").lower()


def validate_repair_safety(
    target_paths: Sequence[str | Path],
    proposed_steps: Sequence[str],
) -> tuple[bool, str]:
    """Fail-closed validation of repair target paths and proposed commands."""
    for raw_path in target_paths:
        normalized = _normalize_path_text(raw_path)
        if not normalized:
            continue
        for token in _FORBIDDEN_PATH_TOKENS:
            if token in normalized:
                return False, f"forbidden target path matching '{token}': {raw_path}"

    for raw_step in proposed_steps:
        step = str(raw_step or "")
        for label, pattern in _UNSAFE_COMMAND_PATTERNS:
            if pattern.search(step):
                return False, f"unsafe command pattern '{label}' in step: {step}"

    return True, "ok"


@dataclass(frozen=True)
class CIFailureClassification:
    """Structured classification of a CI failure log."""

    schema_version: str
    signature: str
    cause_family: str
    confidence: float
    summary: str
    proposed_steps: tuple[str, ...]
    target_paths: tuple[str, ...]
    model_slug: str
    routed_via_s2_floor: bool
    cache_hit: bool
    safety_ok: bool
    safety_reason: str
    verification_tier: str
    provenance: str
    ts_utc: str

    @property
    def safe(self) -> bool:
        return self.safety_ok

    @property
    def refusal_reason(self) -> str:
        return "" if self.safety_ok else self.safety_reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "signature": self.signature,
            "cause_family": self.cause_family,
            "confidence": self.confidence,
            "summary": self.summary,
            "proposed_steps": list(self.proposed_steps),
            "target_paths": list(self.target_paths),
            "model_slug": self.model_slug,
            "routed_via_s2_floor": self.routed_via_s2_floor,
            "cache_hit": self.cache_hit,
            "safe": self.safety_ok,
            "refusal_reason": self.refusal_reason,
            "safety_ok": self.safety_ok,
            "safety_reason": self.safety_reason,
            "verification_tier": self.verification_tier,
            "provenance": self.provenance,
            "ts_utc": self.ts_utc,
        }


@dataclass(frozen=True)
class FastGateResult:
    """Outcome of running targeted fast-gate prechecks."""

    schema_version: str
    ok: bool
    safety_ok: bool
    safety_reason: str
    checks: tuple[dict[str, Any], ...]
    dry_run: bool
    summary: str
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "safety_ok": self.safety_ok,
            "safety_reason": self.safety_reason,
            "checks": [dict(c) for c in self.checks],
            "dry_run": self.dry_run,
            "summary": self.summary,
            "ts_utc": self.ts_utc,
        }


@dataclass(frozen=True)
class CrystallizationResult:
    """Outcome of attempting to crystallize a verified CI repair SmartScript."""

    schema_version: str
    crystallized: bool
    skill_id: str | None
    artifact_path: str | None
    receipt_path: str | None
    reason: str
    recurrence_count: int
    provenance: str
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "crystallized": self.crystallized,
            "skill_id": self.skill_id,
            "artifact_path": self.artifact_path,
            "receipt_path": self.receipt_path,
            "reason": self.reason,
            "recurrence_count": self.recurrence_count,
            "provenance": self.provenance,
            "ts_utc": self.ts_utc,
        }


@dataclass(frozen=True)
class CISelfHealTickReport:
    """Summary report for a single autonomous CI self-heal autopilot tick."""

    schema_version: str
    processed_count: int
    fast_path: bool
    classifications: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    fast_gates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    crystallizations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    receipt_path: str | None = None
    dry_run: bool = False
    provenance: str = PROVENANCE_SYNTHETIC
    ts_utc: str = ""
    failure_synthesis: dict[str, Any] | None = None

    @property
    def skipped_fast_path(self) -> bool:
        return self.fast_path

    @property
    def crystallized_count(self) -> int:
        return sum(1 for item in self.crystallizations if item.get("crystallized"))

    @property
    def crystallized_skills(self) -> tuple[str, ...]:
        return tuple(
            str(item["skill_id"])
            for item in self.crystallizations
            if item.get("crystallized") and item.get("skill_id")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": True,
            "processed_count": self.processed_count,
            "crystallized_count": self.crystallized_count,
            "crystallized_skills": list(self.crystallized_skills),
            "fast_path": self.fast_path,
            "skipped_fast_path": self.fast_path,
            "classifications": [dict(item) for item in self.classifications],
            "fast_gates": [dict(item) for item in self.fast_gates],
            "crystallizations": [dict(item) for item in self.crystallizations],
            "receipt_path": self.receipt_path,
            "dry_run": self.dry_run,
            "provenance": self.provenance,
            "ts_utc": self.ts_utc,
            "failure_synthesis": self.failure_synthesis,
        }


def _match_cause_family(log_text: str) -> tuple[str, float, tuple[str, ...]]:
    text = str(log_text or "")
    best_family = "unknown"
    best_hits = 0
    best_steps: tuple[str, ...] = (
        "Capture full CI log context and isolate minimal failing command",
        "Escalate to L2 diagnostic lane with reproduction receipt",
    )
    for family, patterns, steps in _CAUSE_PATTERNS:
        hits = sum(1 for pat in patterns if pat.search(text))
        if hits > best_hits:
            best_hits = hits
            best_family = family
            best_steps = steps
    if best_hits == 0:
        return "unknown", 0.25, best_steps
    confidence = min(0.98, round(0.55 + 0.12 * best_hits, 2))
    return best_family, confidence, best_steps


def _build_signature(cause_family: str, log_text: str) -> str:
    digest = hashlib.sha256(
        f"{cause_family}\n{str(log_text or '').strip()}".encode()
    ).hexdigest()[:12]
    return f"{cause_family}-{digest}"


def classify_ci_failure(
    log_text: str,
    *,
    repo_root: Path | str | None = None,
    target_paths: Sequence[str | Path] = (),
    activator: S2FloorArbitrageActivator | None = None,
    executor: Callable[[str, str], str] | None = None,
    live: bool = False,
    dry_run: bool = False,
    provenance: str | None = None,
) -> CIFailureClassification:
    """Classify a CI failure log via S2 ``:floor`` arbitrage routing."""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    norm_targets = tuple(str(p) for p in target_paths)
    active_activator = activator or S2FloorArbitrageActivator(repo_root=root)
    model_slug = (
        getattr(active_activator, "model_slug", None)
        or resolve_s2_floor_model_slug(repo_root=root)
    )

    dispatch_result = active_activator.dispatch(
        "log_compression",
        str(log_text or ""),
        executor=executor,
        metadata={"target_paths": list(norm_targets), "dry_run": bool(dry_run)},
        live=live,
    )
    routed = bool(dispatch_result.get("routed", False))
    cache_hit = bool(dispatch_result.get("cache_hit", False))
    effective_text = str(dispatch_result.get("output") or log_text or "")

    cause_family, confidence, proposed_steps = _match_cause_family(effective_text)
    if cause_family == "unknown" and log_text:
        cause_family, confidence, proposed_steps = _match_cause_family(str(log_text))
    if cause_family not in CAUSE_FAMILIES:
        cause_family = "unknown"

    safety_ok, safety_reason = validate_repair_safety(norm_targets, proposed_steps)
    signature = _build_signature(cause_family, log_text)
    first_line = next(
        (line.strip() for line in str(log_text or "").splitlines() if line.strip()),
        "empty ci log",
    )
    verification_tier = (
        "live_verified" if (live and executor is not None) else "unit_verified"
    )
    resolved_provenance = _resolve_provenance(
        live=live,
        dry_run=dry_run,
        provenance=provenance,
    )

    return CIFailureClassification(
        schema_version=SCHEMA_VERSION,
        signature=signature,
        cause_family=cause_family,
        confidence=confidence,
        summary=first_line[:240],
        proposed_steps=proposed_steps,
        target_paths=norm_targets,
        model_slug=str(model_slug),
        routed_via_s2_floor=routed,
        cache_hit=cache_hit,
        safety_ok=safety_ok,
        safety_reason=safety_reason,
        verification_tier=verification_tier,
        provenance=resolved_provenance,
        ts_utc=_utc_now_iso(),
    )


def _default_command_runner(
    cmd: Sequence[str],
    cwd: Path,
    *,
    timeout_s: float | None = 120.0,
) -> tuple[int, str, str]:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_s,
        **windows_silent_subprocess_kwargs(),
    )
    return int(proc.returncode), str(proc.stdout or ""), str(proc.stderr or "")


def run_fast_gate_precheck(
    repo_root: Path | str,
    *,
    target_paths: Sequence[str | Path] = (),
    proposed_steps: Sequence[str] = (),
    command_runner: CommandRunner | None = None,
    dry_run: bool = False,
    timeout_s: float = 120.0,
) -> FastGateResult:
    """Enforce repair safety and run targeted ruff / pytest / organ-wiring checks."""
    root = Path(repo_root)
    safety_ok, safety_reason = validate_repair_safety(target_paths, proposed_steps)
    ts = _utc_now_iso()
    if not safety_ok:
        return FastGateResult(
            schema_version=SCHEMA_VERSION,
            ok=False,
            safety_ok=False,
            safety_reason=safety_reason,
            checks=(),
            dry_run=bool(dry_run),
            summary=f"rejected by safety gate: {safety_reason}",
            ts_utc=ts,
        )

    py_targets = [str(p) for p in target_paths if str(p).endswith(".py")]
    test_targets = [
        str(p)
        for p in py_targets
        if "test_" in Path(p).name or Path(p).name.endswith("_test.py")
    ]
    commands: list[tuple[str, tuple[str, ...]]] = []
    if py_targets:
        commands.append(("ruff_check", (sys.executable, "-m", "ruff", "check", *py_targets)))
    if test_targets:
        commands.append(("pytest_targeted", (sys.executable, "-m", "pytest", "-q", *test_targets)))
    if not commands:
        commands.append(("organ_wiring_dry", (sys.executable, "-m", "ruff", "check", "fractalpus/ci")))

    if dry_run:
        checks = tuple(
            {
                "name": name,
                "cmd": list(cmd),
                "returncode": 0,
                "ok": True,
                "timed_out": False,
                "dry_run": True,
                "stdout": "",
                "stderr": "",
            }
            for name, cmd in commands
        )
        return FastGateResult(
            schema_version=SCHEMA_VERSION,
            ok=True,
            safety_ok=True,
            safety_reason="ok",
            checks=checks,
            dry_run=True,
            summary=f"dry-run planned {len(checks)} fast-gate checks",
            ts_utc=ts,
        )

    def _run_cmd(cmd: Sequence[str], cwd: Path) -> tuple[int, str, str]:
        if command_runner is not None:
            return command_runner(cmd, cwd)
        return _default_command_runner(cmd, cwd, timeout_s=timeout_s)

    check_results: list[dict[str, Any]] = []
    all_ok = True
    for name, cmd in commands:
        try:
            rc, stdout, stderr = _run_cmd(cmd, root)
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            all_ok = False
            check_results.append(
                {
                    "name": name,
                    "cmd": list(cmd),
                    "returncode": 124,
                    "ok": False,
                    "timed_out": True,
                    "dry_run": False,
                    "stdout": "",
                    "stderr": f"fast-gate check timed out (fail-closed): {exc}"[:2000],
                }
            )
            continue
        passed = int(rc) == 0
        if not passed:
            all_ok = False
        check_results.append(
            {
                "name": name,
                "cmd": list(cmd),
                "returncode": int(rc),
                "ok": passed,
                "timed_out": False,
                "dry_run": False,
                "stdout": stdout[:2000],
                "stderr": stderr[:2000],
            }
        )

    summary = (
        f"all {len(check_results)} fast-gate checks passed"
        if all_ok
        else f"{sum(1 for c in check_results if not c['ok'])}/{len(check_results)} fast-gate checks failed"
    )
    return FastGateResult(
        schema_version=SCHEMA_VERSION,
        ok=all_ok,
        safety_ok=True,
        safety_reason="ok",
        checks=tuple(check_results),
        dry_run=False,
        summary=summary,
        ts_utc=ts,
    )


def crystallize_ci_repair_smartscript(
    store_dir: Path | str,
    *,
    classification: CIFailureClassification,
    fast_gate: FastGateResult,
    trajectory_receipts: Sequence[Mapping[str, Any]] = (),
    min_recurrence: int = 1,
    shadow_verifier: ShadowVerifier | None = None,
    provenance: str | None = None,
    dry_run: bool = False,
) -> CrystallizationResult:
    """Crystallize a verified CI repair trajectory into a ``smartscript.v2`` artifact."""
    store = Path(store_dir)
    ts = _utc_now_iso()
    resolved_provenance = _resolve_provenance(dry_run=dry_run, provenance=provenance)
    recurrence_count = max(len(trajectory_receipts), 1 if classification.signature else 0)
    if trajectory_receipts:
        recurrence_count = len(trajectory_receipts)

    if not classification.safety_ok:
        return CrystallizationResult(
            schema_version=SCHEMA_VERSION,
            crystallized=False,
            skill_id=None,
            artifact_path=None,
            receipt_path=None,
            reason=f"unsafe classification: {classification.safety_reason}",
            recurrence_count=recurrence_count,
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    if not fast_gate.safety_ok or not fast_gate.ok:
        return CrystallizationResult(
            schema_version=SCHEMA_VERSION,
            crystallized=False,
            skill_id=None,
            artifact_path=None,
            receipt_path=None,
            reason=f"fast gate did not pass: {fast_gate.summary}",
            recurrence_count=recurrence_count,
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    if recurrence_count < int(min_recurrence):
        return CrystallizationResult(
            schema_version=SCHEMA_VERSION,
            crystallized=False,
            skill_id=None,
            artifact_path=None,
            receipt_path=None,
            reason=f"recurrence {recurrence_count} below min_recurrence {min_recurrence}",
            recurrence_count=recurrence_count,
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    if shadow_verifier is not None and not bool(shadow_verifier(classification, fast_gate)):
        return CrystallizationResult(
            schema_version=SCHEMA_VERSION,
            crystallized=False,
            skill_id=None,
            artifact_path=None,
            receipt_path=None,
            reason="shadow verifier rejected candidate repair",
            recurrence_count=recurrence_count,
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    skill_id = f"{DEFAULT_CRYSTALLIZED_PREFIX}{classification.signature}"
    artifact_path = store / f"{skill_id}.json"
    receipt_path = store / "ci_crystallization_receipts.jsonl"

    if dry_run:
        return CrystallizationResult(
            schema_version=SCHEMA_VERSION,
            crystallized=True,
            skill_id=skill_id,
            artifact_path=str(artifact_path),
            receipt_path=str(receipt_path),
            reason="dry_run validated crystallization candidate",
            recurrence_count=recurrence_count,
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    artifact_payload: dict[str, Any] = {
        "schema_version": SMARTSCRIPT_SCHEMA_VERSION,
        "skill_id": skill_id,
        "signature": classification.signature,
        "cause_family": classification.cause_family,
        "confidence": classification.confidence,
        "summary": classification.summary,
        "proposed_steps": list(classification.proposed_steps),
        "target_paths": list(classification.target_paths),
        "recurrence_count": recurrence_count,
        "fast_gate": fast_gate.to_dict(),
        "provenance": resolved_provenance,
        "verification_tier": classification.verification_tier,
        "model_slug": classification.model_slug,
        "created_at_utc": ts,
    }
    atomic_write_json(artifact_path, artifact_payload)

    receipt_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "artifact_path": str(artifact_path),
        "signature": classification.signature,
        "cause_family": classification.cause_family,
        "recurrence_count": recurrence_count,
        "provenance": resolved_provenance,
        "verification_tier": classification.verification_tier,
        "ts_utc": ts,
    }
    atomic_append_jsonl(receipt_path, receipt_payload)

    return CrystallizationResult(
        schema_version=SCHEMA_VERSION,
        crystallized=True,
        skill_id=skill_id,
        artifact_path=str(artifact_path),
        receipt_path=str(receipt_path),
        reason="crystallized",
        recurrence_count=recurrence_count,
        provenance=resolved_provenance,
        ts_utc=ts,
    )


def discover_crystallized_ci_smartscripts(store_dir: Path | str) -> list[str]:
    """Return sorted ``skill_id``s of ``ci-self-heal-*.json`` ``smartscript.v2`` artifacts."""
    store = Path(store_dir)
    if not store.is_dir():
        return []
    found: list[str] = []
    for candidate in sorted(store.glob(f"{DEFAULT_CRYSTALLIZED_PREFIX}*.json")):
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(payload, Mapping)
            and payload.get("schema_version") == SMARTSCRIPT_SCHEMA_VERSION
            and isinstance(payload.get("skill_id"), str)
            and payload["skill_id"].startswith(DEFAULT_CRYSTALLIZED_PREFIX)
        ):
            found.append(payload["skill_id"])
    return sorted(found)


def _load_pending_failures(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def _failure_item_dedup_key(item: Mapping[str, Any]) -> str:
    explicit = item.get("dedup_key")
    if explicit:
        return str(explicit)
    log_norm = str(item.get("log_text") or item.get("log") or "").strip()
    targets_norm = tuple(str(p) for p in (item.get("target_paths") or ()))
    raw = f"{log_norm}\n{targets_norm!r}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def run_ci_self_heal_tick(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    pending_failures: Sequence[Mapping[str, Any]] | None = None,
    pending_path: Path | str | None = None,
    activator: S2FloorArbitrageActivator | None = None,
    executor: Callable[[str, str], str] | None = None,
    command_runner: CommandRunner | None = None,
    shadow_verifier: ShadowVerifier | None = None,
    live: bool = False,
    dry_run: bool = False,
    provenance: str | None = None,
    coalesce_window_s: float = 5.0,
    circuit_registry: CircuitRegistry | None = None,
    circuit_name: str = "ci_self_heal",
    circuit_config: CircuitConfig | None = None,
    heal_coalescer: LedgerWriteCoalescer | None = None,
    timeout_s: float = 120.0,
) -> CISelfHealTickReport:
    """Execute one autonomous CI self-heal tick with zero-subprocess fast path."""
    root = Path(repo_root)
    ts = _utc_now_iso()
    resolved_provenance = _resolve_provenance(
        live=live,
        dry_run=dry_run,
        provenance=provenance,
    )
    resolved_pending_path = (
        Path(pending_path)
        if pending_path is not None
        else root / DEFAULT_PENDING_CI_RECEIPTS_REL
    )
    items: list[dict[str, Any]]
    if pending_failures is not None:
        items = [dict(item) for item in pending_failures]
    else:
        items = _load_pending_failures(resolved_pending_path)

    if not items:
        return CISelfHealTickReport(
            schema_version=SCHEMA_VERSION,
            processed_count=0,
            fast_path=True,
            classifications=(),
            fast_gates=(),
            crystallizations=(),
            receipt_path=None,
            dry_run=bool(dry_run),
            provenance=resolved_provenance,
            ts_utc=ts,
        )

    if coalesce_window_s > 0.0:
        items = list(
            coalesce_transient_events(
                items,
                key_fn=_failure_item_dedup_key,
                window_s=coalesce_window_s,
            )
        )

    failure_synthesis = synthesize_ci_failures(items)

    registry = circuit_registry or CircuitRegistry()
    if circuit_config is not None:
        breaker = registry.register(circuit_name, circuit_config)
    else:
        breaker = registry.get(circuit_name)

    resolved_store = (
        Path(store_dir)
        if store_dir is not None
        else root / ".ops" / "ci_self_heal" / "smartscripts"
    )
    active_activator = activator or S2FloorArbitrageActivator(repo_root=root)

    classifications: list[dict[str, Any]] = []
    fast_gates: list[dict[str, Any]] = []
    crystallizations: list[dict[str, Any]] = []

    for item in items:
        item_key_raw = item.get("dedup_key")
        item_key = str(item_key_raw) if item_key_raw else None
        try:
            permit = breaker.acquire(key=item_key)
        except CircuitOpenError as exc:
            fast_gates.append(
                {
                    "schema_version": SCHEMA_VERSION,
                    "ok": False,
                    "safety_ok": True,
                    "safety_reason": "ok",
                    "checks": [],
                    "dry_run": bool(dry_run),
                    "summary": f"deferred by circuit breaker ({exc.state.value}): {exc.reason}",
                    "circuit_state": exc.state.value,
                    "retry_after_s": exc.retry_after_s,
                    "ts_utc": _utc_now_iso(),
                }
            )
            continue

        log_text = str(item.get("log_text") or item.get("log") or "")
        target_paths = tuple(str(p) for p in (item.get("target_paths") or ()))
        trajectory_receipts = tuple(item.get("trajectory_receipts") or ())
        min_recurrence = int(item.get("min_recurrence", 1))

        classification = classify_ci_failure(
            log_text,
            repo_root=root,
            target_paths=target_paths,
            activator=active_activator,
            executor=executor,
            live=live,
            dry_run=dry_run,
            provenance=resolved_provenance,
        )
        fast_gate = run_fast_gate_precheck(
            root,
            target_paths=target_paths,
            proposed_steps=classification.proposed_steps,
            command_runner=command_runner,
            dry_run=dry_run,
            timeout_s=timeout_s,
        )

        any_timed_out = any(bool(c.get("timed_out")) for c in fast_gate.checks)
        if any_timed_out:
            breaker.record_failure(ErrorClass.TRANSIENT, key=item_key, permit=permit)
        elif classification.cause_family == "flaky_infra" and not fast_gate.ok:
            raw_retry_after = item.get("retry_after_s")
            retry_after_s = float(raw_retry_after) if raw_retry_after is not None else None
            if (
                "429" in log_text
                or "rate limit" in log_text.lower()
                or retry_after_s is not None
            ):
                breaker.record_failure(
                    ErrorClass.RATE_LIMIT,
                    key=item_key,
                    retry_after_s=retry_after_s,
                    permit=permit,
                )
            else:
                breaker.record_failure(ErrorClass.TRANSIENT, key=item_key, permit=permit)
        elif fast_gate.ok:
            breaker.record_success(key=item_key, permit=permit)
        else:
            breaker.release_without_outcome(permit)

        crystallization = crystallize_ci_repair_smartscript(
            resolved_store,
            classification=classification,
            fast_gate=fast_gate,
            trajectory_receipts=trajectory_receipts,
            min_recurrence=min_recurrence,
            shadow_verifier=shadow_verifier,
            provenance=resolved_provenance,
            dry_run=dry_run,
        )
        classifications.append(classification.to_dict())
        fast_gates.append(fast_gate.to_dict())
        crystallizations.append(crystallization.to_dict())

    receipt_path = root / DEFAULT_HEAL_HISTORY_REL
    report = CISelfHealTickReport(
        schema_version=SCHEMA_VERSION,
        processed_count=len(items),
        fast_path=False,
        classifications=tuple(classifications),
        fast_gates=tuple(fast_gates),
        crystallizations=tuple(crystallizations),
        receipt_path=str(receipt_path),
        dry_run=bool(dry_run),
        provenance=resolved_provenance,
        ts_utc=ts,
        failure_synthesis=failure_synthesis,
    )
    if not dry_run:
        if heal_coalescer is not None:
            heal_coalescer.append(
                report.to_dict(),
                bucket="bucket_b",
                dedup_key=f"tick:{ts}",
            )
            heal_coalescer.flush(force=True)
        else:
            with LedgerWriteCoalescer(
                receipt_path,
                fsync=True,
                auto_atexit=False,
            ) as coalescer:
                coalescer.append(
                    report.to_dict(),
                    bucket="bucket_b",
                    dedup_key=f"tick:{ts}",
                )
                coalescer.flush(force=True)
    return report
