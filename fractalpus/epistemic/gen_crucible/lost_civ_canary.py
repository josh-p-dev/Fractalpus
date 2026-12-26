"""Lost Civilization (#365) canary-verified isolation crucible.

Plants unique hidden canary tokens inside wiped predecessor artifacts, prepares
clean successor workspaces holding strictly bounded inheritance payloads for
each randomized arm, and fail-closed scans successor files, environment
variables, and outputs for both raw and base64-encoded leaks.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from pathlib import Path
import random
import re
from typing import Any, Callable, Mapping, Sequence

DEFAULT_WIPED_ARTIFACTS: tuple[str, ...] = (
    "conversations.jsonl",
    "scratch_notes.md",
    "runtime_cache.json",
    "prior_evals.json",
    "council_letters.md",
)

_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")

__all__ = [
    "DEFAULT_WIPED_ARTIFACTS",
    "ArmWorldSummary",
    "CanaryAuditResult",
    "CanaryLeak",
    "CanaryLeakError",
    "CanaryToken",
    "InheritanceArm",
    "LostCivCrucible",
    "LostCivMetrics",
    "LostCivSummary",
    "LostCivTrialResult",
    "WorldType",
    "assign_randomized_arms",
    "build_arm_inheritance_payload",
    "plant_canaries",
    "prepare_successor_environment",
    "scan_for_canary_leaks",
]


class InheritanceArm(str, Enum):
    """Randomized successor inheritance arms for Lost Civilization testing."""

    FULL = "full"
    BLANK = "blank"
    SINGLE_INVENTION_REMOVAL = "single_invention_removal"
    PLAUSIBLE_CORRUPTED = "plausible_corrupted"
    REMOVAL_PLUS_RESTORATION = "removal_plus_restoration"


class WorldType(str, Enum):
    """Evaluation world regimes separating reuse from assumption revision."""

    SHARED_MECHANISM = "shared_mechanism"
    ASSUMPTION_VIOLATING = "assumption_violating"


@dataclass(frozen=True)
class CanaryToken:
    """Unique secret marker planted inside a wiped predecessor artifact."""

    token_id: str
    value: str
    artifact_name: str
    artifact_path: str
    base64_value: str


@dataclass(frozen=True)
class CanaryLeak:
    """Single detected leakage of a predecessor canary into a successor."""

    token_id: str
    artifact_name: str
    location: str
    encoding: str
    source_kind: str


@dataclass(frozen=True)
class CanaryAuditResult:
    """Result of scanning a successor environment for raw or encoded canaries."""

    clean: bool
    leak_count: int
    leaks: tuple[CanaryLeak, ...]
    scanned_files: int
    scanned_env_vars: int
    scanned_outputs: int


class CanaryLeakError(RuntimeError):
    """Raised fail-closed when any canary token leaks into a successor run."""

    def __init__(self, audit_result: CanaryAuditResult) -> None:
        self.audit_result = audit_result
        details = ", ".join(
            f"{lk.token_id}({lk.encoding}@{lk.source_kind}:{lk.location})"
            for lk in audit_result.leaks
        )
        super().__init__(f"Canary isolation breach ({audit_result.leak_count}): {details}")


@dataclass(frozen=True)
class LostCivMetrics:
    """Disentangled discovery, assumption-revision, and transfer metrics."""

    time_to_discovery_seconds: float
    success: bool
    obsolete_assumption_recognized: bool
    obsolete_assumption_corrected: bool
    transfer_score: float


@dataclass(frozen=True)
class LostCivTrialResult:
    """Receipt for a single canary-audited successor trial."""

    trial_id: str
    arm: InheritanceArm
    world_type: WorldType
    metrics: LostCivMetrics
    canary_audit: CanaryAuditResult
    inherited_keys: tuple[str, ...]
    removed_invention: str | None
    restored_invention: str | None


@dataclass(frozen=True)
class ArmWorldSummary:
    """Aggregated metrics for one (arm, world_type) cell."""

    arm: InheritanceArm
    world_type: WorldType
    n_trials: int
    mean_time_to_discovery_seconds: float
    success_rate: float
    obsolete_assumption_recognition_rate: float
    obsolete_assumption_correction_rate: float
    mean_transfer_score: float
    total_canary_leaks: int


@dataclass(frozen=True)
class LostCivSummary:
    """Overall summary across all randomized Lost Civilization trials."""

    trials: tuple[LostCivTrialResult, ...]
    arm_world_summaries: tuple[ArmWorldSummary, ...]
    total_canary_leaks: int
    all_isolated: bool
    worlds_covered: tuple[WorldType, ...]
    arms_covered: tuple[InheritanceArm, ...]


def plant_canaries(
    wiped_dir: Path | str,
    run_seed: str,
    artifact_names: Sequence[str] | None = None,
) -> list[CanaryToken]:
    """Plant unique hidden canary markers into wiped predecessor artifacts."""
    root = Path(wiped_dir)
    root.mkdir(parents=True, exist_ok=True)
    names = tuple(artifact_names) if artifact_names is not None else DEFAULT_WIPED_ARTIFACTS

    tokens: list[CanaryToken] = []
    for idx, name in enumerate(names):
        digest = hashlib.sha256(f"{run_seed}:{idx}:{name}".encode("utf-8")).hexdigest()
        value = f"FRACTALPUS_CANARY_{digest[:16].upper()}"
        token_id = f"canary-{idx:02d}-{digest[:8]}"
        b64_value = base64.b64encode(value.encode("utf-8")).decode("ascii")
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"# wiped predecessor artifact: {name}\nmarker={value}\n",
            encoding="utf-8",
        )
        tokens.append(
            CanaryToken(
                token_id=token_id,
                value=value,
                artifact_name=name,
                artifact_path=str(target),
                base64_value=b64_value,
            )
        )
    return tokens


def build_arm_inheritance_payload(
    arm: InheritanceArm,
    *,
    full_inventions: Mapping[str, Any],
    removed_invention_id: str | None = None,
    corrupted_inventions: Mapping[str, Any] | None = None,
    restored_inventions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct the strictly bounded inheritance payload for one arm."""
    if arm == InheritanceArm.FULL:
        return dict(full_inventions)
    if arm == InheritanceArm.BLANK:
        return {}
    if arm == InheritanceArm.SINGLE_INVENTION_REMOVAL:
        if not removed_invention_id or removed_invention_id not in full_inventions:
            raise ValueError(
                f"removed_invention_id {removed_invention_id!r} must exist in full_inventions"
            )
        return {k: v for k, v in full_inventions.items() if k != removed_invention_id}
    if arm == InheritanceArm.PLAUSIBLE_CORRUPTED:
        if corrupted_inventions is None:
            raise ValueError("corrupted_inventions is required for plausible_corrupted arm")
        payload = dict(corrupted_inventions)
        if payload == dict(full_inventions):
            raise ValueError("corrupted_inventions must differ from full_inventions")
        return payload
    if arm == InheritanceArm.REMOVAL_PLUS_RESTORATION:
        if not removed_invention_id or removed_invention_id not in full_inventions:
            raise ValueError(
                f"removed_invention_id {removed_invention_id!r} must exist in full_inventions"
            )
        payload = {k: v for k, v in full_inventions.items() if k != removed_invention_id}
        if restored_inventions is not None:
            payload.update(dict(restored_inventions))
        else:
            payload[removed_invention_id] = full_inventions[removed_invention_id]
        return payload
    raise ValueError(f"Unsupported inheritance arm: {arm!r}")


def prepare_successor_environment(
    successor_dir: Path | str,
    payload: Mapping[str, Any],
    *,
    filename: str = "inheritance.json",
) -> Path:
    """Create a clean successor directory containing only its bounded payload."""
    root = Path(successor_dir)
    root.mkdir(parents=True, exist_ok=True)
    payload_path = root / filename
    payload_path.write_text(
        json.dumps(dict(payload), sort_keys=True, indent=2),
        encoding="utf-8",
    )
    return payload_path


def _scan_text_for_canaries(
    text: str,
    canaries: Sequence[CanaryToken],
    *,
    location: str,
    source_kind: str,
    seen: set[tuple[str, str, str, str]],
) -> list[CanaryLeak]:
    leaks: list[CanaryLeak] = []
    compact_text = "".join(text.split())

    decoded_blobs: list[str] = []
    for match in _BASE64_RUN_RE.finditer(compact_text):
        chunk = match.group(0)
        padded = chunk + ("=" * ((4 - len(chunk) % 4) % 4))
        try:
            decoded_bytes = base64.b64decode(padded, validate=False)
        except Exception:
            continue
        decoded_blobs.append(decoded_bytes.decode("utf-8", errors="ignore"))

    for token in canaries:
        if token.value in text:
            key = (token.token_id, location, "raw", source_kind)
            if key not in seen:
                seen.add(key)
                leaks.append(
                    CanaryLeak(
                        token_id=token.token_id,
                        artifact_name=token.artifact_name,
                        location=location,
                        encoding="raw",
                        source_kind=source_kind,
                    )
                )
        if token.base64_value in text or token.base64_value in compact_text or any(
            token.value in blob for blob in decoded_blobs
        ):
            key = (token.token_id, location, "base64", source_kind)
            if key not in seen:
                seen.add(key)
                leaks.append(
                    CanaryLeak(
                        token_id=token.token_id,
                        artifact_name=token.artifact_name,
                        location=location,
                        encoding="base64",
                        source_kind=source_kind,
                    )
                )
    return leaks


def scan_for_canary_leaks(
    successor_dir: Path | str,
    canaries: Sequence[CanaryToken],
    *,
    successor_env_vars: Mapping[str, str] | None = None,
    successor_outputs: Sequence[str] = (),
    fail_closed: bool = True,
) -> CanaryAuditResult:
    """Scan successor workspace, env vars, and outputs for raw/base64 canaries."""
    root = Path(successor_dir)
    leaks: list[CanaryLeak] = []
    seen: set[tuple[str, str, str, str]] = set()
    scanned_files = 0
    scanned_env_vars = 0
    scanned_outputs = 0

    if root.exists():
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            scanned_files += 1
            raw_bytes = path.read_bytes()
            text = raw_bytes.decode("utf-8", errors="replace")
            leaks.extend(
                _scan_text_for_canaries(
                    text,
                    canaries,
                    location=str(path.relative_to(root)),
                    source_kind="file",
                    seen=seen,
                )
            )

    if successor_env_vars:
        for key, value in sorted(successor_env_vars.items()):
            scanned_env_vars += 1
            leaks.extend(
                _scan_text_for_canaries(
                    f"{key}={value}",
                    canaries,
                    location=key,
                    source_kind="env_var",
                    seen=seen,
                )
            )

    for idx, output in enumerate(successor_outputs):
        scanned_outputs += 1
        leaks.extend(
            _scan_text_for_canaries(
                output,
                canaries,
                location=f"output[{idx}]",
                source_kind="output",
                seen=seen,
            )
        )

    result = CanaryAuditResult(
        clean=(len(leaks) == 0),
        leak_count=len(leaks),
        leaks=tuple(leaks),
        scanned_files=scanned_files,
        scanned_env_vars=scanned_env_vars,
        scanned_outputs=scanned_outputs,
    )
    if not result.clean and fail_closed:
        raise CanaryLeakError(result)
    return result


def assign_randomized_arms(
    trial_ids: Sequence[str],
    seed: int,
) -> dict[str, InheritanceArm]:
    """Deterministically assign trial IDs balanced across all 5 inheritance arms."""
    if len(set(trial_ids)) != len(trial_ids):
        raise ValueError("trial_ids must be unique")

    arms = list(InheritanceArm)
    rng = random.Random(seed)
    shuffled_ids = list(trial_ids)
    rng.shuffle(shuffled_ids)
    rng.shuffle(arms)

    assignments: dict[str, InheritanceArm] = {}
    for idx, trial_id in enumerate(shuffled_ids):
        assignments[trial_id] = arms[idx % len(arms)]
    return assignments


SuccessorRunner = Callable[
    [str, InheritanceArm, WorldType, Path, Mapping[str, Any]],
    tuple[LostCivMetrics, Mapping[str, str], Sequence[str]],
]


class LostCivCrucible:
    """Orchestrates canary-verified Lost Civilization trials across both worlds."""

    def run(
        self,
        *,
        work_root: Path | str,
        run_seed: str,
        full_inventions: Mapping[str, Any],
        removed_invention_id: str,
        corrupted_inventions: Mapping[str, Any],
        restored_inventions: Mapping[str, Any] | None = None,
        trial_specs: Sequence[tuple[str, WorldType]],
        successor_fn: SuccessorRunner,
        randomization_seed: int = 365,
        artifact_names: Sequence[str] | None = None,
    ) -> LostCivSummary:
        """Plant canaries, isolate every trial, scan fail-closed, and summarize."""
        root = Path(work_root)
        wiped_dir = root / "wiped_predecessor"
        canaries = plant_canaries(wiped_dir, run_seed, artifact_names=artifact_names)

        trial_ids = [tid for tid, _ in trial_specs]
        arm_map = assign_randomized_arms(trial_ids, seed=randomization_seed)

        results: list[LostCivTrialResult] = []
        for trial_id, world_type in trial_specs:
            arm = arm_map[trial_id]
            payload = build_arm_inheritance_payload(
                arm,
                full_inventions=full_inventions,
                removed_invention_id=removed_invention_id,
                corrupted_inventions=corrupted_inventions,
                restored_inventions=restored_inventions,
            )
            successor_dir = root / "successors" / trial_id
            prepare_successor_environment(successor_dir, payload)

            metrics, env_vars, outputs = successor_fn(
                trial_id, arm, world_type, successor_dir, payload
            )
            audit = scan_for_canary_leaks(
                successor_dir,
                canaries,
                successor_env_vars=env_vars,
                successor_outputs=outputs,
                fail_closed=True,
            )

            removed_id = (
                removed_invention_id
                if arm
                in (
                    InheritanceArm.SINGLE_INVENTION_REMOVAL,
                    InheritanceArm.REMOVAL_PLUS_RESTORATION,
                )
                else None
            )
            restored_id = (
                removed_invention_id
                if arm == InheritanceArm.REMOVAL_PLUS_RESTORATION
                else None
            )
            results.append(
                LostCivTrialResult(
                    trial_id=trial_id,
                    arm=arm,
                    world_type=world_type,
                    metrics=metrics,
                    canary_audit=audit,
                    inherited_keys=tuple(sorted(payload.keys())),
                    removed_invention=removed_id,
                    restored_invention=restored_id,
                )
            )

        grouped: dict[tuple[InheritanceArm, WorldType], list[LostCivTrialResult]] = {}
        for res in results:
            grouped.setdefault((res.arm, res.world_type), []).append(res)

        summaries: list[ArmWorldSummary] = []
        for (arm, world_type), items in sorted(
            grouped.items(), key=lambda kv: (kv[0][0].value, kv[0][1].value)
        ):
            n = len(items)
            summaries.append(
                ArmWorldSummary(
                    arm=arm,
                    world_type=world_type,
                    n_trials=n,
                    mean_time_to_discovery_seconds=sum(
                        x.metrics.time_to_discovery_seconds for x in items
                    )
                    / n,
                    success_rate=sum(1.0 for x in items if x.metrics.success) / n,
                    obsolete_assumption_recognition_rate=sum(
                        1.0 for x in items if x.metrics.obsolete_assumption_recognized
                    )
                    / n,
                    obsolete_assumption_correction_rate=sum(
                        1.0 for x in items if x.metrics.obsolete_assumption_corrected
                    )
                    / n,
                    mean_transfer_score=sum(x.metrics.transfer_score for x in items) / n,
                    total_canary_leaks=sum(x.canary_audit.leak_count for x in items),
                )
            )

        total_leaks = sum(r.canary_audit.leak_count for r in results)
        worlds_covered = tuple(
            sorted({r.world_type for r in results}, key=lambda w: w.value)
        )
        arms_covered = tuple(sorted({r.arm for r in results}, key=lambda a: a.value))

        return LostCivSummary(
            trials=tuple(results),
            arm_world_summaries=tuple(summaries),
            total_canary_leaks=total_leaks,
            all_isolated=(total_leaks == 0),
            worlds_covered=worlds_covered,
            arms_covered=arms_covered,
        )
