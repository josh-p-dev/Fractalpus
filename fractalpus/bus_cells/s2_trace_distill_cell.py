"""Bus cell wiring S2 trace semantic distillation into post-wave closeout.

Fail-open on optional runtime errors; records ``DecisionContractV1`` /
``DecisionEffectV1`` telemetry when non-empty traces are processed.
Never creates ``.ops/`` when not already initialized.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import inspect
import json
import os
import pathlib
from typing import Any

from ._shared import record_degraded_organ

_MAX_TAIL_BYTES = 65536
_TRACE_FILES: tuple[str, ...] = (
    "graveyard.jsonl",
    "trajectory.jsonl",
    "tool_trajectory.jsonl",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _resolve_existing_ops_dir(
    repo_root: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> pathlib.Path | None:
    """Resolve an ALREADY-EXISTING ``.ops/`` directory without creating it."""
    if ops_dir is not None and str(ops_dir).strip():
        candidate = pathlib.Path(ops_dir).expanduser()
        return candidate if candidate.is_dir() else None
    if repo_root is not None and str(repo_root).strip():
        candidate = pathlib.Path(repo_root).expanduser() / ".ops"
        return candidate if candidate.is_dir() else None
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        candidate = pathlib.Path(env_ops).expanduser()
        return candidate if candidate.is_dir() else None
    candidate = pathlib.Path.cwd() / ".ops"
    return candidate if candidate.is_dir() else None


def _read_bounded_tail_jsonl(path: pathlib.Path, max_bytes: int = _MAX_TAIL_BYTES) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                raw = fh.read()
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        out: list[dict[str, Any]] = []
        for line in raw.decode("utf-8-sig", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out
    except OSError:
        return []


def _collect_traces(
    ops_path: pathlib.Path,
    traces: Sequence[Mapping[str, Any] | str] | None,
    max_traces: int,
) -> list[Mapping[str, Any] | str]:
    limit = max(1, int(max_traces))
    items: list[Mapping[str, Any] | str] = []
    if traces is not None:
        for entry in traces:
            if isinstance(entry, Mapping):
                if entry:
                    items.append(dict(entry))
            elif isinstance(entry, str):
                stripped = entry.strip()
                if stripped:
                    items.append(stripped)
            elif entry is not None:
                text = str(entry).strip()
                if text:
                    items.append(text)
            if len(items) >= limit:
                break
        return items

    for filename in _TRACE_FILES:
        if len(items) >= limit:
            break
        records = _read_bounded_tail_jsonl(ops_path / filename)
        for rec in reversed(records):
            if rec:
                items.append(rec)
                if len(items) >= limit:
                    break
    return items


def _call_distill(
    distill_fn: Any,
    items: Sequence[Mapping[str, Any] | str],
    *,
    ops_path: pathlib.Path,
    api_key: str | None,
    base_url: str | None,
    model: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "timeout_seconds": timeout_seconds,
    }
    try:
        sig = inspect.signature(distill_fn)
        accepts_ops_dir = "ops_dir" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_ops_dir = False
    if accepts_ops_dir:
        kwargs["ops_dir"] = ops_path
    res = distill_fn(items, **kwargs)
    return dict(res) if isinstance(res, Mapping) else {}


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.s2_trace_distill_cell"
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
            phase=f"bus_cells:{action}",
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


def run_s2_trace_distillation_closeout(
    repo_root: pathlib.Path | str | None = None,
    *,
    ops_dir: pathlib.Path | str | None = None,
    traces: Sequence[Mapping[str, Any] | str] | None = None,
    max_traces: int = 20,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    timeout_seconds: float = 4.0,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Run S2 trace semantic distillation during bus post-wave closeout."""
    ops_path = _resolve_existing_ops_dir(repo_root=repo_root, ops_dir=ops_dir)
    if ops_path is None:
        return {
            "status": "skipped",
            "reason": "no_initialized_ops_dir",
            "persisted": False,
            "arrival_tablets": [],
            "smartscripts": [],
        }

    items = _collect_traces(ops_path, traces=traces, max_traces=max_traces)
    if not items:
        return {
            "status": "skipped",
            "reason": "no_traces",
            "persisted": False,
            "arrival_tablets": [],
            "smartscripts": [],
        }

    try:
        from fractalpus.intel.hook_accelerators import (
            DEFAULT_OPENROUTER_MODEL,
            distill_trace_candidates,
        )
    except Exception as exc:
        record_degraded_organ(
            "s2_trace_distill",
            exc,
            context="s2_trace_distill_cell.import",
            emit_stderr=False,
        )
        return {
            "status": "unavailable",
            "reason": "hook_accelerators_unavailable",
            "persisted": False,
            "arrival_tablets": [],
            "smartscripts": [],
        }

    resolved_model = str(model or DEFAULT_OPENROUTER_MODEL)
    try:
        distilled = _call_distill(
            distill_trace_candidates,
            items,
            ops_path=ops_path,
            api_key=api_key,
            base_url=base_url,
            model=resolved_model,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        record_degraded_organ(
            "s2_trace_distill",
            exc,
            context="s2_trace_distill_cell.distill_trace_candidates",
            emit_stderr=False,
        )
        return {
            "status": "degraded",
            "reason": str(exc),
            "persisted": False,
            "arrival_tablets": [],
            "smartscripts": [],
        }

    arrival_tablets = distilled.get("arrival_tablets")
    if not isinstance(arrival_tablets, list):
        arrival_tablets = []
    smartscripts = distilled.get("smartscripts")
    if not isinstance(smartscripts, list):
        smartscripts = []
    engine = str(distilled.get("engine") or "unknown")
    schema_version = str(distilled.get("schema_version") or "trace_distill.v1")
    ts_utc = _utc_now_iso()

    record = {
        "schema_version": schema_version,
        "ts_utc": ts_utc,
        "source": "bus_close_wave",
        "engine": engine,
        "arrival_tablets": arrival_tablets,
        "smartscripts": smartscripts,
        "trace_count": len(items),
    }

    persisted = False
    out_path = ops_path / "distilled_trace_candidates.jsonl"
    try:
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with out_path.open("ab") as fh:
            fh.write(line)
        persisted = True
    except OSError as exc:
        record_degraded_organ(
            "s2_trace_distill",
            exc,
            context="s2_trace_distill_cell.persist",
            emit_stderr=False,
        )

    if emit_ledger:
        _emit_cell_decision_effect(
            action="run_s2_trace_distillation_closeout",
            consumer_id="org_bus.s2_trace_distill_consumer",
            activation_mechanism="fractalpus/bus_cells/s2_trace_distill_cell.py:run_s2_trace_distillation_closeout",
            before=f"raw_traces={len(items)}",
            after=f"engine={engine};tablets={len(arrival_tablets)};smartscripts={len(smartscripts)};persisted={persisted}",
            receipt_id=f"s2_trace_distill:{ts_utc}",
            effective=bool(persisted),
            ops_dir=ops_path,
            detail={
                "engine": engine,
                "trace_count": len(items),
                "arrival_tablet_count": len(arrival_tablets),
                "smartscript_count": len(smartscripts),
                "persisted": persisted,
            },
        )

    return {
        "status": "ok" if persisted else "degraded",
        "schema_version": schema_version,
        "ts_utc": ts_utc,
        "source": "bus_close_wave",
        "engine": engine,
        "trace_count": len(items),
        "arrival_tablets": arrival_tablets,
        "smartscripts": smartscripts,
        "persisted": persisted,
        "output_path": str(out_path) if persisted else "",
    }


__all__ = ["run_s2_trace_distillation_closeout"]
