"""Bus command cell: audit-worktrees."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus
from fractalpus.bus.worktree_pool import (
    bind_shift_card_worktree,
    build_shared_cargo_env,
    find_reparse_points,
    is_reparse_point,
    resolve_shared_cargo_target_dir,
    unlink_reparse_points,
)
from fractalpus.worktree_ops import (
    CANONICAL_WORKTREE_ROOT,
    LEGACY_WORKTREE_ROOTS,
    classify_worktree_root_kind,
    is_managed_worktree_path,
    resolve_canonical_worktree_root,
    resolve_worktree_path,
)

__all__ = [
    "BUS_COMMAND_SPEC",
    "CANONICAL_WORKTREE_ROOT",
    "LEGACY_WORKTREE_ROOTS",
    "audit_worktrees",
    "bind_shift_card_worktree",
    "build_shared_cargo_env",
    "check_root_checkout_branch_isolation",
    "classify_worktree_root_kind",
    "classify_worktrees",
    "cmd_audit_worktrees",
    "find_reparse_points",
    "is_managed_worktree_path",
    "is_reparse_point",
    "register_worktree_commands",
    "resolve_canonical_worktree_root",
    "resolve_shared_cargo_target_dir",
    "resolve_worktree_path",
    "unlink_reparse_points",
]


def _resolve_git_path(base: pathlib.Path, raw: str) -> pathlib.Path:
    p = pathlib.Path(raw)
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def check_root_checkout_branch_isolation(
    repo_path: pathlib.Path | str,
    *,
    default_branch: str = "main",
    run_cmd: Any = None,
) -> dict[str, Any]:
    """Fail-closed check ensuring primary repo root checkouts stay on default_branch.

    Linked isolated worktrees may check out any feature branch. Missing paths,
    non-git directories, git command failures, or ambiguous output return ``ok=False``.
    """
    ob = resolve_org_bus()
    runner = run_cmd or ob._run_cmd_capture
    raw_str = str(repo_path or "").strip()
    if not raw_str:
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": "missing_repo_path",
            "repo_path": raw_str,
        }

    path = pathlib.Path(raw_str)
    try:
        resolved = path.resolve()
    except OSError as exc:
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": f"invalid_repo_path:{type(exc).__name__}",
            "repo_path": raw_str,
        }

    if not resolved.exists() or not resolved.is_dir():
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": "missing_repo_path",
            "repo_path": str(resolved),
        }

    try:
        rc, out, err = runner(
            [
                "git",
                "-C",
                str(resolved),
                "rev-parse",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
                "--abbrev-ref",
                "HEAD",
            ]
        )
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": f"git_command_exception:{type(exc).__name__}",
            "repo_path": str(resolved),
        }

    if rc != 0:
        err_text = str(err or out or "").strip().lower()
        reason = "not_a_git_repository" if "not a git repository" in err_text else f"git_rev_parse_failed:rc={rc}"
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": reason,
            "repo_path": str(resolved),
        }

    lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    if len(lines) < 4:
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": "",
            "reason": "ambiguous_git_rev_parse_output",
            "repo_path": str(resolved),
        }

    toplevel_raw, git_dir_raw, common_dir_raw, branch = lines[0], lines[1], lines[2], lines[3]
    try:
        toplevel_path = _resolve_git_path(resolved, toplevel_raw)
        git_dir = _resolve_git_path(toplevel_path, git_dir_raw)
        common_dir = _resolve_git_path(toplevel_path, common_dir_raw)
    except OSError as exc:
        return {
            "ok": False,
            "is_primary_root": None,
            "branch": branch,
            "reason": f"invalid_git_dir:{type(exc).__name__}",
            "repo_path": str(resolved),
        }

    is_primary_root = ob._norm_resolved_path(git_dir) == ob._norm_resolved_path(common_dir)
    if not is_primary_root:
        return {
            "ok": True,
            "is_primary_root": False,
            "branch": branch,
            "reason": "linked_worktree",
            "repo_path": str(resolved),
        }

    if branch == "HEAD":
        return {
            "ok": False,
            "is_primary_root": True,
            "branch": branch,
            "reason": "primary_root_detached_head",
            "repo_path": str(resolved),
        }

    if branch != default_branch:
        return {
            "ok": False,
            "is_primary_root": True,
            "branch": branch,
            "reason": "primary_root_non_default_branch",
            "repo_path": str(resolved),
        }

    return {
        "ok": True,
        "is_primary_root": True,
        "branch": branch,
        "reason": "primary_root_on_default_branch",
        "repo_path": str(resolved),
    }


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.worktrees"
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


def classify_worktrees(
    worktrees: list[dict[str, Any]],
    *,
    main_repo_root: pathlib.Path,
    active_branches: set[str] | None = None,
    active_paths: set[str] | None = None,
    has_manifest: bool | None = None,
) -> dict[str, Any]:
    """Classify worktrees into `protected`, `active`, `stale`, and `untracked` using Path.resolve() normalization."""
    ob = resolve_org_bus()
    main_norm = ob._norm_resolved_path(main_repo_root)
    eff_has_manifest = (
        bool(has_manifest)
        if has_manifest is not None
        else (active_branches is not None or active_paths is not None)
    )
    branches_set = {ob._norm_branch_ref(b) for b in (active_branches or set()) if ob._norm_branch_ref(b)}
    paths_norm = {ob._norm_resolved_path(p) for p in (active_paths or set()) if str(p).strip()}
    protected: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    untracked: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []

    for wt in worktrees:
        if not isinstance(wt, dict):
            malformed.append({"record": repr(wt), "reason": "non_dict_record"})
            continue
        item = dict(wt)
        raw_path = str(wt.get("path") or "").strip()
        if not raw_path:
            item["reason"] = "missing_path_field"
            malformed.append(item)
            continue
        wt_path = pathlib.Path(raw_path)
        wt_norm = ob._norm_resolved_path(wt_path)
        exists = wt_path.exists()
        item["resolved_path"] = str(wt_path.resolve())
        item["exists"] = exists
        item["root_kind"] = classify_worktree_root_kind(wt_path, main_repo_root)
        item["is_managed_root"] = item["root_kind"] in {"canonical", "legacy"}
        branch = ob._norm_branch_ref(wt.get("branch"))

        if wt_norm == main_norm:
            item["reason"] = "main_repo_root"
            protected.append(item)
        elif wt.get("bare"):
            item["reason"] = "bare"
            protected.append(item)
        elif wt.get("locked"):
            item["reason"] = "locked_worktree"
            protected.append(item)
        elif wt.get("prunable"):
            item["reason"] = "prunable"
            stale.append(item)
        elif not exists:
            item["reason"] = "missing_path"
            stale.append(item)
        elif branch and branch in branches_set:
            item["reason"] = "active_branch"
            active.append(item)
        elif wt_norm in paths_norm:
            item["reason"] = "active_path"
            active.append(item)
        elif not eff_has_manifest:
            item["reason"] = "no_manifest"
            untracked.append(item)
        else:
            item["reason"] = "untracked_branch_and_path"
            stale.append(item)

    return {
        "main_repo_root": str(pathlib.Path(main_repo_root).resolve()),
        "canonical_worktree_root": str(resolve_canonical_worktree_root(main_repo_root)),
        "legacy_worktree_roots": list(LEGACY_WORKTREE_ROOTS),
        "protected": protected,
        "active": active,
        "stale": stale,
        "untracked": untracked,
        "malformed": malformed,
    }


def audit_worktrees(
    *,
    repo_root: pathlib.Path,
    apply: bool = False,
    prune: bool = False,
    manifest: str = "",
    run_cmd: Any = None,
) -> tuple[dict[str, Any], int]:
    ob = resolve_org_bus()
    runner = run_cmd or ob._run_cmd_capture
    resolved_root = pathlib.Path(repo_root).resolve()
    has_manifest = bool(str(manifest or "").strip())
    if has_manifest:
        try:
            active_branches, active_paths = ob._extract_active_from_manifest(manifest, strict=bool(apply))
        except ValueError as exc:
            mode = "apply" if apply else ("prune" if prune else "audit")
            _emit_bus_decision_effect(
                action="audit_worktrees",
                effective=False,
                consumer_id="fractalpus.bus.worktrees.audit_caller",
                activation_mechanism="fractalpus/bus/worktrees.py:audit_worktrees",
                before="manifest_parse",
                after=f"error:{type(exc).__name__}",
                receipt_id=f"wt_audit_err:{resolved_root.name}",
                ops_dir=resolved_root / ".ops",
                detail={"mode": mode, "exit_code": 2},
            )
            return {"error": str(exc), "manifest": str(manifest), "mode": mode}, 2
    else:
        active_branches, active_paths = set(), set()

    # Always consult active non-retired shift-card worktree paths & branches so
    # active agent worktrees are never pruned even without --manifest.
    shift_discovery_error = ""
    try:
        from fractalpus.autopilot.disk_worktree_watchdog import (
            collect_active_shift_worktree_info,
        )

        shift_paths, shift_branches = collect_active_shift_worktree_info(resolved_root)
        active_paths = set(active_paths) | shift_paths
        active_branches = set(active_branches) | shift_branches
    except Exception as exc:
        shift_discovery_error = f"{type(exc).__name__}: {exc}"

    rc, out, err = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        _emit_bus_decision_effect(
            action="audit_worktrees",
            effective=False,
            consumer_id="fractalpus.bus.worktrees.audit_caller",
            activation_mechanism="fractalpus/bus/worktrees.py:audit_worktrees",
            before="worktree_list",
            after=f"git_rc={rc}",
            receipt_id=f"wt_audit_git_err:{resolved_root.name}",
            ops_dir=resolved_root / ".ops",
            detail={"git_rc": rc, "exit_code": 1},
        )
        return {"error": f"git worktree list failed (rc={rc}): {err.strip()}"}, 1
    worktrees = ob.parse_git_worktree_porcelain(out)
    # Ensure locked worktrees are always flagged even if parser omits `locked`.
    locked_norms: set[str] = set()
    cur_wt_raw = ""
    for raw_line in str(out or "").splitlines():
        line = raw_line.strip()
        if not line:
            cur_wt_raw = ""
        elif line.startswith("worktree "):
            cur_wt_raw = line[len("worktree ") :].strip()
        elif cur_wt_raw and (line == "locked" or line.startswith("locked ")):
            locked_norms.add(ob._norm_resolved_path(pathlib.Path(cur_wt_raw)))
    if locked_norms:
        for wt in worktrees:
            raw_p = str(wt.get("path") or "").strip()
            if raw_p and ob._norm_resolved_path(pathlib.Path(raw_p)) in locked_norms:
                wt["locked"] = True
    report = classify_worktrees(
        worktrees,
        main_repo_root=resolved_root,
        active_branches=active_branches,
        active_paths=active_paths,
        has_manifest=has_manifest,
    )
    report["mode"] = "apply" if apply else ("prune" if prune else "audit")
    report["root_checkout_isolation"] = check_root_checkout_branch_isolation(
        resolved_root,
        run_cmd=runner,
    )
    report["removed"] = []
    report["errors"] = []
    report["pruned"] = False
    if shift_discovery_error:
        report["shift_discovery_error"] = shift_discovery_error
    exit_code = 0

    if apply and shift_discovery_error:
        report["errors"].append({
            "action": "shift_discovery",
            "returncode": 1,
            "stderr": f"Refusing to remove worktrees because active shift discovery failed: {shift_discovery_error}",
        })
        exit_code = 1
    elif apply:
        main_norm = ob._norm_resolved_path(resolved_root)
        active_paths_norm = {ob._norm_resolved_path(p) for p in active_paths if str(p).strip()}
        active_branches_norm = {ob._norm_branch_ref(b) for b in active_branches if ob._norm_branch_ref(b)}
        for wt in report["stale"]:
            if not wt.get("exists") or wt.get("prunable"):
                continue
            if wt.get("locked") or wt.get("bare"):
                continue
            wt_path = pathlib.Path(str(wt["path"]))
            wt_norm = ob._norm_resolved_path(wt_path)
            branch = ob._norm_branch_ref(wt.get("branch"))
            if wt_norm == main_norm or wt_norm in active_paths_norm or (branch and branch in active_branches_norm):
                continue
            # Safely unlink any Windows NTFS ReparsePoint junctions / symlinks inside
            # the worktree BEFORE calling `git worktree remove` so targets are never wiped.
            unlink_reparse_points(wt_path)
            # Strictly `git worktree remove` without `--force` (never rm -rf / shutil.rmtree).
            if run_cmd is None and ob.worktree_ops is not None:
                wt_res = ob.worktree_ops.remove_worktree_safe(
                    wt_path,
                    repo_root=resolved_root,
                    dry_run=not apply,
                    prune=prune,
                )
                if wt_res.get("ok") and wt_res.get("removed"):
                    report["removed"].append(str(wt.get("resolved_path") or wt_path))
                elif not wt_res.get("ok"):
                    report["errors"].append({
                        "path": str(wt.get("resolved_path") or wt_path),
                        "returncode": 1,
                        "stderr": str(wt_res.get("error") or wt_res.get("reason_code") or "remove_worktree_safe failed"),
                    })
                    exit_code = 1
            else:
                r_rc, r_out, r_err = runner(["git", "-C", str(resolved_root), "worktree", "remove", str(wt_path)])
                if r_rc == 0:
                    report["removed"].append(str(wt.get("resolved_path") or wt_path))
                else:
                    report["errors"].append({
                        "path": str(wt.get("resolved_path") or wt_path),
                        "returncode": r_rc,
                        "stderr": (r_err or r_out).strip(),
                    })
                    exit_code = 1

    if prune:
        p_rc, p_out, p_err = runner(["git", "-C", str(resolved_root), "worktree", "prune"])
        report["pruned"] = p_rc == 0
        if p_rc != 0:
            report["errors"].append({
                "action": "prune",
                "returncode": p_rc,
                "stderr": (p_err or p_out).strip(),
            })
            exit_code = 1

    _emit_bus_decision_effect(
        action="audit_worktrees",
        effective=(exit_code == 0 and (bool(report["removed"]) or bool(report["pruned"]) or bool(worktrees))),
        consumer_id="fractalpus.bus.worktrees.audit_caller",
        activation_mechanism="fractalpus/bus/worktrees.py:audit_worktrees",
        before=f"mode={report['mode']},worktrees={len(worktrees)}",
        after=f"stale={len(report['stale'])},removed={len(report['removed'])},pruned={report['pruned']},rc={exit_code}",
        receipt_id=f"wt_audit:{report['mode']}:{len(worktrees)}:{len(report['removed'])}:{int(report['pruned'])}",
        ops_dir=resolved_root / ".ops",
        detail={
            "mode": report["mode"],
            "worktree_count": len(worktrees),
            "stale_count": len(report["stale"]),
            "removed_count": len(report["removed"]),
            "pruned": bool(report["pruned"]),
            "exit_code": exit_code,
        },
    )
    return report, exit_code


def cmd_audit_worktrees(args: argparse.Namespace) -> int:
    _ = resolve_org_bus()
    repo_root = pathlib.Path(args.repo_root).resolve() if args.repo_root else pathlib.Path.cwd().resolve()
    report, rc = audit_worktrees(
        repo_root=repo_root,
        apply=bool(args.apply),
        prune=bool(args.prune),
        manifest=args.manifest,
    )
    print(json.dumps(report, indent=2), flush=True)
    _emit_bus_decision_effect(
        action="cmd_audit_worktrees",
        effective=(rc == 0),
        consumer_id="fractalpus.bus.worktrees.cli_caller",
        activation_mechanism="fractalpus/bus/worktrees.py:cmd_audit_worktrees",
        before=f"apply={bool(args.apply)},prune={bool(args.prune)}",
        after=f"rc={rc},removed={len(report.get('removed') or ())},pruned={bool(report.get('pruned'))}",
        receipt_id=f"wt_cmd_audit:{rc}:{len(report.get('removed') or ())}",
        ops_dir=repo_root / ".ops",
        detail={"apply": bool(args.apply), "prune": bool(args.prune), "rc": rc},
    )
    return rc


def _cmd_close_wave(args):
    try:
        from fractalpus.bus.close_wave import cmd_close_wave
        rc = cmd_close_wave(args)
    except ImportError:
        rc = resolve_org_bus().cmd_close_wave(args)
    _emit_bus_decision_effect(
        action="close_wave_delegate",
        effective=(rc == 0),
        consumer_id="fractalpus.bus.close_wave",
        activation_mechanism="fractalpus/bus/worktrees.py:_cmd_close_wave",
        before="close_wave_dispatch",
        after=f"rc={rc}",
        receipt_id=f"wt_close_wave:{rc}",
        ops_dir=pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())).resolve() / ".ops",
        detail={"rc": rc},
    )
    return rc


def register_worktree_commands(subparsers, org_bus_mod=None):
    _ = resolve_org_bus(org_bus_mod)

    p_awt = subparsers.add_parser("audit-worktrees", allow_abbrev=False)
    p_awt.add_argument("--repo-root", default="")
    p_awt.add_argument("--apply", action="store_true", help="Remove stale existing worktrees via `git worktree remove` (never --force or rm -rf)")
    p_awt.add_argument("--prune", action="store_true", help="Run `git worktree prune` after audit/apply")
    p_awt.add_argument("--manifest", default="")
    p_awt.add_argument("--json", action="store_true")
    p_awt.set_defaults(func=cmd_audit_worktrees)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("audit-worktrees",),
    register=register_worktree_commands,
    help="Audit worktrees",
)
