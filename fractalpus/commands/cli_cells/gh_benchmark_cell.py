"""Self-registering CLI cell for ``fractalpus ghost-hands benchmark``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.benchmark_crucible.runner import (
    PrivacyRailError,
    resolve_repo_root,
    run_benchmark,
)
from fractalpus.ghost_hands.benchmark_crucible.scenarios import get_scenario, list_scenarios
from fractalpus.ghost_hands.benchmark_crucible.scorecard import (
    build_scorecard,
    load_scorecard,
    render_markdown_scorecard,
    write_scorecards,
)

_DEFAULT_OUTPUT_RELPATH = Path(".ops") / "outputs" / "benchmark_crucible"


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _parse_scenario_ids(raw_values: list[str] | None) -> list[str] | None:
    if not raw_values:
        return None
    ids: list[str] = []
    for raw in raw_values:
        for part in str(raw).split(","):
            sid = part.strip()
            if sid and sid not in ids:
                ids.append(sid)
    if not ids:
        return None
    available = [s.scenario_id for s in list_scenarios()]
    for sid in ids:
        try:
            get_scenario(sid)
        except KeyError as exc:
            raise KeyError(
                f"Unknown scenario {sid!r}. Available scenarios: {', '.join(available)}"
            ) from exc
    return ids


def _find_latest_scorecard(repo_root: Path) -> Path:
    base_dir = repo_root / _DEFAULT_OUTPUT_RELPATH
    if not base_dir.is_dir():
        raise FileNotFoundError(
            f"No benchmark_crucible output directory found at {base_dir}. "
            "Run `fractalpus gh-benchmark run` first or pass --input."
        )
    candidates = [p for p in base_dir.rglob("scorecard.json") if p.is_file()]
    if not candidates:
        raise FileNotFoundError(
            f"No scorecard.json found under {base_dir}. "
            "Run `fractalpus gh-benchmark run` first or pass --input."
        )
    return max(candidates, key=lambda p: p.stat().st_mtime)


def cmd_gh_benchmark(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "gh_benchmark_command", ""))

    try:
        repo_root = resolve_repo_root()

        if subcmd == "run":
            scenario_ids = _parse_scenario_ids(getattr(args, "scenario", None))
            captures_dir = getattr(args, "captures_dir", None)
            result = run_benchmark(
                scenario_ids=scenario_ids,
                captures_dir=captures_dir,
                repo_root=repo_root,
            )
            scorecard = build_scorecard(result)
            run_id = str(scorecard.get("run_id") or result.get("run_id") or "latest")
            raw_output_dir = getattr(args, "output_dir", None)
            output_dir = (
                Path(raw_output_dir)
                if raw_output_dir
                else repo_root / _DEFAULT_OUTPUT_RELPATH / run_id
            )
            paths = write_scorecards(scorecard, output_dir)
            passed = scorecard["summary"]["status"] == "pass"

            if as_json:
                _emit_json(
                    {
                        "ok": passed,
                        "scorecard": scorecard,
                        "artifacts": {
                            "json": str(paths["json"]),
                            "markdown": str(paths["markdown"]),
                        },
                    }
                )
            else:
                print(render_markdown_scorecard(scorecard))
            return 0 if passed else 1

        if subcmd == "scorecard":
            raw_input = getattr(args, "input", None)
            input_path = Path(raw_input) if raw_input else _find_latest_scorecard(repo_root)
            sc = load_scorecard(input_path)
            fmt = str(getattr(args, "format", None) or "json").lower()

            if fmt == "markdown":
                md = render_markdown_scorecard(sc)
                if as_json:
                    _emit_json({"ok": True, "format": "markdown", "markdown": md})
                else:
                    print(md)
            else:
                _emit_json({"ok": True, "scorecard": sc})
            return 0

        return 2
    except (PrivacyRailError, KeyError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        err_payload = {
            "ok": False,
            "command": f"gh-benchmark {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            _emit_json(err_payload)
        else:
            sys.stderr.write(f"error (gh-benchmark {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus ghost-hands benchmark`` subparser."""
    skip = set(skip_cmds or ())
    if "gh-benchmark" in skip:
        return

    p_cb = subparsers.add_parser(
        "gh-benchmark",
        help="Run the Ghost Hands Benchmark Crucible suite and inspect anonymized scorecards.",
    )
    cb_sub = p_cb.add_subparsers(dest="gh_benchmark_command", required=True)

    p_run = cb_sub.add_parser("run", help="Execute Ghost Hands benchmark scenarios and write scorecards.")
    p_run.add_argument(
        "--scenario",
        action="append",
        default=None,
        help="Scenario ID to run (repeatable or comma-separated). Runs all if omitted.",
    )
    p_run.add_argument(
        "--output-dir",
        dest="output_dir",
        default=None,
        help="Directory for scorecard.json and scorecard.md (default: .ops/outputs/benchmark_crucible/<run_id>).",
    )
    p_run.add_argument(
        "--captures-dir",
        dest="captures_dir",
        default=None,
        help="Override private captures directory inside .ops/.",
    )
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_run.set_defaults(func=cmd_gh_benchmark)

    p_sc = cb_sub.add_parser("scorecard", help="Display a previously generated benchmark scorecard.")
    p_sc.add_argument(
        "--input",
        dest="input",
        default=None,
        help="Path to scorecard.json (default: latest under .ops/outputs/benchmark_crucible/).",
    )
    p_sc.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format for the scorecard (default: json).",
    )
    p_sc.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_sc.set_defaults(func=cmd_gh_benchmark)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_gh_benchmark",
    "register_parser",
)
