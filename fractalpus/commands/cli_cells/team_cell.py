"""Multi-human co-swarm CLI cell (team: join, lease, renew, release, status, branch)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import _cli_attr, _import_fractalpus_module


def _team_resolve_repo_root(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "repo", None) or ".").resolve()


def _team_resolve_handle(args: argparse.Namespace, repo_root: Path, error_cls: type[Exception]) -> str:
    explicit = getattr(args, "handle", None)
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        import config_loader  # type: ignore[import-not-found]
    except ImportError:
        from scripts import config_loader  # type: ignore[no-redef]
    cfg = config_loader.load_local_team_config(repo_root)
    handle = str(cfg.get("handle") or "").strip() if isinstance(cfg, dict) else ""
    if not handle:
        raise error_cls("No GitHub handle configured. Run `fractalpus team join --handle <gh_handle>` or pass --handle.")
    return handle


def _team_resolve_github_repo(args: argparse.Namespace, repo_root: Path, error_cls: type[Exception]) -> str:
    explicit = getattr(args, "github_repo", None)
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        import config_loader  # type: ignore[import-not-found]
    except ImportError:
        from scripts import config_loader  # type: ignore[no-redef]
    repo = config_loader.resolve_github_repo(repo_root) if hasattr(config_loader, "resolve_github_repo") else ""
    if not repo:
        try:
            import gh_board  # type: ignore[import-not-found]
        except ImportError:
            from scripts import gh_board  # type: ignore[no-redef]
        if hasattr(gh_board, "resolve_repo"):
            try:
                repo = str(gh_board.resolve_repo(cwd=repo_root) or "").strip()
            except Exception:
                repo = ""
    if not repo:
        raise error_cls("Could not resolve GitHub repository (owner/repo). Pass --github-repo or configure github.repo.")
    return repo


def _team_emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def cmd_team(args: argparse.Namespace) -> int:
    _team_mod = _cli_attr("_import_fractalpus_module", _import_fractalpus_module)("team_coswarm")
    DEFAULT_LEASE_TTL_SECONDS = _team_mod.DEFAULT_LEASE_TTL_SECONDS
    GitHubLeaseStore = _team_mod.GitHubLeaseStore
    LeaseConflictError = _team_mod.LeaseConflictError
    TeamCoswarmError = _team_mod.TeamCoswarmError
    TeamSecurityError = _team_mod.TeamSecurityError
    acquire_lease = _team_mod.acquire_lease
    compute_team_branch = _team_mod.compute_team_branch
    join_team = _team_mod.join_team
    lease_status = _team_mod.lease_status
    parse_ttl_seconds = _team_mod.parse_ttl_seconds
    release_lease = _team_mod.release_lease
    renew_lease = _team_mod.renew_lease

    subcmd = str(getattr(args, "team_command", "") or "").strip()
    repo_root = _team_resolve_repo_root(args)
    try:
        if subcmd == "join":
            res = join_team(args.handle, repo_root)
            _team_emit(
                args,
                {"ok": True, "command": "team join", **res},
                f"team join handle={res.get('handle')} branch_prefix={res.get('branch_prefix')}",
            )
            return 0

        if subcmd == "lease":
            globs = [g.strip() for g in (getattr(args, "glob", None) or []) if g and g.strip()]
            if getattr(args, "globs", None):
                globs.extend(g.strip() for g in str(args.globs).split(",") if g.strip())
            if not globs:
                raise TeamCoswarmError("At least one --glob or --globs pattern is required.")
            ttl_raw = getattr(args, "ttl", None)
            ttl_seconds = parse_ttl_seconds(ttl_raw) if ttl_raw is not None else DEFAULT_LEASE_TTL_SECONDS
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            rec = acquire_lease(store, issue=args.issue, holder=handle, globs=globs, ttl_seconds=ttl_seconds)
            _team_emit(
                args,
                {"ok": True, "command": "team lease", "lease": rec.to_dict()},
                f"team lease issue=#{rec.issue} holder={rec.holder} fencing_token={rec.fencing_token}",
            )
            return 0

        if subcmd == "renew":
            ttl_raw = getattr(args, "ttl", None)
            ttl_seconds = parse_ttl_seconds(ttl_raw) if ttl_raw is not None else DEFAULT_LEASE_TTL_SECONDS
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            rec = renew_lease(
                store,
                issue=args.issue,
                holder=handle,
                ttl_seconds=ttl_seconds,
                fencing_token=getattr(args, "fencing_token", None),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team renew", "lease": rec.to_dict()},
                f"team renew issue=#{rec.issue} holder={rec.holder} expires={rec.expires_utc}",
            )
            return 0

        if subcmd == "release":
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            released = release_lease(
                store,
                issue=args.issue,
                holder=handle,
                fencing_token=getattr(args, "fencing_token", None),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team release", "issue": args.issue, "holder": handle, "released": bool(released)},
                f"team release issue=#{args.issue} holder={handle} released={bool(released)}",
            )
            return 0

        if subcmd == "status":
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            records = lease_status(
                store,
                issue=getattr(args, "issue", None),
                holder=getattr(args, "handle", None),
                include_expired=bool(getattr(args, "include_expired", False)),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team status", "leases": [r.to_dict() for r in records]},
                f"team status leases={len(records)}",
            )
            return 0

        if subcmd == "branch":
            branch_name = compute_team_branch(
                args.slug,
                handle=getattr(args, "handle", None),
                repo_root=repo_root,
            )
            _team_emit(
                args,
                {"ok": True, "command": "team branch", "branch": branch_name},
                branch_name,
            )
            return 0

        raise TeamCoswarmError(f"Unknown team subcommand: {subcmd!r}")
    except LeaseConflictError as exc:
        conflicts = [c.to_dict() if hasattr(c, "to_dict") else vars(c) for c in (getattr(exc, "conflicts", None) or [])]
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "conflicts": conflicts,
            },
            f"error: {exc}",
        )
        return 2
    except TeamSecurityError as exc:
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "conflicts": [],
            },
            f"error: {exc}",
        )
        return 2
    except Exception as exc:
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            f"error: {exc}",
        )
        return 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    if "team" in skip:
        return set()

    p_team = subparsers.add_parser("team", help="Multi-human co-swarm join, lease, renew, release, status, and branch.")
    team_sub = p_team.add_subparsers(dest="team_command", required=True)

    p_team_join = team_sub.add_parser("join", help="Register local GitHub handle in gitignored .ops/fractalpus.local.json.")
    p_team_join.add_argument("--handle", required=True, help="GitHub handle.")
    p_team_join.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_join.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_join.set_defaults(func=cmd_team)

    p_team_lease = team_sub.add_parser("lease", help="Acquire a glob lease for a GitHub issue.")
    p_team_lease.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_lease.add_argument("--glob", action="append", default=[], help="Owned file glob pattern (repeatable).")
    p_team_lease.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
    p_team_lease.add_argument("--ttl", default=None, help="Lease TTL (seconds or duration like 60m, 1h).")
    p_team_lease.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_lease.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_lease.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_lease.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_lease.set_defaults(func=cmd_team)

    p_team_renew = team_sub.add_parser("renew", help="Renew an existing glob lease.")
    p_team_renew.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_renew.add_argument("--ttl", default=None, help="Lease TTL (seconds or duration like 60m, 1h).")
    p_team_renew.add_argument("--fencing-token", dest="fencing_token", type=int, default=None, help="Expected fencing token.")
    p_team_renew.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_renew.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_renew.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_renew.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_renew.set_defaults(func=cmd_team)

    p_team_release = team_sub.add_parser("release", help="Release an existing glob lease.")
    p_team_release.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_release.add_argument("--fencing-token", dest="fencing_token", type=int, default=None, help="Expected fencing token.")
    p_team_release.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_release.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_release.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_release.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_release.set_defaults(func=cmd_team)

    p_team_status = team_sub.add_parser("status", help="Show active (or expired) team leases.")
    p_team_status.add_argument("--issue", type=int, default=None, help="Filter by GitHub issue number.")
    p_team_status.add_argument("--handle", default=None, help="Filter by GitHub handle.")
    p_team_status.add_argument("--include-expired", dest="include_expired", action="store_true", help="Include expired leases.")
    p_team_status.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_status.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_status.set_defaults(func=cmd_team)

    p_team_branch = team_sub.add_parser("branch", help="Compute or validate a namespaced swarm/<handle>/<slug> branch.")
    p_team_branch.add_argument("--slug", required=True, help="Branch slug or full swarm/<handle>/<slug> name.")
    p_team_branch.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_branch.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_branch.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_branch.set_defaults(func=cmd_team)

    return {"team"}


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_team_resolve_repo_root",
    "_team_resolve_handle",
    "_team_resolve_github_repo",
    "_team_emit",
    "cmd_team",
)
