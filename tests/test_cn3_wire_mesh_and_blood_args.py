"""CN-3 (#8345): Verify wire_mesh timeout/degraded_reason cure and Blood discarded-arg hardening."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.bus_cells import role_routing_cell
from fractalpus.native_cutover.dispatcher import emit_native_dispatch_ledger

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_role_routing_wire_mesh_handles_cold_spawn_under_1_percent_degraded(tmp_path: Path) -> None:
    """100 invocations with 2.1s-3.5s cold-spawn latency must not degrade under the cured timeout."""
    seen_timeouts: list[float] = []

    class _FakeDispatcher:
        def __init__(self, repo_root: Path, timeout_s: float = 5.0) -> None:
            seen_timeouts.append(timeout_s)
            self.timeout_s = timeout_s

        def dispatch(self, domain: str, argv: list[str], *, fallback_fn, parse_json: bool = True):
            # Simulate cold-spawn Windows tail latency (2.1s - 3.5s) observed in live ledger.
            simulated_elapsed_s = 2.1 + (len(seen_timeouts) % 15) * 0.1
            if simulated_elapsed_s > self.timeout_s:
                return SimpleNamespace(
                    used_native=False,
                    value=fallback_fn(),
                    reason="native_timeout",
                    stderr="",
                    binary_sha256="abc123",
                )
            return SimpleNamespace(
                used_native=True,
                value={
                    "topology": "TwoTierLean",
                    "selected_model": "gemini-helium-low",
                    "tier": "L3",
                    "gear": "cruise",
                },
                reason="ok",
                stderr="",
                binary_sha256="abc123",
            )

    degraded = 0
    total = 100
    with patch.object(role_routing_cell, "_NativeHotPathDispatcher", _FakeDispatcher):
        for _ in range(total):
            res = role_routing_cell._dispatch_wire_mesh_route(
                norm_lvl="l3",
                gear="cruise",
                model="gemini-helium-low",
                owned_globs=["fractalpus/x.py"],
                risk_high=False,
                shared_contracts=False,
                allow_l0=False,
                cfg={},
                cwd=tmp_path,
                validate_fn=lambda m, allow_l0=False, cwd=None: m,
                emit_ledger=True,
            )
            if res.get("engine") != "native":
                degraded += 1

    assert len(seen_timeouts) == total
    assert min(seen_timeouts) >= 5.0
    assert (degraded / total) < 0.01, f"Expected <1% degraded, got {degraded}/{total}"


def test_emit_native_dispatch_ledger_always_emits_structured_degraded_reason(tmp_path: Path) -> None:
    """Every degraded ledger event must carry a non-empty structured degraded_reason."""
    ledger_path = tmp_path / "capability_ledger.jsonl"

    emit_native_dispatch_ledger(
        ledger_path,
        domain="wire-mesh",
        phase="runtime",
        used_native=False,
        elapsed_ms=2950.0,
        binary_sha256="deadbeef",
        fallback_reason="native_timeout",
    )
    emit_native_dispatch_ledger(
        ledger_path,
        domain="wire-mesh",
        phase="runtime",
        used_native=False,
        elapsed_ms=10.0,
        binary_sha256="deadbeef",
        fallback_reason="",
    )

    events = [json.loads(ln) for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    degraded_events = [e for e in events if e.get("stage") == "degraded"]
    assert len(degraded_events) == 2

    first_det = degraded_events[0]["detail"]
    assert first_det["degraded_reason"] == "native_timeout"
    assert first_det["fallback_reason"] == "native_timeout"

    second_det = degraded_events[1]["detail"]
    assert isinstance(second_det["degraded_reason"], str) and second_det["degraded_reason"].strip()
    assert second_det["degraded_reason"] == second_det["fallback_reason"]


def test_blood_discarded_arg_sites_hardened_and_safety_discards_preserved() -> None:
    """Verify the three target Blood files removed/wired discarded args while keeping safety discards."""
    ledger_src = (REPO_ROOT / "fractalpus-native/autopilot/ledger_engine.blood").read_text(encoding="utf-8")
    assert "let _ = reason" not in ledger_src
    assert "rollback_reason" in ledger_src
    assert "UPDATE budget_reservations SET state = 'ROLLED_BACK', rollback_reason = ?1 WHERE reservation_id = ?2" in ledger_src

    hygiene_src = (REPO_ROOT / "fractalpus-native/autopilot/worktree_hygiene.blood").read_text(encoding="utf-8")
    assert "let _ = git_dir" not in hygiene_src
    assert "let _ = repo_path" not in hygiene_src
    assert "let _ = now_sec" not in hygiene_src
    assert "last_activity_ts" in hygiene_src
    assert "now_sec - last_ts" in hygiene_src

    watchdog_src = (REPO_ROOT / "fractalpus-native/autopilot/hook_watchdog.blood").read_text(encoding="utf-8")
    assert "let _ = staged_valid" not in watchdog_src
    assert "validate_backup_tree(staging_dir" in watchdog_src
    assert "validate_required_install_contents(staging_dir)" in watchdog_src
