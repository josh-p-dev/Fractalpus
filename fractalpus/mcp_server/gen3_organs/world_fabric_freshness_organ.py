"""Gen-3 organ cell: ``world_fabric_freshness`` — adaptive freshness decay & Jev-box scorer."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.freshness_decay import (
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
    compute_region_pixel_delta,
    decay_entries,
)

ORGAN_META: dict[str, Any] = {
    "name": "world_fabric_freshness",
    "description": "Adaptive freshness decay and Jev-box confidence scorer for cached visual grounding entries",
    "priority": 55,
    "tags": ("world_fabric", "freshness_decay", "grounding_cache"),
}


def _decode_bytes(value: Any) -> bytes | None:
    """Decode raw bytes, bytearray, memoryview, or hex string into ``bytes``."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, str):
        return bytes.fromhex(value.strip())
    raise TypeError(f"Unsupported buffer type: {type(value).__name__}")


def _build_policy(raw_policy: Any) -> FreshnessPolicy:
    """Build a ``FreshnessPolicy`` from an optional mapping."""
    if isinstance(raw_policy, Mapping):
        return FreshnessPolicy.from_mapping(raw_policy)
    return FreshnessPolicy()


def _parse_now_ts(args: Mapping[str, Any]) -> float | None:
    """Extract optional ``now_ts`` float timestamp."""
    raw = args.get("now_ts")
    return None if raw is None else float(raw)


def _extract_pixel_delta(args: Mapping[str, Any]) -> tuple[float | None, bool]:
    """Compute pixel delta from optional ``before``/``after`` buffers."""
    if "before" in args and "after" in args and args["before"] is not None and args["after"] is not None:
        before_bytes = _decode_bytes(args["before"])
        after_bytes = _decode_bytes(args["after"])
        assert before_bytes is not None and after_bytes is not None
        return compute_region_pixel_delta(before_bytes, after_bytes), True
    return None, False


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch adaptive freshness decay actions for cached visual grounding entries."""
    nested = args.get("organ_params")
    payload: Mapping[str, Any] = nested if isinstance(nested, Mapping) else args
    action = str(payload.get("action", "status") or "status").strip().lower()

    try:
        policy = _build_policy(payload.get("policy"))
    except (TypeError, ValueError) as exc:
        return {
            "ok": False,
            "organ": ORGAN_META["name"],
            "action": action,
            "error": f"Invalid policy payload: {exc}",
            "repo_root": str(repo_root),
        }

    if action == "status":
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "status",
            "available_actions": ["status", "evaluate", "decay_entries"],
            "policy": policy.summary(),
            "repo_root": str(repo_root),
        }

    if action == "evaluate":
        try:
            entry_raw = payload.get("entry")
            entry_map = entry_raw if isinstance(entry_raw, Mapping) else payload
            entry = CachedGroundingEntry.from_mapping(entry_map)

            signals_raw = payload.get("signals")
            signals_map = dict(signals_raw) if isinstance(signals_raw, Mapping) else {}
            if not isinstance(signals_raw, Mapping):
                for key in ("pixel_delta_magnitude", "focus_transitions", "input_mutations", "elapsed_seconds"):
                    if key in payload:
                        signals_map[key] = payload[key]

            computed_delta, has_computed = _extract_pixel_delta(payload)
            if has_computed and computed_delta is not None:
                signals_map["pixel_delta_magnitude"] = computed_delta

            signals = FreshnessSignals.from_mapping(signals_map)
            now_ts = _parse_now_ts(payload)
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "evaluate",
                "error": f"Invalid evaluate payload: {exc}",
                "repo_root": str(repo_root),
            }

        decision = policy.evaluate(entry, signals, now_ts=now_ts)
        response: dict[str, Any] = {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "evaluate",
            **decision.to_dict(),
            "repo_root": str(repo_root),
        }
        if has_computed and computed_delta is not None:
            response["computed_pixel_delta"] = computed_delta
        return response

    if action == "decay_entries":
        entries_raw = payload.get("entries")
        if not isinstance(entries_raw, list):
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "decay_entries",
                "error": "entries must be a list of grounding entry mappings",
                "repo_root": str(repo_root),
            }
        try:
            entries = [
                CachedGroundingEntry.from_mapping(item)
                if isinstance(item, Mapping)
                else CachedGroundingEntry.from_mapping({})
                for item in entries_raw
            ]
            if any(not isinstance(item, Mapping) for item in entries_raw):
                raise TypeError("each entry must be a mapping")

            signals_raw = payload.get("signals_by_id")
            signals_by_id: dict[str, FreshnessSignals] = {}
            if isinstance(signals_raw, Mapping):
                for entry_id, sig_val in signals_raw.items():
                    if not isinstance(sig_val, Mapping):
                        raise TypeError(f"signals_by_id[{entry_id!r}] must be a mapping")
                    signals_by_id[str(entry_id)] = FreshnessSignals.from_mapping(sig_val)
            now_ts = _parse_now_ts(payload)
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "decay_entries",
                "error": f"Invalid decay_entries payload: {exc}",
                "repo_root": str(repo_root),
            }

        result = decay_entries(
            entries,
            signals_by_id=signals_by_id,
            policy=policy,
            now_ts=now_ts,
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "decay_entries",
            **result.to_dict(),
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown world_fabric_freshness action: {action!r}",
        "repo_root": str(repo_root),
    }
