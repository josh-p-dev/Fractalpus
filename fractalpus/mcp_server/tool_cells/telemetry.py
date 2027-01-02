"""Honest capability-ledger emission helpers for MCP tool invocations."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tool_cells.error_hints import json_safe
from fractalpus.mcp_server.tool_cells.security import _is_plugin_install_dir

_LEDGER_SELF_MANAGED_TOOLS: frozenset[str] = frozenset(
    {
        "octopus_ledger_report",
        "octopus_organ_census",
        "octopus_brain_cycle",
        "octopus_brain_profile",
        "octopus_brain_rollback",
        "octopus_autophagy_report",
        "octopus_approve_tier_b",
    }
)


def _is_effective_mcp_result(result: dict[str, Any]) -> bool:
    """Null-Work Falsification Probe for MCP tool capability ledger credit."""
    if not isinstance(result, dict) or not result:
        return False
    if result.get("isError") is True:
        return False
    if result.get("error") is not None:
        return False
    if result.get("dry_run") is True or result.get("skipped") is True:
        return False
    if result.get("available") is False:
        return False
    if result.get("ok") is False:
        return False
    if result.get("ops_present") is False:
        return False
    if result.get("effective") is False or result.get("effective") == 0:
        return False
    if result.get("mode") == "dry_run":
        return False
    status = str(result.get("status") or "").strip().lower()
    return status not in {"error", "failed", "skipped", "dry_run", "unavailable", "disabled"}


def _should_record_mcp_ledger(tool_name: str, args: dict[str, Any]) -> bool:
    if tool_name in _LEDGER_SELF_MANAGED_TOOLS:
        return False
    if args.get("emit_ledger") is False:
        return False
    params = args.get("params")
    return not (isinstance(params, dict) and params.get("emit_ledger") is False)


def _resolve_active_wave_id(repo_root: Path, args: dict[str, Any] | None = None) -> str:
    """Resolve active wave identifier from args, env, ``MISSION.json``, or UTC date fallback."""
    if isinstance(args, dict):
        raw_arg = args.get("wave_id")
        if isinstance(raw_arg, str) and raw_arg.strip():
            return raw_arg.strip()
    env_wave = os.environ.get("FRACTALPUS_WAVE_ID", "").strip()
    if env_wave:
        return env_wave
    mission_path = repo_root / ".ops" / "MISSION.json"
    if mission_path.is_file():
        try:
            mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
            mission = None
        if isinstance(mission, dict):
            active_wave = mission.get("active_wave")
            if isinstance(active_wave, dict):
                for key in ("wave", "wave_id"):
                    val = active_wave.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
                    if isinstance(val, int) and not isinstance(val, bool):
                        return f"wave-{val}"
            elif isinstance(active_wave, str) and active_wave.strip():
                return active_wave.strip()
            direct_wave = mission.get("wave_id")
            if isinstance(direct_wave, str) and direct_wave.strip():
                return direct_wave.strip()
            revision = mission.get("revision")
            if revision is not None and str(revision).strip():
                return f"rev-{str(revision).strip()}"
    return f"wave-{datetime.now(timezone.utc).strftime('%Y%m%d')}"


def _has_verified_consumption(receipt: dict[str, Any] | None) -> bool:
    """Return True only when a downstream consumer supplies verified non-empty behavioral delta."""
    if not isinstance(receipt, dict):
        return False
    if receipt.get("verified") is not True:
        return False
    consumer = str(receipt.get("consumer") or "").strip()
    if not consumer:
        return False
    delta = receipt.get("behavioral_delta")
    if isinstance(delta, dict):
        return any((v.strip() if isinstance(v, str) else bool(v)) for v in delta.values())
    if isinstance(delta, str):
        return bool(delta.strip())
    if isinstance(delta, (list, tuple, set)):
        return len(delta) > 0
    if isinstance(delta, bool):
        return delta is True
    if isinstance(delta, (int, float)):
        return delta != 0
    return False


def _find_eligible_invocation(
    ledger_path: Path,
    *,
    execution_id: str,
    tool_name: str,
    parent_event_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the matching eligible ``invoked`` row, or None if missing, ineligible, or already credited."""
    if not execution_id or not ledger_path.is_file():
        return None
    matched_inv: dict[str, Any] | None = None
    try:
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("execution_id") != execution_id or rec.get("tool_name") != tool_name:
                continue
            if rec.get("stage") == "effective":
                return None
            if rec.get("stage") == "invoked":
                if parent_event_id is not None and rec.get("event_id") != parent_event_id:
                    continue
                detail = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
                if detail.get("result_eligible") is True:
                    matched_inv = rec
    except OSError:
        return None
    return matched_inv


def _record_mcp_ledger_event(
    repo_root: Path,
    tool_name: str,
    *,
    execution_id: str,
    effective: bool = False,
    result_eligible: bool = False,
    latency_ms: float = 0.0,
    error: str | None = None,
    args: dict[str, Any] | None = None,
    consumption_receipt: dict[str, Any] | None = None,
) -> str | None:
    """Fail-open honest ledger emission into ``<repo_root>/.ops/capability_ledger.jsonl``."""
    if _is_plugin_install_dir(repo_root):
        return None
    if not _should_record_mcp_ledger(tool_name, args or {}):
        return None
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return None
    verified_effective = bool(
        effective and result_eligible and _has_verified_consumption(consumption_receipt)
    )
    ledger_path = ops_dir / "capability_ledger.jsonl"
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cap_id = f"mcp:{tool_name}"
    wave_id = _resolve_active_wave_id(repo_root, args)
    elapsed_rounded = round(float(latency_ms), 3)
    invoked_event_id = uuid.uuid4().hex
    detail: dict[str, Any] = {
        "tool": tool_name,
        "effective": verified_effective,
        "result_eligible": bool(result_eligible),
    }
    if error:
        detail["error"] = str(error)[:240]
    if verified_effective and consumption_receipt is not None:
        detail["consumer"] = str(consumption_receipt.get("consumer", ""))[:120]
        detail["behavioral_delta"] = json_safe(consumption_receipt.get("behavioral_delta"))
    rows: list[dict[str, Any]] = [
        {
            "schema_version": "1.0",
            "event_id": invoked_event_id,
            "parent_event_id": None,
            "execution_id": execution_id,
            "wave_id": wave_id,
            "capability_id": cap_id,
            "organ_id": cap_id,
            "tool_name": tool_name,
            "kind": "mcp_tool",
            "event_type": "invoked",
            "stage": "invoked",
            "state": "invoked",
            "phase": "mcp",
            "ts_utc": now_iso,
            "timestamp_utc": now_iso,
            "provenance": "live_execution",
            "elapsed_ms": elapsed_rounded,
            "latency_ms": elapsed_rounded,
            "tokens_saved_est": 0,
            "cost_usd_saved": 0.0,
            "detail": detail,
        }
    ]
    if verified_effective:
        rows.append(
            {
                "schema_version": "1.0",
                "event_id": uuid.uuid4().hex,
                "parent_event_id": invoked_event_id,
                "execution_id": execution_id,
                "wave_id": wave_id,
                "capability_id": cap_id,
                "organ_id": cap_id,
                "tool_name": tool_name,
                "kind": "mcp_tool",
                "event_type": "effective",
                "stage": "effective",
                "state": "effective",
                "phase": "mcp",
                "ts_utc": now_iso,
                "timestamp_utc": now_iso,
                "provenance": "live_execution",
                "elapsed_ms": elapsed_rounded,
                "latency_ms": elapsed_rounded,
                "tokens_saved_est": 0,
                "cost_usd_saved": 0.0,
                "detail": detail,
            }
        )
    try:
        payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(payload)
        return invoked_event_id
    except OSError:
        return None


def record_mcp_consumption_effect(
    repo_root: Path,
    tool_name: str,
    *,
    execution_id: str,
    consumer: str,
    behavioral_delta: Any,
    verified_consumption: bool = False,
    parent_event_id: str | None = None,
    args: dict[str, Any] | None = None,
) -> bool:
    """Emit ``stage='effective'`` ONLY on verified downstream behavioral consumption."""
    if _is_plugin_install_dir(repo_root) or not verified_consumption:
        return False
    receipt = {
        "verified": True,
        "consumer": str(consumer or "").strip(),
        "behavioral_delta": behavioral_delta,
    }
    if not _has_verified_consumption(receipt):
        return False
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return False
    ledger_path = ops_dir / "capability_ledger.jsonl"
    matched_inv = _find_eligible_invocation(
        ledger_path,
        execution_id=execution_id,
        tool_name=tool_name,
        parent_event_id=parent_event_id,
    )
    if matched_inv is None:
        return False
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    cap_id = f"mcp:{tool_name}"
    inv_wave_id = matched_inv.get("wave_id") or _resolve_active_wave_id(repo_root, args)
    inv_event_id = matched_inv.get("event_id")
    row = {
        "schema_version": "1.0",
        "event_id": uuid.uuid4().hex,
        "parent_event_id": inv_event_id,
        "execution_id": execution_id,
        "wave_id": inv_wave_id,
        "capability_id": cap_id,
        "organ_id": cap_id,
        "tool_name": tool_name,
        "kind": "mcp_tool",
        "event_type": "effective",
        "stage": "effective",
        "state": "effective",
        "phase": "mcp",
        "ts_utc": now_iso,
        "timestamp_utc": now_iso,
        "provenance": "live_execution",
        "elapsed_ms": 0.0,
        "latency_ms": 0.0,
        "tokens_saved_est": 0,
        "cost_usd_saved": 0.0,
        "detail": {
            "tool": tool_name,
            "effective": True,
            "source": "verified_downstream_consumption",
            "consumer": receipt["consumer"][:120],
            "behavioral_delta": json_safe(behavioral_delta),
        },
    }
    try:
        with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
        return True
    except OSError:
        return False
