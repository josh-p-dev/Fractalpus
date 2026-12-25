"""Bus command cell: audit-worktrees, close-wave."""
from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus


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

    for wt in worktrees:
        item = dict(wt)
        raw_path = str(wt.get("path") or "").strip()
        if not raw_path:
            continue
        wt_path = pathlib.Path(raw_path)
        wt_norm = ob._norm_resolved_path(wt_path)
        exists = wt_path.exists()
        item["resolved_path"] = str(wt_path.resolve())
        item["exists"] = exists
        branch = ob._norm_branch_ref(wt.get("branch"))

        if wt_norm == main_norm:
            item["reason"] = "main_repo_root"
            protected.append(item)
        elif wt.get("bare"):
            item["reason"] = "bare"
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
        "protected": protected,
        "active": active,
        "stale": stale,
        "untracked": untracked,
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
            return {"error": str(exc), "manifest": str(manifest), "mode": "apply" if apply else ("prune" if prune else "audit")}, 2
    else:
        active_branches, active_paths = set(), set()
    rc, out, err = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        return {"error": f"git worktree list failed (rc={rc}): {err.strip()}"}, 1
    worktrees = ob.parse_git_worktree_porcelain(out)
    report = classify_worktrees(
        worktrees,
        main_repo_root=resolved_root,
        active_branches=active_branches,
        active_paths=active_paths,
        has_manifest=has_manifest,
    )
    report["mode"] = "apply" if apply else ("prune" if prune else "audit")
    report["removed"] = []
    report["errors"] = []
    report["pruned"] = False
    exit_code = 0

    if apply:
        main_norm = ob._norm_resolved_path(resolved_root)
        for wt in report["stale"]:
            if not wt.get("exists") or wt.get("prunable"):
                continue
            wt_path = pathlib.Path(str(wt["path"]))
            if ob._norm_resolved_path(wt_path) == main_norm:
                continue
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
    return rc


def _cmd_close_wave(args):
    return resolve_org_bus().cmd_close_wave(args)


def register_worktree_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_awt = subparsers.add_parser("audit-worktrees", allow_abbrev=False)
    p_awt.add_argument("--repo-root", default="")
    p_awt.add_argument("--apply", action="store_true", help="Remove stale existing worktrees via `git worktree remove` (never --force or rm -rf)")
    p_awt.add_argument("--prune", action="store_true", help="Run `git worktree prune` after audit/apply")
    p_awt.add_argument("--manifest", default="")
    p_awt.add_argument("--json", action="store_true")
    p_awt.set_defaults(func=cmd_audit_worktrees)

    p_cw = subparsers.add_parser("close-wave", allow_abbrev=False)
    p_cw.add_argument("--wave", required=True)
    p_cw.add_argument("--manifest", default="")
    p_cw.add_argument("--repo-root", default="")
    p_cw.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_cw.add_argument("--ops-dir", default="")
    p_cw.add_argument("--current-md", default="")
    p_cw.add_argument("--handoff-out", default="")
    p_cw.add_argument("--intent", default="")
    p_cw.add_argument("--next-move", action="append", default=[])
    p_cw.add_argument("--no-retire", action="store_true")
    p_cw.add_argument("--dry-run", action="store_true")
    p_cw.add_argument("--archive", dest="archive", action="store_true")
    p_cw.add_argument("--no-archive", dest="archive", action="store_false")
    p_cw.add_argument("--recursive", dest="recursive", action="store_true")
    p_cw.add_argument("--no-recursive", dest="recursive", action="store_false")
    org_bus._add_telemetry_cli_args(p_cw)
    p_cw.set_defaults(func=_cmd_close_wave, archive=True, recursive=True)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("audit-worktrees", "close-wave"),
    register=register_worktree_commands,
    help="Audit worktrees and close waves",
)
