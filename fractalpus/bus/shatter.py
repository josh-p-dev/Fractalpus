"""Bus command cell: ``fractalpus bus shatter`` (AST-disjoint wave compiler wrapper)."""

from __future__ import annotations

import argparse
import fnmatch
import glob
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.bus.merkle_s0 import (
    MerkleProvenanceChain,
    shatter_graph_s0,
    verify_lanes_disjoint_s0,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit canonical 2-event DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, RuntimeError):
        return None
    organ_id = "fractalpus.bus.shatter"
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
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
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
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return None


def _stage_json(target: Path, payload: Any) -> Path:
    """Prepare a complete, durable sibling file before publishing either JSON output."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return tmp_path


def _resolve_wave_id(repo_root: Path, explicit: str = "") -> str:
    """Resolve active wave ID: explicit -> env -> .ops/MISSION.json -> 'rev57'."""
    cleaned_explicit = str(explicit or "").strip()
    if cleaned_explicit:
        return cleaned_explicit

    env_wave = str(os.environ.get("FRACTALPUS_WAVE_ID", "") or "").strip()
    if env_wave:
        return env_wave

    mission_path = Path(repo_root) / ".ops" / "MISSION.json"
    if mission_path.is_file():
        try:
            mission = json.loads(mission_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            mission = None
        if isinstance(mission, Mapping):
            active_wave = mission.get("active_wave")
            if isinstance(active_wave, Mapping):
                mission_wave = str(active_wave.get("wave") or "").strip()
                if mission_wave:
                    return mission_wave

    return "rev57"


def _is_within_root(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_and_normalize_token(root: Path, raw_token: str) -> str:
    """Validate a single scope token against traversal/escape and return repo-relative POSIX pattern."""
    token = raw_token.strip()
    slash_norm = token.replace("\\", "/")
    if any(part == ".." for part in slash_norm.split("/")):
        raise ValueError(f"Scope path traversal ('..') is not allowed: {raw_token!r}")

    is_abs = (
        Path(token).is_absolute()
        or token.startswith(("/", "\\"))
        or bool(_WIN_DRIVE_RE.match(token))
    )
    if is_abs:
        if glob.has_magic(slash_norm):
            root_posix = root.as_posix().rstrip("/")
            cmp_slash = slash_norm.lower() if os.name == "nt" else slash_norm
            cmp_root = root_posix.lower() if os.name == "nt" else root_posix
            if cmp_slash == cmp_root or cmp_slash.startswith(cmp_root + "/"):
                rel = slash_norm[len(root_posix):].lstrip("/")
                if not rel:
                    raise ValueError(f"Scope glob cannot target repository root directly: {raw_token!r}")
                return rel
            raise ValueError(f"Scope path escapes repo_root ({root.as_posix()}): {raw_token!r}")
        resolved = Path(token).resolve()
        if not _is_within_root(root, resolved):
            raise ValueError(f"Scope path escapes repo_root ({root.as_posix()}): {raw_token!r}")
        rel_posix = resolved.relative_to(root).as_posix()
        return rel_posix

    parts = [p for p in slash_norm.split("/") if p and p != "."]
    if not parts:
        raise ValueError(f"Invalid empty scope path: {raw_token!r}")
    return "/".join(parts)


def expand_scope_globs(
    repo_root: Path,
    scope: Sequence[str] | None,
    *,
    emit_ledger: bool = True,
) -> list[str] | None:
    """Expand repeatable or comma-separated repo-relative paths/globs to existing POSIX paths.

    Returns ``None`` when ``scope`` is empty/None (meaning compile the whole repo).
    Raises ``ValueError`` for path traversal (``..``) or paths escaping ``repo_root``.
    """
    if not scope:
        return None

    raw_tokens: list[str] = []
    for entry in scope:
        if entry is None:
            continue
        for part in str(entry).split(","):
            cleaned = part.strip()
            if cleaned:
                raw_tokens.append(cleaned)

    if not raw_tokens:
        return []

    root = Path(repo_root).resolve()
    from fractalpus.architect.contention_radar import SKIP_DIRS

    matched: set[str] = set()

    def _is_skipped_rel(rel_posix: str) -> bool:
        parts = rel_posix.split("/")[:-1]
        return any(part in SKIP_DIRS for part in parts)

    for raw_token in raw_tokens:
        rel_pattern = _validate_and_normalize_token(root, raw_token)
        # Python 3.12's Path.glob("dir/**") yields directories only, not nested files.
        if rel_pattern.endswith("/**"):
            base_pattern = rel_pattern[:-3]
            if base_pattern and not glob.has_magic(base_pattern):
                rel_pattern = base_pattern
            else:
                rel_pattern = f"{rel_pattern}/*"
        elif rel_pattern == "**":
            rel_pattern = "**/*"
        if glob.has_magic(rel_pattern):
            for candidate in root.glob(rel_pattern):
                if not candidate.is_file():
                    continue
                resolved = candidate.resolve()
                if not _is_within_root(root, resolved):
                    raise ValueError(
                        f"Scope glob matched file escaping repo_root ({root.as_posix()}): {candidate}"
                    )
                rel_posix = resolved.relative_to(root).as_posix()
                if not _is_skipped_rel(rel_posix):
                    matched.add(rel_posix)
        else:
            candidate = root / rel_pattern
            if candidate.is_file():
                resolved = candidate.resolve()
                if not _is_within_root(root, resolved):
                    raise ValueError(
                        f"Scope path escapes repo_root ({root.as_posix()}): {raw_token!r}"
                    )
                matched.add(resolved.relative_to(root).as_posix())
            elif candidate.is_dir():
                for child in candidate.rglob("*"):
                    if not child.is_file():
                        continue
                    resolved = child.resolve()
                    if not _is_within_root(root, resolved):
                        raise ValueError(
                            f"Scope directory matched file escaping repo_root ({root.as_posix()}): {child}"
                        )
                    rel_posix = resolved.relative_to(root).as_posix()
                    if not _is_skipped_rel(rel_posix):
                        matched.add(rel_posix)

    result = sorted(matched)
    if emit_ledger:
        _emit_bus_decision_effect(
            action="expand_scope_globs",
            effective=bool(result),
            consumer_id="fractalpus.bus.shatter.wave_compiler",
            activation_mechanism="fractalpus/bus/shatter.py:expand_scope_globs",
            before=f"patterns={len(raw_tokens)}",
            after=f"matched={len(result)}",
            receipt_id=f"shatter_scope:{len(raw_tokens)}:{len(result)}",
            ops_dir=root / ".ops",
            detail={"pattern_count": len(raw_tokens), "matched_count": len(result)},
        )
    return result


def _has_valid_publishable_lanes(report: Mapping[str, Any]) -> bool:
    manifest = report.get("bus_launch_manifest")
    if not isinstance(manifest, Mapping):
        return False
    lanes = manifest.get("conversations", manifest.get("missions"))
    if not isinstance(lanes, list) or not lanes:
        return False
    if not all(isinstance(lane, Mapping) for lane in lanes):
        return False
    lane_count = report.get("lane_count")
    return isinstance(lane_count, int) and not isinstance(lane_count, bool) and lane_count == len(lanes)


def _dispatch_error(root: Path, report: Mapping[str, Any]) -> str:
    """Fail closed on overlapping owned globs, cone conflicts, or unserialized imports."""
    from fractalpus.architect.wave_compiler import _extract_regex_import_edges
    from fractalpus.architect.wave_partitioner import _verify_all_lanes_disjoint

    if report.get("disjoint_verified") is not True or int(report.get("overlap_count") or 0) > 0:
        return f"Overlapping owned_globs reported (disjoint_verified={report.get('disjoint_verified')}, overlap_count={report.get('overlap_count')})"
    exec_dag = report.get("execution_dag")
    if isinstance(exec_dag, Mapping) and (
        exec_dag.get("disjoint_verified") is False or int(exec_dag.get("overlap_count") or 0) > 0
    ):
        return "ExecutionDAG reported overlapping owned_globs"

    audit = report.get("stage2_cone_audit") or {}
    if audit.get("safe_for_parallel_dispatch") is not True:
        detail = audit.get("error") or "unresolved cross-lane symbol edges or ownership overlap"
        return f"safe_for_parallel_dispatch is not True: {detail}"
    if audit.get("high_risk_pairs") or audit.get("conflict_pairs"):
        return "Conflict cone audit reported conflicting lanes despite a safe verdict"

    # The compiler also finds imports via a polyglot fallback outside the cone graph.
    manifest = report.get("bus_launch_manifest")
    if not isinstance(manifest, Mapping):
        return "Missing or invalid bus_launch_manifest"
    lanes = manifest.get("conversations")
    if not isinstance(lanes, list) or not lanes or not all(isinstance(ln, Mapping) for ln in lanes):
        return "Missing or invalid manifest conversations"
    if isinstance(exec_dag, Mapping) and isinstance(exec_dag.get("lanes"), list):
        dag_globs = {
            str(ln.get("slot") or ""): list(ln.get("owned_globs") or ())
            for ln in exec_dag["lanes"]
            if isinstance(ln, Mapping)
        }
        manifest_globs = {
            str(lane.get("slot") or ""): list(lane.get("owned_globs") or ())
            for lane in lanes
        }
        if dag_globs and dag_globs != manifest_globs:
            return "ExecutionDAG owned_globs disagree with manifest lane ownership"
    named_globs = [
        (str(lane.get("slot") or ""), [str(g) for g in (lane.get("owned_globs") or ())])
        for lane in lanes
    ]
    try:
        _verify_all_lanes_disjoint(named_globs)
    except ValueError as exc:
        return f"Overlapping owned_globs: {exc}"
    deps: dict[str, list[str]] = {}
    for lane in lanes:
        slot = str(lane.get("slot") or "").strip()
        if not slot:
            return "Lane missing non-empty slot identifier"
        if slot in deps:
            return "Duplicate lane slot or unknown dependency"
        raw_deps = lane.get("depends_on") or ()
        deps[slot] = [str(d) for d in raw_deps]
    if any(dep not in deps for ds in deps.values() for dep in ds):
        return "Duplicate lane slot or unknown dependency"
    try:
        order = TopologicalSorter(deps).static_order()
        predecessors: dict[str, set[str]] = {}
        for slot in order:
            predecessors[slot] = set(deps[slot])
            for dep in deps[slot]:
                predecessors[slot].update(predecessors[dep])
    except CycleError:
        return "Cyclic lane dependencies cannot serialize imports"
    if len(lanes) > 1 and report["stage2_contention"]["ast_edge_count"]:
        owner = {file: lane["slot"] for lane in lanes for file in lane["files"]}
        for src, dst in sorted(_extract_regex_import_edges(root, sorted(owner))):
            if owner[src] != owner[dst]:
                if owner[dst] not in predecessors[owner[src]]:
                    return f"Unserialized inter-lane import: {src} ({owner[src]}) imports {dst} ({owner[dst]})"
                return (
                    "Cross-lane import requires sequential depends_on ordering unsupported by "
                    f"concurrent bus launch: {src} ({owner[src]}) imports {dst} ({owner[dst]})"
                )
    return ""


def _constrain_scope(report: dict[str, Any], target_files: Sequence[str]) -> None:
    """Replace directory compression with the concrete scoped files on every surface."""
    from fractalpus.architect.wave_compiler import _render_lane_brief

    allowed = set(target_files)
    lanes = {
        lane["slot"]: lane
        for lane in report["stage0_strangler_lanes"] + report["micro_lanes"]
    }
    for lane in lanes.values():
        files = lane["files"]
        if not files or not allowed.issuperset(files) or any(map(glob.has_magic, files)):
            raise ValueError(f"Cannot express exact scoped ownership for {lane['slot']}")
        lane["owned_globs"] = list(files)
        lane["brief_markdown"] = _render_lane_brief(
            lane, epic_description=report["epic_description"], epic_issue=report["epic_issue"],
        )
    for conversation in report["bus_launch_manifest"]["conversations"]:
        lane = lanes[conversation["slot"]]
        conversation.update(owned_globs=lane["owned_globs"], brief_markdown=lane["brief_markdown"])
    for epic in report["board_apply_plan"]["epics"]:
        for issue in epic["sub_issues"]:
            lane = lanes[issue["key"]]
            issue.update(owned_globs=lane["owned_globs"], body=lane["brief_markdown"])
    if isinstance(report.get("execution_dag"), Mapping):
        from fractalpus.architect.wave_compiler import _build_execution_dag_from_report

        convs = report["bus_launch_manifest"]["conversations"]
        dag_meta = report["execution_dag"]
        report["execution_dag"] = _build_execution_dag_from_report(
            convs,
            disjoint_verified=bool(report.get("disjoint_verified", True)),
            overlap_count=int(report.get("overlap_count") or 0),
            stage2_cone_audit=report.get("stage2_cone_audit") or {},
            stage2_contention=report.get("stage2_contention") or {},
            native_meta={
                "engine": dag_meta.get("engine") or "python_fallback",
                "used_native": bool(dag_meta.get("used_native", False)),
                "elapsed_ms": dag_meta.get("elapsed_ms") or 0.0,
                "fallback_reason": dag_meta.get("fallback_reason"),
                "binary_sha256": dag_meta.get("binary_sha256"),
            },
        ).to_dict()


def _publish_wave(
    report: dict[str, Any], briefs_dir: Path, board_plan_out: str | Path | None,
    out_manifest: str | Path | None,
) -> None:
    from fractalpus.architect.wave_compiler import _atomic_write_text

    written = report["written_artifacts"]
    staged: dict[Path, tuple[str, Path]] = {}
    with ExitStack() as cleanup:
        for key, path in (("board_apply_plan", board_plan_out), ("bus_launch_manifest", out_manifest)):
            if path is None:
                continue
            target = Path(path).resolve()
            if target in staged or target.is_dir():
                raise ValueError(f"Expected distinct output files, got {target}")
            tmp = _stage_json(target, report[key])
            cleanup.callback(tmp.unlink, missing_ok=True)
            staged[target] = (key, tmp)

        briefs_dir.mkdir(mode=0o700)
        for lane in report["bus_launch_manifest"]["conversations"]:
            Path(lane["output_dir"]).mkdir(parents=True)
            brief = _atomic_write_text(Path(lane["brief_file"]), lane["brief_markdown"])
            written["briefs"].append(brief)
        for target, (key, tmp) in staged.items():
            os.replace(tmp, target)
            written[f"{key}_out"] = target.as_posix()
    repo_root_raw = (
        (report.get("bus_launch_manifest") or {}).get("repo_root")
        if isinstance(report.get("bus_launch_manifest"), Mapping)
        else None
    )
    ops_dir = (Path(repo_root_raw).resolve() / ".ops") if repo_root_raw else None
    _emit_bus_decision_effect(
        action="publish_wave",
        effective=bool(written.get("briefs") or staged),
        consumer_id="fractalpus.bus.shatter.wave_manifest",
        activation_mechanism="fractalpus/bus/shatter.py:_publish_wave",
        before=f"staged={len(staged)}",
        after=f"briefs={len(written.get('briefs') or ())},outputs={len(staged)}",
        receipt_id=f"shatter_pub:{report.get('wave_id') or 'wave'}:{len(written.get('briefs') or ())}",
        ops_dir=ops_dir,
        detail={
            "brief_count": len(written.get("briefs") or ()),
            "manifest_out": str(written.get("bus_launch_manifest_out") or ""),
        },
    )


def _emit_shatter_ledger_receipts(
    root: Path,
    report: Mapping[str, Any],
    *,
    resolved_wave_id: str,
    epic_issue: int | str | None,
    granularity: str,
    out_manifest: str | Path | None,
) -> dict[str, Any]:
    """Emit honest live capability ledger receipts for wave_compiler and voi_planner."""
    from fractalpus.smartscripts.recorder import emit_capability_ledger_event

    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    ledger_posix = ledger_path.as_posix()

    file_count = int(report.get("file_count") or 0)
    lane_count = int(report.get("lane_count") or 0)
    stage0_count = int(report.get("stage0_strangler_count") or 0)
    micro_count = int(report.get("micro_lane_count") or 0)
    disjoint_verified = bool(report.get("disjoint_verified", False))
    compile_succeeded = (
        report.get("ok") is True
        and report.get("disjoint_verified") is True
        and _has_valid_publishable_lanes(report)
    )
    written = report.get("written_artifacts") if isinstance(report.get("written_artifacts"), Mapping) else {}
    manifest_out = str(
        written.get("bus_launch_manifest_out")
        or (Path(out_manifest).resolve().as_posix() if out_manifest and compile_succeeded else "")
    )

    wc_receipt: dict[str, Any] = {
        "recorded": False,
        "ledger_path": ledger_posix,
        "execution_id": f"shatter_wc_{uuid.uuid4().hex[:12]}",
    }
    try:
        wc_inv = emit_capability_ledger_event(
            ledger_path,
            capability_id="wave_compiler",
            state="invoked",
            kind="organ",
            execution_id=wc_receipt["execution_id"],
            provenance="live_execution",
            detail={
                "wave_id": resolved_wave_id,
                "epic_issue": epic_issue,
                "granularity": granularity,
                "file_count": file_count,
            },
        )
        wc_receipt["invoked_event_id"] = wc_inv["event_id"]

        wc_final_state = (
            "effective"
            if compile_succeeded
            else "terminal_run"
        )
        wc_detail = {
            "wave_id": resolved_wave_id,
            "epic_issue": epic_issue,
            "lane_count": lane_count,
            "file_count": file_count,
            "stage0_strangler_count": stage0_count,
            "micro_lane_count": micro_count,
            "disjoint_verified": disjoint_verified,
            "manifest_out": manifest_out,
        }
        wc_final = emit_capability_ledger_event(
            ledger_path,
            capability_id="wave_compiler",
            state=wc_final_state,
            kind="organ",
            execution_id=wc_receipt["execution_id"],
            parent_event_id=wc_inv["event_id"],
            provenance="live_execution",
            detail=wc_detail,
        )
        wc_receipt["final_state"] = wc_final_state
        wc_receipt[f"{wc_final_state}_event_id"] = wc_final["event_id"]
        wc_receipt["detail"] = wc_detail
        wc_receipt["recorded"] = True
    except Exception as exc:  # noqa: BLE001
        wc_receipt.update(recorded=False, error=str(exc))

    stage1_voi = report.get("stage1_voi") if isinstance(report.get("stage1_voi"), Mapping) else {}
    selected_count = int(stage1_voi.get("selected_count") or 0)
    skipped_count = int(stage1_voi.get("skipped_count") or 0)
    token_reduction_pct = float(stage1_voi.get("token_reduction_pct") or 0.0)
    total_repo_tokens = int(stage1_voi.get("total_repo_tokens") or 0)
    selected_tokens = int(stage1_voi.get("selected_tokens") or 0)
    tokens_saved = max(0, total_repo_tokens - selected_tokens)

    voi_receipt: dict[str, Any] = {
        "recorded": False,
        "ledger_path": ledger_posix,
        "execution_id": f"shatter_voi_{uuid.uuid4().hex[:12]}",
    }
    try:
        voi_inv = emit_capability_ledger_event(
            ledger_path,
            capability_id="voi_planner",
            state="invoked",
            kind="organ",
            execution_id=voi_receipt["execution_id"],
            provenance="live_execution",
            detail={
                "wave_id": resolved_wave_id,
                "epic_issue": epic_issue,
                "file_count": file_count,
            },
        )
        voi_receipt["invoked_event_id"] = voi_inv["event_id"]

        voi_final_state = (
            "effective"
            if (compile_succeeded and (selected_count > 0 or skipped_count > 0))
            else "terminal_run"
        )
        voi_detail = {
            "wave_id": resolved_wave_id,
            "selected_count": selected_count,
            "skipped_count": skipped_count,
            "token_reduction_pct": token_reduction_pct,
            "tokens_saved": tokens_saved,
        }
        voi_final = emit_capability_ledger_event(
            ledger_path,
            capability_id="voi_planner",
            state=voi_final_state,
            kind="organ",
            execution_id=voi_receipt["execution_id"],
            parent_event_id=voi_inv["event_id"],
            provenance="live_execution",
            detail=voi_detail,
        )
        voi_receipt["final_state"] = voi_final_state
        voi_receipt[f"{voi_final_state}_event_id"] = voi_final["event_id"]
        voi_receipt["detail"] = voi_detail
        voi_receipt["recorded"] = True
    except Exception as exc:  # noqa: BLE001
        voi_receipt.update(recorded=False, error=str(exc))

    return {
        "wave_compiler": wc_receipt,
        "voi_planner": voi_receipt,
    }


def shatter_wave(
    repo_root: str | Path,
    *,
    epic_issue: int | str | None = None,
    scope: Sequence[str] | None = None,
    out_manifest: str | Path | None = None,
    board_plan_out: str | Path | None = None,
    parent_cid: str = "",
    granularity: str = "micro",
    epic_description: str = "",
    wave_id: str = "",
    budget_tokens: int | None = None,
    include_tests: bool = False,
    dry_run: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compile a provably AST-disjoint wave manifest and emit wave-stamped ledger receipts."""
    from fractalpus.architect.wave_compiler import compile_parallel_wave

    root = Path(repo_root).resolve()
    resolved_wave_id = _resolve_wave_id(root, wave_id)
    target_files = expand_scope_globs(
        root,
        scope,
        emit_ledger=bool(emit_ledger and not dry_run),
    )
    # Plan paths without letting the compiler write briefs or JSON before validation.
    briefs_dir = None if dry_run else Path(tempfile.gettempdir()) / f"shatter-{uuid.uuid4().hex}"

    report = compile_parallel_wave(
        root,
        epic_description=epic_description,
        target_files=target_files,
        epic_issue=epic_issue,
        parent_cid=parent_cid,
        granularity=granularity,
        budget_tokens=budget_tokens,
        briefs_dir=briefs_dir,
        dry_run=True,
        include_tests=include_tests,
        emit_ledger=False,
    )

    manifest = report.setdefault("bus_launch_manifest", {})
    manifest["repo_root"] = str(root.resolve())
    manifest["wave_id"] = resolved_wave_id
    metadata = manifest.setdefault("metadata", {})
    metadata["wave_id"] = resolved_wave_id
    metadata["cone_partitioning_mode"] = "wave_compiler_default_on"
    exec_dag = report.get("execution_dag")
    if isinstance(exec_dag, Mapping):
        metadata["execution_dag_engine"] = str(exec_dag.get("engine") or "python_fallback")
        metadata["used_native_architect"] = bool(exec_dag.get("used_native", False))
    s0_files: list[str] = []
    manifest_lanes = manifest.get("conversations")
    if isinstance(manifest_lanes, list):
        for ln in manifest_lanes:
            if isinstance(ln, Mapping):
                s0_files.extend(str(f) for f in (ln.get("files") or ()) if f)
    if not s0_files and target_files:
        s0_files = [str(f) for f in target_files]
    s0_graph = shatter_graph_s0(s0_files, repo_root=root if s0_files else None)
    s0_merkle_root = str(s0_graph.get("merkle_root") or "")
    report["merkle_root"] = s0_merkle_root
    report["s0_provenance"] = {
        "schema_version": s0_graph.get("schema_version"),
        "engine": s0_graph.get("engine"),
        "used_native": bool(s0_graph.get("used_native", False)),
        "elapsed_ms": float(s0_graph.get("elapsed_ms") or 0.0),
        "merkle_root": s0_merkle_root,
        "disjoint_verified": bool(s0_graph.get("disjoint_verified", False)),
    }
    metadata["merkle_root"] = s0_merkle_root
    metadata["s0_engine"] = str(s0_graph.get("engine") or "python_s0")
    from fractalpus.architect._conflict_cone_native_ipc import (
        shatter_disjoint_waves_ipc,
    )

    ipc_shatter = shatter_disjoint_waves_ipc(s0_files, [], repo_root=root, verify_parity=True)
    report["conflict_cone_ipc"] = {
        "engine": ipc_shatter["engine"],
        "used_native": bool(ipc_shatter["used_native"]),
        "verdict_verified_parity": bool(ipc_shatter["verdict_verified_parity"]),
        "fallback_reason": ipc_shatter["fallback_reason"],
        "partition_count": int(ipc_shatter["partition_count"]),
        "disjoint_verified": bool(ipc_shatter["disjoint_verified"]),
        "elapsed_ms": float(ipc_shatter["elapsed_ms"]),
    }
    metadata["conflict_cone_ipc_engine"] = str(ipc_shatter["engine"])
    arbiter_lanes = manifest_lanes if isinstance(manifest_lanes, list) else []
    disjoint_arbiter_s0 = arbitrate_lanes_disjoint_s0(arbiter_lanes, repo_root=root)
    report["disjoint_arbiter_s0"] = disjoint_arbiter_s0
    metadata["disjoint_arbiter_backend"] = str(
        disjoint_arbiter_s0.get("backend") or "python_fallback"
    )
    report["wave_id"] = resolved_wave_id
    report["dry_run"] = dry_run

    compile_succeeded = (
        report.get("ok") is True
        and report.get("disjoint_verified") is True
        and _has_valid_publishable_lanes(report)
    )
    if not compile_succeeded:
        report["ok"] = False
        if not report.get("error"):
            reasons: list[str] = []
            audit = report.get("stage2_cone_audit") or {}
            if audit.get("safe_for_parallel_dispatch") is False:
                reasons.append(_dispatch_error(root, report))
            if report.get("disjoint_verified") is not True:
                reasons.append("disjoint_verified is not True")
            if not _has_valid_publishable_lanes(report):
                reasons.append("no valid lanes compiled")
            if not reasons:
                reasons.append("wave compilation failed (ok=False)")
            report["error"] = "; ".join(reasons)
    else:
        if target_files is not None:
            _constrain_scope(report, target_files)
        error = _dispatch_error(root, report)
        if error:
            report.update(ok=False, error=error)
            compile_succeeded = False
        elif briefs_dir is not None:
            _publish_wave(report, briefs_dir, board_plan_out, out_manifest)

    if emit_ledger and not dry_run:
        report["shatter_ledger_receipts"] = _emit_shatter_ledger_receipts(
            root,
            report,
            resolved_wave_id=resolved_wave_id,
            epic_issue=epic_issue,
            granularity=granularity,
            out_manifest=out_manifest if compile_succeeded else None,
        )
    else:
        report["shatter_ledger_receipts"] = {
            "wave_compiler": {"recorded": False, "skipped": True},
            "voi_planner": {"recorded": False, "skipped": True},
        }

    return report


def _normalize_path_token(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    norm = posixpath.normpath(text)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.rstrip("/") if norm not in ("", "/") else norm


def _normalize_lane_specs(items: Sequence[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(items, start=1):
        if not isinstance(raw, Mapping):
            normalized.append(
                {
                    "slot": f"slice-{idx}",
                    "owned_globs": [],
                    "files": [],
                    "dependencies": [],
                    "role": "",
                    "pr_number": None,
                    "_invalid_errors": [
                        {
                            "type": "invalid_lane_spec",
                            "index": idx,
                            "detail": f"Expected mapping, got {type(raw).__name__}",
                        }
                    ],
                }
            )
            continue
        slot = ""
        for key in ("slice_id", "slot", "lane_id", "id"):
            val = str(raw.get(key) or "").strip()
            if val:
                slot = val
                break
        if not slot:
            slot = f"slice-{idx}"
        invalid_errors: list[dict[str, Any]] = []
        owned_globs: list[str] = []
        for g in raw.get("owned_globs") or ():
            raw_str = str(g or "").strip()
            if not raw_str:
                continue
            norm_g = _normalize_path_token(raw_str)
            if not norm_g:
                invalid_errors.append({"type": "invalid_path", "path": raw_str, "slot": slot})
            else:
                owned_globs.append(norm_g)
        files: list[str] = []
        for f in raw.get("files") or ():
            raw_str = str(f or "").strip()
            if not raw_str:
                continue
            norm_f = _normalize_path_token(raw_str)
            if not norm_f:
                invalid_errors.append({"type": "invalid_path", "path": raw_str, "slot": slot})
            else:
                files.append(norm_f)
        raw_deps = raw.get("dependencies") if raw.get("dependencies") is not None else raw.get("depends_on")
        dependencies = [str(d).strip() for d in (raw_deps or ()) if str(d or "").strip()]
        pr_raw = raw.get("pr_number") if raw.get("pr_number") is not None else raw.get("pr")
        entry: dict[str, Any] = {
            "slot": slot,
            "owned_globs": owned_globs if owned_globs else list(files),
            "files": files,
            "dependencies": dependencies,
            "role": str(raw.get("role") or "").strip(),
            "pr_number": pr_raw,
        }
        if invalid_errors:
            entry["_invalid_errors"] = invalid_errors
        normalized.append(entry)
    return normalized


def _format_cmd_display(argv: Sequence[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(list(argv))
    return shlex.join(argv)


def _norm_wt_path(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str)).casefold()


def _list_registered_worktrees(repo_root: Path) -> set[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError:
        return set()
    if proc.returncode != 0:
        return set()
    registered: set[str] = set()
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            wt = line[len("worktree "):].strip()
            if wt:
                registered.add(_norm_wt_path(wt))
    return registered


def _local_branch_exists(repo_root: Path, branch: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError:
        return False
    return proc.returncode == 0


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Conservative glob overlap check replacing pruned specialization._helpers."""
    import fnmatch

    a = str(glob_a or "").replace("\\", "/").lstrip("./").strip()
    b = str(glob_b or "").replace("\\", "/").lstrip("./").strip()
    if not a or not b:
        return False
    if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
        return True
    pa = a.split("*")[0].rstrip("/")
    pb = b.split("*")[0].rstrip("/")
    if not pa or not pb:
        return True
    return pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


def resolve_disjoint_glob_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the compiled Blood S0 ``disjoint_glob_s0`` binary if present."""
    env_bin = str(os.environ.get("FRACTALPUS_DISJOINT_GLOB_S0_BIN") or "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_names = (
        ("disjoint_glob_s0.exe", "disjoint_glob_s0")
        if os.name == "nt"
        else ("disjoint_glob_s0", "disjoint_glob_s0.exe")
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    pkg_root = Path(__file__).resolve().parents[2]
    if pkg_root not in search_roots:
        search_roots.append(pkg_root)

    for root in search_roots:
        crate_dir = root / "fractalpus-native" / "disjoint_glob_s0"
        for base_dir in (crate_dir / "build", crate_dir):
            for name in exe_names:
                candidate = base_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _has_glob_wildcards(pattern: str) -> bool:
    return any(ch in pattern for ch in ("*", "?", "["))


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern supporting ``**``, ``*``, and ``?`` into a regex."""
    i = 0
    n = len(pattern)
    parts: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts))


def _literal_prefix(pattern: str) -> str:
    idx = len(pattern)
    for ch in ("*", "?", "["):
        pos = pattern.find(ch)
        if pos != -1 and pos < idx:
            idx = pos
    return pattern[:idx].rstrip("/")


def _literal_suffix(pattern: str) -> str:
    last_wild = max(pattern.rfind("*"), pattern.rfind("?"), pattern.rfind("]"))
    if last_wild == -1:
        return pattern
    return pattern[last_wild + 1 :]


def _glob_matches_path(pattern: str, path: str) -> bool:
    if not pattern or not path:
        return False
    if not _has_glob_wildcards(pattern):
        return pattern == path or path.startswith(pattern + "/")
    if _glob_to_regex(pattern).match(path):
        return True
    return fnmatch.fnmatchcase(path, pattern)


def _patterns_overlap_s0(pat_a: str, pat_b: str) -> bool:
    if not pat_a or not pat_b:
        return False
    if pat_a == pat_b:
        return True
    a_wild = _has_glob_wildcards(pat_a)
    b_wild = _has_glob_wildcards(pat_b)
    if not a_wild and not b_wild:
        return pat_a.startswith(pat_b + "/") or pat_b.startswith(pat_a + "/")
    if a_wild and not b_wild:
        if _glob_matches_path(pat_a, pat_b):
            return True
        pa = _literal_prefix(pat_a)
        return bool(pa) and (pa == pat_b or pa.startswith(pat_b + "/"))
    if b_wild and not a_wild:
        if _glob_matches_path(pat_b, pat_a):
            return True
        pb = _literal_prefix(pat_b)
        return bool(pb) and (pb == pat_a or pb.startswith(pat_a + "/"))
    if _glob_matches_path(pat_a, pat_b) or _glob_matches_path(pat_b, pat_a):
        return True
    pa = _literal_prefix(pat_a)
    pb = _literal_prefix(pat_b)
    if pa and pb and not (pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")):
        return False
    sa = _literal_suffix(pat_a)
    sb = _literal_suffix(pat_b)
    return not (sa and sb and not (sa.endswith(sb) or sb.endswith(sa)))


def _arbitrate_lanes_python_s0(
    norm_lanes: Sequence[Mapping[str, Any]],
    norm_locks: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    """Pure-Python parity-matched Stage-0 disjoint-glob and merge-conflict arbiter."""
    overlaps: list[dict[str, Any]] = []
    lock_conflicts: list[dict[str, Any]] = []
    predicted_merge_conflicts: list[dict[str, Any]] = []
    seen_merge_keys: set[tuple[str, str, str, str]] = set()
    seen_overlap_keys: set[tuple[str, str, str, tuple[str, ...]]] = set()
    seen_lock_keys: set[tuple[str, str, str]] = set()

    def _add_overlap(kind: str, path: str, other_path: str, lanes_involved: Sequence[str]) -> None:
        sorted_lanes = sorted(str(x) for x in lanes_involved)
        key = (kind, path, other_path, tuple(sorted_lanes))
        if key in seen_overlap_keys:
            return
        seen_overlap_keys.add(key)
        overlaps.append(
            {
                "kind": kind,
                "path": path,
                "other_path": other_path,
                "lanes": sorted_lanes,
            }
        )

    def _add_merge_conflict(lane_a: str, lane_b: str, path: str, reason: str) -> None:
        a, b = (lane_a, lane_b) if lane_a <= lane_b else (lane_b, lane_a)
        key = (a, b, path, reason)
        if key in seen_merge_keys:
            return
        seen_merge_keys.add(key)
        predicted_merge_conflicts.append(
            {
                "lane_a": a,
                "lane_b": b,
                "path": path,
                "reason": reason,
            }
        )

    def _add_lock_conflict(path: str, lock_owner: str, lane_slot: str) -> None:
        key = (path, lock_owner, lane_slot)
        if key in seen_lock_keys:
            return
        seen_lock_keys.add(key)
        lock_conflicts.append(
            {
                "path": path,
                "lock_owner": lock_owner,
                "lane": lane_slot,
            }
        )

    # 1. Duplicate slot detection (O(N))
    slot_counts: dict[str, list[str]] = {}
    for lane in norm_lanes:
        slot = str(lane.get("slot") or "")
        slot_counts.setdefault(slot.casefold(), []).append(slot)
    for folded, raw_slots in sorted(slot_counts.items()):
        if len(raw_slots) > 1:
            rep = raw_slots[0]
            _add_overlap("duplicate_slot", rep, rep, raw_slots)
            _add_merge_conflict(rep, raw_slots[1], rep, "duplicate_slot")

    # 2. Index exact paths & wildcard patterns (O(N))
    exact_owners: dict[str, list[str]] = {}
    wildcard_entries: list[tuple[str, str]] = []  # (slot, pattern)
    lane_all_patterns: list[tuple[str, list[str]]] = []

    for lane in norm_lanes:
        slot = str(lane.get("slot") or "")
        combined = list(
            dict.fromkeys(
                [str(p) for p in (lane.get("files") or ()) if str(p)]
                + [str(g) for g in (lane.get("owned_globs") or ()) if str(g)]
            )
        )
        lane_all_patterns.append((slot, combined))
        for pat in combined:
            if _has_glob_wildcards(pat):
                wildcard_entries.append((slot, pat))
            else:
                owners = exact_owners.setdefault(pat, [])
                if slot not in owners:
                    owners.append(slot)

    # 3. Exact path collisions (O(N))
    for path, owners in sorted(exact_owners.items()):
        if len(owners) > 1:
            sorted_owners = sorted(owners)
            _add_overlap("exact_overlap", path, path, sorted_owners)
            for idx_a in range(len(sorted_owners)):
                for idx_b in range(idx_a + 1, len(sorted_owners)):
                    _add_merge_conflict(sorted_owners[idx_a], sorted_owners[idx_b], path, "exact_overlap")

    # 4. Directory prefix collisions (O(N * depth))
    for path, owners in sorted(exact_owners.items()):
        parts = path.split("/")
        for depth in range(1, len(parts)):
            anc = "/".join(parts[:depth])
            anc_owners = exact_owners.get(anc)
            if not anc_owners:
                continue
            for lane_a in anc_owners:
                for lane_b in owners:
                    if lane_a == lane_b:
                        continue
                    _add_overlap("prefix_overlap", anc, path, [lane_a, lane_b])
                    _add_merge_conflict(lane_a, lane_b, path, "prefix_overlap")

    # 5. Wildcard glob collisions (only runs when wildcards are present)
    if wildcard_entries:
        for wild_slot, wild_pat in wildcard_entries:
            for other_slot, other_pats in lane_all_patterns:
                if other_slot == wild_slot:
                    continue
                for other_pat in other_pats:
                    if _patterns_overlap_s0(wild_pat, other_pat):
                        _add_overlap("glob_overlap", wild_pat, other_pat, [wild_slot, other_slot])
                        _add_merge_conflict(wild_slot, other_slot, other_pat, "glob_overlap")

    # 6. Active file-lock contention
    for lock in norm_locks:
        lock_path = lock["path"]
        lock_owner = lock["owner"]
        if not lock_path:
            continue
        # Direct exact match
        for lane_slot in exact_owners.get(lock_path, ()):
            if lane_slot != lock_owner:
                _add_lock_conflict(lock_path, lock_owner, lane_slot)
        # Ancestor directory match (lane owns parent dir of locked file)
        parts = lock_path.split("/")
        for depth in range(1, len(parts)):
            anc = "/".join(parts[:depth])
            for lane_slot in exact_owners.get(anc, ()):
                if lane_slot != lock_owner:
                    _add_lock_conflict(lock_path, lock_owner, lane_slot)
        # Wildcard match
        for wild_slot, wild_pat in wildcard_entries:
            if wild_slot != lock_owner and _patterns_overlap_s0(wild_pat, lock_path):
                _add_lock_conflict(lock_path, lock_owner, wild_slot)

    return {
        "ok": True,
        "lane_count": len(norm_lanes),
        "disjoint_verified": len(overlaps) == 0 and len(lock_conflicts) == 0,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "lock_conflicts": lock_conflicts,
        "predicted_merge_conflicts": predicted_merge_conflicts,
        "merge_conflict_count": len(predicted_merge_conflicts),
    }


def arbitrate_lanes_disjoint_s0(
    lanes: Sequence[Mapping[str, Any]],
    *,
    active_locks: Sequence[Mapping[str, Any]] | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = True,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Arbitrate lane disjointness, file-lock contention, and merge conflicts via Blood S0.

    Prefers the compiled ``disjoint_glob_s0`` Blood binary when ``prefer_native=True``
    and not disabled via ``FRACTALPUS_DISJOINT_GLOB_S0_DISABLE=1``, with a full
    parity-matched pure-Python fallback and zero hardcoded lane caps.
    """
    t0 = time.perf_counter()
    norm_lanes = _normalize_lane_specs(lanes)
    payload_lanes = [
        {
            "slot": str(ln.get("slot") or ""),
            "files": [str(f) for f in (ln.get("files") or ()) if str(f)],
            "owned_globs": [str(g) for g in (ln.get("owned_globs") or ()) if str(g)],
            "dependencies": [str(d) for d in (ln.get("dependencies") or ()) if str(d)],
        }
        for ln in norm_lanes
    ]
    norm_locks: list[dict[str, str]] = []
    for raw_lock in active_locks or ():
        if not isinstance(raw_lock, Mapping):
            continue
        lpath = _normalize_path_token(str(raw_lock.get("path") or ""))
        if not lpath:
            continue
        lowner = str(
            raw_lock.get("owner")
            or raw_lock.get("lane")
            or raw_lock.get("slot")
            or ""
        ).strip()
        norm_locks.append({"path": lpath, "owner": lowner})

    disable_env = (
        str(os.environ.get("FRACTALPUS_DISJOINT_GLOB_S0_DISABLE") or "").strip().lower()
        in ("1", "true", "yes")
    )
    fallback_reason: str | None = None

    if prefer_native and not disable_env:
        binary = resolve_disjoint_glob_s0_binary(repo_root)
        if binary is not None:
            request_payload = json.dumps(
                {
                    "op": "arbitrate",
                    "lanes": payload_lanes,
                    "active_locks": norm_locks,
                }
            )
            try:
                proc = subprocess.run(
                    [str(binary)],
                    input=request_payload,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=timeout_s,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired:
                fallback_reason = "native_timeout"
            except OSError as exc:
                fallback_reason = f"native_os_error:{exc}"
            else:
                if proc.returncode != 0:
                    fallback_reason = f"native_exit_{proc.returncode}"
                else:
                    try:
                        parsed = json.loads(proc.stdout)
                    except (ValueError, TypeError) as exc:
                        fallback_reason = f"native_invalid_json:{exc}"
                    else:
                        if isinstance(parsed, Mapping) and parsed.get("ok") is True:
                            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                            overlaps = list(parsed.get("overlaps") or ())
                            lock_conflicts = list(parsed.get("lock_conflicts") or ())
                            predicted = list(parsed.get("predicted_merge_conflicts") or ())
                            return {
                                "ok": True,
                                "backend": str(parsed.get("backend") or "blood_s0"),
                                "used_native": True,
                                "elapsed_ms": elapsed_ms,
                                "lane_count": int(parsed.get("lane_count", len(payload_lanes))),
                                "disjoint_verified": bool(parsed.get("disjoint_verified", False)),
                                "overlap_count": int(parsed.get("overlap_count", len(overlaps))),
                                "overlaps": overlaps,
                                "lock_conflicts": lock_conflicts,
                                "predicted_merge_conflicts": predicted,
                                "merge_conflict_count": int(
                                    parsed.get("merge_conflict_count", len(predicted))
                                ),
                                "fallback_reason": None,
                            }
                        fallback_reason = "native_error_payload"
        else:
            fallback_reason = "binary_not_found"
    elif disable_env:
        fallback_reason = "env_disabled"
    else:
        fallback_reason = "prefer_native_false"

    py_result = _arbitrate_lanes_python_s0(payload_lanes, norm_locks)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "ok": True,
        "backend": "python_fallback",
        "used_native": False,
        "elapsed_ms": elapsed_ms,
        "lane_count": py_result["lane_count"],
        "disjoint_verified": py_result["disjoint_verified"],
        "overlap_count": py_result["overlap_count"],
        "overlaps": py_result["overlaps"],
        "lock_conflicts": py_result["lock_conflicts"],
        "predicted_merge_conflicts": py_result["predicted_merge_conflicts"],
        "merge_conflict_count": py_result["merge_conflict_count"],
        "fallback_reason": fallback_reason,
    }


def _collect_cross_lane_overlaps(normalized_lanes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from fractalpus.architect.wave_partitioner import _verify_all_lanes_disjoint

    overlaps: list[dict[str, Any]] = []
    # Wire Stage-0 disjointness check & Blood S0 disjoint-glob arbiter into live overlap verification.
    _s0_disjoint = verify_lanes_disjoint_s0(normalized_lanes)
    if not _s0_disjoint.get("disjoint_verified", True):
        for s0_ov in _s0_disjoint.get("overlaps") or ():
            if s0_ov.get("type") not in ("duplicate_slot", "file_overlap"):
                overlaps.append(dict(s0_ov))
    _s0_arbiter = arbitrate_lanes_disjoint_s0(normalized_lanes)
    if not _s0_arbiter.get("disjoint_verified", True):
        for lc in _s0_arbiter.get("lock_conflicts") or ():
            overlaps.append({"type": "lock_conflict", **dict(lc)})
    seen_slots: set[str] = set()
    duplicate_slots: set[str] = set()
    file_owners: dict[str, set[str]] = {}
    all_slots: set[str] = set()
    for lane in normalized_lanes:
        slot = str(lane.get("slot") or "")
        all_slots.add(slot)
        for inv_err in lane.get("_invalid_errors") or ():
            overlaps.append(dict(inv_err))
        if any(e.get("type") == "invalid_lane_spec" for e in (lane.get("_invalid_errors") or ())):
            continue
        folded_slot = slot.casefold()
        if folded_slot in seen_slots:
            duplicate_slots.add(slot)
        else:
            seen_slots.add(folded_slot)
        lane_files = list(lane.get("files") or ())
        lane_globs = list(lane.get("owned_globs") or ())
        if not lane_files and not lane_globs and not lane.get("_invalid_errors"):
            overlaps.append({"type": "empty_ownership", "slot": slot})
        for fpath in lane_files + lane_globs:
            f_str = str(fpath)
            if (
                not f_str
                or f_str == ".."
                or f_str.startswith(("../", "/"))
                or bool(_WIN_DRIVE_RE.match(f_str))
            ):
                overlaps.append({"type": "invalid_path", "path": f_str, "slot": slot})
        for fpath in lane_files:
            key = str(fpath).casefold()
            file_owners.setdefault(key, set()).add(slot)
    for slot in sorted(duplicate_slots):
        overlaps.append({"type": "duplicate_slot", "slot": slot})
    for fpath in sorted(file_owners):
        owners = sorted(file_owners[fpath])
        if len(owners) > 1:
            overlaps.append({"type": "file_overlap", "path": fpath, "lanes": owners})

    for i, lane in enumerate(normalized_lanes):
        if any(e.get("type") == "invalid_lane_spec" for e in (lane.get("_invalid_errors") or ())):
            continue
        slot = str(lane.get("slot") or "")
        lane_items = [
            str(x)
            for x in list(lane.get("files") or ()) + list(lane.get("owned_globs") or ())
            if str(x)
        ]
        lane_files_set = {str(x).casefold() for x in (lane.get("files") or ()) if str(x)}
        for other in normalized_lanes[i + 1:]:
            if any(e.get("type") == "invalid_lane_spec" for e in (other.get("_invalid_errors") or ())):
                continue
            other_slot = str(other.get("slot") or "")
            if other_slot == slot:
                continue
            other_items = [
                str(x)
                for x in list(other.get("files") or ()) + list(other.get("owned_globs") or ())
                if str(x)
            ]
            other_files_set = {str(x).casefold() for x in (other.get("files") or ()) if str(x)}
            for a_str in lane_items:
                for b_str in other_items:
                    if a_str.casefold() in lane_files_set and b_str.casefold() in other_files_set and a_str.casefold() == b_str.casefold():
                        continue
                    try:
                        collides = _globs_overlap(a_str, b_str)
                    except ValueError as exc:
                        overlaps.append({"type": "invalid_path", "path": a_str, "detail": str(exc), "slot": slot})
                        continue
                    if collides:
                        overlaps.append(
                            {
                                "type": "file_glob_overlap",
                                "path": a_str,
                                "glob": b_str,
                                "lanes": sorted({slot, other_slot}),
                            }
                        )

    dep_graph: dict[str, list[str]] = {}
    for lane in normalized_lanes:
        slot = str(lane.get("slot") or "")
        deps = [str(d) for d in (lane.get("dependencies") or ())]
        valid_deps: list[str] = []
        for dep in deps:
            if dep not in all_slots:
                overlaps.append({"type": "unknown_dependency", "slot": slot, "dependency": dep})
            else:
                valid_deps.append(dep)
        dep_graph[slot] = valid_deps
    if dep_graph:
        try:
            list(TopologicalSorter(dep_graph).static_order())
        except CycleError as exc:
            overlaps.append({"type": "cyclic_dependency", "detail": str(exc)})

    named_globs = [
        (
            str(lane.get("slot") or ""),
            list(
                dict.fromkeys(
                    [str(g) for g in (lane.get("files") or ()) if str(g)]
                    + [str(g) for g in (lane.get("owned_globs") or ()) if str(g)]
                )
            ),
        )
        for lane in normalized_lanes
        if (lane.get("files") or lane.get("owned_globs"))
    ]
    if named_globs:
        try:
            _verify_all_lanes_disjoint(named_globs)
        except ValueError as exc:
            overlaps.append({"type": "glob_overlap", "detail": str(exc)})
    return overlaps


def evaluate_autonomic_shatter_reflex(
    repo_root: str | Path,
    *,
    scope: Sequence[str] | None = None,
    goal: str = "",
    lanes: Sequence[Mapping[str, Any]] | None = None,
    granularity: str = "micro",
    high_risk: bool = False,
    wave_id: str = "",
    dry_run: bool = False,
    emit_ledger: bool = True,
    jev_scorer: Any = None,
    plan_ok: bool | None = None,
    plan_error: str = "",
) -> dict[str, Any]:
    """Evaluate multi-file scope or explicit lanes with a 3-outcome fail-closed reflex gate."""
    root = Path(repo_root).resolve()
    resolved_wave_id = _resolve_wave_id(root, wave_id)

    overlaps: list[dict[str, Any]] = []
    disjoint_verified = False
    cone_count = 0
    file_count = 0
    decision = "escalate"
    reason = ""
    safe_for_parallel = True

    if lanes is not None:
        norm_lanes = _normalize_lane_specs(lanes)
        cone_count = len(norm_lanes)
        file_count = len({f for ln in norm_lanes for f in ln["files"]})
        overlaps = _collect_cross_lane_overlaps(norm_lanes)
        disjoint_verified = len(overlaps) == 0
        if overlaps:
            decision = "hold"
            reason = f"cross-lane overlap detected ({len(overlaps)})"
        elif high_risk:
            decision = "escalate"
            reason = "high_risk=True requires review"
        elif cone_count < 2:
            decision = "escalate"
            reason = f"cone_count={cone_count} < 2 requires review"
        else:
            decision = "act"
            reason = "disjoint multi-cone lanes verified"
    else:
        try:
            target_files = expand_scope_globs(root, scope, emit_ledger=False)
        except ValueError as exc:
            decision = "hold"
            reason = f"invalid scope path: {exc}"
            disjoint_verified = False
            overlaps = [{"type": "invalid_scope", "detail": str(exc)}]
            target_files = None
        else:
            if target_files is not None and len(target_files) == 0:
                cone_count = 0
                file_count = 0
                disjoint_verified = True
                decision = "escalate"
                reason = "empty scope requires review"
            else:
                file_count = len(target_files) if target_files is not None else 0
                report = shatter_wave(
                    root,
                    scope=scope,
                    granularity=granularity,
                    epic_description=goal,
                    wave_id=resolved_wave_id,
                    dry_run=True,
                    emit_ledger=False,
                )
                cone_count = int(report.get("lane_count") or 0)
                file_count = int(report.get("file_count") or file_count)
                audit = (
                    report.get("stage2_cone_audit")
                    if isinstance(report.get("stage2_cone_audit"), Mapping)
                    else {}
                )
                safe_for_parallel = audit.get("safe_for_parallel_dispatch") is not False
                high_risk_pairs = list(audit.get("high_risk_pairs") or ())
                conflict_pairs = list(audit.get("conflict_pairs") or ())
                manifest = report.get("bus_launch_manifest")
                manifest_lanes = (
                    manifest.get("conversations") or []
                    if isinstance(manifest, Mapping)
                    else []
                )
                if manifest_lanes:
                    overlaps = _collect_cross_lane_overlaps(_normalize_lane_specs(manifest_lanes))
                reported_overlap_count = int(report.get("overlap_count") or 0)
                disjoint_verified = (
                    bool(report.get("disjoint_verified", False))
                    and len(overlaps) == 0
                    and reported_overlap_count == 0
                )

                if overlaps or reported_overlap_count > 0:
                    decision = "hold"
                    reason = f"cross-lane overlap detected ({max(len(overlaps), reported_overlap_count)})"
                elif audit.get("safe_for_parallel_dispatch") is False:
                    decision = "hold"
                    reason = str(audit.get("error") or "stage2_cone_audit unsafe for parallel dispatch")
                elif high_risk_pairs or conflict_pairs:
                    decision = "hold"
                    reason = "stage2_cone_audit reported high_risk_pairs or conflict_pairs"
                elif report.get("ok") is False:
                    decision = "hold"
                    reason = str(report.get("error") or "wave compilation failed")
                elif high_risk:
                    decision = "escalate"
                    reason = "high_risk=True requires review"
                elif cone_count < 2:
                    decision = "escalate"
                    reason = f"cone_count={cone_count} < 2 requires review"
                elif disjoint_verified and safe_for_parallel:
                    decision = "act"
                    reason = "disjoint multi-cone scope verified"
                else:
                    decision = "escalate"
                    reason = "scope requires review"

    if plan_ok is False:
        decision = "hold"
        disjoint_verified = False
        reason = f"compiler rejected plan: {plan_error or 'wave compiler rejected plan'}"

    jev_status = "skipped_unconfigured"
    jev_result: Any = None
    if jev_scorer is not None and callable(jev_scorer):
        summary = {
            "goal": goal,
            "wave_id": resolved_wave_id,
            "decision": decision,
            "cone_count": cone_count,
            "file_count": file_count,
            "disjoint_verified": disjoint_verified,
            "overlap_count": len(overlaps),
            "high_risk": bool(high_risk),
            "granularity": granularity,
        }
        try:
            jev_result = jev_scorer(summary)
            jev_status = "invoked_callable"
            if isinstance(jev_result, Mapping):
                jev_decision = str(jev_result.get("decision") or "").strip().lower()
                if jev_decision == "hold" and decision != "hold":
                    decision = "hold"
                    reason = str(jev_result.get("reason") or "jev_scorer escalated decision to hold")
                elif jev_decision == "escalate" and decision == "act":
                    decision = "escalate"
                    reason = str(jev_result.get("reason") or "jev_scorer escalated decision to escalate")
        except Exception as exc:  # noqa: BLE001
            jev_status = "error"
            jev_result = {"error": str(exc)}
            if decision == "act":
                decision = "escalate"
                reason = f"jev_scorer failed: {exc}"

    result = {
        "schema_version": "AutonomicShatterReflexV1",
        "ok": decision != "hold",
        "decision": decision,
        "reason": reason,
        "cone_count": cone_count,
        "file_count": file_count,
        "disjoint_verified": disjoint_verified,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "high_risk": bool(high_risk),
        "wave_id": resolved_wave_id,
        "granularity": granularity,
        "jev_status": jev_status,
        "jev_result": jev_result,
        "dry_run": bool(dry_run),
    }

    if emit_ledger and not dry_run:
        _emit_bus_decision_effect(
            action="evaluate_autonomic_shatter_reflex",
            effective=(decision != "hold"),
            consumer_id="fractalpus.bus.shatter.reflex",
            activation_mechanism="fractalpus/bus/shatter.py:evaluate_autonomic_shatter_reflex",
            before=f"wave_id={resolved_wave_id},files={file_count}",
            after=f"decision={decision},cones={cone_count},overlaps={len(overlaps)}",
            receipt_id=f"shatter_reflex:{resolved_wave_id}:{decision}",
            ops_dir=root / ".ops",
            detail={
                "decision": decision,
                "cone_count": cone_count,
                "file_count": file_count,
                "overlap_count": len(overlaps),
                "jev_status": jev_status,
            },
        )
    return result


def plan_collision_free_worktree_handoff(
    repo_root: str | Path,
    *,
    lanes: Sequence[Mapping[str, Any]] | None = None,
    slices: Sequence[Mapping[str, Any]] | None = None,
    wave_id: str = "",
    worktree_root: str | Path | None = None,
    branch_prefix: str = "feat",
    pr_numbers: Sequence[int | str] | None = None,
    plan_ok: bool = True,
    dry_run: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Plan collision-free git worktree allocations and a train handoff command."""
    root = Path(repo_root).resolve()
    resolved_wave_id = _resolve_wave_id(root, wave_id)
    raw_items = lanes if lanes is not None else (slices if slices is not None else ())
    norm_slices = _normalize_lane_specs(raw_items)
    overlaps = _collect_cross_lane_overlaps(norm_slices)

    if worktree_root is not None and str(worktree_root).strip():
        resolved_wt_root = Path(worktree_root).as_posix()
    elif os.environ.get("FRACTALPUS_WORKTREE_ROOT", "").strip():
        resolved_wt_root = Path(os.environ["FRACTALPUS_WORKTREE_ROOT"].strip()).as_posix()
    elif os.name == "nt":
        resolved_wt_root = "C:/Fractalpus-worktrees"
    else:
        resolved_wt_root = (root.parent / f"{root.name}-worktrees").as_posix()

    seen_prs: set[str] = set()
    prs: list[str] = []
    for raw_pr in list(pr_numbers or ()) + [s.get("pr_number") for s in norm_slices]:
        if raw_pr is None:
            continue
        cleaned = str(raw_pr).strip().lstrip("#")
        if cleaned.isdigit() and cleaned not in seen_prs:
            seen_prs.add(cleaned)
            prs.append(cleaned)

    train_handoff = {
        "prs": prs,
        "command": (
            f"fractalpus train stream --prs {','.join(prs)}"
            if prs
            else "fractalpus train stream --prs <green_subset>"
        ),
        "ready": bool(prs) and len(overlaps) == 0 and len(norm_slices) > 0 and bool(plan_ok),
        "strategy": "stream_merge_green_disjoint_prs",
    }

    worktrees: list[dict[str, Any]] = []
    cleanup_commands: list[str] = []
    error = ""
    if overlaps:
        error = f"Cross-slice file/glob collision detected ({len(overlaps)})"
    else:
        wt_base = resolved_wt_root.rstrip("/")
        repo_posix = root.as_posix()
        seen_wt_paths: set[str] = set()
        registered_worktrees = _list_registered_worktrees(root)
        wt_collision_found = False
        for item in norm_slices:
            slot = item["slot"]
            branch = f"{branch_prefix}/{resolved_wave_id}-{slot}"
            wt_path = f"{wt_base}/{resolved_wave_id}-{slot}"
            norm_wt_path = _norm_wt_path(wt_path)
            if norm_wt_path in seen_wt_paths:
                overlaps.append({"type": "worktree_path_collision", "slot": slot, "worktree_path": wt_path})
                wt_collision_found = True
                continue
            seen_wt_paths.add(norm_wt_path)
            if Path(wt_path).exists() or norm_wt_path in registered_worktrees:
                overlaps.append({"type": "existing_worktree", "slot": slot, "path": wt_path})
                wt_collision_found = True
                continue
            if _local_branch_exists(root, branch):
                overlaps.append({"type": "existing_branch", "slot": slot, "branch": branch})
                wt_collision_found = True
                continue
            create_argv = ["git", "-C", repo_posix, "worktree", "add", "-b", branch, wt_path]
            cleanup_argv = ["git", "-C", repo_posix, "worktree", "remove", wt_path]
            create_cmd = _format_cmd_display(create_argv)
            cleanup_cmd = _format_cmd_display(cleanup_argv)
            worktrees.append(
                {
                    "slot": slot,
                    "branch": branch,
                    "worktree_path": wt_path,
                    "owned_globs": list(item["owned_globs"]),
                    "files": list(item["files"]),
                    "dependencies": list(item["dependencies"]),
                    "create_argv": create_argv,
                    "cleanup_argv": cleanup_argv,
                    "create_command": create_cmd,
                    "cleanup_command": cleanup_cmd,
                }
            )
            cleanup_commands.append(cleanup_cmd)
        if wt_collision_found:
            worktrees.clear()
            cleanup_commands.clear()
            train_handoff["ready"] = False
            error = f"Worktree or branch collision detected ({len(overlaps)})"

    collision_free = len(overlaps) == 0 and bool(plan_ok)
    if not plan_ok:
        error = error or "Plan failed verification"
        train_handoff["ready"] = False
    result = {
        "schema_version": "CollisionFreeWorktreeHandoffV1",
        "ok": collision_free,
        "collision_free": collision_free,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
        "repo_root": root.as_posix(),
        "wave_id": resolved_wave_id,
        "worktree_root": resolved_wt_root,
        "worktrees": worktrees,
        "cleanup_commands": cleanup_commands,
        "train_handoff": train_handoff,
        "dry_run": bool(dry_run),
        "error": error,
    }

    if emit_ledger and not dry_run:
        _emit_bus_decision_effect(
            action="plan_collision_free_worktree_handoff",
            effective=collision_free,
            consumer_id="fractalpus.bus.shatter.worktree_handoff",
            activation_mechanism="fractalpus/bus/shatter.py:plan_collision_free_worktree_handoff",
            before=f"wave_id={resolved_wave_id},slices={len(norm_slices)}",
            after=f"collision_free={collision_free},worktrees={len(worktrees)}",
            receipt_id=f"shatter_handoff:{resolved_wave_id}:{len(worktrees)}",
            ops_dir=root / ".ops",
            detail={
                "collision_free": collision_free,
                "overlap_count": len(overlaps),
                "worktree_count": len(worktrees),
                "pr_count": len(prs),
            },
        )
    return result


def _add_shatter_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--epic",
        "--epic-issue",
        dest="epic_issue",
        default=None,
        help="GitHub epic issue number or identifier.",
    )
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Repeatable or comma-separated repo-relative file path or glob pattern.",
    )
    parser.add_argument(
        "--out",
        dest="out",
        default=None,
        help="Output path for the compiled bus launch manifest JSON.",
    )
    parser.add_argument(
        "--board-plan-out",
        dest="board_plan_out",
        default=None,
        help="Optional output path for the board apply plan JSON.",
    )
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        default=".",
        help="Repository root to analyze (default: current directory).",
    )
    parser.add_argument(
        "--parent-cid",
        dest="parent_cid",
        default="",
        help="Parent conversation ID to stamp into generated launch conversations.",
    )
    parser.add_argument(
        "--granularity",
        choices=("micro", "cluster"),
        default="micro",
        help="Lane shattering granularity (default: micro).",
    )
    parser.add_argument(
        "--epic-description",
        dest="epic_description",
        default="",
        help="Optional epic description included in lane briefs and board plan.",
    )
    parser.add_argument(
        "--wave-id",
        dest="wave_id",
        default="",
        help="Explicit wave ID to stamp into manifest metadata and ledger receipts.",
    )
    parser.add_argument(
        "--budget-tokens",
        dest="budget_tokens",
        type=int,
        default=None,
        help="Optional token budget for Stage-1 VoI scouting.",
    )
    parser.add_argument(
        "--include-tests",
        dest="include_tests",
        action="store_true",
        help="Include test files in wave compilation.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview wave compilation without writing manifests or ledger events.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print the full JSON report instead of the human summary.",
    )


def cmd_shatter(args: argparse.Namespace) -> int:
    """Execute ``fractalpus bus shatter``."""
    from fractalpus.architect.wave_compiler import format_wave_compile_summary

    try:
        report = shatter_wave(
            args.repo_root,
            epic_issue=args.epic_issue,
            scope=args.scope,
            out_manifest=args.out,
            board_plan_out=args.board_plan_out,
            parent_cid=args.parent_cid,
            granularity=args.granularity,
            epic_description=args.epic_description,
            wave_id=args.wave_id,
            budget_tokens=args.budget_tokens,
            include_tests=bool(args.include_tests),
            dry_run=bool(args.dry_run),
            emit_ledger=True,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        _emit_bus_decision_effect(
            action="cmd_shatter",
            effective=False,
            consumer_id="fractalpus.bus.shatter.cli_caller",
            activation_mechanism="fractalpus/bus/shatter.py:cmd_shatter",
            before="shatter_start",
            after=f"error:{type(exc).__name__}",
            receipt_id=f"shatter_err:{getattr(args, 'wave_id', '') or 'default'}",
            ops_dir=Path(args.repo_root).resolve() / ".ops",
            detail={"dry_run": bool(getattr(args, "dry_run", False))},
        )
        return 2

    if bool(getattr(args, "json_output", False)):
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        print(format_wave_compile_summary(report))
        if report.get("error"):
            print(f"error: {report['error']}", file=sys.stderr)
        written = report.get("written_artifacts") if isinstance(report.get("written_artifacts"), Mapping) else {}
        manifest_out = written.get("bus_launch_manifest_out")
        if manifest_out:
            print(f"Manifest: {manifest_out}")

    if not bool(getattr(args, "dry_run", False)):
        _emit_bus_decision_effect(
            action="cmd_shatter",
            effective=bool(report.get("ok")),
            consumer_id="fractalpus.bus.shatter.cli_caller",
            activation_mechanism="fractalpus/bus/shatter.py:cmd_shatter",
            before=f"wave_id={report.get('wave_id') or ''},granularity={args.granularity}",
            after=f"ok={bool(report.get('ok'))},lanes={int(report.get('lane_count') or 0)}",
            receipt_id=f"shatter_cmd:{report.get('wave_id') or 'default'}:{int(report.get('lane_count') or 0)}",
            ops_dir=Path(args.repo_root).resolve() / ".ops",
            detail={
                "ok": bool(report.get("ok")),
                "lane_count": int(report.get("lane_count") or 0),
                "wave_id": str(report.get("wave_id") or ""),
            },
        )

    return 0 if report.get("ok") else 1


def register_shatter_commands(subparsers: Any, org_bus_mod: Any = None) -> argparse.ArgumentParser:
    """Register the ``shatter`` subcommand on an ``org_bus`` subparsers action."""
    del org_bus_mod
    parser = subparsers.add_parser(
        "shatter",
        allow_abbrev=False,
        help="Compile a provably AST-disjoint wave launch manifest via wave_compiler",
    )
    _add_shatter_arguments(parser)
    parser.set_defaults(func=cmd_shatter)
    return parser


def run_shatter_cli(argv: Sequence[str]) -> int:
    """Standalone CLI entrypoint for ``fractalpus bus shatter``."""
    parser = argparse.ArgumentParser(
        prog="fractalpus bus shatter",
        allow_abbrev=False,
        description="Compile a provably AST-disjoint wave launch manifest via wave_compiler.",
    )
    _add_shatter_arguments(parser)
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 0 if not exc.code else 2
    return cmd_shatter(args)


def shatter_wave_fast_s0(
    repo_root: str | Path,
    files: Sequence[str],
    *,
    edges: Sequence[tuple[str, str]] | None = None,
    wave_id: str = "",
    ops_dir: str | Path | None = None,
    append_merkle: bool = False,
) -> dict[str, Any]:
    """Run the fast Stage-0 Union-Find wave shatter graph with IPC parity check and optional Merkle chain."""
    from fractalpus.architect._conflict_cone_native_ipc import (
        shatter_disjoint_waves_ipc,
    )

    root = Path(repo_root).resolve()
    resolved_wave_id = _resolve_wave_id(root, wave_id)
    result = shatter_graph_s0(files, edges=edges, repo_root=root)
    result["wave_id"] = resolved_wave_id
    ipc_result = shatter_disjoint_waves_ipc(
        files,
        list(edges or ()),
        repo_root=root,
        verify_parity=True,
    )
    result["ipc_shatter"] = ipc_result
    result["ipc_engine"] = ipc_result["engine"]
    result["ipc_parity_verified"] = bool(ipc_result["verdict_verified_parity"])
    if append_merkle:
        target_ops = Path(ops_dir) if ops_dir is not None else root / ".ops"
        chain = MerkleProvenanceChain(target_ops / "shatter_s0.merkle.jsonl")
        receipt = chain.append(
            "bus.shatter.s0",
            {
                "wave_id": resolved_wave_id,
                "file_count": result["file_count"],
                "lane_count": result["lane_count"],
                "merkle_root": result["merkle_root"],
                "disjoint_verified": result["disjoint_verified"],
            },
            actor="fractalpus.bus.shatter",
        )
        result["merkle_receipt"] = receipt
    return result


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("shatter",),
    register=register_shatter_commands,
    help="Compile a provably AST-disjoint wave launch manifest via wave_compiler",
)

__all__ = [
    "BUS_COMMAND_SPEC",
    "_resolve_wave_id",
    "arbitrate_lanes_disjoint_s0",
    "cmd_shatter",
    "evaluate_autonomic_shatter_reflex",
    "expand_scope_globs",
    "plan_collision_free_worktree_handoff",
    "register_shatter_commands",
    "resolve_disjoint_glob_s0_binary",
    "run_shatter_cli",
    "shatter_wave",
    "shatter_wave_fast_s0",
]
