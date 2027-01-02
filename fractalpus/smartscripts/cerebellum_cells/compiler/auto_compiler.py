"""Auto-compiler and ghost-trace compilation entrypoints for Procedural Cerebellum."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shlex
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    SkillCondition,
    _slugify,
    _utc_now_iso,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _atomic_write_text,
    _update_active_json,
    generate_script_source,
    refresh_capability_index,
    validate_step_safety,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    CerebellumError,
    GroundingCascadeDriftResolver,
    TierBCompilationBlockedError,
    _analyze_cluster_parametrization,
    cluster_trajectories,
    normalize_trajectory,
)

from .constants import (
    CEREBELLUM_BUNDLE_FORMAT,
    CEREBELLUM_DAG_SCHEMA_VERSION,
    DEFAULT_CEREBELLUM_STORE_DIR,
)
from .demotion_compiler import ActionSpaceDemotionCompiler
from .demotion_rules import DemotionReport
from .ingest import ingest_ghost_trace_v2, ingest_multi_source_traces
from .io_templates import _auto_populate_step_anchor_ring
from .models import (
    CerebellumCompileReport,
    CompiledCerebellumDag,
    FactoredSubPlaybook,
    OutcomeLabel,
)
from .safety_motifs import (
    assert_trajectory_compilation_safe,
    factor_repeated_motifs,
)


class CerebellumAutoCompiler:
    """Compiles multi-source verified traces into sealed ``smartscript.v2`` Hybrid DAGs."""

    def __init__(
        self,
        *,
        min_support: int = 2,
        require_verified: bool = True,
        require_live_provenance: bool = True,
        factor_motifs: bool = True,
        min_motif_len: int = 2,
        min_motif_occurrences: int = 2,
        enable_action_demotion: bool = True,
        demotion_compiler: ActionSpaceDemotionCompiler | None = None,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> None:
        if isinstance(min_support, bool) or not isinstance(min_support, int) or min_support < 1:
            raise CerebellumError(f"min_support must be an int >= 1, got {min_support!r}")
        if isinstance(min_motif_len, bool) or not isinstance(min_motif_len, int) or min_motif_len < 1:
            raise CerebellumError(f"min_motif_len must be an int >= 1, got {min_motif_len!r}")
        if (
            isinstance(min_motif_occurrences, bool)
            or not isinstance(min_motif_occurrences, int)
            or min_motif_occurrences < 1
        ):
            raise CerebellumError(
                f"min_motif_occurrences must be an int >= 1, got {min_motif_occurrences!r}"
            )
        self.min_support = int(min_support)
        self.require_verified = bool(require_verified)
        self.require_live_provenance = bool(require_live_provenance)
        self.factor_motifs = bool(factor_motifs)
        self.min_motif_len = int(min_motif_len)
        self.min_motif_occurrences = int(min_motif_occurrences)
        self.enable_action_demotion = bool(enable_action_demotion)
        self.demotion_compiler = demotion_compiler or ActionSpaceDemotionCompiler()
        self.store_dir = Path(store_dir)

    def compile(
        self,
        *,
        ghost_traces: Sequence[Any] | Any = (),
        cognitive_traces: Sequence[Any] | Path | str = (),
        trajectories: Sequence[ActionTrajectory] = (),
        outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
        persist: bool = False,
        raise_on_tier_b: bool = False,
    ) -> CerebellumCompileReport:
        report = CerebellumCompileReport()

        # Ingest without filtering first so we can report rejected_unverified explicitly.
        all_ingested = ingest_multi_source_traces(
            ghost_traces=ghost_traces,
            cognitive_traces=cognitive_traces,
            trajectories=trajectories,
            outcome_labels=outcome_labels,
            require_verified=False,
        )
        report.total_ingested = len(all_ingested)

        safe_trajectories: list[ActionTrajectory] = []
        demotion_by_traj: dict[str, DemotionReport] = {}
        for traj in all_ingested:
            if self.require_verified and not traj.is_verified_deterministic():
                report.rejected_unverified.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": "unverified_or_failed_steps",
                    }
                )
                continue

            # Fail-closed Tier-B safety check BEFORE redaction/normalization/compilation!
            try:
                assert_trajectory_compilation_safe(traj)
            except TierBCompilationBlockedError as exc:
                if raise_on_tier_b:
                    raise
                report.blocked_tier_b.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": str(exc),
                    }
                )
                continue

            for traj_step in traj.steps:
                _auto_populate_step_anchor_ring(traj_step)

            norm_traj = normalize_trajectory(traj)
            if self.enable_action_demotion:
                dem_traj, dem_rep = self.demotion_compiler.demote_trajectory(norm_traj)
                demotion_by_traj[dem_traj.trajectory_id] = dem_rep
                safe_trajectories.append(dem_traj)
            else:
                safe_trajectories.append(norm_traj)

        clusters = cluster_trajectories(
            safe_trajectories,
            min_support=self.min_support,
            require_verified=self.require_verified,
            require_live_provenance=self.require_live_provenance,
        )
        report.total_clusters = len(clusters)

        if self.factor_motifs and clusters:
            subplaybooks, factored_lists = factor_repeated_motifs(
                clusters,
                min_motif_len=self.min_motif_len,
                min_motif_occurrences=self.min_motif_occurrences,
            )
            report.subplaybooks = subplaybooks
        else:
            subplaybooks = {}
            factored_lists = []
            for c in clusters:
                if c.trajectories:
                    _inferred_params, _var_fields, template_steps, _invariant_count = (
                        _analyze_cluster_parametrization(c.trajectories)
                    )
                    factored_lists.append([copy.deepcopy(s) for s in template_steps])
                else:
                    factored_lists.append([])

        agg_rules: list[str] = []
        for cluster, steps in zip(clusters, factored_lists):
            dag_id = f"cb-{_slugify(cluster.workflow_name)}-{cluster.fingerprint[:12]}"
            referenced_subs: dict[str, FactoredSubPlaybook] = {}
            stack = [
                s.sub_playbook_anchor.target_playbook_id
                for s in steps
                if s.sub_playbook_anchor is not None
            ]
            while stack:
                sp_id = stack.pop()
                if sp_id in referenced_subs or sp_id not in subplaybooks:
                    continue
                sp = subplaybooks[sp_id]
                referenced_subs[sp_id] = sp
                for child_step in sp.steps:
                    if child_step.sub_playbook_anchor is not None:
                        stack.append(child_step.sub_playbook_anchor.target_playbook_id)

            rep_dem: DemotionReport | None = None
            if cluster.trajectory_ids:
                rep_dem = demotion_by_traj.get(cluster.trajectory_ids[0])

            dag = CompiledCerebellumDag(
                dag_id=dag_id,
                workflow_name=cluster.workflow_name,
                version=1,
                schema_version=CEREBELLUM_DAG_SCHEMA_VERSION,
                bundle_format=CEREBELLUM_BUNDLE_FORMAT,
                fingerprint=cluster.fingerprint,
                provenance=cluster.trajectories[0].provenance if cluster.trajectories else "live_execution",
                support_count=cluster.support_count,
                source_trajectory_ids=list(cluster.trajectory_ids),
                input_schema=list(cluster.inferred_params),
                steps=steps,
                subplaybooks=referenced_subs,
                demoted_sequences_count=rep_dem.demoted_sequences_count if rep_dem else 0,
                demoted_steps_count=rep_dem.demoted_steps_count if rep_dem else 0,
                original_gui_steps_count=rep_dem.original_gui_steps_count if rep_dem else 0,
                demotion_ratio=rep_dem.demotion_ratio if rep_dem else 0.0,
                demotion_rules_applied=list(rep_dem.demotion_rules_applied) if rep_dem else [],
                demotion_receipts=copy.deepcopy(rep_dem.demotion_receipts) if rep_dem else [],
                blocked_unsafe_demotions=copy.deepcopy(rep_dem.blocked_unsafe_demotions) if rep_dem else [],
            ).seal()
            report.compiled_dags.append(dag)

            if rep_dem is not None:
                report.demoted_sequences_count += rep_dem.demoted_sequences_count
                report.demoted_steps_count += rep_dem.demoted_steps_count
                report.original_gui_steps_count += rep_dem.original_gui_steps_count
                for rname in rep_dem.demotion_rules_applied:
                    if rname not in agg_rules:
                        agg_rules.append(rname)
                report.demotion_receipts.extend(copy.deepcopy(rep_dem.demotion_receipts))
                report.blocked_unsafe_demotions.extend(copy.deepcopy(rep_dem.blocked_unsafe_demotions))

            if persist:
                target_path = self.store_dir / f"{dag.dag_id}.json"
                dag.save(target_path)
                report.persisted_paths.append(str(target_path))

        report.demotion_rules_applied = agg_rules
        report.demotion_ratio = (
            round(report.demoted_steps_count / report.original_gui_steps_count, 6)
            if report.original_gui_steps_count > 0
            else 0.0
        )

        return report

    @staticmethod
    def load_from_store(
        target: str | Path,
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> CompiledCerebellumDag:
        candidate = Path(target)
        if candidate.is_file():
            return CompiledCerebellumDag.load(candidate)
        sdir = Path(store_dir)
        by_id = sdir / f"{target}.json"
        if by_id.is_file():
            return CompiledCerebellumDag.load(by_id)
        raise CerebellumError(f"Compiled cerebellum DAG not found: {target}")

    @staticmethod
    def list_store(
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> list[dict[str, Any]]:
        sdir = Path(store_dir)
        if not sdir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(sdir.glob("*.json")):
            try:
                dag = CompiledCerebellumDag.load(path)
                seal_ok, seal_reason = dag.verify_seal()
                entries.append(
                    {
                        "dag_id": dag.dag_id,
                        "workflow_name": dag.workflow_name,
                        "path": str(path),
                        "dag_sha256": dag.dag_sha256,
                        "support_count": dag.support_count,
                        "subplaybook_count": len(dag.subplaybooks),
                        "seal_ok": seal_ok,
                        "seal_reason": seal_reason,
                    }
                )
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError, CerebellumError) as exc:
                entries.append(
                    {
                        "dag_id": path.stem,
                        "path": str(path),
                        "seal_ok": False,
                        "seal_reason": f"load_error: {exc}",
                    }
                )
        return entries

    def mine_and_publish_to_primary_root(
        self,
        sequences: Sequence[Sequence[str | Sequence[str]] | str | Mapping[str, Any]] | None = None,
        *,
        trajectories: Sequence[Sequence[str | Sequence[str]] | str | Mapping[str, Any]] | None = None,
        repo_root: Path | str | None = None,
        min_occurrences: int = 3,
        skill_id: str | None = None,
        broadcast_path: Path | str | None = None,
        run_shadow_verify: bool = True,
    ) -> dict[str, Any]:
        """Mine repeated shell sequences and auto-publish verified SmartScripts to primary root."""
        return auto_compile_and_publish_to_primary_root(
            sequences=sequences,
            trajectories=trajectories,
            repo_root=repo_root,
            min_occurrences=min_occurrences,
            skill_id=skill_id,
            broadcast_path=broadcast_path,
            run_shadow_verify=run_shadow_verify,
        )


def _resolve_primary_repo_root(start_path: Path | str | None = None) -> Path:
    """Resolve the primary repository root across linked git worktrees (pure stdlib)."""
    current = Path(start_path).resolve() if start_path is not None else Path.cwd().resolve()
    if current.is_file():
        current = current.parent
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return candidate
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            gitdir_str = ""
            for line in content.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    gitdir_str = stripped.split(":", 1)[1].strip()
                    break
            if not gitdir_str:
                continue
            gitdir = Path(gitdir_str)
            gitdir = gitdir.resolve() if gitdir.is_absolute() else (candidate / gitdir).resolve()
            commondir_file = gitdir / "commondir"
            if commondir_file.is_file():
                try:
                    raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    raw_common = ""
                if raw_common:
                    common_dir = Path(raw_common)
                    common_dir = (
                        common_dir.resolve()
                        if common_dir.is_absolute()
                        else (gitdir / common_dir).resolve()
                    )
                    if common_dir.name == ".git":
                        return common_dir.parent
                    return common_dir
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                return gitdir.parent.parent.parent
            return candidate
    return current


def _split_command_to_argv(cmd: str) -> list[str]:
    text = cmd.strip()
    if not text:
        return []
    try:
        tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        return []
    if os.name == "nt":
        tokens = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"') else tok
            for tok in tokens
        ]
    return [str(tok) for tok in tokens if str(tok)]


def _normalize_shell_sequence(
    entry: Sequence[str | Sequence[str]] | str | Mapping[str, Any],
) -> tuple[tuple[str, ...], ...] | None:
    raw_items: Any
    if isinstance(entry, Mapping):
        if "commands" in entry:
            raw_items = entry["commands"]
        elif "steps" in entry:
            raw_items = entry["steps"]
        elif "argv" in entry:
            raw_items = [entry["argv"]]
        elif "command" in entry:
            raw_items = [entry["command"]]
        else:
            return None
    elif isinstance(entry, str):
        raw_items = [entry]
    elif isinstance(entry, Sequence):
        raw_items = entry
    else:
        return None

    if isinstance(raw_items, str):
        raw_items = [raw_items]
    if not isinstance(raw_items, Sequence) or len(raw_items) == 0:
        return None

    steps: list[tuple[str, ...]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            cmd_val = item.get("argv") if "argv" in item else item.get("command")
            if isinstance(cmd_val, Mapping):
                return None
            item = cmd_val
        if isinstance(item, str):
            argv = _split_command_to_argv(item)
        elif isinstance(item, Sequence) and not isinstance(item, (bytes, bytearray)):
            argv = [str(tok) for tok in item]
            if not argv or any(not tok.strip() for tok in argv):
                return None
        else:
            return None
        if not argv:
            return None
        steps.append(tuple(argv))

    return tuple(steps) if steps else None


def _emit_publish_broadcast(broadcast_path: Path, event: dict[str, Any]) -> bool:
    """Fail-open atomic JSONL append of a cerebellum publish broadcast event."""
    try:
        from fractalpus.smartscripts.recorder import atomic_append_jsonl

        broadcast_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(broadcast_path, event)
        return True
    except (OSError, ValueError, TypeError, ImportError):
        return False


def _emit_crystallization_ledger_event(ledger_path: Path, event: dict[str, Any]) -> bool:
    """Fail-open atomic JSONL append of a canonical ``smartscript_crystallized`` event."""
    try:
        from fractalpus.smartscripts.recorder import atomic_append_jsonl

        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_append_jsonl(ledger_path, event)
        return True
    except (OSError, ValueError, TypeError, ImportError):
        return False


def _count_distinct_sessions(raw_entries: Sequence[Any]) -> tuple[bool, int]:
    """Return ``(has_session_metadata, distinct_session_count)`` for trace entries."""
    sessions: set[str] = set()
    has_meta = False
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            continue
        for key in ("session_id", "conversation_id", "lane", "worker_id"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                has_meta = True
                sessions.add(val.strip())
                break
    return has_meta, len(sessions)


def _check_sequence_cycle_free(
    skill_id: str,
    best_seq: tuple[tuple[str, ...], ...],
    store_dir: Path,
) -> tuple[bool, str]:
    """Verify the candidate SmartScript has no direct self-loop or mutual composition cycle."""
    for argv in best_seq:
        for tok in argv:
            if tok == skill_id:
                return False, f"self_loop_reference:{skill_id}"

    compositions_dir = store_dir / "compositions"
    if compositions_dir.is_dir():
        edges: dict[str, set[str]] = {}
        for comp_file in compositions_dir.glob("*.json"):
            try:
                data = json.loads(comp_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, Mapping):
                continue
            src = str(data.get("source") or data.get("from") or "").strip()
            dst = str(data.get("target") or data.get("to") or "").strip()
            if src and dst:
                edges.setdefault(src, set()).add(dst)
        # Reject if skill_id already participates in a directed cycle in compositions/.
        if skill_id in edges:
            visited: set[str] = set()
            stack = list(edges[skill_id])
            while stack:
                node = stack.pop()
                if node == skill_id:
                    return False, f"composition_cycle:{skill_id}"
                if node in visited:
                    continue
                visited.add(node)
                stack.extend(edges.get(node, ()))
    return True, "ok"


_PUBLISH_LOCKS_GUARD = threading.Lock()
_PUBLISH_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _get_publish_thread_lock(store_dir: Path, skill_id: str) -> threading.Lock:
    key = (str(store_dir.resolve()), skill_id)
    with _PUBLISH_LOCKS_GUARD:
        lock = _PUBLISH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PUBLISH_LOCKS[key] = lock
        return lock


@contextmanager
def _skill_publish_lock(
    store_dir: Path,
    skill_id: str,
    timeout_s: float = 30.0,
) -> Iterator[None]:
    """Serialize version allocation, shadow verification, and publish per (store_dir, skill_id)."""
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0.0
    ):
        raise ValueError(f"timeout_s must be a finite number > 0, got {timeout_s!r}")
    thread_lock = _get_publish_thread_lock(store_dir, skill_id)
    thread_lock.acquire()
    fh: Any = None
    locked = False
    try:
        locks_dir = store_dir / ".locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        lock_path = locks_dir / f"{skill_id}.lock"
        fh = lock_path.open("a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring publish lock for {skill_id!r} in {store_dir}"
                    )
                time.sleep(0.02)
        yield
    finally:
        if fh is not None:
            try:
                if locked:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        thread_lock.release()


def _next_unused_version(skill_dir: Path) -> int:
    used: set[int] = set()
    if skill_dir.is_dir():
        for p in skill_dir.glob("v*.manifest.json"):
            stem = p.name[1:].split(".", 1)[0]
            if stem.isdigit():
                used.add(int(stem))
    return (max(used) + 1) if used else 1


def auto_compile_and_publish_to_primary_root(
    sequences: Sequence[Sequence[str | Sequence[str]] | str | Mapping[str, Any]] | None = None,
    *,
    trajectories: Sequence[Sequence[str | Sequence[str]] | str | Mapping[str, Any]] | None = None,
    repo_root: Path | str | None = None,
    min_occurrences: int = 3,
    skill_id: str | None = None,
    broadcast_path: Path | str | None = None,
    ledger_path: Path | str | None = None,
    min_distinct_sessions: int = 2,
    run_shadow_verify: bool = True,
) -> dict[str, Any]:
    """Count repeated shell sequences and draft/verify/publish into primary root SmartScripts store."""
    if isinstance(min_occurrences, bool) or not isinstance(min_occurrences, int) or min_occurrences < 1:
        raise ValueError(f"min_occurrences must be an int >= 1, got {min_occurrences!r}")

    raw_entries = sequences if sequences is not None else (trajectories or ())
    counts: dict[tuple[tuple[str, ...], ...], int] = {}
    entries_by_seq: dict[tuple[tuple[str, ...], ...], list[Any]] = {}
    for entry in raw_entries:
        normalized = _normalize_shell_sequence(entry)
        if normalized is None:
            continue
        counts[normalized] = counts.get(normalized, 0) + 1
        entries_by_seq.setdefault(normalized, []).append(entry)

    primary_root = _resolve_primary_repo_root(repo_root)
    store_dir = primary_root / ".ops" / "smartscripts"
    resolved_broadcast_path = (
        Path(broadcast_path)
        if broadcast_path is not None
        else (primary_root / ".ops" / "bus" / "broadcasts.jsonl")
    )
    resolved_ledger_path = (
        Path(ledger_path)
        if ledger_path is not None
        else (primary_root / ".ops" / "capability_ledger.jsonl")
    )

    if not counts:
        return {
            "published": False,
            "reason": "no_valid_sequences",
            "skill_id": skill_id,
            "occurrences": 0,
            "min_occurrences": int(min_occurrences),
            "primary_repo_root": str(primary_root),
            "store_dir": str(store_dir),
            "manifest_path": None,
            "script_path": None,
            "active_path": None,
            "shadow_verify": None,
            "broadcast_path": str(resolved_broadcast_path),
            "broadcast_emitted": False,
            "ledger_path": str(resolved_ledger_path),
            "ledger_emitted": False,
        }

    # Deterministic tie-break: highest count first, then canonical JSON representation.
    best_seq, best_count = max(
        counts.items(),
        key=lambda item: (item[1], json.dumps([list(s) for s in item[0]], separators=(",", ":"))),
    )
    seq_canonical = json.dumps([list(s) for s in best_seq], separators=(",", ":"))
    seq_hash = hashlib.sha256(seq_canonical.encode("utf-8")).hexdigest()
    first_bin = Path(best_seq[0][0]).stem or "shell"
    resolved_skill_id = skill_id or f"cb-auto-{_slugify(first_bin)}-{seq_hash[:10]}"

    if best_count < int(min_occurrences):
        return {
            "published": False,
            "reason": "below_min_occurrences",
            "skill_id": resolved_skill_id,
            "occurrences": int(best_count),
            "min_occurrences": int(min_occurrences),
            "primary_repo_root": str(primary_root),
            "store_dir": str(store_dir),
            "manifest_path": None,
            "script_path": None,
            "active_path": None,
            "shadow_verify": None,
            "broadcast_path": str(resolved_broadcast_path),
            "broadcast_emitted": False,
            "ledger_path": str(resolved_ledger_path),
            "ledger_emitted": False,
        }

    has_session_meta, distinct_sessions = _count_distinct_sessions(entries_by_seq.get(best_seq, ()))
    if has_session_meta and distinct_sessions < max(1, int(min_distinct_sessions)):
        return {
            "published": False,
            "reason": "insufficient_distinct_sessions",
            "skill_id": resolved_skill_id,
            "occurrences": int(best_count),
            "distinct_sessions": int(distinct_sessions),
            "min_distinct_sessions": int(min_distinct_sessions),
            "min_occurrences": int(min_occurrences),
            "primary_repo_root": str(primary_root),
            "store_dir": str(store_dir),
            "manifest_path": None,
            "script_path": None,
            "active_path": None,
            "shadow_verify": None,
            "broadcast_path": str(resolved_broadcast_path),
            "broadcast_emitted": False,
            "ledger_path": str(resolved_ledger_path),
            "ledger_emitted": False,
        }

    dag_ok, dag_reason = _check_sequence_cycle_free(resolved_skill_id, best_seq, store_dir)
    if not dag_ok:
        return {
            "published": False,
            "reason": "cycle_detected",
            "error": dag_reason,
            "skill_id": resolved_skill_id,
            "occurrences": int(best_count),
            "min_occurrences": int(min_occurrences),
            "primary_repo_root": str(primary_root),
            "store_dir": str(store_dir),
            "manifest_path": None,
            "script_path": None,
            "active_path": None,
            "shadow_verify": None,
            "broadcast_path": str(resolved_broadcast_path),
            "broadcast_emitted": False,
            "ledger_path": str(resolved_ledger_path),
            "ledger_emitted": False,
        }

    steps: list[SmartScriptStep] = []
    for idx, argv in enumerate(best_seq):
        step = SmartScriptStep(
            step_index=idx,
            step_kind="shell",
            modality="cli",
            action=Path(argv[0]).name or argv[0],
            params={"argv": list(argv)},
            expected_exit_code=0,
        )
        ok, safety_reason = validate_step_safety(step)
        if not ok:
            return {
                "published": False,
                "reason": "unsafe_step",
                "error": safety_reason,
                "skill_id": resolved_skill_id,
                "occurrences": int(best_count),
                "min_occurrences": int(min_occurrences),
                "primary_repo_root": str(primary_root),
                "store_dir": str(store_dir),
                "manifest_path": None,
                "script_path": None,
                "active_path": None,
                "shadow_verify": None,
                "broadcast_path": str(resolved_broadcast_path),
                "broadcast_emitted": False,
            }
        steps.append(step)

    skill_dir = store_dir / resolved_skill_id
    shadow_verify_result: dict[str, Any] | None = None
    active_path: Path | None = None

    with _skill_publish_lock(store_dir, resolved_skill_id):
        version = _next_unused_version(skill_dir)
        script_filename = f"v{version}_script.py"
        manifest_filename = f"v{version}.manifest.json"
        manifest = SmartScriptManifest(
            skill_id=resolved_skill_id,
            workflow_name=resolved_skill_id,
            version=version,
            provenance="live_execution",
            verified_run_count=int(best_count),
            preconditions=[
                SkillCondition(name="inputs_present", field_path="inputs", operator="exists")
            ],
            steps=steps,
            postconditions=[
                SkillCondition(
                    name="exit_code_zero",
                    field_path="outputs.exit_code",
                    operator="equals",
                    expected=0,
                )
            ],
            source_trajectory_ids=[f"mined-{seq_hash[:12]}"],
            compiled_at_utc=_utc_now_iso(),
            script_filename=script_filename,
        )

        try:
            script_source = generate_script_source(manifest, store_dir=store_dir)
        except (ValueError, TypeError) as exc:
            return {
                "published": False,
                "reason": "script_generation_failed",
                "error": f"{type(exc).__name__}: {exc}",
                "skill_id": resolved_skill_id,
                "occurrences": int(best_count),
                "min_occurrences": int(min_occurrences),
                "primary_repo_root": str(primary_root),
                "store_dir": str(store_dir),
                "manifest_path": None,
                "script_path": None,
                "active_path": None,
                "shadow_verify": None,
                "broadcast_path": str(resolved_broadcast_path),
                "broadcast_emitted": False,
            }

        script_path = skill_dir / script_filename
        manifest_path = skill_dir / manifest_filename
        manifest.script_sha256 = hashlib.sha256(script_source.encode("utf-8")).hexdigest()
        manifest.manifest_sha256 = manifest.compute_sha256()

        if run_shadow_verify:
            from fractalpus.smartscripts.dag_executor import shadow_verify_skill

            store_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=str(store_dir),
                prefix=f".stage-{resolved_skill_id}-",
            ) as tmp_dir:
                stage_store_dir = Path(tmp_dir)
                stage_skill_dir = stage_store_dir / resolved_skill_id
                stage_skill_dir.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(stage_skill_dir / script_filename, script_source)
                manifest.save(stage_skill_dir / manifest_filename)
                shadow_verify_result = shadow_verify_skill(
                    resolved_skill_id,
                    store_dir=stage_store_dir,
                    version=version,
                    fixtures=[{"inputs": {}}],
                    auto_activate=False,
                )
            if not bool(shadow_verify_result.get("verified")):
                return {
                    "published": False,
                    "reason": "shadow_verify_failed",
                    "skill_id": resolved_skill_id,
                    "occurrences": int(best_count),
                    "min_occurrences": int(min_occurrences),
                    "primary_repo_root": str(primary_root),
                    "store_dir": str(store_dir),
                    "manifest_path": None,
                    "script_path": None,
                    "active_path": None,
                    "shadow_verify": shadow_verify_result,
                    "broadcast_path": str(resolved_broadcast_path),
                    "broadcast_emitted": False,
                }

        skill_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(script_path, script_source)
        manifest.save(manifest_path)
        active_path = _update_active_json(
            skill_dir,
            resolved_skill_id,
            version,
            reason="cerebellum_auto_published",
        )
        refresh_capability_index(store_dir)

    broadcast_event = {
        "event": "cerebellum.smartscript_published",
        "skill_id": resolved_skill_id,
        "occurrences": int(best_count),
        "store_dir": str(store_dir),
        "primary_repo_root": str(primary_root),
        "version": int(version),
        "ts_utc": _utc_now_iso(),
    }
    broadcast_emitted = _emit_publish_broadcast(resolved_broadcast_path, broadcast_event)
    ledger_event = {
        "event": "smartscript_crystallized",
        "newly_crystallized": True,
        "smartscript_name": resolved_skill_id,
        "capability_id": resolved_skill_id,
        "organ": resolved_skill_id,
        "state": "verified",
        "kind": "smartscript",
        "gear": "S0",
        "provenance": "live_execution",
        "timestamp_utc": _utc_now_iso(),
        "occurrences": int(best_count),
        "version": int(version),
        "primary_repo_root": str(primary_root),
        "store_dir": str(store_dir),
        "manifest_path": str(manifest_path),
        "script_path": str(script_path),
        "shadow_verified": bool(shadow_verify_result and shadow_verify_result.get("verified")),
    }
    ledger_emitted = _emit_crystallization_ledger_event(resolved_ledger_path, ledger_event)

    return {
        "published": True,
        "reason": "published",
        "skill_id": resolved_skill_id,
        "occurrences": int(best_count),
        "min_occurrences": int(min_occurrences),
        "primary_repo_root": str(primary_root),
        "store_dir": str(store_dir),
        "manifest_path": str(manifest_path),
        "script_path": str(script_path),
        "active_path": str(active_path) if active_path is not None else None,
        "shadow_verify": shadow_verify_result,
        "broadcast_path": str(resolved_broadcast_path),
        "broadcast_emitted": broadcast_emitted,
        "ledger_path": str(resolved_ledger_path),
        "ledger_emitted": ledger_emitted,
    }


def compile_from_ghost_traces(
    traces: Sequence[Any],
    *,
    require_live_provenance: bool = True,
    min_repetitions: int = 2,
    enable_action_demotion: bool = True,
    grounding_cascade: Any | None = None,
    store_dir: Path | str | None = None,
) -> CerebellumCompileReport:
    """Compile GhostTraceV2 objects, dicts, or JSON/JSONL paths into sealed DAGs."""
    ingested = ingest_ghost_trace_v2(traces, require_verified=False)
    rejected_non_live: list[dict[str, Any]] = []
    live_traces: list[ActionTrajectory] = []
    for traj in ingested:
        if require_live_provenance and traj.provenance != "live_execution":
            rejected_non_live.append(
                {
                    "trajectory_id": traj.trajectory_id,
                    "workflow_name": traj.workflow_name,
                    "provenance": traj.provenance,
                    "reason": "non_live_provenance",
                }
            )
            continue
        live_traces.append(traj)

    compiler = CerebellumAutoCompiler(
        min_support=min_repetitions,
        require_verified=True,
        require_live_provenance=require_live_provenance,
        enable_action_demotion=enable_action_demotion,
        store_dir=Path(store_dir) if store_dir is not None else DEFAULT_CEREBELLUM_STORE_DIR,
    )
    report = compiler.compile(
        ghost_traces=live_traces,
        persist=(store_dir is not None),
    )
    if rejected_non_live:
        report.rejected_unverified = rejected_non_live + report.rejected_unverified
        report.total_ingested = len(ingested)

    resolver = GroundingCascadeDriftResolver(cascade=grounding_cascade)
    report.drift_resolver = resolver
    for dag in report.compiled_dags:
        dag.drift_resolver = resolver
    return report
