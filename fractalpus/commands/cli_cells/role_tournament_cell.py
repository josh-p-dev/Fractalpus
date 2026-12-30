"""Anytime-valid e-value BAI role prompt tournament CLI cell (role-tournament)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.rsi.role_tournament.evalue_bai import (
    DEFAULT_ALPHA,
    DEFAULT_REGRESSION_MARGIN,
    compute_sequential_evalue,
    load_ledger_outcomes,
)
from fractalpus.rsi.role_tournament.promoter import (
    evaluate_tournament,
    promote_challenger,
    rollback_variant,
    tournament_status,
)
from fractalpus.rsi.role_tournament.variants import (
    load_state,
    register_variant,
)

PRIORITY = 100


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def _resolve_ledger(args: argparse.Namespace, ops_dir: Path) -> Path:
    raw = getattr(args, "ledger", None)
    if raw:
        return Path(str(raw))
    return ops_dir / "capability_ledger.jsonl"


def cmd_role_tournament(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "role_tournament_command", "") or "").strip()
    role = str(getattr(args, "role", "") or "").strip()
    ops_dir = Path(getattr(args, "ops_dir", None) or ".ops")
    repo_root = Path(getattr(args, "repo", None) or ".")
    ledger_path = _resolve_ledger(args, ops_dir)
    alpha = float(getattr(args, "alpha", DEFAULT_ALPHA))
    variant = getattr(args, "variant", None)
    reason = str(getattr(args, "reason", "") or "")

    try:
        if not role:
            raise ValueError("--role is required")

        if subcmd == "status":
            status = tournament_status(
                role,
                ops_dir=ops_dir,
                repo_root=repo_root,
                ledger_path=ledger_path,
                alpha=alpha,
            )
            payload = {"ok": True, "command": "role-tournament status", **status}
            _emit(
                args,
                payload,
                f"role-tournament status role={role} active={status.get('active_variant_id', '')} "
                f"variants={len(status.get('variants', []))}",
            )
            return 0

        if subcmd == "evaluate":
            margin = float(getattr(args, "margin", DEFAULT_REGRESSION_MARGIN))
            auto_promote = bool(getattr(args, "auto_promote", False))
            auto_rollback = not bool(getattr(args, "no_auto_rollback", False))
            # Inspect current state & ledger outcomes via direct package helpers
            state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
            sample_count = 0
            if ledger_path.exists():
                samples = load_ledger_outcomes(ledger_path, role=role)
                sample_count = len(samples)
                if variant and samples:
                    inc_rewards = [s.reward for s in samples if s.variant_id == state.incumbent_variant_id]
                    chg_rewards = [s.reward for s in samples if s.variant_id == variant]
                    if inc_rewards and chg_rewards:
                        compute_sequential_evalue(inc_rewards, chg_rewards, alpha=alpha)
            result = evaluate_tournament(
                role,
                ops_dir=ops_dir,
                repo_root=repo_root,
                ledger_path=ledger_path,
                challenger_variant_id=variant,
                alpha=alpha,
                margin=margin,
                auto_promote=auto_promote,
                auto_rollback=auto_rollback,
            )
            payload = {
                "ok": True,
                "command": "role-tournament evaluate",
                "ledger_samples": sample_count,
                **result,
            }
            _emit(
                args,
                payload,
                f"role-tournament evaluate role={role} active={result.get('active_variant_id', '')} "
                f"samples={sample_count}",
            )
            return 0

        if subcmd == "promote":
            if not variant:
                raise ValueError("--variant is required for promote")
            force = bool(getattr(args, "force", False))
            receipt = promote_challenger(
                role,
                str(variant),
                ops_dir=ops_dir,
                repo_root=repo_root,
                ledger_path=ledger_path,
                alpha=alpha,
                reason=reason,
                force=force,
            )
            payload = {"ok": True, "command": "role-tournament promote", **receipt.to_dict()}
            _emit(
                args,
                payload,
                f"role-tournament promote role={role} active={receipt.active_variant_id} "
                f"e_value={receipt.e_value:.4f}",
            )
            return 0

        if subcmd == "rollback":
            receipt = rollback_variant(
                role,
                ops_dir=ops_dir,
                repo_root=repo_root,
                target_variant_id=variant,
                alpha=alpha,
                reason=reason or "manual rollback",
            )
            payload = {"ok": True, "command": "role-tournament rollback", **receipt.to_dict()}
            _emit(
                args,
                payload,
                f"role-tournament rollback role={role} active={receipt.active_variant_id}",
            )
            return 0

        if subcmd == "register":
            content = getattr(args, "content", None)
            content_file = getattr(args, "content_file", None)
            if content is None and content_file is None:
                raise ValueError("Provide --content or --content-file for register")
            notes = str(getattr(args, "notes", "") or "")
            registered = register_variant(
                role,
                content=content,
                content_path=content_file,
                variant_id=variant,
                ops_dir=ops_dir,
                repo_root=repo_root,
                notes=notes,
            )
            payload = {"ok": True, "command": "role-tournament register", **registered.to_dict()}
            _emit(
                args,
                payload,
                f"role-tournament register role={role} variant={registered.variant_id} "
                f"sha256={registered.sha256[:12]}",
            )
            return 0

        raise ValueError(f"Unknown role-tournament subcommand: {subcmd!r}")
    except (ValueError, FileNotFoundError) as exc:
        _emit(
            args,
            {
                "ok": False,
                "command": f"role-tournament {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            f"error: {exc}",
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary emits structured error JSON
        _emit(
            args,
            {
                "ok": False,
                "command": f"role-tournament {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            f"error: {exc}",
        )
        return 1


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", required=True, help="Role name (e.g. builder).")
    parser.add_argument("--ops-dir", dest="ops_dir", default=".ops", help="Ops directory (default: .ops).")
    parser.add_argument("--repo", default=".", help="Repository root directory (default: .).")
    parser.add_argument("--ledger", default=None, help="Override capability ledger JSONL path.")
    parser.add_argument("--alpha", type=float, default=DEFAULT_ALPHA, help=f"Significance level (default: {DEFAULT_ALPHA}).")
    parser.add_argument("--variant", default=None, help="Challenger or target variant ID.")
    parser.add_argument("--reason", default="", help="Reason recorded in tournament receipts.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def _attach_subcommands(p_rt: argparse.ArgumentParser) -> None:
    rt_sub = p_rt.add_subparsers(dest="role_tournament_command", required=True)

    p_status = rt_sub.add_parser("status", help="Show active variant, baseline sha256, and recent receipts.")
    _add_common_args(p_status)
    p_status.set_defaults(func=cmd_role_tournament)

    p_eval = rt_sub.add_parser("evaluate", help="Evaluate challenger variants and detect regressions via e-values.")
    _add_common_args(p_eval)
    p_eval.add_argument(
        "--margin",
        type=float,
        default=DEFAULT_REGRESSION_MARGIN,
        help=f"Regression margin (default: {DEFAULT_REGRESSION_MARGIN}).",
    )
    p_eval.add_argument("--auto-promote", dest="auto_promote", action="store_true", help="Auto-promote winning challenger.")
    p_eval.add_argument("--no-auto-rollback", dest="no_auto_rollback", action="store_true", help="Disable auto-rollback on regression.")
    p_eval.set_defaults(func=cmd_role_tournament)

    p_promote = rt_sub.add_parser("promote", help="Promote a challenger variant to active.")
    _add_common_args(p_promote)
    p_promote.add_argument("--force", action="store_true", help="Bypass e-value threshold gate.")
    p_promote.set_defaults(func=cmd_role_tournament)

    p_rollback = rt_sub.add_parser("rollback", help="Roll back to a target or previous variant.")
    _add_common_args(p_rollback)
    p_rollback.set_defaults(func=cmd_role_tournament)

    p_reg = rt_sub.add_parser("register", help="Register a new candidate role prompt variant.")
    _add_common_args(p_reg)
    p_reg.add_argument("--content", default=None, help="Inline variant prompt content.")
    p_reg.add_argument("--content-file", dest="content_file", default=None, help="Path to variant prompt markdown file.")
    p_reg.add_argument("--notes", default="", help="Optional notes for the registered variant.")
    p_reg.set_defaults(func=cmd_role_tournament)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus role-tournament",
        description="Anytime-valid e-value BAI tournament for role prompt variants.",
    )
    _attach_subcommands(parser)
    return parser


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    skip = set(skip_cmds or ())
    if "role-tournament" in skip:
        return set()
    p_rt = subparsers.add_parser(
        "role-tournament",
        help="Anytime-valid e-value BAI tournament for role prompt variants.",
    )
    _attach_subcommands(p_rt)
    return {"role-tournament"}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if not raw_argv or raw_argv[0] != "role-tournament":
        return None
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return cmd_role_tournament(args)


COMMAND_SPEC = CommandSpec(
    name="role-tournament",
    help="Anytime-valid e-value BAI tournament for role prompt variants.",
    register_parser=register_parser,
    handler=cmd_role_tournament,
    passthrough=True,
    dispatch=passthrough_dispatch,
    priority=PRIORITY,
)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "COMMAND_SPEC",
    "cmd_role_tournament",
    "passthrough_dispatch",
    "register_parser",
)
