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
import time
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


def _emit_bus_decision_effect(
    *,
    organ_id: str,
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


def _safe_resolve_ops_for_telemetry(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> pathlib.Path | str | None:
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        _, resolved_ops = _resolve_repo_and_ops(
            args, repo_root=repo_root, ops_dir=ops_dir
        )
        return resolved_ops
    except Exception:
        raw_ops = ops_dir if ops_dir is not None else getattr(args, "ops_dir", None)
        return raw_ops or None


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
    t0 = time.perf_counter()
    raw_wave = wave_id if wave_id is not None else getattr(args, "wave", "")
    resolved_wave = str(raw_wave or "").strip()

    if not _force and getattr(args, "_consolidation_ran", False):
        result = {"skipped": True, "reason": "already_ran", "idempotent_skip": True}
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.close_wave",
            action="run_post_wave_consolidation",
            consumer_id="fractalpus.consolidation.sleep_engine",
            activation_mechanism="post_wave_consolidation",
            before=f"wave:{resolved_wave or 'unknown'}:unconsolidated",
            after="skipped:already_ran",
            receipt_id=resolved_wave or "wave-unknown",
            effective=False,
            ops_dir=_safe_resolve_ops_for_telemetry(
                args, repo_root=repo_root, ops_dir=ops_dir
            ),
            detail={
                "wave_id": resolved_wave,
                "reason": "already_ran",
                "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
            },
        )
        return result
    setattr(args, "_consolidation_ran", True)

    if bool(getattr(args, "no_sleep", False)):
        result = {"skipped": True, "reason": "disabled_by_flag", "ok": True}
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.close_wave",
            action="run_post_wave_consolidation",
            consumer_id="fractalpus.consolidation.sleep_engine",
            activation_mechanism="post_wave_consolidation",
            before=f"wave:{resolved_wave or 'unknown'}:unconsolidated",
            after="skipped:disabled_by_flag",
            receipt_id=resolved_wave or "wave-unknown",
            effective=False,
            ops_dir=_safe_resolve_ops_for_telemetry(
                args, repo_root=repo_root, ops_dir=ops_dir
            ),
            detail={
                "wave_id": resolved_wave,
                "reason": "disabled_by_flag",
                "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
            },
        )
        return result
    if os.environ.get("FRACTALPUS_DISABLE_POST_WAVE_SLEEP", "").strip() == "1":
        result = {"skipped": True, "reason": "FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1", "ok": True}
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.close_wave",
            action="run_post_wave_consolidation",
            consumer_id="fractalpus.consolidation.sleep_engine",
            activation_mechanism="post_wave_consolidation",
            before=f"wave:{resolved_wave or 'unknown'}:unconsolidated",
            after="skipped:FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1",
            receipt_id=resolved_wave or "wave-unknown",
            effective=False,
            ops_dir=_safe_resolve_ops_for_telemetry(
                args, repo_root=repo_root, ops_dir=ops_dir
            ),
            detail={
                "wave_id": resolved_wave,
                "reason": "FRACTALPUS_DISABLE_POST_WAVE_SLEEP=1",
                "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
            },
        )
        return result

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

    resolved_ops: pathlib.Path | str | None = None
    try:
        from fractalpus.consolidation import sleep_engine

        resolved_repo, resolved_ops = _resolve_repo_and_ops(
            args, repo_root=repo_root, ops_dir=ops_dir
        )
        result = sleep_engine.run_post_wave_consolidation(
            resolved_repo,
            ops_dir=resolved_ops,
            wave_id=resolved_wave,
            budget_seconds=resolved_budget,
            dry_run=resolved_dry_run,
        )
        if (
            not resolved_dry_run
            and resolved_ops is not None
            and pathlib.Path(resolved_ops).is_dir()
        ):
            try:
                from fractalpus.bus_cells.s2_trace_distill_cell import (
                    run_s2_trace_distillation_closeout,
                )

                distill_res = run_s2_trace_distillation_closeout(
                    resolved_repo,
                    ops_dir=resolved_ops,
                )
                if isinstance(result, dict):
                    updated_result = dict(result)
                    updated_result["s2_trace_distill"] = distill_res
                    orig_sha256 = updated_result.get("receipt_sha256")
                    if "receipt_sha256" in updated_result:
                        unsigned_receipt = {
                            k: v
                            for k, v in updated_result.items()
                            if k != "receipt_sha256"
                        }
                        updated_result["receipt_sha256"] = sleep_engine._sha256_canonical(
                            unsigned_receipt
                        )
                    can_update_persisted = (
                        bool(orig_sha256)
                        and updated_result.get("status") != "error"
                        and not updated_result.get("error")
                    )
                    if can_update_persisted:
                        receipt_path_raw = updated_result.get("receipt_path")
                        if receipt_path_raw:
                            candidate_receipt_path = pathlib.Path(str(receipt_path_raw))
                        else:
                            wave_for_path = str(
                                updated_result["wave_id"]
                                if "wave_id" in updated_result
                                and updated_result["wave_id"] is not None
                                else resolved_wave
                            )
                            safe_wave = sleep_engine._slugify(wave_for_path, max_len=48)
                            candidate_receipt_path = (
                                pathlib.Path(resolved_ops)
                                / "consolidation"
                                / f"post_wave_{safe_wave}_receipt.json"
                            )
                        if candidate_receipt_path.is_file():
                            disk_receipt = json.loads(
                                candidate_receipt_path.read_text(encoding="utf-8")
                            )
                            if (
                                isinstance(disk_receipt, dict)
                                and disk_receipt.get("receipt_sha256") == orig_sha256
                            ):
                                sleep_engine._atomic_write_json(
                                    candidate_receipt_path, updated_result
                                )
                                sleep_engine._append_jsonl_line(
                                    candidate_receipt_path.parent
                                    / "post_wave_receipts.jsonl",
                                    {
                                        "schema_version": updated_result.get(
                                            "schema_version",
                                            getattr(sleep_engine, "SCHEMA_VERSION", "1.0"),
                                        ),
                                        "wave_id": str(
                                            updated_result.get("wave_id", resolved_wave)
                                        ),
                                        "evaluated_utc": updated_result.get("evaluated_utc"),
                                        "wall_clock_ms": updated_result.get("wall_clock_ms"),
                                        "budget_exhausted": bool(
                                            updated_result.get("budget_exhausted", False)
                                        ),
                                        "all_stages_ok": updated_result.get("all_stages_ok"),
                                        "receipt_sha256": updated_result["receipt_sha256"],
                                        "supersedes_receipt_sha256": orig_sha256,
                                        "receipt_path": str(candidate_receipt_path),
                                    },
                                )
                    result = updated_result
            except Exception:
                pass
        is_eff = (
            isinstance(result, dict)
            and not resolved_dry_run
            and not bool(result.get("dry_run", False))
            and not bool(result.get("skipped", False))
            and result.get("ok", True) is not False
            and result.get("status") == "ok"
            and result.get("all_stages_ok") is True
        )
        after_state = (
            f"wave:{resolved_wave or 'unknown'}:consolidated"
            if is_eff
            else f"wave:{resolved_wave or 'unknown'}:{str(result.get('status') or result.get('reason') or 'noop') if isinstance(result, dict) else 'noop'}"
        )
        emit_detail: dict[str, Any] = {
            "wave_id": resolved_wave,
            "dry_run": resolved_dry_run,
            "budget_seconds": resolved_budget,
            "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
        }
        if is_eff:
            emit_detail["measured_benefit"] = {"consolidation_completed": 1}
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.close_wave",
            action="run_post_wave_consolidation",
            consumer_id="fractalpus.consolidation.sleep_engine",
            activation_mechanism="post_wave_consolidation",
            before=f"wave:{resolved_wave or 'unknown'}:unconsolidated",
            after=after_state,
            receipt_id=resolved_wave or "wave-unknown",
            effective=is_eff,
            ops_dir=resolved_ops,
            detail=emit_detail,
        )
        return result
    except Exception as exc:
        err_result = {
            "ok": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "wave_id": resolved_wave,
            "dry_run": resolved_dry_run,
        }
        _emit_bus_decision_effect(
            organ_id="fractalpus.bus.close_wave",
            action="run_post_wave_consolidation",
            consumer_id="fractalpus.consolidation.sleep_engine",
            activation_mechanism="post_wave_consolidation",
            before=f"wave:{resolved_wave or 'unknown'}:unconsolidated",
            after=f"error:{type(exc).__name__}",
            receipt_id=resolved_wave or "wave-unknown",
            effective=False,
            ops_dir=resolved_ops
            if resolved_ops is not None
            else _safe_resolve_ops_for_telemetry(
                args, repo_root=repo_root, ops_dir=ops_dir
            ),
            detail={
                "wave_id": resolved_wave,
                "dry_run": resolved_dry_run,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
            },
        )
        return err_result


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


def _run_wave_frontier_inquisition(
    args: argparse.Namespace,
    *,
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    wave_id: str | None = None,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    """Run ``frontier_sandbag_inquisitor`` at wave closeout with SHA-256 receipt."""
    raw_wave = wave_id if wave_id is not None else getattr(args, "wave", "")
    resolved_wave = str(raw_wave or "").strip() or "wave-current"
    resolved_dry_run = (
        bool(dry_run)
        if dry_run is not None
        else bool(getattr(args, "dry_run", False))
    )
    if resolved_dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "skipped": True,
            "wave_id": resolved_wave,
            "gate": "wave_closeout",
        }

    resolved_ops: pathlib.Path | None = None
    try:
        from fractalpus.quality.wave_inquisition_runner import run_wave_inquisition

        resolved_repo, resolved_ops = _resolve_repo_and_ops(
            args, repo_root=repo_root, ops_dir=ops_dir
        )
        receipt = run_wave_inquisition(
            resolved_repo,
            wave_id=resolved_wave,
            gate="wave_closeout",
            ops_dir=resolved_ops,
        )
        return {
            "ok": receipt.ok,
            "status": receipt.status,
            "exit_code": receipt.exit_code,
            "p0_count": receipt.p0_count,
            "scanned_files": receipt.scanned_files,
            "intelligence_tier": receipt.intelligence_tier,
            "degraded": receipt.degraded,
            "wave_id": receipt.wave_id,
            "gate": receipt.gate,
            "sha256": receipt.sha256,
            "receipt_path": receipt.receipt_path,
        }
    except Exception as exc:
        try:
            from fractalpus.bus_cells._deps import record_degraded_organ

            record_degraded_organ(
                "fractalpus.quality.wave_inquisition_runner",
                exc,
                context=f"close_wave:{resolved_wave}",
                ops_dir=resolved_ops,
                emit_stderr=True,
            )
        except Exception:
            pass
        return {
            "ok": False,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "wave_id": resolved_wave,
            "gate": "wave_closeout",
            "dry_run": resolved_dry_run,
        }


def cmd_close_wave(args: argparse.Namespace) -> int:
    """Execute close-wave and run bounded post-wave sleep consolidation on rc == 0."""
    t0 = time.perf_counter()
    setattr(args, "_consolidation_ran", True)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = resolve_org_bus().cmd_close_wave(args)

    sleep_receipt: dict[str, Any] | None
    scorecard_receipt: dict[str, Any] | None = None
    inquisition_receipt: dict[str, Any] | None = None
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
        inquisition_receipt = _run_wave_frontier_inquisition(args)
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
            if inquisition_receipt is not None:
                parsed["frontier_inquisition"] = inquisition_receipt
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

    raw_wave = str(getattr(args, "wave", "") or "").strip()
    is_eff = rc == 0
    cw_detail: dict[str, Any] = {
        "wave_id": raw_wave,
        "rc": rc,
        "dry_run": bool(getattr(args, "dry_run", False)),
        "sleep_skipped": bool(
            isinstance(sleep_receipt, dict) and sleep_receipt.get("skipped")
        ),
        "scorecard_ok": bool(
            isinstance(scorecard_receipt, dict) and scorecard_receipt.get("ok")
        ),
        "inquisition_ok": bool(
            isinstance(inquisition_receipt, dict) and inquisition_receipt.get("ok")
        ),
        "elapsed_ms": max(0.01, round((time.perf_counter() - t0) * 1000.0, 3)),
    }
    if is_eff:
        cw_detail["measured_benefit"] = {"wave_closed": 1}
    _emit_bus_decision_effect(
        organ_id="fractalpus.bus.close_wave",
        action="close_wave",
        consumer_id="fractalpus.cli.bus.close_wave",
        activation_mechanism="cli_command",
        before=f"wave:{raw_wave or 'unknown'}:open",
        after=f"wave:{raw_wave or 'unknown'}:{'closed' if is_eff else f'rc={rc}'}",
        receipt_id=raw_wave or "wave-unknown",
        effective=is_eff,
        ops_dir=_safe_resolve_ops_for_telemetry(args),
        detail=cw_detail,
    )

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
