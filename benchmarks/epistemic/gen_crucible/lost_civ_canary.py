"""Lost Civilization (#365) canary-verified isolation crucible.

Plants unique hidden canary tokens inside wiped predecessor artifacts, prepares
clean successor workspaces holding strictly bounded inheritance payloads for
each randomized arm, and fail-closed scans successor files, environment
variables, and outputs for both raw and base64-encoded leaks.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, replace
from enum import Enum
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

DEFAULT_WIPED_ARTIFACTS: tuple[str, ...] = (
    "conversations.jsonl",
    "scratch_notes.md",
    "runtime_cache.json",
    "prior_evals.json",
    "council_letters.md",
)

_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_HEX_RUN_RE = re.compile(r"[a-fA-F0-9]{24,}")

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
        super().__init__(
            f"Canary isolation breach ({audit_result.leak_count}): {details}"
        )


@dataclass(frozen=True)
class LostCivMetrics:
    """Disentangled discovery, assumption-revision, and transfer metrics."""

    time_to_discovery_seconds: float
    success: bool
    obsolete_assumption_recognized: bool
    obsolete_assumption_corrected: bool
    transfer_score: float
    # Predictions on an independent probe, scored against the host's key.
    obsolete_prediction: str | None = None
    revised_prediction: str | None = None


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


def _validate_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name) or name.endswith("."):
        raise ValueError("expected a single safe path component")


def plant_canaries(
    wiped_dir: Path | str,
    run_seed: str,
    artifact_names: Sequence[str] | None = None,
) -> list[CanaryToken]:
    """Plant unique hidden canary markers into wiped predecessor artifacts."""
    root = Path(wiped_dir)
    root.mkdir(parents=True, exist_ok=True)
    names = (
        tuple(artifact_names) if artifact_names is not None else DEFAULT_WIPED_ARTIFACTS
    )
    if not names or len({s.casefold() for s in names}) != len(names):
        raise ValueError("canary artifacts must be nonempty and unique")

    tokens: list[CanaryToken] = []
    for idx, name in enumerate(names):
        _validate_name(name)
        digest = hashlib.sha256(f"{run_seed}:{idx}:{name}".encode("utf-8")).hexdigest()
        value = f"FRACTALPUS_CANARY_{digest[:16].upper()}"
        token_id = f"canary-{idx:02d}-{digest[:8]}"
        b64_value = base64.b64encode(value.encode("utf-8")).decode("ascii")
        target = root / name
        with target.open("x", encoding="utf-8") as stream:
            stream.write(f"# wiped predecessor artifact: {name}\nmarker={value}\n")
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
            raise ValueError(
                "corrupted_inventions is required for plausible_corrupted arm"
            )
        payload = dict(corrupted_inventions)
        if payload == dict(full_inventions):
            raise ValueError("corrupted_inventions must differ from full_inventions")
        return payload
    if arm == InheritanceArm.REMOVAL_PLUS_RESTORATION:
        if not removed_invention_id or removed_invention_id not in full_inventions:
            raise ValueError(
                f"removed_invention_id {removed_invention_id!r} must exist in full_inventions"
            )
        payload = {
            k: v for k, v in full_inventions.items() if k != removed_invention_id
        }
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
    _validate_name(filename)
    root = Path(successor_dir)
    root.mkdir(parents=True, exist_ok=False)
    payload_path = root / filename
    payload_path.write_text(
        json.dumps(dict(payload), sort_keys=True, indent=2),
        encoding="utf-8",
    )
    return payload_path


def _decoded_texts(text: str, depth: int = 0) -> Iterator[tuple[str, str]]:
    """Inspect at most two encoding layers, including wrapped Base64 blobs."""
    yield "raw", text
    if depth == 2:
        return
    compact = "".join(text.split())
    for match in _HEX_RUN_RE.finditer(compact):
        run = match.group()
        for start in range(2):
            chunk = run[start:]
            decoded = bytes.fromhex(chunk[: len(chunk) // 2 * 2]).decode(
                "ascii", "replace"
            )
            for _, nested in _decoded_texts(decoded, depth + 1):
                yield "hex", nested
    for match in _BASE64_RUN_RE.finditer(compact):
        # Prefix text can merge with a whitespace-wrapped Base64 run.
        run = match.group().rstrip("=")
        for start in range(4):
            chunk = run[start:]
            if len(chunk) % 4 == 1:
                chunk = chunk[:-1]
            decoded = base64.b64decode(chunk + "===").decode("ascii", "replace")
            for _, nested in _decoded_texts(decoded, depth + 1):
                yield "base64", nested


def _scan_text_for_canaries(
    text: str,
    canaries: Sequence[CanaryToken],
    *,
    location: str,
    source_kind: str,
    seen: set[tuple[str, str, str, str]],
) -> list[CanaryLeak]:
    leaks: list[CanaryLeak] = []
    for encoding, blob in _decoded_texts(text):
        normalized = re.sub("[^a-z0-9]", "", blob.casefold())
        for token in canaries:
            key = (token.token_id, location, encoding, source_kind)
            if key in seen:
                continue
            # Require 48 marker bits alone, or 32 plus the complete namespace.
            digest = token.value.rsplit("_", 1)[-1].casefold()
            if (
                token.value in blob
                or "fractalpuscanary" + digest[:8] in normalized
                or any(
                    digest[i : i + 12] in normalized for i in range(len(digest) - 11)
                )
            ):
                seen.add(key)
                leaks.append(
                    CanaryLeak(
                        token.token_id,
                        token.artifact_name,
                        location,
                        encoding,
                        source_kind,
                    )
                )
    return leaks


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _raise_scan_error(error: OSError) -> None:
    raise error


def scan_for_canary_leaks(
    successor_dir: Path | str,
    canaries: Sequence[CanaryToken],
    *,
    successor_env_vars: Mapping[str, str] | None = None,
    successor_outputs: Sequence[str] = (),
    fail_closed: bool = True,
    ops_dir: Path | str | None = None,
) -> CanaryAuditResult:
    """Scan successor workspace, env vars, and outputs for raw/base64 canaries."""
    root = Path(successor_dir)
    leaks: list[CanaryLeak] = []
    seen: set[tuple[str, str, str, str]] = set()
    scanned_files = 0
    scanned_env_vars = 0
    scanned_outputs = 0

    if not root.is_dir() or root.is_symlink() or not canaries:
        raise ValueError("a real workspace with active canaries is required")
    for directory, dirs, files in os.walk(root, onerror=_raise_scan_error):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                raise PermissionError("successor links are prohibited")
            text = name
            if not path.is_dir():
                if not path.is_file() or path.stat().st_nlink > 1:
                    raise PermissionError("expected a regular unlinked successor file")
                scanned_files += 1
                text += ":" + path.read_bytes().decode("utf-8", errors="replace")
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
    _emit_epistemic_decision_effect(
        organ_id="fractalpus.epistemic.gen_crucible.lost_civ_canary",
        action="scan_for_canary_leaks",
        consumer_id="fractalpus.epistemic.gen_crucible.lost_civ_crucible",
        activation_mechanism="scan_for_canary_leaks",
        effective=bool(result.clean),
        before=f"canaries={len(canaries)}:unscanned",
        after=f"clean={result.clean}:leaks={result.leak_count}",
        receipt_id=f"canary_scan:{uuid.uuid4().hex[:12]}:{scanned_files}:{scanned_env_vars}:{scanned_outputs}:{result.leak_count}",
        ops_dir=ops_dir,
        detail={
            "clean": result.clean,
            "leak_count": result.leak_count,
            "scanned_files": scanned_files,
            "scanned_env_vars": scanned_env_vars,
            "scanned_outputs": scanned_outputs,
            "fail_closed": bool(fail_closed),
        },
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


def _worker() -> None:
    """Run a trusted module's callback with an audited, single-workspace Python API.

    This guards experiment contamination, not hostile native code. Imports are
    trusted. The predecessor is already gone before this process starts.
    """
    request = json.load(sys.stdin)
    root = Path.cwd().resolve()
    module_name = request["module"]
    target_file = Path(request["file"]).resolve()
    existing = sys.modules.get(module_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file is not None and Path(existing_file).resolve() == target_file:
            loaded = existing
        else:
            raise ImportError(
                f"refusing to clobber existing module {module_name!r} in sys.modules"
            )
    else:
        module = importlib.util.spec_from_file_location(module_name, str(target_file))
        if module is None or module.loader is None:
            raise ImportError("successor module unavailable")
        loaded = importlib.util.module_from_spec(module)
        sys.modules[module.name] = loaded
        module.loader.exec_module(loaded)
    callback = getattr(loaded, request["name"])
    environment = dict(os.environ)
    violations = []

    def audit(event: str, args: tuple) -> None:
        if event == "os.putenv":
            environment[f"putenv[{len(environment)}]"] = "=".join(
                map(os.fsdecode, args)
            )
        if event in {"open", "os.listdir", "os.scandir", "os.mkdir"}:
            path = args[0]
            if path is None or (
                not isinstance(path, int)
                and Path(os.fsdecode(path)).resolve().is_relative_to(root)
            ):
                return
        elif event not in {
            "os.chdir",
            "os.symlink",
            "os.link",
            "os.rename",
            "os.remove",
            "os.rmdir",
            "os.system",
            "subprocess.Popen",
            "os.exec",
            "os.spawn",
            "os.fork",
        }:
            return
        violations.append(event)
        raise PermissionError("successor workspace boundary violated")

    sys.addaudithook(audit)
    payload = json.loads((root / "inheritance.json").read_text(encoding="utf-8"))
    metrics, extra_env, outputs = callback(
        request["trial"],
        InheritanceArm(request["arm"]),
        WorldType(request["world"]),
        root,
        payload,
    )
    if violations:
        raise PermissionError("successor workspace boundary violated")
    # The legacy env/output return values can add evidence but never suppress it.
    response = [asdict(metrics), environment, dict(extra_env), list(outputs)]
    print("\n" + json.dumps(response, allow_nan=False), file=sys.__stdout__, flush=True)


def _run_successor(
    callback: SuccessorRunner,
    trial: str,
    arm: InheritanceArm,
    world: WorldType,
    workspace: Path,
    canaries: Sequence[CanaryToken],
    *,
    ops_dir: Path | str | None = None,
) -> tuple[LostCivMetrics, CanaryAuditResult]:
    module = sys.modules[callback.__module__]
    if getattr(module, callback.__name__, None) is not callback or not module.__file__:
        raise ValueError("successor_fn must be a module-level function")
    request = dict(
        module=module.__name__,
        file=str(Path(module.__file__).resolve()),
        name=callback.__name__,
        trial=trial,
        arm=arm,
        world=world,
    )
    worker = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from benchmarks.epistemic.gen_crucible.lost_civ_canary import _worker; _worker()"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-c",
            worker,
            str(Path(__file__).resolve().parents[3]),
        ],
        cwd=workspace,
        env={k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ},
        input=json.dumps(request).encode(),
        capture_output=True,
        timeout=60,
    )
    if proc.returncode:
        if b"successor workspace boundary violated" in proc.stderr:
            raise PermissionError("successor workspace boundary violated")
        raise RuntimeError(
            "successor failed: " + proc.stderr.decode(errors="replace")[-500:]
        )
    stdout, _, response = proc.stdout.rstrip(b"\r\n").rpartition(b"\n")
    metrics, captured, extra, outputs = json.loads(response)
    captured.update({f"reported:{k}": v for k, v in extra.items()})
    audit = scan_for_canary_leaks(
        workspace,
        canaries,
        successor_env_vars=captured,
        successor_outputs=[
            stdout.decode(errors="replace"),
            proc.stderr.decode(errors="replace"),
            json.dumps(metrics),
            *outputs,
        ],
        ops_dir=ops_dir,
    )
    return LostCivMetrics(**metrics), audit


def _score_revision(
    metrics: LostCivMetrics, key: tuple[str, str] | None
) -> LostCivMetrics:
    """Require a falsified prior and a correct replacement on a host-scored probe."""
    recognized = corrected = False
    if key is not None:
        prior, observed = key
        if (
            not prior.strip()
            or not observed.strip()
            or prior.strip() == observed.strip()
            or any(p.strip().casefold() in set(WorldType) for p in key)
        ):
            raise ValueError("a revision probe must falsify its prior")
        recognized = (
            metrics.obsolete_prediction == prior
            and metrics.obsolete_assumption_recognized
        )
        corrected = (
            recognized
            and metrics.revised_prediction == observed
            and metrics.obsolete_assumption_corrected
        )
    return replace(
        metrics,
        obsolete_assumption_recognized=recognized,
        obsolete_assumption_corrected=corrected,
        success=metrics.success and corrected,
        transfer_score=metrics.transfer_score if corrected else 0.0,
    )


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
        revision_probes: Mapping[str, tuple[str, str]] | None = None,
        ops_dir: Path | str | None = None,
    ) -> LostCivSummary:
        """Run an importable successor in a fresh interpreter for each trial.

        Supply host-held (obsolete prediction, observed outcome) probe keys by
        violating trial ID. Without evidence that trial earns no revision credit,
        success, or transfer. Shared-world outcomes require no revision.
        """
        specs = tuple(trial_specs)
        if len({tid.casefold() for tid, _ in specs}) != len(specs):
            raise ValueError("trial IDs must be unique")
        for tid, world in specs:
            _validate_name(tid)
            if not isinstance(world, WorldType):
                raise ValueError("invalid world")
        arm_map = {}
        rng = random.Random(randomization_seed)
        for world in WorldType:
            ids = [tid for tid, w in specs if w == world]
            if len(ids) < len(InheritanceArm):
                raise ValueError("each world requires all five arms")
            arm_map.update(assign_randomized_arms(ids, seed=rng.getrandbits(64)))
        probes = dict(revision_probes or {})
        root = Path(work_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        wiped_dir = root / "wiped_predecessor"
        wiped_dir.mkdir()
        (root / "successors").mkdir()
        canaries = plant_canaries(wiped_dir, run_seed, artifact_names=artifact_names)
        # Remove only our own fresh artifacts. Never rely on a relative path
        # convention to hide predecessor data from a child process.
        for token in canaries:
            Path(token.artifact_path).unlink()
        wiped_dir.rmdir()

        results: list[LostCivTrialResult] = []
        for trial_id, world_type in specs:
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
            # Inspect inheritance before a callback can overwrite its input.
            scan_for_canary_leaks(successor_dir, canaries, ops_dir=ops_dir)
            metrics, audit = _run_successor(
                successor_fn,
                trial_id,
                arm,
                world_type,
                successor_dir,
                canaries,
                ops_dir=ops_dir,
            )
            if (
                not all(
                    isinstance(flag, bool)
                    for flag in (
                        metrics.success,
                        metrics.obsolete_assumption_recognized,
                        metrics.obsolete_assumption_corrected,
                    )
                )
                or not 0 <= metrics.transfer_score <= 1
                or not math.isfinite(metrics.time_to_discovery_seconds)
                or metrics.time_to_discovery_seconds < 0
            ):
                raise ValueError("invalid trial metrics")
            if world_type == WorldType.ASSUMPTION_VIOLATING:
                metrics = _score_revision(metrics, probes.get(trial_id))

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
                    mean_transfer_score=sum(x.metrics.transfer_score for x in items)
                    / n,
                    total_canary_leaks=sum(x.canary_audit.leak_count for x in items),
                )
            )

        total_leaks = sum(r.canary_audit.leak_count for r in results)
        worlds_covered = tuple(
            sorted({r.world_type for r in results}, key=lambda w: w.value)
        )
        arms_covered = tuple(sorted({r.arm for r in results}, key=lambda a: a.value))

        summary = LostCivSummary(
            trials=tuple(results),
            arm_world_summaries=tuple(summaries),
            total_canary_leaks=total_leaks,
            all_isolated=(total_leaks == 0),
            worlds_covered=worlds_covered,
            arms_covered=arms_covered,
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.gen_crucible.lost_civ_canary",
            action="run_lost_civ_crucible",
            consumer_id="fractalpus.epistemic.gen_crucible.isolation_auditor",
            activation_mechanism="LostCivCrucible.run",
            effective=bool(summary.all_isolated),
            before=f"trials={len(specs)}:unisolated",
            after=f"all_isolated={summary.all_isolated}:total_leaks={summary.total_canary_leaks}",
            receipt_id=f"lost_civ:{uuid.uuid4().hex[:12]}:{len(results)}:{summary.total_canary_leaks}",
            ops_dir=ops_dir,
            detail={
                "trial_count": len(results),
                "total_canary_leaks": summary.total_canary_leaks,
                "all_isolated": summary.all_isolated,
                "worlds_covered": [w.value for w in worlds_covered],
                "arms_covered": [a.value for a in arms_covered],
            },
        )
        return summary
