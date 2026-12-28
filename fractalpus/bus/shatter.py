"""Bus command cell: ``fractalpus bus shatter`` (AST-disjoint wave compiler wrapper)."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import glob
from graphlib import CycleError, TopologicalSorter
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Mapping, Sequence
import uuid

from fractalpus.bus import BusCommandSpec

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
    except Exception:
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
    except Exception:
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
    lane_count = int(report.get("lane_count") or 0)
    return lane_count == len(lanes)


def _dispatch_error(root: Path, report: Mapping[str, Any]) -> str:
    """Fail closed on overlapping owned globs, cone conflicts, or unserialized imports."""
    from fractalpus.architect.wave_compiler import _extract_regex_import_edges
    from fractalpus.architect.wave_partitioner import _verify_all_lanes_disjoint

    if report.get("disjoint_verified") is not True or int(report.get("overlap_count") or 0) > 0:
        return f"Overlapping owned_globs reported (disjoint_verified={report.get('disjoint_verified')}, overlap_count={report.get('overlap_count')})"
    exec_dag = report.get("execution_dag")
    if isinstance(exec_dag, Mapping):
        if exec_dag.get("disjoint_verified") is False or int(exec_dag.get("overlap_count") or 0) > 0:
            return "ExecutionDAG reported overlapping owned_globs"

    audit = report.get("stage2_cone_audit") or {}
    if audit.get("safe_for_parallel_dispatch") is not True:
        detail = audit.get("error") or "unresolved cross-lane symbol edges or ownership overlap"
        return f"safe_for_parallel_dispatch is not True: {detail}"
    if audit.get("high_risk_pairs") or audit.get("conflict_pairs"):
        return "Conflict cone audit reported conflicting lanes despite a safe verdict"

    # The compiler also finds imports via a polyglot fallback outside the cone graph.
    lanes = report["bus_launch_manifest"]["conversations"]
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
    deps = {lane["slot"]: lane["depends_on"] for lane in lanes}
    if len(deps) != len(lanes) or any(dep not in deps for ds in deps.values() for dep in ds):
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
            if owner[src] != owner[dst] and owner[dst] not in predecessors[owner[src]]:
                return f"Unserialized inter-lane import: {src} ({owner[src]}) imports {dst} ({owner[dst]})"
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


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("shatter",),
    register=register_shatter_commands,
    help="Compile a provably AST-disjoint wave launch manifest via wave_compiler",
)

__all__ = [
    "BUS_COMMAND_SPEC",
    "_resolve_wave_id",
    "cmd_shatter",
    "expand_scope_globs",
    "register_shatter_commands",
    "run_shatter_cli",
    "shatter_wave",
]
