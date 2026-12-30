"""Organ decision-effect emission, fail-closed kill switch, and origin consent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.native_bridge import NativeBridge


def _emit_visual_decision_effect(
    *,
    organ_id: str = "fractalpus.ghost_hands.visual_engine",
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    effective_crashes = int(crash_count) or (1 if crashed else 0)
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
        "crash_count": effective_crashes,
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
            phase=f"ghost_hands:{action}",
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


def _emit_ghost_hands_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    return _emit_visual_decision_effect(organ_id="fractalpus.ghost_hands.visual_pr_gate", **kwargs)


def _emit_ab_diff_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    return _emit_visual_decision_effect(organ_id="fractalpus.ghost_hands.ab_diff_runner", **kwargs)


def _assert_kill_switch_clear(
    ops_dir: Path | str | None = None,
    kill_switch_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    """Fail-closed check for the ``.ops/ghost_hands_kill_switch`` (or legacy ``.ops/ghost_hands_kill_switch``) file or env var."""
    for env_name in (
        "FRACTALPUS_GHOST_HANDS_KILL_SWITCH",
        "GHOST_HANDS_KILL_SWITCH",
        "FRACTALPUS_GHOST_HANDS_KILL_SWITCH",
        "GHOST_HANDS_KILL_SWITCH",
    ):
        env_val = str(os.environ.get(env_name, "")).strip().lower()
        if env_val in {"1", "true", "yes", "on", "engaged"}:
            raise KillSwitchError(f"{env_name} environment variable is engaged")

    candidates: list[Path] = []
    if kill_switch_path is not None:
        p = Path(kill_switch_path)
        if p.is_dir():
            candidates.append(p / "ghost_hands_kill_switch")
            candidates.append(p / "ghost_hands_kill_switch")
        else:
            candidates.append(p)
    if ops_dir is not None:
        p = Path(ops_dir)
        if p.is_dir():
            candidates.append(p / "ghost_hands_kill_switch")
            candidates.append(p / "ghost_hands_kill_switch")
        elif p.exists():
            candidates.append(p)
    if repo_root is not None:
        candidates.append(Path(repo_root) / ".ops" / "ghost_hands_kill_switch")
        candidates.append(Path(repo_root) / ".ops" / "ghost_hands_kill_switch")
    ops_env = Path(os.environ.get("FRACTALPUS_OPS_DIR", ".ops"))
    candidates.append(ops_env / "ghost_hands_kill_switch")
    candidates.append(ops_env / "ghost_hands_kill_switch")

    seen: set[Path] = set()
    for ks_path in candidates:
        if ks_path in seen:
            continue
        seen.add(ks_path)
        if ks_path.exists():
            try:
                content = ks_path.read_text(encoding="utf-8", errors="ignore").strip().lower()
            except OSError:
                raise KillSwitchError(f"Unable to read kill switch file: {ks_path}")
            if content not in {"0", "false", "off"}:
                raise KillSwitchError(f"Ghost Hands kill switch engaged: {ks_path}")


_DEFAULT_ALLOWED_ORIGINS = frozenset({
    "http://127.0.0.1:8080",
    "http://localhost:8080",
    "https://127.0.0.1:8080",
    "https://localhost:8080",
})


def _verify_zero_stealth_consent(
    origin: str = "http://127.0.0.1:8080",
    *,
    allowed_origins: set[str] | frozenset[str] | None = None,
) -> bool:
    """Verify NativeBridge origin validation / zero-stealth consent."""
    consent_env = os.environ.get("FRACTALPUS_GHOST_HANDS_ZERO_STEALTH_CONSENT", "").strip().lower()
    if consent_env in {"0", "false", "no", "off", "denied"}:
        return False
    allowlist = set(allowed_origins) if allowed_origins is not None else set(_DEFAULT_ALLOWED_ORIGINS)
    bridge = NativeBridge(allowed_origins=allowlist)
    return bool(bridge.validate_origin(origin))
