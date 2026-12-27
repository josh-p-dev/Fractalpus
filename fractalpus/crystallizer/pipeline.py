# wiring-exempt: reason=OURO04 disjoint lane owns fractalpus/crystallizer; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""4-Rung Autonomic Crystallization Pipeline (OURO04).

Drives repeated Python modules and battle-forged ``smartscript.v2`` trajectories
down the 4-rung crystallization ladder toward sovereign native Blood (``.blood``)
and Mojo (``.mojo``) kernels while preserving consequential judgment points:

1. Rung 1: ``frontier_gui_s2_trajectory`` — captures/normalizes S2 trajectories.
2. Rung 2: ``ephemeral_mind`` — distills the module and trajectory ($0.001 tier).
3. Rung 3: ``taste_the_sauce_smartscript_v2`` — compiles hybrid ``smartscript.v2``
   DAGs without calcifying judgment checkpoints.
4. Rung 4: ``sovereign_native_kernel`` — transpiles to Blood and/or Mojo, runs
   the differential oracle when legacy/candidate callables are provided, and
   ALWAYS evaluates the Rev-62 Pillar-4 strangler deletion gate.

Pure Python 3.10+ standard library only (plus internal ``fractalpus`` modules).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import inspect
import json
import math
from pathlib import Path
import random
from typing import TYPE_CHECKING, Any, Literal

from fractalpus.eval.consequential_perturbation import JudgeFn, SubjectFn
from fractalpus.smartscripts.taste_sauce_compiler import (
    compile_taste_sauce_trajectory,
    scan_and_compile_taste_sauce,
)

from .differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    DEFAULT_MIN_VECTORS,
    MIN_E_VALUE_FLOOR,
    MIN_VECTORS_FLOOR,
    DifferentialOracleReport,
    canonical_json_bytes,
    run_differential_oracle,
)
from .strangler_deleter import (
    DeletionCandidate,
    StranglerDeletionManifest,
    plan_strangler_deletion,
)

if TYPE_CHECKING:
    from .blood_transpiler import BloodTranspileResult
    from .mojo_transpiler import MojoTranspileResult

BASELINE_PYTHON_LOC: int = 825_000
TARGET_PYTHON_LOC: int = 150_000

_VALID_BACKENDS: frozenset[str] = frozenset({"blood", "mojo", "both"})
_EPHEMERAL_MIND_COST_USD: float = 0.001


@dataclass(frozen=True)
class ModuleCrystallizationScore:
    """Crystallization priority score for a single Python module."""

    module_path: str
    module_name: str
    loc: int
    invocation_frequency: float
    fan_in: int
    priority_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "module_path": self.module_path,
            "module_name": self.module_name,
            "loc": self.loc,
            "invocation_frequency": self.invocation_frequency,
            "fan_in": self.fan_in,
            "priority_score": self.priority_score,
        }


@dataclass(frozen=True)
class RungReceipt:
    """Structured receipt emitted by one rung of the 4-rung pipeline."""

    rung: int
    name: str
    status: str
    cost_usd: float
    artifact_sha256: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rung": self.rung,
            "name": self.name,
            "status": self.status,
            "cost_usd": self.cost_usd,
            "artifact_sha256": self.artifact_sha256,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class CrystallizationRunReport:
    """Complete result from running a module through all four crystallization rungs."""

    module_path: str
    target_backend: Literal["blood", "mojo", "both"]
    rungs: tuple[RungReceipt, ...]
    taste_sauce_result: dict[str, Any]
    blood_result: BloodTranspileResult | None
    mojo_result: MojoTranspileResult | None
    oracle_report: DifferentialOracleReport | None
    deletion_manifest: StranglerDeletionManifest | None
    decision_effect: dict[str, Any]
    promoted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "module_path": self.module_path,
            "target_backend": self.target_backend,
            "rungs": [rung.to_dict() for rung in self.rungs],
            "taste_sauce_result": dict(self.taste_sauce_result),
            "blood_result": (
                self.blood_result.to_dict() if self.blood_result is not None else None
            ),
            "mojo_result": (
                self.mojo_result.to_dict() if self.mojo_result is not None else None
            ),
            "oracle_report": (
                self.oracle_report.to_dict() if self.oracle_report is not None else None
            ),
            "deletion_manifest": (
                self.deletion_manifest.to_dict()
                if self.deletion_manifest is not None
                else None
            ),
            "decision_effect": dict(self.decision_effect),
            "promoted": self.promoted,
        }


def _load_blood_transpiler() -> Callable[..., Any] | None:
    """Lazily import ``transpile_python_to_blood`` if Lane 1 module is present."""
    try:
        from .blood_transpiler import transpile_python_to_blood

        return transpile_python_to_blood
    except ImportError:
        return None


def _load_mojo_transpiler() -> Callable[..., Any] | None:
    """Lazily import ``transpile_python_to_mojo`` if Lane 1 module is present."""
    try:
        from .mojo_transpiler import transpile_python_to_mojo

        return transpile_python_to_mojo
    except ImportError:
        return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_canonical(value: Any) -> str:
    return _sha256_text(canonical_json_bytes(value))


def _count_python_loc(source: str) -> int:
    """Count non-empty, non-comment lines in Python source text."""
    return sum(
        1
        for line in source.splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def _call_compile_taste_sauce(
    trajectory: Mapping[str, Any],
    *,
    judge_fn: JudgeFn | None,
    ops_dir: Path | None,
) -> dict[str, Any]:
    """Invoke ``compile_taste_sauce_trajectory``, passing ``ops_dir`` only if supported."""
    kwargs: dict[str, Any] = {"judge_fn": judge_fn}
    try:
        params = inspect.signature(compile_taste_sauce_trajectory).parameters
        supports_ops_dir = "ops_dir" in params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
    except (TypeError, ValueError):
        supports_ops_dir = False
    if supports_ops_dir and ops_dir is not None:
        kwargs["ops_dir"] = ops_dir
    return compile_taste_sauce_trajectory(trajectory, **kwargs)


def _emit_provenance(
    *,
    surface: str,
    event: str,
    consumer: str,
    before: str,
    after: str,
    ops_dir: Path | None,
    evidence: dict[str, Any],
) -> None:
    if ops_dir is None:
        return
    from fractalpus.merkle_provenance.ledger import record_provenance_decision

    record_provenance_decision(
        "fractalpus.crystallizer.pipeline",
        surface=surface,
        event=event,
        consumer=consumer,
        before=before,
        after=after,
        ops_dir=ops_dir,
        **evidence,
    )


def _module_name_for_path(
    py_file: Path,
    pkg_root: Path,
    package_dir: str,
) -> str:
    rel_pkg = py_file.relative_to(pkg_root)
    prefix_parts = tuple(part for part in Path(package_dir).parts if part and part != ".")
    rel_parts = rel_pkg.with_suffix("").parts
    if rel_parts and rel_parts[-1] == "__init__":
        rel_parts = rel_parts[:-1]
    combined = (*prefix_parts, *rel_parts)
    if combined:
        return ".".join(combined)
    return py_file.stem


def _extract_imported_modules(
    tree: ast.AST,
    *,
    source_module: str,
    is_package_init: bool,
    known_modules: set[str],
) -> set[str]:
    """Extract internal target module names imported by a parsed Python AST."""
    targets: set[str] = set()
    current_pkg_parts = (
        source_module.split(".") if is_package_init else source_module.split(".")[:-1]
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in known_modules and name != source_module:
                    targets.add(name)
        elif isinstance(node, ast.ImportFrom):
            base_module = ""
            if node.level > 0:
                ascend = node.level - 1
                if ascend > len(current_pkg_parts):
                    continue
                base_parts = current_pkg_parts[: len(current_pkg_parts) - ascend]
                if node.module:
                    base_parts = [*base_parts, *node.module.split(".")]
                base_module = ".".join(part for part in base_parts if part)
            elif node.module:
                base_module = node.module

            for alias in node.names:
                if alias.name == "*":
                    if base_module in known_modules and base_module != source_module:
                        targets.add(base_module)
                    continue
                candidate_sub = (
                    f"{base_module}.{alias.name}" if base_module else alias.name
                )
                if candidate_sub in known_modules and candidate_sub != source_module:
                    targets.add(candidate_sub)
                elif base_module in known_modules and base_module != source_module:
                    targets.add(base_module)

    return targets


def _resolve_invocation_frequency(
    invocation_counts: Mapping[str, float] | None,
    *,
    module_name: str,
    module_path: str,
    stem: str,
) -> float:
    if invocation_counts is None:
        return 1.0
    for key in (module_name, module_path, stem):
        if key in invocation_counts:
            return float(invocation_counts[key])
    return 0.0


def rank_python_modules(
    repo_root: Path | str,
    *,
    package_dir: str = "fractalpus",
    invocation_counts: Mapping[str, float] | None = None,
) -> list[ModuleCrystallizationScore]:
    """Rank Python modules under ``repo_root / package_dir`` by crystallization priority.

    Exact formula: ``priority_score = float(loc) * float(invocation_frequency) * float(fan_in)``.
    Results are sorted descending by ``(priority_score, loc, fan_in, module_path)``.
    """
    root_path = Path(repo_root)
    pkg_root = root_path / package_dir
    if not pkg_root.is_dir():
        return []

    py_files: list[Path] = sorted(
        path
        for path in pkg_root.rglob("*.py")
        if "__pycache__" not in path.parts and path.is_file()
    )

    records: list[tuple[Path, str, str, int, bool, str]] = []
    known_modules: set[str] = set()

    for py_file in py_files:
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel_path = py_file.relative_to(root_path).as_posix()
        module_name = _module_name_for_path(py_file, pkg_root, package_dir)
        loc = _count_python_loc(source)
        is_pkg_init = py_file.name == "__init__.py"
        records.append((py_file, rel_path, module_name, loc, is_pkg_init, source))
        known_modules.add(module_name)

    fan_in_counts: dict[str, int] = {name: 0 for name in known_modules}

    for py_file, _rel_path, module_name, _loc, is_pkg_init, source in records:
        try:
            tree = ast.parse(source, filename=str(py_file))
        except SyntaxError:
            continue
        imported = _extract_imported_modules(
            tree,
            source_module=module_name,
            is_package_init=is_pkg_init,
            known_modules=known_modules,
        )
        for target in imported:
            fan_in_counts[target] = fan_in_counts.get(target, 0) + 1

    scores: list[ModuleCrystallizationScore] = []
    for py_file, rel_path, module_name, loc, _is_pkg_init, _source in records:
        invocation_frequency = _resolve_invocation_frequency(
            invocation_counts,
            module_name=module_name,
            module_path=rel_path,
            stem=py_file.stem,
        )
        fan_in = fan_in_counts.get(module_name, 0)
        priority_score = float(loc) * float(invocation_frequency) * float(fan_in)
        scores.append(
            ModuleCrystallizationScore(
                module_path=rel_path,
                module_name=module_name,
                loc=loc,
                invocation_frequency=invocation_frequency,
                fan_in=fan_in,
                priority_score=priority_score,
            )
        )

    scores.sort(
        key=lambda item: (item.priority_score, item.loc, item.fan_in, item.module_path),
        reverse=True,
    )
    return scores


def _normalize_bounty_portal(raw_portal: Mapping[str, Any], index: int) -> dict[str, Any]:
    normalized = dict(raw_portal)
    trajectory_id = str(
        raw_portal.get("trajectory_id")
        or raw_portal.get("portal_id")
        or raw_portal.get("id")
        or f"bounty_portal_{index:04d}"
    )
    asked = str(
        raw_portal.get("asked")
        or raw_portal.get("goal")
        or raw_portal.get("title")
        or trajectory_id
    )
    raw_steps = raw_portal.get("steps")
    if isinstance(raw_steps, list):
        steps = [
            dict(step) if isinstance(step, Mapping) else {"action": str(step)}
            for step in raw_steps
        ]
    elif isinstance(raw_portal.get("nodes"), list):
        steps = [
            dict(node) if isinstance(node, Mapping) else {"action": str(node)}
            for node in raw_portal["nodes"]
        ]
    else:
        steps = []

    normalized["trajectory_id"] = trajectory_id
    normalized["asked"] = asked
    normalized["steps"] = steps
    normalized["schema_version"] = str(
        raw_portal.get("schema_version") or "smartscript.v2"
    )
    normalized["source"] = "external_bounty_portal"
    return normalized


def _load_portal_records_from_file(path: Path) -> list[Mapping[str, Any]]:
    records: list[Mapping[str, Any]] = []
    if not path.is_file():
        return records
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records

    if path.suffix.lower() == ".jsonl":
        for line in raw_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(parsed, Mapping):
                records.append(parsed)
        return records

    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        return records
    if isinstance(parsed, Mapping):
        records.append(parsed)
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, Mapping):
                records.append(item)
    return records


def ingest_external_bounty_portals(
    ops_dir: Path | str,
    *,
    portals: Sequence[Mapping[str, Any]] | None = None,
    portals_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Ingest external bounty ``smartscript.v2`` portals into trajectory records."""
    raw_records: list[Mapping[str, Any]] = []
    if portals is not None:
        raw_records.extend(item for item in portals if isinstance(item, Mapping))
    else:
        ops_path = Path(ops_dir)
        seen_files: set[Path] = set()
        candidate_files: list[Path] = []

        if portals_path is not None:
            candidate_files.append(Path(portals_path))
        candidate_files.append(ops_path / "bounty_portals.jsonl")

        external_dir = ops_path / "external_portals"
        if external_dir.is_dir():
            candidate_files.extend(sorted(external_dir.glob("*.json")))

        for file_path in candidate_files:
            try:
                resolved = file_path.resolve()
            except OSError:
                resolved = file_path
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            raw_records.extend(_load_portal_records_from_file(file_path))

    return [
        _normalize_bounty_portal(record, idx)
        for idx, record in enumerate(raw_records)
    ]


def _default_ephemeral_mind_distill(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic AST-based distillation adapter for Rung 2."""
    source = str(payload.get("python_source") or "")
    module_path = str(payload.get("module_path") or "")
    function_names: list[str] = []
    imports: list[str] = []
    ast_valid = True
    try:
        tree = ast.parse(source, filename=module_path or "<module>")
    except SyntaxError:
        ast_valid = False
    else:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_names.append(node.name)
            elif isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)

    return {
        "adapter": "deterministic_ast_distiller",
        "module_path": module_path,
        "ast_valid": ast_valid,
        "loc": _count_python_loc(source),
        "function_names": sorted(set(function_names)),
        "imports": sorted(set(imports)),
        "target_backend": str(payload.get("target_backend") or "blood"),
        "python_sha256": str(payload.get("python_sha256") or ""),
    }


def _normalize_run_trajectory(
    module_path: str,
    python_source: str,
    trajectory: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if trajectory is not None:
        normalized = dict(trajectory)
        traj_id = str(
            normalized.get("trajectory_id")
            or normalized.get("id")
            or f"crystallize:{module_path}"
        )
        normalized["trajectory_id"] = traj_id
        normalized.setdefault("asked", f"Crystallize {module_path}")
        if not isinstance(normalized.get("steps"), list):
            normalized["steps"] = []
        return normalized

    return {
        "trajectory_id": f"crystallize:{module_path}",
        "asked": f"Crystallize pure S0 module {module_path}",
        "source": "frontier_gui_s2_trajectory",
        "steps": [
            {
                "kind": "shell",
                "command": f"python -m pytest {module_path}",
                "description": f"Deterministic baseline for {module_path}",
                "source_sha256": _sha256_text(python_source),
            }
        ],
    }


class FourRungCrystallizer:
    """Orchestrates the 4-Rung Autonomic Crystallization Pipeline for Python modules."""

    def __init__(
        self,
        *,
        ops_dir: Path | str | None = None,
        judge_fn: JudgeFn | None = None,
        ephemeral_mind_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
        min_vectors: int = DEFAULT_MIN_VECTORS,
    ) -> None:
        if (
            isinstance(min_vectors, bool)
            or not isinstance(min_vectors, int)
            or min_vectors < MIN_VECTORS_FLOOR
        ):
            raise ValueError(
                f"min_vectors must be an int >= {MIN_VECTORS_FLOOR}, got {min_vectors!r}"
            )
        if (
            isinstance(e_value_threshold, bool)
            or not isinstance(e_value_threshold, (int, float))
            or not math.isfinite(float(e_value_threshold))
            or float(e_value_threshold) < MIN_E_VALUE_FLOOR
        ):
            raise ValueError(
                "e_value_threshold must be a finite number >= "
                f"{MIN_E_VALUE_FLOOR}, got {e_value_threshold!r}"
            )
        self.ops_dir: Path | None = Path(ops_dir) if ops_dir is not None else None
        self.judge_fn = judge_fn
        self.ephemeral_mind_fn = ephemeral_mind_fn
        self.e_value_threshold = float(e_value_threshold)
        self.min_vectors = min_vectors

    def ingest_external_bounty_portals(
        self,
        ops_dir: Path | str | None = None,
        *,
        portals: Sequence[Mapping[str, Any]] | None = None,
        portals_path: Path | str | None = None,
    ) -> list[dict[str, Any]]:
        """Ingest external bounty ``smartscript.v2`` portals using instance or explicit ``ops_dir``."""
        effective_ops_dir = Path(ops_dir) if ops_dir is not None else self.ops_dir
        if effective_ops_dir is None and portals is None and portals_path is None:
            return []
        return ingest_external_bounty_portals(
            effective_ops_dir or Path("."),
            portals=portals,
            portals_path=portals_path,
        )

    def run_module(
        self,
        module_path: str,
        python_source: str,
        *,
        target_backend: Literal["blood", "mojo", "both"] = "blood",
        trajectory: Mapping[str, Any] | None = None,
        legacy_fn: Callable[[Any], Any] | None = None,
        candidate_fn: Callable[[Any], Any] | None = None,
        recorded_vectors: Sequence[Any] = (),
        fuzz_generator: Callable[[random.Random, int], Any] | None = None,
        perturbation_subject: SubjectFn | None = None,
        invoked: int = 0,
        observation_waves: int = 0,
        verify_blood_cli: bool = False,
        judge_fn: JudgeFn | None = None,
        ephemeral_mind_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        ops_dir: Path | str | None = None,
        seed: int = 42,
    ) -> CrystallizationRunReport:
        """Execute all four crystallization rungs for a single Python module."""
        if target_backend not in _VALID_BACKENDS:
            raise ValueError(
                f"target_backend must be one of {sorted(_VALID_BACKENDS)}, got {target_backend!r}"
            )

        effective_ops_dir = Path(ops_dir) if ops_dir is not None else self.ops_dir
        effective_judge_fn = judge_fn if judge_fn is not None else self.judge_fn
        effective_ephemeral_fn = (
            ephemeral_mind_fn
            if ephemeral_mind_fn is not None
            else self.ephemeral_mind_fn
        )
        stem_name = Path(module_path).stem or "crystallized"
        loc = _count_python_loc(python_source)

        # Rung 1: Capture / normalize S2 trajectory.
        trajectory_captured = trajectory is not None
        trajectory_synthetic = not trajectory_captured
        normalized_trajectory = _normalize_run_trajectory(
            module_path, python_source, trajectory
        )
        rung1 = RungReceipt(
            rung=1,
            name="frontier_gui_s2_trajectory",
            status="captured" if trajectory_captured else "synthesized",
            cost_usd=0.0,
            artifact_sha256=_sha256_canonical(normalized_trajectory),
            detail={
                "trajectory_id": normalized_trajectory["trajectory_id"],
                "step_count": len(normalized_trajectory.get("steps", [])),
                "source": str(
                    normalized_trajectory.get("source") or "frontier_gui_s2_trajectory"
                ),
                "captured": trajectory_captured,
                "synthetic": trajectory_synthetic,
            },
        )

        # Rung 2: Ephemeral-mind distillation ($0.001 tier when adapter invoked).
        ephemeral_payload = {
            "module_path": module_path,
            "python_source": python_source,
            "python_sha256": _sha256_text(python_source),
            "trajectory": normalized_trajectory,
            "target_backend": target_backend,
        }
        if effective_ephemeral_fn is not None:
            raw_distilled = effective_ephemeral_fn(ephemeral_payload)
            distilled: dict[str, Any] = (
                dict(raw_distilled)
                if isinstance(raw_distilled, Mapping)
                else {"raw": raw_distilled}
            )
            raw_cost = distilled.get("cost_usd", _EPHEMERAL_MIND_COST_USD)
            rung2_cost_usd = float(
                _EPHEMERAL_MIND_COST_USD if raw_cost is None else raw_cost
            )
        else:
            distilled = _default_ephemeral_mind_distill(ephemeral_payload)
            rung2_cost_usd = 0.0

        ephemeral_decision = str(
            distilled.get("decision")
            or ("hold" if distilled.get("ast_valid") is False else "act")
        ).strip().lower()
        rung2_detail = dict(distilled)
        rung2_detail["decision"] = ephemeral_decision

        rung2 = RungReceipt(
            rung=2,
            name="ephemeral_mind",
            status="distilled" if ephemeral_decision == "act" else ephemeral_decision,
            cost_usd=rung2_cost_usd,
            artifact_sha256=_sha256_canonical(rung2_detail),
            detail=rung2_detail,
        )

        # Rung 3: Decision-preserving Taste-the-Sauce smartscript.v2 compilation.
        taste_sauce_result = _call_compile_taste_sauce(
            normalized_trajectory,
            judge_fn=effective_judge_fn,
            ops_dir=effective_ops_dir,
        )
        taste_decision = str(taste_sauce_result.get("decision") or "escalate")
        rung3 = RungReceipt(
            rung=3,
            name="taste_the_sauce_smartscript_v2",
            status=taste_decision,
            cost_usd=0.0,
            artifact_sha256=str(
                taste_sauce_result.get("dag_sha256")
                or _sha256_canonical(taste_sauce_result)
            ),
            detail={
                "decision": taste_decision,
                "prep_s0_count": len(taste_sauce_result.get("prep_steps") or ()),
                "taste_checkpoint_count": len(
                    taste_sauce_result.get("taste_checkpoints") or ()
                ),
                "calcification_prevented_count": int(
                    taste_sauce_result.get("calcification_prevented_count") or 0
                ),
            },
        )

        # Rung 4: Transpile to sovereign native kernels, verify oracle, gate deletion.
        blood_result: BloodTranspileResult | None = None
        if target_backend in ("blood", "both"):
            blood_transpiler = _load_blood_transpiler()
            if blood_transpiler is not None:
                blood_result = blood_transpiler(
                    python_source,
                    module_name=stem_name,
                    verify_cli=verify_blood_cli,
                    ops_dir=effective_ops_dir,
                )

        mojo_result: MojoTranspileResult | None = None
        if target_backend in ("mojo", "both"):
            mojo_transpiler = _load_mojo_transpiler()
            if mojo_transpiler is not None:
                mojo_result = mojo_transpiler(
                    python_source,
                    module_name=stem_name,
                    ops_dir=effective_ops_dir,
                )

        blood_valid = (
            blood_result is not None
            and bool(blood_result.ast_valid)
            and len(blood_result.function_names) > 0
            and (not verify_blood_cli or blood_result.cli_status == "verified")
        )
        mojo_valid = (
            mojo_result is not None
            and bool(mojo_result.abi_valid)
            and len(mojo_result.exported_symbols) > 0
        )
        if target_backend == "both":
            if blood_valid and mojo_valid:
                replacement_path: str | None = f"{stem_name}.blood+{stem_name}.mojo"
                replacement_kind = "blood+mojo"
            else:
                replacement_path = None
                replacement_kind = "both"
        elif target_backend == "blood" and blood_valid:
            replacement_path = f"{stem_name}.blood"
            replacement_kind = "blood"
        elif target_backend == "mojo" and mojo_valid:
            replacement_path = f"{stem_name}.mojo"
            replacement_kind = "mojo"
        else:
            replacement_path = None
            replacement_kind = target_backend
        artifact_verified = replacement_path is not None

        oracle_report: DifferentialOracleReport | None = None
        if legacy_fn is not None and candidate_fn is not None:
            oracle_report = run_differential_oracle(
                legacy_fn,
                candidate_fn,
                recorded_vectors=recorded_vectors,
                fuzz_generator=fuzz_generator,
                min_vectors=self.min_vectors,
                perturbation_subject=perturbation_subject,
                e_value_threshold=self.e_value_threshold,
                seed=seed,
                ops_dir=effective_ops_dir,
            )

        candidate = DeletionCandidate(
            module_path=module_path,
            loc=loc,
            invoked=invoked,
            replacement_path=replacement_path,
            replacement_kind=replacement_kind,
            oracle_report=oracle_report,
            artifact_verified=artifact_verified,
            observation_waves=observation_waves,
            taste_decision=taste_decision,
            ephemeral_mind_decision=ephemeral_decision,
        )
        deletion_manifest = plan_strangler_deletion(
            [candidate],
            e_value_threshold=self.e_value_threshold,
            ops_dir=effective_ops_dir,
        )

        promoted = bool(
            oracle_report is not None
            and oracle_report.passed
            and deletion_manifest.status == "approved_delete"
            and taste_decision == "act"
            and ephemeral_decision == "act"
            and artifact_verified
        )

        rung4 = RungReceipt(
            rung=4,
            name="sovereign_native_kernel",
            status="promoted" if promoted else deletion_manifest.status,
            cost_usd=0.0,
            artifact_sha256=deletion_manifest.manifest_sha256,
            detail={
                "target_backend": target_backend,
                "blood_transpiled": blood_result is not None,
                "mojo_transpiled": mojo_result is not None,
                "blood_valid": blood_valid,
                "mojo_valid": mojo_valid,
                "artifact_verified": artifact_verified,
                "replacement_path": replacement_path,
                "oracle_ran": oracle_report is not None,
                "oracle_passed": (
                    oracle_report.passed if oracle_report is not None else False
                ),
                "deletion_status": deletion_manifest.status,
                "promoted": promoted,
            },
        )

        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": "fractalpus.crystallizer.pipeline",
            "consumer_id": "fractalpus.crystallizer.sovereign_runtime",
            "behavioral_delta": {
                "before": "python_module_active",
                "after": (
                    "promoted_sovereign_kernel"
                    if promoted
                    else "retained_pending_gates"
                ),
            },
            "module_path": module_path,
            "target_backend": target_backend,
            "taste_decision": taste_decision,
            "deletion_status": deletion_manifest.status,
            "manifest_sha256": deletion_manifest.manifest_sha256,
            "promoted": promoted,
        }

        _emit_provenance(
            surface="FourRungCrystallizer.run_module",
            event="crystallize_module",
            consumer="fractalpus.crystallizer.sovereign_runtime",
            before="python_module_active",
            after="promoted_sovereign_kernel" if promoted else "retained_pending_gates",
            ops_dir=effective_ops_dir,
            evidence={
                "module_path": module_path,
                "target_backend": target_backend,
                "taste_decision": taste_decision,
                "deletion_status": deletion_manifest.status,
                "manifest_sha256": deletion_manifest.manifest_sha256,
                "promoted": promoted,
            },
        )

        return CrystallizationRunReport(
            module_path=module_path,
            target_backend=target_backend,
            rungs=(rung1, rung2, rung3, rung4),
            taste_sauce_result=taste_sauce_result,
            blood_result=blood_result,
            mojo_result=mojo_result,
            oracle_report=oracle_report,
            deletion_manifest=deletion_manifest,
            decision_effect=decision_effect,
            promoted=promoted,
        )


def run_post_wave_consolidation(
    repo_root: Path | str | None = None,
    *,
    ops_dir: Path | str | None = None,
    invocation_counts: Mapping[str, float] | None = None,
    judge_fn: JudgeFn | None = None,
) -> dict[str, Any]:
    """Run post-wave crystallization consolidation across traces, portals, and modules."""
    effective_root = Path(repo_root) if repo_root is not None else Path.cwd()
    effective_ops_dir = Path(ops_dir) if ops_dir is not None else None

    ranked = rank_python_modules(
        effective_root,
        invocation_counts=invocation_counts,
    )

    if effective_ops_dir is not None:
        taste_sauce_summary = scan_and_compile_taste_sauce(
            effective_ops_dir,
            judge_fn=judge_fn,
        )
        ingested_portals = ingest_external_bounty_portals(effective_ops_dir)
        compiled_portals = [
            _call_compile_taste_sauce(
                portal,
                judge_fn=judge_fn,
                ops_dir=effective_ops_dir,
            )
            for portal in ingested_portals
            if isinstance(portal.get("steps"), list)
        ]
    else:
        taste_sauce_summary = {
            "trajectories_scanned": 0,
            "compiled_count": 0,
            "total_prep_s0_steps": 0,
            "total_taste_checkpoints": 0,
            "decision_counts": {"act": 0, "escalate": 0, "hold": 0},
            "compiled": [],
        }
        ingested_portals = []
        compiled_portals = []

    top_modules = [item.to_dict() for item in ranked[:10]]  # Summary preview only; ranking covers all modules.

    core_summary: dict[str, Any] = {
        "status": "consolidated",
        "baseline_python_loc": BASELINE_PYTHON_LOC,
        "target_python_loc": TARGET_PYTHON_LOC,
        "modules_ranked_count": len(ranked),
        "top_modules": top_modules,
        "bounty_portals_ingested": len(ingested_portals),
        "bounty_portals_compiled": len(compiled_portals),
        "taste_sauce_compiled_count": int(
            taste_sauce_summary.get("compiled_count") or 0
        ),
    }
    consolidation_sha256 = _sha256_canonical(core_summary)

    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.crystallizer.pipeline",
        "consumer_id": "fractalpus.crystallizer.wave_planner",
        "behavioral_delta": {
            "before": "post_wave_unconsolidated",
            "after": "consolidated",
        },
        "modules_ranked_count": len(ranked),
        "bounty_portals_ingested": len(ingested_portals),
        "bounty_portals_compiled": len(compiled_portals),
        "consolidation_sha256": consolidation_sha256,
    }

    _emit_provenance(
        surface="run_post_wave_consolidation",
        event="post_wave_consolidation",
        consumer="fractalpus.crystallizer.wave_planner",
        before="post_wave_unconsolidated",
        after="consolidated",
        ops_dir=effective_ops_dir,
        evidence={
            "modules_ranked_count": len(ranked),
            "bounty_portals_ingested": len(ingested_portals),
            "bounty_portals_compiled": len(compiled_portals),
            "consolidation_sha256": consolidation_sha256,
        },
    )

    return {
        "status": "consolidated",
        "baseline_python_loc": BASELINE_PYTHON_LOC,
        "target_python_loc": TARGET_PYTHON_LOC,
        "modules_ranked_count": len(ranked),
        "top_modules": top_modules,
        "taste_sauce_summary": taste_sauce_summary,
        "bounty_portals_ingested": len(ingested_portals),
        "bounty_portals_compiled": len(compiled_portals),
        "decision_effect": decision_effect,
        "consolidation_sha256": consolidation_sha256,
    }


__all__ = [
    "BASELINE_PYTHON_LOC",
    "TARGET_PYTHON_LOC",
    "ModuleCrystallizationScore",
    "RungReceipt",
    "CrystallizationRunReport",
    "rank_python_modules",
    "ingest_external_bounty_portals",
    "FourRungCrystallizer",
    "run_post_wave_consolidation",
]
