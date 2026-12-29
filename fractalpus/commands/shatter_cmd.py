"""Cellular CLI command: ``fractalpus shatter`` (partition, dispatch, status, handoff).

Optional power-user override layered directly on top of the autonomic
``fractalpus.bus.shatter.shatter_wave`` / ``fractalpus.architect.wave_compiler``
primitives (ZERO duplicate AST graph builders).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

SHATTER_PLAN_SCHEMA = "ShatterSlicePlanV1"
SHATTER_HANDOFF_SCHEMA = "ShatterHandoffV1"
DEFAULT_PLAN_RELPATH = ".ops/shatter_plan.json"
DEFAULT_MANIFEST_RELPATH = ".ops/shatter_manifest.json"

_SUBCOMMANDS: tuple[str, ...] = ("partition", "dispatch", "status", "handoff", "mcp")


def _emit_shatter_organ_effect(
    *,
    action: str,
    consumer_id: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    ops_dir: Path | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit canonical DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.commands.shatter_cmd"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": "fractalpus/commands/shatter_cmd.py",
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
            phase=f"shatter:{action}",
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


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    """Write JSON atomically via sibling temp file + os.replace."""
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
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _resolve_plan_path(repo_root: Path, explicit: str | Path | None) -> Path:
    if explicit:
        p = Path(explicit)
        return p.resolve() if p.is_absolute() else (repo_root / p).resolve()
    return (repo_root / DEFAULT_PLAN_RELPATH).resolve()


def _extract_slices(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Project wave_compiler lanes into normalized ShatterSlicePlanV1 slices."""
    slices: list[dict[str, Any]] = []
    stage0_raw = report.get("stage0_strangler_lanes") or []
    micro_raw = report.get("micro_lanes") or []
    manifest = report.get("bus_launch_manifest") if isinstance(report.get("bus_launch_manifest"), Mapping) else {}
    manifest_lanes = manifest.get("conversations") or manifest.get("missions") or []

    def _to_slice(raw: Mapping[str, Any], *, idx: int, is_stage0: bool) -> dict[str, Any]:
        owned = [str(g).replace("\\", "/") for g in (raw.get("owned_globs") or []) if str(g).strip()]
        files = [str(f).replace("\\", "/") for f in (raw.get("files") or []) if str(f).strip()]
        deps = [str(d) for d in (raw.get("dependencies") or raw.get("depends_on") or []) if str(d).strip()]
        slice_id = str(raw.get("slot") or raw.get("lane_id") or raw.get("id") or raw.get("slug") or f"slice-{idx:02d}")
        title = str(raw.get("title") or raw.get("label") or slice_id)
        role = str(raw.get("role") or raw.get("specialist_role") or "builder")
        return {
            "slice_id": slice_id,
            "role": role,
            "title": title,
            "owned_globs": owned,
            "files": files,
            "dependencies": deps,
            "is_stage0": is_stage0,
        }

    for idx, lane in enumerate(stage0_raw):
        if isinstance(lane, Mapping):
            slices.append(_to_slice(lane, idx=idx, is_stage0=True))
    for idx, lane in enumerate(micro_raw, start=len(slices)):
        if isinstance(lane, Mapping):
            slices.append(_to_slice(lane, idx=idx, is_stage0=False))

    if not slices and isinstance(manifest_lanes, list):
        for idx, lane in enumerate(manifest_lanes):
            if isinstance(lane, Mapping):
                slices.append(_to_slice(lane, idx=idx, is_stage0=False))
    return slices


def build_shatter_slice_plan(
    report: Mapping[str, Any],
    *,
    goal: str = "",
    manifest_path: str | None = None,
    plan_path: str | None = None,
) -> dict[str, Any]:
    """Convert a ``shatter_wave`` report into a ``ShatterSlicePlanV1`` receipt."""
    slices = _extract_slices(report)
    native_info = report.get("native_architect") if isinstance(report.get("native_architect"), Mapping) else {}
    written = report.get("written_artifacts") if isinstance(report.get("written_artifacts"), Mapping) else {}
    resolved_manifest = manifest_path or (
        str(written["bus_launch_manifest_out"]) if written.get("bus_launch_manifest_out") else None
    )
    ok = bool(report.get("ok") is True and report.get("disjoint_verified") is True)
    return {
        "schema_version": SHATTER_PLAN_SCHEMA,
        "ok": ok,
        "goal": str(goal or report.get("epic_description") or ""),
        "repo_root": str(report.get("repo_root") or ""),
        "wave_id": str(report.get("wave_id") or ""),
        "granularity": str(report.get("granularity") or "micro"),
        "disjoint_verified": bool(report.get("disjoint_verified", False)),
        "overlap_count": int(report.get("overlap_count") or 0),
        "file_count": int(report.get("file_count") or 0),
        "lane_count": int(report.get("lane_count") or len(slices)),
        "stage0_strangler_count": int(report.get("stage0_strangler_count") or 0),
        "micro_lane_count": int(report.get("micro_lane_count") or 0),
        "slices": slices,
        "engine": str(native_info.get("engine") or "python_fallback"),
        "used_native_architect": bool(native_info.get("used_native", False)),
        "manifest_path": resolved_manifest,
        "plan_path": plan_path,
        "dry_run": bool(report.get("dry_run", False)),
        "error": report.get("error"),
    }


def run_partition(
    repo_root: str | Path,
    *,
    goal: str = "",
    scope: Sequence[str] | None = None,
    epic_issue: int | str | None = None,
    granularity: str = "micro",
    parent_cid: str = "",
    wave_id: str = "",
    budget_tokens: int | None = None,
    include_tests: bool = False,
    out_path: str | Path | None = None,
    manifest_out: str | Path | None = None,
    board_plan_out: str | Path | None = None,
    dry_run: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compile a verified AST-disjoint ``ShatterSlicePlanV1`` via ``shatter_wave``."""
    from fractalpus.bus.shatter import shatter_wave

    root = Path(repo_root).resolve()
    report = shatter_wave(
        root,
        epic_issue=epic_issue,
        scope=scope or None,
        out_manifest=manifest_out,
        board_plan_out=board_plan_out,
        parent_cid=parent_cid,
        granularity=granularity,
        epic_description=goal,
        wave_id=wave_id,
        budget_tokens=budget_tokens,
        include_tests=include_tests,
        dry_run=dry_run,
        emit_ledger=emit_ledger,
    )

    saved_plan_path: str | None = None
    target_plan = _resolve_plan_path(root, out_path) if (out_path or not dry_run) else None
    plan = build_shatter_slice_plan(
        report,
        goal=goal,
        manifest_path=str(manifest_out) if manifest_out else None,
        plan_path=str(target_plan) if target_plan is not None else None,
    )
    if target_plan is not None and (out_path or not dry_run):
        _atomic_write_json(target_plan, plan)
        saved_plan_path = str(target_plan)
        plan["plan_path"] = saved_plan_path

    if emit_ledger and not dry_run:
        _emit_shatter_organ_effect(
            action="partition",
            consumer_id="fractalpus.commands.shatter_cmd:cli",
            before=f"goal_len={len(goal)},granularity={granularity}",
            after=f"ok={plan['ok']},lanes={plan['lane_count']},disjoint={plan['disjoint_verified']}",
            receipt_id=f"shatter_plan:{plan['wave_id']}:{plan['lane_count']}",
            effective=bool(plan["ok"]),
            ops_dir=root / ".ops",
            detail={
                "wave_id": plan["wave_id"],
                "lane_count": plan["lane_count"],
                "disjoint_verified": plan["disjoint_verified"],
                "plan_path": saved_plan_path,
            },
        )
    return plan


def run_dispatch(
    repo_root: str | Path,
    *,
    goal: str = "",
    scope: Sequence[str] | None = None,
    epic_issue: int | str | None = None,
    granularity: str = "micro",
    parent_cid: str = "",
    wave_id: str = "",
    manifest_out: str | Path | None = None,
    include_tests: bool = False,
    execute: bool = False,
    emit_ledger: bool = True,
    worktree_root: str | Path | None = None,
    pr_numbers: Sequence[int | str] | None = None,
) -> dict[str, Any]:
    """Compile a verified launch manifest and optionally dispatch via ``fractalpus bus launch``."""
    from fractalpus.bus.shatter import (
        evaluate_autonomic_shatter_reflex,
        plan_collision_free_worktree_handoff,
        shatter_wave,
    )

    root = Path(repo_root).resolve()
    target_manifest = (
        Path(manifest_out).resolve()
        if manifest_out and Path(manifest_out).is_absolute()
        else (root / (manifest_out or DEFAULT_MANIFEST_RELPATH)).resolve()
    )

    preview_report = shatter_wave(
        root,
        epic_issue=epic_issue,
        scope=scope or None,
        out_manifest=None,
        parent_cid=parent_cid,
        granularity=granularity,
        epic_description=goal,
        wave_id=wave_id,
        include_tests=include_tests,
        dry_run=True,
        emit_ledger=False,
    )
    plan = build_shatter_slice_plan(
        preview_report,
        goal=goal,
        manifest_path=str(target_manifest),
    )
    compiler_ok = bool(preview_report.get("ok", True) and preview_report.get("disjoint_verified", True))
    compiler_err = str(preview_report.get("error") or "wave compiler rejected plan") if not compiler_ok else ""
    reflex = evaluate_autonomic_shatter_reflex(
        root,
        goal=goal,
        lanes=plan["slices"],
        granularity=granularity,
        wave_id=plan["wave_id"],
        plan_ok=compiler_ok,
        plan_error=compiler_err,
        dry_run=not execute,
        emit_ledger=bool(emit_ledger and execute),
    )
    should_publish = bool(execute and compiler_ok and reflex.get("decision") == "act")
    report = preview_report
    if should_publish:
        report = shatter_wave(
            root,
            epic_issue=epic_issue,
            scope=scope or None,
            out_manifest=target_manifest,
            parent_cid=parent_cid,
            granularity=granularity,
            epic_description=goal,
            wave_id=wave_id,
            include_tests=include_tests,
            dry_run=False,
            emit_ledger=emit_ledger,
        )
        plan = build_shatter_slice_plan(
            report,
            goal=goal,
            manifest_path=str(target_manifest),
        )
        compiler_ok = bool(report.get("ok", True) and report.get("disjoint_verified", True))
    plan_ok = bool(compiler_ok and plan["slices"] and reflex.get("decision") == "act")
    worktree_handoff = plan_collision_free_worktree_handoff(
        root,
        slices=plan["slices"],
        wave_id=plan["wave_id"],
        worktree_root=worktree_root,
        pr_numbers=pr_numbers,
        plan_ok=plan_ok,
        dry_run=not execute,
        emit_ledger=bool(emit_ledger and execute),
    )
    launch_cmd = [sys.executable, "-m", "fractalpus", "bus", "launch", "--manifest", str(target_manifest)]

    dispatched = False
    launch_returncode: int | None = None
    launch_stdout = ""
    launch_stderr = ""
    if should_publish and plan["ok"] and reflex.get("decision") == "act":
        target_plan = _resolve_plan_path(root, None)
        plan["plan_path"] = str(target_plan)
        _atomic_write_json(target_plan, plan)
        proc = subprocess.run(
            launch_cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )
        launch_returncode = proc.returncode
        launch_stdout = proc.stdout.strip()
        launch_stderr = proc.stderr.strip()
        dispatched = proc.returncode == 0

    effective = bool(plan["ok"] and (not execute or dispatched))
    if emit_ledger and execute:
        _emit_shatter_organ_effect(
            action="dispatch",
            consumer_id="fractalpus.commands.shatter_cmd:cli",
            before=f"execute={bool(execute)},lanes={plan['lane_count']}",
            after=f"ok={effective},dispatched={dispatched},collision_free={bool(worktree_handoff.get('collision_free', False))}",
            receipt_id=f"shatter_dispatch:{plan['wave_id']}:{plan['lane_count']}",
            effective=effective,
            ops_dir=root / ".ops",
            detail={
                "wave_id": plan["wave_id"],
                "lane_count": plan["lane_count"],
                "dispatched": dispatched,
                "collision_free": bool(worktree_handoff.get("collision_free", False)),
                "manifest_path": str(target_manifest),
            },
        )

    return {
        "schema_version": SHATTER_PLAN_SCHEMA,
        "action": "dispatch",
        "ok": effective,
        "dispatched": dispatched,
        "execute_requested": bool(execute),
        "launch_command": launch_cmd,
        "launch_returncode": launch_returncode,
        "launch_stdout": launch_stdout,
        "launch_stderr": launch_stderr,
        "plan": plan,
        "reflex": reflex,
        "worktree_handoff": worktree_handoff,
        "train_handoff": worktree_handoff.get("train_handoff") or {},
    }


def run_status(
    repo_root: str | Path,
    *,
    plan_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read the latest persisted ``ShatterSlicePlanV1`` receipt for status inspection."""
    root = Path(repo_root).resolve()
    target = _resolve_plan_path(root, plan_path)
    if not target.is_file():
        return {
            "schema_version": SHATTER_PLAN_SCHEMA,
            "action": "status",
            "ok": False,
            "found": False,
            "repo_root": str(root),
            "plan_path": str(target),
            "error": f"No shatter plan found at {target}",
        }
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "schema_version": SHATTER_PLAN_SCHEMA,
            "action": "status",
            "ok": False,
            "found": True,
            "repo_root": str(root),
            "plan_path": str(target),
            "error": f"Failed to parse shatter plan: {exc}",
        }
    slices = data.get("slices") if isinstance(data, Mapping) and isinstance(data.get("slices"), list) else []
    return {
        "schema_version": str(data.get("schema_version") or SHATTER_PLAN_SCHEMA),
        "action": "status",
        "ok": bool(data.get("ok", False)),
        "found": True,
        "repo_root": str(data.get("repo_root") or root),
        "plan_path": str(target),
        "wave_id": str(data.get("wave_id") or ""),
        "goal": str(data.get("goal") or ""),
        "disjoint_verified": bool(data.get("disjoint_verified", False)),
        "overlap_count": int(data.get("overlap_count") or 0),
        "lane_count": int(data.get("lane_count") or len(slices)),
        "manifest_path": data.get("manifest_path"),
        "slice_ids": [str(s.get("slice_id") or "") for s in slices if isinstance(s, Mapping)],
    }


def run_handoff(
    repo_root: str | Path,
    *,
    plan_path: str | Path | None = None,
    out_path: str | Path | None = None,
    parent_cid: str = "",
    note: str = "",
    worktree_root: str | Path | None = None,
    pr_numbers: Sequence[int | str] | None = None,
    emit_ledger: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Emit a deterministic ``ShatterHandoffV1`` packet from a persisted plan."""
    from fractalpus.bus.shatter import plan_collision_free_worktree_handoff

    root = Path(repo_root).resolve()
    target = _resolve_plan_path(root, plan_path)
    if not target.is_file():
        return {
            "schema_version": SHATTER_HANDOFF_SCHEMA,
            "action": "handoff",
            "ok": False,
            "repo_root": str(root),
            "plan_path": str(target),
            "error": f"No shatter plan found at {target}",
        }
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "schema_version": SHATTER_HANDOFF_SCHEMA,
            "action": "handoff",
            "ok": False,
            "repo_root": str(root),
            "plan_path": str(target),
            "error": f"Failed to parse shatter plan: {exc}",
        }
    empty_train_handoff = {
        "ready": False,
        "prs": [],
        "command": "fractalpus train stream --prs <green_subset>",
        "strategy": "stream_merge_green_disjoint_prs",
    }
    if not isinstance(data, Mapping):
        return {
            "schema_version": SHATTER_HANDOFF_SCHEMA,
            "action": "handoff",
            "ok": False,
            "collision_free": False,
            "repo_root": str(root),
            "plan_path": str(target),
            "train_handoff": empty_train_handoff,
            "error": "Saved shatter plan rejected: expected JSON object",
        }
    declared_repo = str(data.get("repo_root") or "").strip()
    if declared_repo:
        if os.path.normcase(str(Path(declared_repo).resolve())) != os.path.normcase(str(root)):
            return {
                "schema_version": SHATTER_HANDOFF_SCHEMA,
                "action": "handoff",
                "ok": False,
                "collision_free": False,
                "repo_root": str(root),
                "plan_path": str(target),
                "wave_id": str(data.get("wave_id") or ""),
                "train_handoff": empty_train_handoff,
                "error": (
                    f"Saved shatter plan repo_root ({declared_repo}) "
                    f"does not match requested repo_root ({root})"
                ),
            }
    slices = data.get("slices") if isinstance(data.get("slices"), list) else []
    rejection_reasons: list[str] = []
    if data.get("ok") is not True:
        rejection_reasons.append("plan ok is not True")
    if data.get("disjoint_verified") is not True:
        rejection_reasons.append("plan disjoint_verified is not True")
    if int(data.get("overlap_count") or 0) != 0:
        rejection_reasons.append(f"plan overlap_count is {int(data.get('overlap_count') or 0)}")
    if not slices:
        rejection_reasons.append("plan has no slices")
    if rejection_reasons:
        return {
            "schema_version": SHATTER_HANDOFF_SCHEMA,
            "action": "handoff",
            "ok": False,
            "disjoint_verified": False,
            "collision_free": False,
            "repo_root": str(data.get("repo_root") or root),
            "plan_path": str(target),
            "wave_id": str(data.get("wave_id") or ""),
            "train_handoff": empty_train_handoff,
            "error": f"Saved shatter plan rejected: {', '.join(rejection_reasons)}",
        }
    wave_id = str(data.get("wave_id") or "")
    worktree_handoff = plan_collision_free_worktree_handoff(
        root,
        slices=slices,
        wave_id=wave_id,
        worktree_root=worktree_root,
        pr_numbers=pr_numbers,
        dry_run=dry_run,
        emit_ledger=emit_ledger,
    )
    collision_free = bool(worktree_handoff.get("collision_free", False))
    packet: dict[str, Any] = {
        "schema_version": SHATTER_HANDOFF_SCHEMA,
        "action": "handoff",
        "ok": True,
        "repo_root": str(data.get("repo_root") or root),
        "plan_path": str(target),
        "wave_id": wave_id,
        "goal": str(data.get("goal") or ""),
        "parent_cid": str(parent_cid or ""),
        "note": str(note or ""),
        "disjoint_verified": bool(data.get("disjoint_verified", False)),
        "slice_count": len(slices),
        "slices": [
            {
                "slice_id": s.get("slice_id"),
                "role": s.get("role"),
                "owned_globs": s.get("owned_globs") or [],
                "dependencies": s.get("dependencies") or [],
            }
            for s in slices
            if isinstance(s, Mapping)
        ],
        "manifest_path": data.get("manifest_path"),
        "collision_free": collision_free,
        "worktree_handoff": worktree_handoff,
        "train_handoff": worktree_handoff.get("train_handoff") or {},
        "next_command": (
            f"fractalpus shatter status --repo-root {root} --plan {target} --json"
        ),
    }
    if not collision_free:
        packet["ok"] = False
        packet["error"] = worktree_handoff.get("error") or "Cross-slice file collision detected"
    if out_path:
        dest = _resolve_plan_path(root, out_path)
        _atomic_write_json(dest, packet)
        packet["handoff_path"] = str(dest)
    if emit_ledger and not dry_run:
        _emit_shatter_organ_effect(
            action="handoff",
            consumer_id="fractalpus.commands.shatter_cmd:cli",
            before=f"wave_id={wave_id},slices={len(slices)}",
            after=f"ok={bool(packet['ok'])},collision_free={collision_free}",
            receipt_id=f"shatter_handoff:{wave_id}:{len(slices)}",
            effective=bool(packet["ok"]),
            ops_dir=root / ".ops",
            detail={
                "wave_id": wave_id,
                "slice_count": len(slices),
                "collision_free": collision_free,
                "plan_path": str(target),
            },
        )
    return packet


def _format_plan_summary(plan: Mapping[str, Any]) -> str:
    lines = [
        f"ShatterSlicePlanV1 ({plan.get('granularity', 'micro')}): "
        f"{plan.get('file_count', 0)} files -> {plan.get('lane_count', 0)} slices "
        f"({plan.get('stage0_strangler_count', 0)} Stage-0, {plan.get('micro_lane_count', 0)} micro)",
        f"Repo: {plan.get('repo_root', '')}",
        f"Wave: {plan.get('wave_id', '')}",
        f"Disjoint: {'OK' if plan.get('disjoint_verified') else 'FAILED'} (overlaps={plan.get('overlap_count', 0)})",
        f"Engine: {plan.get('engine', 'python_fallback')} (native={bool(plan.get('used_native_architect', False))})",
    ]
    if plan.get("goal"):
        lines.append(f"Goal: {plan['goal']}")
    if plan.get("plan_path"):
        lines.append(f"Plan: {plan['plan_path']}")
    if plan.get("error"):
        lines.append(f"Error: {plan['error']}")
    return "\n".join(lines)


def _add_common_compile_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--goal", default="", help="Mission goal or epic description.")
    parser.add_argument("--repo-root", dest="repo_root", default=".", help="Repository root (default: .).")
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Repeatable or comma-separated repo-relative path, directory, or glob filter.",
    )
    parser.add_argument("--epic", "--epic-issue", dest="epic_issue", default=None, help="GitHub epic issue number.")
    parser.add_argument("--granularity", choices=("micro", "cluster"), default="micro")
    parser.add_argument("--parent-cid", dest="parent_cid", default="", help="Parent conversation ID.")
    parser.add_argument("--wave-id", dest="wave_id", default="", help="Explicit wave ID.")
    parser.add_argument("--budget-tokens", dest="budget_tokens", type=int, default=None)
    parser.add_argument("--include-tests", dest="include_tests", action="store_true")
    parser.add_argument("--json", dest="json_output", action="store_true", help="Emit JSON receipt.")


def _parse_pr_numbers(raw_values: Sequence[str] | None) -> list[str] | None:
    if not raw_values:
        return None
    items: list[str] = []
    for raw in raw_values:
        for part in str(raw).split(","):
            token = part.strip()
            if token:
                items.append(token)
    return items or None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus shatter",
        allow_abbrev=False,
        description="Optional power-user override over autonomic bus shatter / wave_compiler.",
    )
    sub = parser.add_subparsers(dest="shatter_subcmd")

    p_part = sub.add_parser("partition", help="Compile a verified AST-disjoint ShatterSlicePlanV1.")
    _add_common_compile_flags(p_part)
    p_part.add_argument("--out", default=None, help="Write ShatterSlicePlanV1 JSON to this path.")
    p_part.add_argument("--manifest-out", dest="manifest_out", default=None, help="Write bus launch manifest JSON.")
    p_part.add_argument("--board-plan-out", dest="board_plan_out", default=None)
    p_part.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview without writing files/ledger.")

    p_disp = sub.add_parser("dispatch", help="Compile manifest and optionally run `fractalpus bus launch`.")
    _add_common_compile_flags(p_disp)
    p_disp.add_argument("--manifest-out", dest="manifest_out", default=None)
    p_disp.add_argument("--worktree-root", dest="worktree_root", default=None, help="Root directory for isolated slice worktrees.")
    p_disp.add_argument("--prs", action="append", default=[], help="Comma-separated or repeatable PR numbers for train handoff.")
    p_disp.add_argument("--execute", action="store_true", help="Actually invoke `fractalpus bus launch`.")

    p_stat = sub.add_parser("status", help="Inspect the latest persisted ShatterSlicePlanV1.")
    p_stat.add_argument("--repo-root", dest="repo_root", default=".")
    p_stat.add_argument("--plan", dest="plan_path", default=None)
    p_stat.add_argument("--json", dest="json_output", action="store_true")

    p_hand = sub.add_parser("handoff", help="Generate a ShatterHandoffV1 packet from a persisted plan.")
    p_hand.add_argument("--repo-root", dest="repo_root", default=".")
    p_hand.add_argument("--plan", dest="plan_path", default=None)
    p_hand.add_argument("--out", default=None)
    p_hand.add_argument("--parent-cid", dest="parent_cid", default="")
    p_hand.add_argument("--note", default="")
    p_hand.add_argument("--worktree-root", dest="worktree_root", default=None, help="Root directory for isolated slice worktrees.")
    p_hand.add_argument("--prs", action="append", default=[], help="Comma-separated or repeatable PR numbers for train handoff.")
    p_hand.add_argument("--json", dest="json_output", action="store_true")

    p_mcp = sub.add_parser("mcp", help="Inspect or register the shatter MCP tool schema.")
    p_mcp.add_argument("--register", action="store_true", help="Register the shatter tool into the MCP registry.")
    p_mcp.add_argument("--json", dest="json_output", action="store_true")
    return parser


def _dispatch_shatter(forwarded: list[str]) -> int:
    parser = _build_parser()
    if not forwarded or forwarded[0] in ("-h", "--help"):
        parser.print_help()
        return 0
    try:
        args = parser.parse_args(forwarded)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if not exc.code else 2)

    subcmd = args.shatter_subcmd
    if subcmd not in _SUBCOMMANDS:
        parser.print_help()
        return 2

    try:
        if subcmd == "partition":
            result = run_partition(
                args.repo_root,
                goal=args.goal,
                scope=args.scope,
                epic_issue=args.epic_issue,
                granularity=args.granularity,
                parent_cid=args.parent_cid,
                wave_id=args.wave_id,
                budget_tokens=args.budget_tokens,
                include_tests=bool(args.include_tests),
                out_path=args.out,
                manifest_out=args.manifest_out,
                board_plan_out=args.board_plan_out,
                dry_run=bool(args.dry_run),
                emit_ledger=not bool(args.dry_run),
            )
            if args.json_output:
                print(json.dumps(result, indent=2, sort_keys=False))
            else:
                print(_format_plan_summary(result))
            return 0 if result.get("ok") else 1

        if subcmd == "dispatch":
            result = run_dispatch(
                args.repo_root,
                goal=args.goal,
                scope=args.scope,
                epic_issue=args.epic_issue,
                granularity=args.granularity,
                parent_cid=args.parent_cid,
                wave_id=args.wave_id,
                manifest_out=args.manifest_out,
                include_tests=bool(args.include_tests),
                execute=bool(args.execute),
                emit_ledger=bool(args.execute),
                worktree_root=args.worktree_root,
                pr_numbers=_parse_pr_numbers(args.prs),
            )
            if args.json_output:
                print(json.dumps(result, indent=2, sort_keys=False))
            else:
                status_label = "DISPATCHED" if result.get("dispatched") else "DRY-RUN"
                print(f"Shatter Dispatch [{status_label}]: ok={result.get('ok')}")
                print(_format_plan_summary(result["plan"]))
                print(f"Launch command: {' '.join(result['launch_command'])}")
            return 0 if result.get("ok") else 1

        if subcmd == "status":
            result = run_status(args.repo_root, plan_path=args.plan_path)
            if args.json_output:
                print(json.dumps(result, indent=2, sort_keys=False))
            else:
                print(
                    f"Shatter Status: found={result.get('found')} ok={result.get('ok')} "
                    f"lanes={result.get('lane_count', 0)} wave={result.get('wave_id', '')}"
                )
                if result.get("error"):
                    print(f"Error: {result['error']}", file=sys.stderr)
            return 0 if result.get("ok") else 1

        if subcmd == "mcp":
            from fractalpus.mcp_server.shatter_tool import (
                list_shatter_tools,
                register_shatter_tools,
            )

            registered = register_shatter_tools() if bool(args.register) else []
            tools = list_shatter_tools()
            payload = {
                "ok": True,
                "action": "mcp",
                "registered": registered,
                "tools": tools,
            }
            if args.json_output:
                print(json.dumps(payload, indent=2, sort_keys=False))
            else:
                names = ", ".join(t["name"] for t in tools)
                print(f"Shatter MCP tools: {names} (registered={registered})")
            return 0

        result = run_handoff(
            args.repo_root,
            plan_path=args.plan_path,
            out_path=args.out,
            parent_cid=args.parent_cid,
            note=args.note,
            worktree_root=args.worktree_root,
            pr_numbers=_parse_pr_numbers(args.prs),
        )
        if args.json_output:
            print(json.dumps(result, indent=2, sort_keys=False))
        else:
            print(
                f"Shatter Handoff ({result.get('schema_version')}): "
                f"ok={result.get('ok')} slices={result.get('slice_count', 0)}"
            )
            if result.get("handoff_path"):
                print(f"Handoff: {result['handoff_path']}")
            if result.get("error"):
                print(f"Error: {result['error']}", file=sys.stderr)
        return 0 if result.get("ok") else 1
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def cmd_shatter(args: argparse.Namespace) -> int:
    return _dispatch_shatter(list(getattr(args, "shatter_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "shatter",
        add_help=False,
        help="Optional override CLI for AST-disjoint wave shattering (partition|dispatch|status|handoff).",
    )
    parser.add_argument("shatter_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=cmd_shatter)
    return parser


COMMAND_SPEC = CommandSpec(
    name="shatter",
    help="Optional override CLI for AST-disjoint wave shattering (partition|dispatch|status|handoff).",
    register_parser=register_parser,
    handler=cmd_shatter,
    passthrough=True,
    dispatch=_dispatch_shatter,
    group="orchestration",
)

__all__ = [
    "COMMAND_SPEC",
    "SHATTER_HANDOFF_SCHEMA",
    "SHATTER_PLAN_SCHEMA",
    "build_shatter_slice_plan",
    "cmd_shatter",
    "register_parser",
    "run_dispatch",
    "run_handoff",
    "run_partition",
    "run_status",
]
