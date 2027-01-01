"""Live autonomous RSI compounding proof crucible orchestrator.

Pure-stdlib orchestrator that:
1. Evaluates existing RSI proof evidence or live ``.ops/`` state fail-closed via
   ``fractalpus.rsi.proof_receipt.evaluate_proof_bundle``.
2. Runs an immediate, event-driven on-demand proof evaluation (or optional
   monotonic proof window when ``window_minutes > 0``), recording independent
   heartbeats to ``.ops/rsi/proof_heartbeats.jsonl`` and atomic run state to
   ``.ops/rsi/proof_run_state.json``, executing Tier 1 and Tier 2 canaries,
   inspecting MCP live activation state, and persisting signed proof receipts.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.crucibles.live_contract_canaries import run_live_contract_canaries
from fractalpus.crucibles.studio_e2e_orchestrator import build_studio_e2e_summary_hook
from fractalpus.crucibles.win32_popup_canary import run_win32_popup_canary
from fractalpus.mcp_server.live_state import read_mcp_server_live, read_upgrade_epoch
from fractalpus.rsi.autonomous_loop_state import (
    DEFAULT_LOOP_STATE_REL_PATH,
    RSILoopStateV1,
)
from fractalpus.rsi.causal_chain_collector import (
    collect_real_scar_causal_chains,
    mark_evidence_ids_consumed,
)
from fractalpus.rsi.proof_receipt import (
    DEFAULT_REQUIRED_WINDOW_SECONDS,
    compute_proof_receipt_sha256,
    evaluate_proof_bundle,
    persist_proof_receipt,
    render_proof_receipt_markdown,
)
from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_WINDOW_MINUTES: float = DEFAULT_REQUIRED_WINDOW_SECONDS / 60.0
DEFAULT_HEARTBEAT_INTERVAL_S: float = 30.0
PROOF_HEARTBEATS_REL_PATH: Path = Path(".ops") / "rsi" / "proof_heartbeats.jsonl"
PROOF_RUN_STATE_REL_PATH: Path = Path(".ops") / "rsi" / "proof_run_state.json"

_DENOMINATOR_VERSION: str = "smartscripts.ledger_bridge.v1"
_MAX_STALLED_CLOCK_TICKS: int = 8


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _installed_fractalpus_version() -> str:
    """Return the installed fractalpus package version, or empty string if unavailable."""
    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _normalize_generation_id(value: Any) -> int | str | None:
    """Normalize generation IDs to non-negative ints when numeric, rejecting bool/negative/invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
        if stripped.startswith("-") and stripped[1:].isascii() and stripped[1:].isdigit():
            return None
        return stripped
    return None


def detect_import_shadowing(
    repo_root: Path | str | None = None,
    *,
    module_file: Path | str | None = None,
    sys_path: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Detect whether this module is shadowed by CWD/sys.path[0] instead of site-packages."""
    raw_module = Path(module_file) if module_file is not None else Path(__file__)
    resolved_module = raw_module.resolve()
    parts_lower = {part.lower() for part in resolved_module.parts}
    in_site_packages = "site-packages" in parts_lower or "dist-packages" in parts_lower

    eff_sys_path = list(sys_path) if sys_path is not None else list(sys.path)
    sys_path_0 = eff_sys_path[0] if eff_sys_path else ""
    try:
        shadow_root = Path.cwd().resolve() if sys_path_0 == "" else Path(sys_path_0).resolve()
    except OSError:
        shadow_root = None

    cwd_shadowing = False
    if not in_site_packages:
        if shadow_root is not None:
            try:
                resolved_module.relative_to(shadow_root)
                cwd_shadowing = True
            except ValueError:
                pass
        if not cwd_shadowing and repo_root is not None:
            try:
                resolved_module.relative_to(Path(repo_root).resolve())
                cwd_shadowing = True
            except (OSError, ValueError):
                pass

    warning_msg = ""
    if cwd_shadowing:
        warning_msg = (
            f"sys.path[0] shadowing detected: {resolved_module} imported from local checkout "
            f"(sys.path[0]={sys_path_0!r}) instead of installed site-packages"
        )

    return {
        "imported_module_file": str(resolved_module),
        "installed_version": _installed_fractalpus_version(),
        "in_site_packages": in_site_packages,
        "sys_path_0": sys_path_0,
        "cwd_shadowing": cwd_shadowing,
        "warning": warning_msg,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON with fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _append_jsonl_record(path: Path, record: Mapping[str, Any]) -> None:
    """Append a single JSONL record with flush + fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, default=str) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _read_jsonl_dicts(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _resolve_git_head_sha(repo_root: Path) -> str:
    """Resolve current git HEAD SHA silently without spawning a console window."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _read_validated_loop_state(repo_root: Path) -> dict[str, Any] | None:
    loop_state_path = repo_root / DEFAULT_LOOP_STATE_REL_PATH
    raw = _read_json_dict(loop_state_path)
    if raw is None:
        return None
    try:
        state = RSILoopStateV1.from_dict(raw)
        return state.to_dict()
    except (TypeError, ValueError):
        return None


def _build_delta_snapshot(
    ledger_summary: Mapping[str, Any] | None,
    *,
    latency_ms: float | None = None,
    token_cost: float | None = None,
) -> dict[str, Any]:
    summary = dict(ledger_summary) if isinstance(ledger_summary, Mapping) else {}
    counts_raw = summary.get("counts")
    counts = dict(counts_raw) if isinstance(counts_raw, Mapping) else {}
    per_skill_raw = summary.get("per_skill")
    per_skill = dict(per_skill_raw) if isinstance(per_skill_raw, Mapping) else {}
    telemetry_raw = summary.get("telemetry")
    telemetry = dict(telemetry_raw) if isinstance(telemetry_raw, Mapping) else {}

    if latency_ms is None:
        raw_lat = telemetry.get("mean_latency_ms")
        resolved_latency_ms = float(raw_lat) if raw_lat is not None else 0.0
    else:
        resolved_latency_ms = float(latency_ms)

    if token_cost is None:
        raw_cost = telemetry.get("mean_token_cost_usd")
        resolved_token_cost = float(raw_cost) if raw_cost is not None else 0.0
    else:
        resolved_token_cost = float(token_cost)

    invoked_count = int(counts.get("invoked", 0) or 0)
    effective_count = int(counts.get("effective", 0) or 0)
    effectiveness_rate = (
        round(effective_count / invoked_count, 6) if invoked_count > 0 else 0.0
    )

    return {
        "denominator_version": _DENOMINATOR_VERSION,
        "latency_ms": resolved_latency_ms,
        "token_cost": resolved_token_cost,
        "capability_effectiveness": {
            "counts": {
                "invoked": invoked_count,
                "effective": effective_count,
            },
            "effectiveness_rate": effectiveness_rate,
            "per_skill": per_skill,
        },
        "captured_utc": _utc_now_iso(),
    }


def _build_live_activation_evidence(
    *,
    mcp_live: Mapping[str, Any] | None,
    upgrade_epoch: Mapping[str, Any] | None,
    prior_upgrade_epoch: Mapping[str, Any] | None = None,
    tier1_result: Mapping[str, Any] | None = None,
    tier2_result: Mapping[str, Any] | None = None,
    studio_e2e_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    live = dict(mcp_live) if isinstance(mcp_live, Mapping) else {}
    epoch = dict(upgrade_epoch) if isinstance(upgrade_epoch, Mapping) else {}
    prior = dict(prior_upgrade_epoch) if isinstance(prior_upgrade_epoch, Mapping) else {}

    target_generation = _normalize_generation_id(epoch.get("upgrade_epoch"))
    if target_generation is None:
        target_generation = _normalize_generation_id(live.get("target_generation"))
    if target_generation is None:
        target_generation = _normalize_generation_id(live.get("upgrade_epoch"))

    loaded_generation = _normalize_generation_id(live.get("loaded_generation"))

    generation_digest = (
        epoch.get("upgrade_epoch_sha256")
        or live.get("upgrade_epoch_sha256")
        or live.get("observed_upgrade_epoch_sha256")
        or ""
    )
    observed_live_digest = str(live.get("observed_upgrade_epoch_sha256") or "")
    prior_digest = (
        epoch.get("prior_upgrade_epoch_sha256")
        or epoch.get("prior_generation_digest")
        or epoch.get("previous_upgrade_epoch_sha256")
        or prior.get("upgrade_epoch_sha256")
        or prior.get("observed_upgrade_epoch_sha256")
        or live.get("prior_upgrade_epoch_sha256")
        or live.get("prior_generation_digest")
        or (
            observed_live_digest
            if observed_live_digest and observed_live_digest != str(generation_digest)
            else ""
        )
        or ""
    )
    release_tag = (
        epoch.get("version")
        or live.get("version")
        or epoch.get("commit_sha")
        or live.get("commit_sha")
        or ""
    )

    activation: dict[str, Any] = {
        "release_tag": str(release_tag),
        "target_generation": target_generation,
        "generation_digest": str(generation_digest),
        "prior_generation_digest": str(prior_digest),
        "serving_pid": live.get("serving_pid"),
        "generation_state": live.get("generation_state"),
        "reload_required": live.get("reload_required"),
        "loaded_generation": loaded_generation,
        "loaded_generation_digest": (
            live.get("upgrade_epoch_sha256")
            or live.get("observed_upgrade_epoch_sha256")
            or ""
        ),
        "mcp_server_live": live,
        "upgrade_epoch": epoch,
    }
    if tier1_result is not None:
        activation["live_contract_canaries"] = dict(tier1_result)
    if tier2_result is not None:
        activation["win32_popup_canary"] = dict(tier2_result)
    activation["studio_e2e_orchestrator"] = (
        dict(studio_e2e_result)
        if studio_e2e_result is not None
        else build_studio_e2e_summary_hook(None)
    )
    return activation


def evaluate_existing_proof(
    repo_root: Path | str,
    *,
    window_minutes: float = DEFAULT_WINDOW_MINUTES,
    ops_dir: Path | str | None = None,
    evidence_path: Path | str | None = None,
    run_canaries: bool = False,
    write_receipts: bool = True,
) -> dict[str, Any]:
    """Evaluate an existing proof evidence bundle or current ``.ops/`` state fail-closed."""
    root = Path(repo_root).resolve()
    eff_ops = Path(ops_dir).resolve() if ops_dir is not None else root / ".ops"
    required_window_seconds = float(window_minutes) * 60.0

    if evidence_path is not None:
        loaded = _read_json_dict(Path(evidence_path))
        bundle: dict[str, Any] = loaded if loaded is not None else {}
    else:
        run_state = _read_json_dict(eff_ops / "rsi" / "proof_run_state.json") or {}
        heartbeats = _read_jsonl_dicts(eff_ops / "rsi" / "proof_heartbeats.jsonl")
        loop_state = _read_validated_loop_state(root)
        mcp_live = read_mcp_server_live(root)
        upgrade_epoch = read_upgrade_epoch(root)
        ledger_summary = summarize_capability_ledger(root)

        tier1_result: dict[str, Any] | None = None
        tier2_result: dict[str, Any] | None = None
        if run_canaries:
            tier1_result = run_live_contract_canaries(root)
            tier2_result = run_win32_popup_canary(root)

        run_id = str(run_state.get("run_id") or "")
        elapsed_seconds = float(run_state.get("elapsed_seconds", 0.0) or 0.0)
        interruptions = (
            list(run_state["interruptions"])
            if isinstance(run_state.get("interruptions"), list)
            else []
        )
        restarts = (
            list(run_state["restarts"])
            if isinstance(run_state.get("restarts"), list)
            else []
        )

        existing_activation = run_state.get("live_activation")
        if isinstance(existing_activation, Mapping) and not run_canaries:
            live_activation = dict(existing_activation)
        else:
            live_activation = _build_live_activation_evidence(
                mcp_live=mcp_live,
                upgrade_epoch=upgrade_epoch,
                tier1_result=tier1_result,
                tier2_result=tier2_result,
            )

        existing_delta = run_state.get("paired_delta")
        if isinstance(existing_delta, Mapping):
            paired_delta = dict(existing_delta)
        else:
            snapshot = _build_delta_snapshot(ledger_summary)
            paired_delta = {"before": snapshot, "after": snapshot}

        collected = collect_real_scar_causal_chains(
            root,
            ops_dir=eff_ops,
            mark_consumed=False,
        )
        collected_scars = (
            list(collected.get("scars", []))
            if isinstance(collected.get("scars"), list)
            else []
        )
        collected_consumed = (
            list(collected.get("previously_consumed_evidence_ids", []))
            if isinstance(collected.get("previously_consumed_evidence_ids"), list)
            else []
        )
        run_state_scars = (
            list(run_state.get("scars", []))
            if isinstance(run_state.get("scars"), list)
            else []
        )
        run_state_consumed = (
            list(run_state.get("previously_consumed_evidence_ids", []))
            if isinstance(run_state.get("previously_consumed_evidence_ids"), list)
            else []
        )
        merged_scars = run_state_scars if run_state_scars else collected_scars
        merged_consumed = sorted(
            {
                str(eid).strip()
                for eid in (*run_state_consumed, *collected_consumed)
                if str(eid).strip()
            }
        )

        bundle = {
            "run_id": run_id,
            "elapsed_seconds": elapsed_seconds,
            "heartbeats": heartbeats,
            "interruptions": interruptions,
            "restarts": restarts,
            "continuous_execution": {
                "run_id": run_id,
                "elapsed_seconds": elapsed_seconds,
                "heartbeats": heartbeats,
                "interruptions": interruptions,
                "restarts": restarts,
            },
            "scars": merged_scars,
            "previously_consumed_evidence_ids": merged_consumed,
            "live_activation": live_activation,
            "paired_delta": paired_delta,
            "loop_state": loop_state,
            "head_commit_sha": _resolve_git_head_sha(root),
        }

    receipt = evaluate_proof_bundle(
        bundle,
        required_window_seconds=required_window_seconds,
    )
    provenance = detect_import_shadowing(root)
    if provenance["cwd_shadowing"] and provenance["warning"]:
        warnings.warn(provenance["warning"], RuntimeWarning, stacklevel=2)
    receipt["imported_module_file"] = provenance["imported_module_file"]
    receipt["installed_version"] = provenance["installed_version"]
    receipt["import_provenance"] = provenance
    receipt["receipt_sha256"] = compute_proof_receipt_sha256(receipt)
    if write_receipts:
        receipt_paths = persist_proof_receipt(root, receipt, ops_dir=eff_ops)
        receipt["receipt_paths"] = receipt_paths
    return receipt


def run_live_proof_crucible(
    repo_root: Path | str,
    *,
    window_minutes: float = DEFAULT_WINDOW_MINUTES,
    ops_dir: Path | str | None = None,
    heartbeat_interval_s: float = DEFAULT_HEARTBEAT_INTERVAL_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    run_tier1_fn: Callable[..., dict[str, Any]] | None = None,
    run_tier2_fn: Callable[..., dict[str, Any]] | None = None,
    write_receipts: bool = True,
) -> dict[str, Any]:
    """Run the autonomous RSI proof crucible immediately on demand (or for an optional window) and evaluate fail-closed."""
    root = Path(repo_root).resolve()
    eff_ops = Path(ops_dir).resolve() if ops_dir is not None else root / ".ops"
    required_window_seconds = max(0.0, float(window_minutes) * 60.0)
    interval_s = max(0.001, float(heartbeat_interval_s))

    run_id = f"rsi-proof-{uuid.uuid4().hex[:12]}"
    heartbeats_path = eff_ops / "rsi" / "proof_heartbeats.jsonl"
    run_state_path = eff_ops / "rsi" / "proof_run_state.json"
    heartbeats_path.parent.mkdir(parents=True, exist_ok=True)
    # Start a fresh heartbeat log for this run_id.
    heartbeats_path.write_text("", encoding="utf-8")

    before_ledger = summarize_capability_ledger(root)
    before_mcp_live = read_mcp_server_live(root)
    before_upgrade_epoch = read_upgrade_epoch(root)
    before_snapshot = _build_delta_snapshot(before_ledger)

    start_mono = float(monotonic_fn())
    prev_mono = start_mono
    elapsed_s = 0.0
    seq = 0
    heartbeats: list[dict[str, Any]] = []
    interruptions: list[dict[str, Any]] = []
    restarts: list[dict[str, Any]] = []
    started_utc = _utc_now_iso()

    def _record_heartbeat(now_mono: float, cur_elapsed: float) -> None:
        nonlocal seq
        seq += 1
        hb = {
            "run_id": run_id,
            "seq": seq,
            "monotonic_s": now_mono,
            "elapsed_seconds": cur_elapsed,
            "timestamp_utc": _utc_now_iso(),
            "pid": os.getpid(),
        }
        heartbeats.append(hb)
        _append_jsonl_record(heartbeats_path, hb)
        _atomic_write_json(
            run_state_path,
            {
                "run_id": run_id,
                "status": "running",
                "started_utc": started_utc,
                "updated_utc": hb["timestamp_utc"],
                "required_window_seconds": required_window_seconds,
                "elapsed_seconds": cur_elapsed,
                "heartbeat_count": len(heartbeats),
                "interruptions": interruptions,
                "restarts": restarts,
            },
        )

    _record_heartbeat(start_mono, 0.0)

    stalled_ticks = 0
    while elapsed_s < required_window_seconds:
        remaining = required_window_seconds - elapsed_s
        sleep_fn(min(interval_s, remaining))
        now_mono = float(monotonic_fn())
        if now_mono <= prev_mono:
            stalled_ticks += 1
            if stalled_ticks >= _MAX_STALLED_CLOCK_TICKS:
                break
        else:
            stalled_ticks = 0
            prev_mono = now_mono
        elapsed_s = max(0.0, now_mono - start_mono)
        _record_heartbeat(now_mono, elapsed_s)

    after_ledger = summarize_capability_ledger(root)
    after_mcp_live = read_mcp_server_live(root)
    after_upgrade_epoch = read_upgrade_epoch(root)
    after_snapshot = _build_delta_snapshot(after_ledger)

    tier1_runner = run_tier1_fn if run_tier1_fn is not None else run_live_contract_canaries
    tier2_runner = run_tier2_fn if run_tier2_fn is not None else run_win32_popup_canary
    tier1_result = tier1_runner(root)
    tier2_result = tier2_runner(root)

    loop_state = _read_validated_loop_state(root)
    live_activation = _build_live_activation_evidence(
        mcp_live=after_mcp_live,
        upgrade_epoch=after_upgrade_epoch,
        prior_upgrade_epoch=before_upgrade_epoch or before_mcp_live,
        tier1_result=tier1_result,
        tier2_result=tier2_result,
    )
    paired_delta = {
        "before": before_snapshot,
        "after": after_snapshot,
    }

    collected = collect_real_scar_causal_chains(
        root,
        ops_dir=eff_ops,
        mark_consumed=False,
    )
    collected_scars = (
        list(collected.get("scars", []))
        if isinstance(collected.get("scars"), list)
        else []
    )
    collected_consumed = (
        list(collected.get("previously_consumed_evidence_ids", []))
        if isinstance(collected.get("previously_consumed_evidence_ids"), list)
        else []
    )

    bundle: dict[str, Any] = {
        "run_id": run_id,
        "elapsed_seconds": elapsed_s,
        "heartbeats": heartbeats,
        "interruptions": interruptions,
        "restarts": restarts,
        "continuous_execution": {
            "run_id": run_id,
            "elapsed_seconds": elapsed_s,
            "heartbeats": heartbeats,
            "interruptions": interruptions,
            "restarts": restarts,
        },
        "scars": collected_scars,
        "previously_consumed_evidence_ids": collected_consumed,
        "live_activation": live_activation,
        "paired_delta": paired_delta,
        "loop_state": loop_state,
        "head_commit_sha": _resolve_git_head_sha(root),
    }

    _atomic_write_json(
        run_state_path,
        {
            "run_id": run_id,
            "status": "completed",
            "started_utc": started_utc,
            "completed_utc": _utc_now_iso(),
            "required_window_seconds": required_window_seconds,
            "elapsed_seconds": elapsed_s,
            "heartbeat_count": len(heartbeats),
            "interruptions": interruptions,
            "restarts": restarts,
            "scars": collected_scars,
            "previously_consumed_evidence_ids": collected_consumed,
            "live_activation": live_activation,
            "paired_delta": paired_delta,
        },
    )

    receipt = evaluate_proof_bundle(
        bundle,
        required_window_seconds=required_window_seconds,
    )
    provenance = detect_import_shadowing(root)
    if provenance["cwd_shadowing"] and provenance["warning"]:
        warnings.warn(provenance["warning"], RuntimeWarning, stacklevel=2)
    receipt["imported_module_file"] = provenance["imported_module_file"]
    receipt["installed_version"] = provenance["installed_version"]
    receipt["import_provenance"] = provenance
    receipt["receipt_sha256"] = compute_proof_receipt_sha256(receipt)
    if write_receipts:
        conditions = receipt.get("conditions")
        c2_passed = (
            isinstance(conditions, Mapping)
            and isinstance(conditions.get("condition_2_distinct_real_scars"), Mapping)
            and bool(conditions["condition_2_distinct_real_scars"].get("passed"))
        )
        c3_passed = (
            isinstance(conditions, Mapping)
            and isinstance(conditions.get("condition_3_causal_receipts"), Mapping)
            and bool(conditions["condition_3_causal_receipts"].get("passed"))
        )
        if receipt.get("verdict") == "PROVEN" or (c2_passed and c3_passed):
            qualifying_ids = [
                str(s.get("evidence_id") or "").strip()
                for s in collected_scars
                if isinstance(s, Mapping) and str(s.get("evidence_id") or "").strip()
            ]
            if qualifying_ids:
                mark_evidence_ids_consumed(
                    root,
                    qualifying_ids,
                    ops_dir=eff_ops,
                    run_id=run_id,
                )
        receipt_paths = persist_proof_receipt(root, receipt, ops_dir=eff_ops)
        receipt["receipt_paths"] = receipt_paths
    return receipt


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Live autonomous RSI compounding proof crucible."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path.")
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory override.")
    parser.add_argument(
        "--window-minutes",
        type=float,
        default=DEFAULT_WINDOW_MINUTES,
        help="Optional continuous execution window in minutes (default: 0.0, immediate on-demand).",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=DEFAULT_HEARTBEAT_INTERVAL_S,
        help="Heartbeat interval in seconds (default: 30.0).",
    )
    parser.add_argument("--evidence-file", default=None, help="JSON evidence bundle path.")
    parser.add_argument("--run-live", action="store_true", help="Run live monotonic window.")
    parser.add_argument("--json", action="store_true", help="Emit JSON receipt.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.run_live:
        receipt = run_live_proof_crucible(
            args.repo_root,
            window_minutes=args.window_minutes,
            ops_dir=args.ops_dir,
            heartbeat_interval_s=args.heartbeat_interval,
            write_receipts=True,
        )
    else:
        receipt = evaluate_existing_proof(
            args.repo_root,
            window_minutes=args.window_minutes,
            ops_dir=args.ops_dir,
            evidence_path=args.evidence_file,
            write_receipts=True,
        )
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True, default=str))
    else:
        print(render_proof_receipt_markdown(receipt))
    return 0 if receipt.get("verdict") == "PROVEN" else 1


__all__ = [
    "DEFAULT_HEARTBEAT_INTERVAL_S",
    "DEFAULT_WINDOW_MINUTES",
    "PROOF_HEARTBEATS_REL_PATH",
    "PROOF_RUN_STATE_REL_PATH",
    "detect_import_shadowing",
    "evaluate_existing_proof",
    "run_live_proof_crucible",
]

if __name__ == "__main__":
    raise SystemExit(main())
