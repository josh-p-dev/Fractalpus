#!/usr/bin/env python3
"""Unified CLI for Frontier Wave Planning and S* Speculative Patch Tournaments.

Subcommands:
  - ``plan``: Partition tasks or GitHub issues into disjoint parallel lanes using
    ``fractalpus.frontier.wave_planner.plan_wave``.
  - ``race``: Execute a real sandboxed patch tournament via
    ``fractalpus.frontier.patch_tournament.run_patch_tournament``, verify the
    SHA-256 hash-chained receipt, and append losing/disqualified candidates to
    the honest negative-result ledger when configured.
  - ``demo-proof``: Run the live wave-planner overlap proof (when available)
    together with the real Box-A (O(N^2)) vs Box-Z (O(N)) patch tournament
    demonstration and verify the resulting receipt chain.

Pure Python 3.10+ standard library only. Zero ``sys.path`` mutations.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]

try:
    from scripts._sibling_loader import load_sibling_module as _load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = importlib.util.module_from_spec(_sl_spec)
        if "scripts._sibling_loader" not in sys.modules:
            sys.modules["scripts._sibling_loader"] = _sl_mod
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module

try:
    from fractalpus.storage_io import atomic_write_json
except ImportError:
    _storage_io = _load_sibling_module(
        "storage_io",
        base_dir=_REPO_ROOT / "fractalpus",
        cache_name="fractalpus.storage_io",
    )
    atomic_write_json = _storage_io.atomic_write_json

try:
    from fractalpus.frontier.patch_tournament import (
        load_tournament_spec,
        run_box_a_vs_box_z_live_demo,
        run_patch_tournament,
        verify_tournament_receipt,
    )
except ImportError:
    _patch_tournament = _load_sibling_module(
        "patch_tournament",
        base_dir=_REPO_ROOT / "fractalpus" / "frontier",
        cache_name="fractalpus.frontier.patch_tournament",
    )
    load_tournament_spec = _patch_tournament.load_tournament_spec
    run_box_a_vs_box_z_live_demo = _patch_tournament.run_box_a_vs_box_z_live_demo
    run_patch_tournament = _patch_tournament.run_patch_tournament
    verify_tournament_receipt = _patch_tournament.verify_tournament_receipt

try:
    from fractalpus.frontier import wave_planner as _wave_planner
except ImportError:
    _wp_file = _REPO_ROOT / "fractalpus" / "frontier" / "wave_planner.py"
    if _wp_file.is_file():
        _wave_planner = _load_sibling_module(  # type: ignore[assignment]
            "wave_planner",
            base_dir=_REPO_ROOT / "fractalpus" / "frontier",
            cache_name="fractalpus.frontier.wave_planner",
        )
    else:
        _wave_planner = None  # type: ignore[assignment]


DEMO_PROOF_SCHEMA_VERSION = "fractalpus.frontier.demo_proof.v1"

SAMPLE_8_TASKS: tuple[dict[str, Any], ...] = (
    {
        "id": "T1",
        "title": "Harden storage atomic replace retry",
        "files": ["fractalpus/storage_io.py"],
    },
    {
        "id": "T2",
        "title": "Refine storage lock stale PID check",
        "files": ["fractalpus/storage_io.py"],
    },
    {
        "id": "T3",
        "title": "Extend anti-theater AST scanner rules",
        "files": ["scripts/anti_theater_guard.py"],
    },
    {
        "id": "T4",
        "title": "Refine repo graph symbol extraction",
        "files": ["scripts/repo_graph.py"],
    },
    {
        "id": "T5",
        "title": "Update doctor environment diagnostics",
        "files": ["fractalpus/doctor.py"],
    },
    {
        "id": "T6",
        "title": "Add frontier tournament CLI documentation examples",
        "files": ["docs/FRONTIER-TOURNAMENT.md"],
    },
    {
        "id": "T7",
        "title": "Update speculative race receipt documentation",
        "files": ["docs/speculative_race.md"],
    },
    {
        "id": "T8",
        "title": "Tighten OSS security shield checks",
        "files": ["fractalpus/oss_shield.py"],
    },
)


def _get_wave_planner() -> Any | None:
    """Return the loaded ``wave_planner`` module, retrying once if absent."""
    global _wave_planner
    if _wave_planner is not None:
        return _wave_planner
    try:
        _wave_planner = importlib.import_module("fractalpus.frontier.wave_planner")
        return _wave_planner
    except ImportError:
        wp_file = _REPO_ROOT / "fractalpus" / "frontier" / "wave_planner.py"
        if wp_file.is_file():
            _wave_planner = _load_sibling_module(
                "wave_planner",
                base_dir=_REPO_ROOT / "fractalpus" / "frontier",
                cache_name="fractalpus.frontier.wave_planner",
            )
            return _wave_planner
        return None


def _to_json_data(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    return obj


def _resolve_negative_ledger_dir(raw_path: str) -> str:
    """Normalize ``--negative-ledger`` path to a directory path.

    If ``raw_path`` ends with ``.jsonl``, return its parent directory; otherwise
    return ``raw_path`` directly as a directory path.
    """
    path = Path(raw_path)
    if path.name.lower().endswith(".jsonl"):
        return str(path.parent)
    return str(path)


def _emit_error(message: str, *, as_json: bool, code: str = "error") -> None:
    if as_json:
        print(json.dumps({"error": message, "status": code}, indent=2, sort_keys=True))
    print(f"error: {message}", file=sys.stderr)


def _cmd_plan(args: argparse.Namespace) -> int:
    wp = _get_wave_planner()
    if wp is None:
        _emit_error(
            "fractalpus.frontier.wave_planner is unavailable",
            as_json=bool(args.json),
            code="unavailable",
        )
        return 2

    input_path_raw = args.tasks_json or args.gh_issues_json
    if not input_path_raw:
        _emit_error(
            "one of --tasks-json or --gh-issues-json is required",
            as_json=bool(args.json),
        )
        return 2

    try:
        input_path = Path(input_path_raw)
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        repo_root = Path(args.repo_root).resolve()
        report = wp.plan_wave(
            repo_root,
            payload,
            merge_threshold=float(args.merge_threshold),
            sniper_max_files=int(args.sniper_max_files),
            max_commits=int(args.max_commits),
            epic_issue=args.epic,
        )
        output = _to_json_data(report)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=bool(args.json))
        return 2

    if args.out:
        atomic_write_json(Path(args.out), output, indent=2, sort_keys=True)

    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        overlap = output.get("glob_overlap_count") if isinstance(output, Mapping) else None
        lanes = output.get("lanes", []) if isinstance(output, Mapping) else []
        print(f"wave_plan: lanes={len(lanes)} glob_overlap_count={overlap}")
    return 0


def _cmd_race(args: argparse.Namespace) -> int:
    try:
        spec = load_tournament_spec(args.spec)
        if args.negative_ledger:
            ledger_dir = _resolve_negative_ledger_dir(args.negative_ledger)
            spec = replace(spec, negative_ledger_dir=ledger_dir)

        prev_receipt: dict[str, Any] | None = None
        if args.prev_receipt:
            prev_receipt = json.loads(Path(args.prev_receipt).read_text(encoding="utf-8"))

        receipt = run_patch_tournament(spec, prev_receipt=prev_receipt)
        verified, errors = verify_tournament_receipt(receipt, prev_receipt=prev_receipt)
        output = receipt.to_dict()
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=bool(args.json))
        return 2

    if args.out:
        atomic_write_json(Path(args.out), output, indent=2, sort_keys=True)

    if not verified:
        print(
            f"receipt verification failed: {'; '.join(errors)}",
            file=sys.stderr,
        )

    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
    else:
        print(
            f"tournament_id={receipt.tournament_id} winner_id={receipt.winner_id} "
            f"all_failed={receipt.all_failed} verified={verified}"
        )

    if receipt.winner_id is not None and verified:
        return 0
    return 1


def _cmd_demo_proof(args: argparse.Namespace) -> int:
    try:
        repo_root = Path(args.repo_root).resolve()
        ledger_dir = Path(args.negative_ledger_dir) if args.negative_ledger_dir else None

        wp = _get_wave_planner()
        wave_plan_data: dict[str, Any] | None
        wave_planner_status: str
        if wp is not None:
            wave_plan_obj = wp.plan_wave(repo_root, list(SAMPLE_8_TASKS))
            wave_plan_data = _to_json_data(wave_plan_obj)
            wave_planner_status = "ok"
        else:
            wave_plan_data = None
            wave_planner_status = "unavailable"

        receipt = run_box_a_vs_box_z_live_demo(negative_ledger_dir=ledger_dir)
        verified, errors = verify_tournament_receipt(receipt)

        combined: dict[str, Any] = {
            "schema_version": DEMO_PROOF_SCHEMA_VERSION,
            "wave_planner_status": wave_planner_status,
            "wave_plan": wave_plan_data,
            "tournament_receipt": receipt.to_dict(),
            "receipt_verified": verified,
            "receipt_errors": list(errors),
        }
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        _emit_error(str(exc), as_json=bool(args.json))
        return 2

    if args.out:
        atomic_write_json(Path(args.out), combined, indent=2, sort_keys=True)

    if args.json:
        print(json.dumps(combined, indent=2, sort_keys=True))
    else:
        print(
            f"demo-proof: wave_planner_status={wave_planner_status} "
            f"winner_id={receipt.winner_id} verified={verified}"
        )

    wave_overlap_ok = True
    if wave_plan_data is not None:
        wave_overlap_ok = (
            isinstance(wave_plan_data, Mapping)
            and wave_plan_data.get("glob_overlap_count") == 0
        )

    if receipt.winner_id == "box_z_indexed" and verified is True and wave_overlap_ok:
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frontier_tournament",
        description="Frontier Wave Planner and S* Speculative Patch Tournament CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Partition tasks/issues into disjoint parallel lanes.")
    p_plan.add_argument("--repo-root", required=True, help="Repository root directory.")
    src_group = p_plan.add_mutually_exclusive_group()
    src_group.add_argument("--tasks-json", default=None, help="Path to JSON tasks payload.")
    src_group.add_argument("--gh-issues-json", default=None, help="Path to JSON GitHub issues payload.")
    p_plan.add_argument("--merge-threshold", type=float, default=0.55, help="Coupling merge threshold.")
    p_plan.add_argument("--sniper-max-files", type=int, default=10, help="Max files for sniper fast path.")
    p_plan.add_argument("--max-commits", type=int, default=200, help="Git history commit window.")
    p_plan.add_argument("--epic", type=int, default=None, help="Optional GitHub epic issue number.")
    p_plan.add_argument("--out", default=None, help="Optional path to write JSON report atomically.")
    p_plan.add_argument("--json", action="store_true", help="Emit JSON output to stdout.")
    p_plan.set_defaults(func=_cmd_plan)

    p_race = sub.add_parser("race", help="Run a sandboxed S* patch tournament and verify its receipt.")
    p_race.add_argument("--spec", required=True, help="Path to TournamentSpec JSON file.")
    p_race.add_argument("--prev-receipt", default=None, help="Optional previous receipt JSON for hash chaining.")
    p_race.add_argument(
        "--negative-ledger",
        default=None,
        help="Optional negative ledger .jsonl file path or parent directory.",
    )
    p_race.add_argument("--out", default=None, help="Optional path to write TournamentReceiptV1 JSON atomically.")
    p_race.add_argument("--json", action="store_true", help="Emit JSON output to stdout.")
    p_race.set_defaults(func=_cmd_race)

    p_demo = sub.add_parser("demo-proof", help="Run live wave-plan + Box-A vs Box-Z proof receipt.")
    p_demo.add_argument("--repo-root", required=True, help="Repository root directory.")
    p_demo.add_argument("--out", default=None, help="Optional path to write combined demo proof JSON atomically.")
    p_demo.add_argument(
        "--negative-ledger-dir",
        default=None,
        help="Optional directory to persist negative_ledger.jsonl.",
    )
    p_demo.add_argument("--json", action="store_true", help="Emit JSON output to stdout.")
    p_demo.set_defaults(func=_cmd_demo_proof)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
