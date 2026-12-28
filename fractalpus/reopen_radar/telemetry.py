"""Live repository telemetry collector for autonomic reopen-trigger evaluation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_SCALAR_TYPES = (int, float, bool, str)
_TAIL_BYTES = 262_144


def _is_scalar(value: Any) -> bool:
    return isinstance(value, _SCALAR_TYPES)


def _extract_dict_metrics(data: dict[str, Any], metrics: dict[str, Any]) -> None:
    """Extract scalar metrics from a flat or ``metrics``-nested dict."""
    for key, val in data.items():
        if key == "metrics" and isinstance(val, dict):
            for mk, mv in val.items():
                if _is_scalar(mv):
                    metrics[str(mk)] = mv
        elif _is_scalar(val) and not key.startswith("_"):
            metrics[str(key)] = val


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return records
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _read_jsonl_tail_records(path: Path, max_bytes: int = _TAIL_BYTES) -> list[dict[str, Any]]:
    """Read JSONL dict records from the last ``max_bytes`` of ``path``."""
    records: list[dict[str, Any]] = []
    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return records
        offset = max(0, file_size - max_bytes)
        with path.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return records
    if offset > 0:
        newline_idx = chunk.find(b"\n")
        if newline_idx == -1:
            return records
        chunk = chunk[newline_idx + 1 :]
    text = chunk.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _collect_rsi_telemetry(repo_root: Path, metrics: dict[str, Any], sources: list[str]) -> None:
    rsi_dir = repo_root / ".ops" / "rsi"
    if not rsi_dir.is_dir():
        return
    for path in sorted(rsi_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix == ".json":
            data = _read_json(path)
            if data is not None:
                _extract_dict_metrics(data, metrics)
                sources.append(str(path.relative_to(repo_root)).replace("\\", "/"))
        elif path.suffix == ".jsonl":
            records = _read_jsonl_records(path)
            if records:
                for rec in records:
                    _extract_dict_metrics(rec, metrics)
                sources.append(str(path.relative_to(repo_root)).replace("\\", "/"))


def _collect_capability_ledger(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return
    records = _read_jsonl_tail_records(ledger_path)
    if not records:
        return
    sources.append(".ops/capability_ledger.jsonl")
    metrics["capability_ledger_records"] = len(records)
    available = 0
    enabled = 0
    invoked = 0
    effective = 0
    for rec in records:
        if rec.get("available"):
            available += 1
        if rec.get("enabled"):
            enabled += 1
        if rec.get("invoked"):
            invoked += 1
        if rec.get("effective"):
            effective += 1
        if isinstance(rec.get("metrics"), dict):
            _extract_dict_metrics({"metrics": rec["metrics"]}, metrics)
        for direct_key in (
            "hook_latency_ms",
            "latency_ms",
            "inference_cost_per_1m",
            "cost_per_1m",
            "context_window",
            "native_crate_live",
        ):
            if direct_key in rec and _is_scalar(rec[direct_key]):
                metrics[direct_key] = rec[direct_key]
    metrics.setdefault("capability_available_count", available)
    metrics.setdefault("capability_enabled_count", enabled)
    metrics.setdefault("capability_invoked_count", invoked)
    metrics.setdefault("capability_effective_count", effective)


def _collect_jev_receipts(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    jev_path = repo_root / ".ops" / "jev_receipts.jsonl"
    if not jev_path.is_file():
        return
    records = _read_jsonl_tail_records(jev_path)
    if not records:
        return
    sources.append(".ops/jev_receipts.jsonl")
    metrics["jev_receipt_count"] = len(records)
    for rec in records:
        if isinstance(rec.get("metrics"), dict):
            _extract_dict_metrics({"metrics": rec["metrics"]}, metrics)
        for key in (
            "inference_cost_per_1m",
            "cost_per_1m",
            "cost_usd",
            "latency_ms",
            "jev_latency_ms",
            "hook_latency_ms",
        ):
            if key in rec and _is_scalar(rec[key]):
                metrics[key] = rec[key]


def _collect_config_telemetry(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    native_cargo = repo_root / "fractalpus-native" / "Cargo.toml"
    metrics.setdefault("native_crate_present", native_cargo.is_file())
    if native_cargo.is_file():
        metrics.setdefault("native_crate_live", False)

    for rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        data = _read_json(cfg_path)
        if data is None:
            continue
        sources.append(rel)
        if isinstance(data.get("metrics"), dict):
            _extract_dict_metrics({"metrics": data["metrics"]}, metrics)
        models = data.get("models")
        if isinstance(models, dict):
            if "peer_sniper_enabled" in models and isinstance(models["peer_sniper_enabled"], bool):
                metrics["peer_sniper_enabled"] = models["peer_sniper_enabled"]
            if "context_window" in models and _is_scalar(models["context_window"]):
                metrics["context_window"] = models["context_window"]
        if "context_window" in data and _is_scalar(data["context_window"]):
            metrics["context_window"] = data["context_window"]
        if "native_crate_live" in data and isinstance(data["native_crate_live"], bool):
            metrics["native_crate_live"] = data["native_crate_live"]


def collect_telemetry_snapshot(
    repo_root: Path,
    overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Collect a read-only telemetry snapshot from live repo signals.

    Sources scanned (missing/malformed files are silently skipped):
    - ``.ops/rsi/*.json`` and ``.ops/rsi/*.jsonl``
    - ``.ops/capability_ledger.jsonl``
    - ``.ops/jev_receipts.jsonl``
    - ``fractalpus.config.json`` and ``.ops/fractalpus.json``
    - Caller-provided ``overrides`` (applied last).
    """
    root = Path(repo_root).resolve()
    metrics: dict[str, Any] = {}
    sources: list[str] = []

    _collect_config_telemetry(root, metrics, sources)
    _collect_rsi_telemetry(root, metrics, sources)
    _collect_capability_ledger(root, metrics, sources)
    _collect_jev_receipts(root, metrics, sources)

    try:
        from fractalpus.smartscripts.substrate_manifest import (
            build_substrate_manifest,
            extract_flat_metrics,
        )

        manifest = build_substrate_manifest(root)
        flat = extract_flat_metrics(manifest)
        if isinstance(flat, dict):
            for key, value in flat.items():
                if value is not None and _is_scalar(value):
                    metrics.setdefault(str(key), value)
            sources.append("substrate_manifest_v1")
    except ImportError:
        pass

    if overrides:
        for key, value in overrides.items():
            metrics[str(key)] = value
        sources.append("caller_overrides")

    return metrics, tuple(sorted(set(sources)))


__all__ = ["collect_telemetry_snapshot"]
