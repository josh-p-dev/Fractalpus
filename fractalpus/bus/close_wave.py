"""Bus command cell: close-wave (with bounded post-wave sleep consolidation)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus


def _safe_slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip()).strip("._-")
    return cleaned or "unknown"


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_repo_and_ops(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
    from fractalpus.supervisor.lifecycle import resolve_lifecycle_ops_dir

    raw_repo = repo_root if repo_root is not None else getattr(args, "repo_root", "")
    resolved_repo = (
        pathlib.Path(raw_repo).resolve()
        if str(raw_repo or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    raw_ops = ops_dir if ops_dir is not None else getattr(args, "ops_dir", "")
    return resolved_repo, resolve_lifecycle_ops_dir(resolved_repo, raw_ops)


def run_post_wave_consolidation(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    wave_id: str | None = None,
    budget_seconds: float | None = None,
    dry_run: bool | None = None,
    _force: bool = False,
) -> dict[str, Any]:
    """Run bounded post-wave sleep consolidation with idempotency and fail-safe guards."""
    if not _force and getattr(args, "_consolidation_ran", False):
        return {"skipped": True, "reason": "already_ran", "idempotent_skip": True}
    setattr(args, "_consolidation_ran", True)

    if bool(getattr(args, "no_sleep", False)):
        return {"skipped": True, "reason": "disabled_by_flag", "ok": True}
    if os.environ.get("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", "").strip() == "1":
        return {"skipped": True, "reason": "FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1", "ok": True}

    raw_wave = wave_id if wave_id is not None else getattr(args, "wave", "")
    resolved_wave = str(raw_wave or "").strip()

    raw_budget = (
        budget_seconds
        if budget_seconds is not None
        else getattr(args, "sleep_budget_seconds", 55.0)
    )
    try:
        parsed_budget = float(raw_budget)
    except (TypeError, ValueError):
        parsed_budget = 55.0
    resolved_budget = max(0.05, min(59.0, parsed_budget))

    resolved_dry_run = (
        bool(dry_run)
        if dry_run is not None
        else bool(getattr(args, "dry_run", False))
    )

    try:
        from fractalpus.consolidation import sleep_engine

        resolved_repo, resolved_ops = _resolve_repo_and_ops(
            args, repo_root=repo_root, ops_dir=ops_dir
        )
        return sleep_engine.run_post_wave_consolidation(
            resolved_repo,
            ops_dir=resolved_ops,
            wave_id=resolved_wave,
            budget_seconds=resolved_budget,
            dry_run=resolved_dry_run,
        )
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "wave_id": resolved_wave,
            "dry_run": resolved_dry_run,
        }


def _record_wave_scorecard(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    wave_id: str | None = None,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Compute (and persist when not dry-run) the 6-KPI Wave RSI Scorecard on close-wave."""
    raw_wave = wave_id if wave_id is not None else getattr(args, "wave", "")
    resolved_wave = str(raw_wave or "").strip() or "wave-current"
    resolved_dry_run = (
        bool(dry_run)
        if dry_run is not None
        else bool(getattr(args, "dry_run", False))
    )
    try:
        from fractalpus.rsi.wave_scorecard import (
            compute_wave_scorecard,
            record_wave_scorecard,
        )

        resolved_repo, resolved_ops = _resolve_repo_and_ops(
            args, repo_root=repo_root, ops_dir=ops_dir
        )
        if resolved_dry_run:
            sc = compute_wave_scorecard(
                resolved_repo,
                wave_id=resolved_wave,
                ops_dir=resolved_ops,
            )
            return {
                "ok": True,
                "dry_run": True,
                "wave_id": resolved_wave,
                "organ_effective_ratio": sc.get("organ_effective_ratio"),
                "autophagy_due": sc.get("autophagy_due", []),
                "unrealized_potential": sc.get("unrealized_potential", []),
            }
        sc, history_path, latest_path = record_wave_scorecard(
            resolved_repo,
            wave_id=resolved_wave,
            ops_dir=resolved_ops,
        )
        return {
            "ok": True,
            "dry_run": False,
            "wave_id": resolved_wave,
            "history_path": str(history_path),
            "latest_path": str(latest_path),
            "organ_effective_ratio": sc.get("organ_effective_ratio"),
            "autophagy_due": sc.get("autophagy_due", []),
            "unrealized_potential": sc.get("unrealized_potential", []),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "wave_id": resolved_wave,
            "dry_run": resolved_dry_run,
        }


def cmd_close_wave(args: argparse.Namespace) -> int:
    """Execute close-wave and run bounded post-wave sleep consolidation on rc == 0."""
    setattr(args, "_consolidation_ran", True)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = resolve_org_bus().cmd_close_wave(args)

    sleep_receipt: dict[str, Any] | None
    scorecard_receipt: dict[str, Any] | None = None
    if rc == 0:
        if bool(getattr(args, "no_sleep", False)):
            sleep_receipt = {"skipped": True, "reason": "disabled_by_flag", "ok": True}
        elif os.environ.get("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", "").strip() == "1":
            sleep_receipt = {
                "skipped": True,
                "reason": "FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1",
                "ok": True,
            }
        else:
            try:
                sleep_receipt = run_post_wave_consolidation(args, _force=True)
            except Exception as exc:
                sleep_receipt = {
                    "ok": False,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "wave_id": str(getattr(args, "wave", "") or "").strip(),
                    "dry_run": bool(getattr(args, "dry_run", False)),
                }
        scorecard_receipt = _record_wave_scorecard(args)
    else:
        sleep_receipt = None

    raw_stdout = buf.getvalue()
    if sleep_receipt is not None:
        parsed: Any = None
        if raw_stdout.strip():
            try:
                parsed = json.loads(raw_stdout)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed = None
        if isinstance(parsed, dict):
            parsed["post_wave_consolidation"] = sleep_receipt
            if isinstance(sleep_receipt, dict):
                if "legible_scoreboard_line" in sleep_receipt:
                    parsed["legible_scoreboard_line"] = sleep_receipt["legible_scoreboard_line"]
                if "semantic_state_digest" in sleep_receipt:
                    parsed["semantic_state_digest"] = sleep_receipt["semantic_state_digest"]
            if scorecard_receipt is not None:
                parsed["wave_scorecard"] = scorecard_receipt
            print(json.dumps(parsed, indent=2), flush=True)
        else:
            sys.stdout.write(raw_stdout)
            sys.stdout.flush()
            if (
                isinstance(sleep_receipt, dict)
                and sleep_receipt.get("status") == "error"
                and not bool(getattr(args, "dry_run", False))
            ):
                try:
                    _, resolved_ops = _resolve_repo_and_ops(args)
                    wave_slug = _safe_slug(str(getattr(args, "wave", "") or ""))
                    receipt_path = (
                        resolved_ops
                        / "consolidation"
                        / f"post_wave_{wave_slug}_receipt.json"
                    )
                    _atomic_write_json(receipt_path, sleep_receipt)
                except Exception:
                    pass
    else:
        sys.stdout.write(raw_stdout)
        sys.stdout.flush()

    return rc


def register_close_wave_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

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
    p_cw.add_argument(
        "--no-sleep",
        dest="no_sleep",
        action="store_true",
        default=False,
        help="Skip automatic post-wave sleep consolidation pass",
    )
    p_cw.add_argument(
        "--sleep-budget-seconds",
        dest="sleep_budget_seconds",
        type=float,
        default=55.0,
        help="Bounded wall-clock budget (<60s) for post-wave sleep consolidation",
    )
    p_cw.set_defaults(
        func=cmd_close_wave,
        archive=True,
        recursive=True,
        no_sleep=False,
        sleep_budget_seconds=55.0,
    )


register_close_wave_command = register_close_wave_commands


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("close-wave",),
    register=register_close_wave_commands,
    help="Close a wave and run bounded post-wave sleep consolidation",
)
