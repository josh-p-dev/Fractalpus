"""Drop-in CLI cell for Cross-Harness Astra Peer Sniper Pool v2.

Exposes ``fractalpus astra-pool`` v2 subcommands (``audit``, ``classify``,
``verify-scars``, ``status``) via ``cli_cells`` auto-discovery and passthrough
dispatch without colliding with v1 ``run`` / ``audit-pr`` subcommands.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.astra_pool_v2 import (
    AstraPoolV2,
    classify_diff_risk,
    collect_git_diff,
    verify_astra_findings,
)

PRIORITY = 90
_V2_ACTIONS = frozenset({"audit", "classify", "verify-scars"})
_ALL_V2_ACTIONS = frozenset({"audit", "classify", "verify-scars", "status"})


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def _add_v2_subcommands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="astra_pool_action", required=True)

    p_audit = sub.add_parser(
        "audit",
        help="Run a risk-gated, 1-pass-capped Astra peer sniper audit on a git diff.",
    )
    p_audit.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_audit.add_argument("--pr", dest="pr_id", default="#0", help="PR identifier for 1-pass ledger (e.g. #4483).")
    p_audit.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    p_audit.add_argument("--diff-ref", dest="diff_ref", default=None, help="Explicit git diff ref/range (e.g. HEAD~1..HEAD).")
    p_audit.add_argument("--dry-run", dest="dry_run", action="store_true", help="Plan and classify without invoking Codex.")
    p_audit.add_argument("--force", action="store_true", help="Bypass 1-pass-per-PR cap (testing/override).")
    p_audit.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_audit.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    p_audit.set_defaults(func=cmd_astra_pool_v2)

    p_classify = sub.add_parser(
        "classify",
        help="Classify a git diff's semantic risk without invoking Codex.",
    )
    p_classify.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_classify.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    p_classify.add_argument("--diff-ref", dest="diff_ref", default=None, help="Explicit git diff ref/range.")
    p_classify.add_argument("--json", action="store_true", help="Emit structured JSON assessment.")
    p_classify.set_defaults(func=cmd_astra_pool_v2)

    p_verify = sub.add_parser(
        "verify-scars",
        help="Verify candidate Astra findings JSON into receipt-verified witness scars.",
    )
    p_verify.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_verify.add_argument("--findings", required=True, help="Path to JSON file containing candidate findings list.")
    p_verify.add_argument("--json", action="store_true", help="Emit structured JSON verification result.")
    p_verify.set_defaults(func=cmd_astra_pool_v2)

    p_status = sub.add_parser(
        "status",
        help="Report Astra Peer Sniper Pool v2 status, Codex availability, and 1-pass ledger.",
    )
    p_status.add_argument("--repo", default=".", help="Target repository/worktree root (default: .).")
    p_status.add_argument("--ledger", default=None, help="Optional custom path for the 1-pass ledger JSON.")
    p_status.add_argument("--json", action="store_true", help="Emit structured JSON status.")
    p_status.set_defaults(func=cmd_astra_pool_v2)


def _build_standalone_parser(prog: str = "fractalpus astra-pool") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Cross-Harness Astra Peer Sniper Pool v2.",
    )
    _add_v2_subcommands(parser)
    return parser


def cmd_astra_pool_v2(args: argparse.Namespace) -> int:
    action = str(getattr(args, "astra_pool_action", "") or "").strip()
    repo_root = Path(getattr(args, "repo", ".") or ".").resolve()

    try:
        if action == "classify":
            files, diff_text, head_sha = collect_git_diff(
                repo_root,
                base=getattr(args, "base", "origin/main"),
                diff_ref=getattr(args, "diff_ref", None),
            )
            assessment = classify_diff_risk(files, diff_text, repo_root=repo_root)
            payload = {
                "ok": True,
                "head_sha": head_sha,
                **assessment.to_dict(),
            }
            _emit(
                args,
                payload,
                f"astra-pool classify band={assessment.band} score={assessment.score:.2f} "
                f"should_audit={assessment.should_audit} engine={assessment.engine}",
            )
            return 0

        if action == "audit":
            pool = AstraPoolV2(repo_root, ledger_path=getattr(args, "ledger", None))
            receipt = pool.audit_pr(
                pr_id=getattr(args, "pr_id", "#0"),
                base=getattr(args, "base", "origin/main"),
                diff_ref=getattr(args, "diff_ref", None),
                dry_run=bool(getattr(args, "dry_run", False)),
                force=bool(getattr(args, "force", False)),
            )
            payload = {"ok": True, **receipt.to_dict()}
            _emit(
                args,
                payload,
                f"astra-pool audit pr={receipt.pr_id} status={receipt.status} "
                f"band={receipt.diff_risk.band} verified_scars={len(receipt.verified_scars)} "
                f"unverified={len(receipt.unverified_findings)}",
            )
            return 0

        if action == "verify-scars":
            findings_path = Path(args.findings).resolve()
            raw = json.loads(findings_path.read_text(encoding="utf-8-sig"))
            findings_list = raw.get("findings", raw) if isinstance(raw, dict) else raw
            if not isinstance(findings_list, list):
                raise ValueError("Expected a JSON list of findings or {'findings': [...]}")
            result = verify_astra_findings(findings_list, repo_root=repo_root)
            payload = {"ok": True, **result.to_dict()}
            _emit(
                args,
                payload,
                f"astra-pool verify-scars verified={len(result.verified_scars)} "
                f"unverified={len(result.unverified_findings)}",
            )
            return 0

        if action == "status":
            pool = AstraPoolV2(repo_root, ledger_path=getattr(args, "ledger", None))
            payload = pool.status()
            _emit(
                args,
                payload,
                f"astra-pool status model={payload['model']} "
                f"codex_available={payload['codex_available']} "
                f"audited_prs={payload['audited_prs_count']}",
            )
            return 0

        raise ValueError(f"Unknown astra-pool action: {action!r}")
    except (OSError, ValueError, TypeError) as exc:
        err_payload = {"ok": False, "action": action, "error": str(exc)}
        _emit(args, err_payload, f"error: {exc}")
        return 1


def passthrough_dispatch(raw_argv: Sequence[str]) -> int | None:
    """Intercept ``fractalpus astra-pool <audit|classify|verify-scars>`` and ``astra-pool-v2``."""
    if not raw_argv:
        return None
    lead = raw_argv[0]
    rest = list(raw_argv[1:])
    if lead == "astra-pool":
        if not rest or rest[0] not in _V2_ACTIONS:
            return None
        parser = _build_standalone_parser(prog="fractalpus astra-pool")
        args = parser.parse_args(rest)
        return int(cmd_astra_pool_v2(args))
    if lead == "astra-pool-v2":
        parser = _build_standalone_parser(prog="fractalpus astra-pool-v2")
        args = parser.parse_args(rest)
        return int(cmd_astra_pool_v2(args))
    return None


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    cmd_name = "astra-pool-v2" if "astra-pool" in skip else "astra-pool"
    if cmd_name in skip:
        return set()
    parser = subparsers.add_parser(
        cmd_name,
        help="Cross-Harness Astra Peer Sniper Pool v2 (risk-gated, 1-pass-capped, witness-verified).",
    )
    _add_v2_subcommands(parser)
    return {cmd_name}


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_astra_pool_v2",
    "passthrough_dispatch",
    "register_parser",
)
