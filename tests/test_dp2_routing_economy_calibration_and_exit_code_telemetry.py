"""End-to-end tests for DP2 routing economy calibration and exit-code telemetry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus.retire import _run_post_retire_hooks, fast_retire_conversation
from fractalpus.bus_cells.role_routing_cell import (
    get_last_dispatch_policy,
    reset_dispatch_policy_state,
    route_model_for_role,
)
from fractalpus.graveyard_cells.promotion import promote_candidates
from fractalpus.immune.friction_harvester import harvest_verified_friction
from fractalpus.routing.bandit_cells.economy_core import (
    DEFAULT_MIN_CALIBRATION_SAMPLES,
    RoutingEconomy,
)
from fractalpus.routing_economy import record_routing_economy_outcome
from hooks.post_tool_use_dispatcher import dispatch_post_tool_use
from scripts.config_loader import (
    MODEL_SLUG_GEMINI_4_NEON_HIGH,
    MODEL_SLUG_GEMINI_HELIUM_LOW,
    MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    load_config,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _write_shift_card(
    ops_dir: Path,
    cid: str,
    *,
    model: str,
    role: str,
    level: str,
    owned_globs: list[str],
    slot: str,
) -> Path:
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card = {
        "conversation_id": cid,
        "model": model,
        "role": role,
        "level": level,
        "owned_globs": owned_globs,
        "slot": slot,
        "wave_id": f"wave-{slot}",
        "status": "active",
    }
    card_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    return card_path


def _make_run_command_payload(
    tmp_path: Path,
    *,
    command: str,
    tool_response: Any,
    conversation_id: str = "cid-telemetry-test",
) -> dict[str, Any]:
    return {
        "hookEventName": "PostToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": command},
        "tool_response": tool_response,
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
        "conversation_id": conversation_id,
    }


# ---------------------------------------------------------------------------
# 1. Uncalibrated vs Calibrated RoutingEconomy in route_model_for_role
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gear", ["eco", "cruise"])
def test_uncalibrated_routing_economy_does_not_override_auto_transmission(
    tmp_path: Path,
    gear: str,
) -> None:
    reset_dispatch_policy_state()
    state_path = tmp_path / "routing_economy_state.json"

    selected = route_model_for_role(
        "L2",
        "builder",
        cwd=Path("."),
        routing_state_path=state_path,
        requested_gear=gear,
        use_jev=False,
        emit_ledger=False,
    )
    policy = get_last_dispatch_policy()
    econ_tel = policy.get("routing_economy")
    auto_tx = policy.get("auto_transmission")

    assert isinstance(econ_tel, dict)
    assert econ_tel["invoked"] is True
    assert econ_tel["applied"] is False
    assert econ_tel["calibrated"] is False
    assert econ_tel["total_observations"] == 0
    assert econ_tel["min_calibration_samples"] == DEFAULT_MIN_CALIBRATION_SAMPLES
    assert econ_tel["fallback_reason"] == "uncalibrated_cold_start"

    assert isinstance(auto_tx, dict)
    assert auto_tx.get("selected_model")
    assert selected == auto_tx["selected_model"]


def test_partially_calibrated_routing_economy_stays_cold_start(tmp_path: Path) -> None:
    reset_dispatch_policy_state()
    state_path = tmp_path / "routing_economy_state.json"
    min_samples = DEFAULT_MIN_CALIBRATION_SAMPLES
    assert min_samples >= 2

    for _ in range(min_samples - 1):
        rec = record_routing_economy_outcome(
            model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
            tier="l2",
            quality=0.95,
            actual_usd=0.01,
            context={"role": "builder", "task_family": "routing"},
            state_path=state_path,
        )
        assert rec["recorded"] is True

    selected = route_model_for_role(
        "L2",
        "builder",
        cwd=Path("."),
        routing_state_path=state_path,
        requested_gear="cruise",
        use_jev=False,
        emit_ledger=False,
    )
    policy = get_last_dispatch_policy()
    econ_tel = policy["routing_economy"]
    assert econ_tel["applied"] is False
    assert econ_tel["calibrated"] is False
    assert econ_tel["total_observations"] == min_samples - 1
    assert econ_tel["fallback_reason"] == "uncalibrated_cold_start"
    assert selected == policy["auto_transmission"]["selected_model"]


def test_calibrated_routing_economy_applies_in_route_model_for_role(tmp_path: Path) -> None:
    reset_dispatch_policy_state()
    state_path = tmp_path / "routing_economy_state.json"
    cfg = load_config(Path("."))
    econ = RoutingEconomy(state_path=state_path, config=cfg)
    min_samples = econ.min_calibration_samples()

    for _ in range(min_samples):
        rec = record_routing_economy_outcome(
            model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
            tier="l2",
            quality=0.95,
            actual_usd=0.01,
            context={"role": "builder", "task_family": "routing"},
            state_path=state_path,
        )
        assert rec["recorded"] is True

    reloaded = RoutingEconomy(state_path=state_path, config=cfg)
    assert reloaded.is_calibrated() is True
    assert reloaded.total_observations() >= min_samples

    selected = route_model_for_role(
        "L2",
        "builder",
        cwd=Path("."),
        routing_state_path=state_path,
        requested_gear="cruise",
        use_jev=False,
        emit_ledger=False,
    )
    policy = get_last_dispatch_policy()
    econ_tel = policy["routing_economy"]
    assert econ_tel["invoked"] is True
    assert econ_tel["applied"] is True
    assert econ_tel["calibrated"] is True
    assert econ_tel["total_observations"] >= min_samples
    assert econ_tel["fallback_reason"] is None
    assert econ_tel["selected_model"] == selected


# ---------------------------------------------------------------------------
# 2. Real model, role, and task_family in routing_outcome Closeouts
# ---------------------------------------------------------------------------


def test_fast_retire_emits_real_model_role_task_family_and_updates_economy(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cid = "dp2-retire-fast-001"
    _write_shift_card(
        ops_dir,
        cid,
        model=MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
        role="implementer",
        level="L2",
        owned_globs=["fractalpus/routing/bandit_cells/economy_core.py"],
        slot="dp2-econ-slot",
    )

    result = fast_retire_conversation(
        cid,
        archive=True,
        shifts_dir=ops_dir / "shifts",
        ops_dir=ops_dir,
        repo_root=tmp_path,
        actual_usd=0.02,
        call_cs_fn=lambda method, body: {"ok": True, "method": method},
    )
    assert isinstance(result, dict)

    ledger_rows = _read_jsonl(ops_dir / "routing_ledger.jsonl")
    outcome_rows = [r for r in ledger_rows if r.get("kind") == "routing_outcome" or r.get("source") == "retire"]
    assert outcome_rows, f"Expected routing_outcome row in routing_ledger.jsonl, got: {ledger_rows}"

    latest = outcome_rows[-1]
    assert latest.get("model") == MODEL_SLUG_GEMINI_HELIUM_MEDIUM
    assert latest.get("role") == "implementer"
    assert latest.get("role") != "unknown"
    task_family = str(latest.get("task_family") or "").strip()
    assert task_family
    assert task_family != "*"
    assert task_family.lower() != "general"

    state_path = ops_dir / "routing_economy_state.json"
    assert state_path.is_file()
    econ = RoutingEconomy(state_path=state_path)
    assert econ.total_observations() > 0


def test_run_post_retire_hooks_emits_real_model_role_task_family_and_updates_economy(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cid = "dp2-retire-hooks-002"
    _write_shift_card(
        ops_dir,
        cid,
        model=MODEL_SLUG_GEMINI_4_NEON_HIGH,
        role="coordinator",
        level="L1",
        owned_globs=["hooks/dogfood_telemetry_hook.py"],
        slot="dp2-telemetry-slot",
    )

    result = _run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wave-dp2-telemetry",
        retired_cids=[cid],
        slot="dp2-telemetry-slot",
        dry_run=False,
        context={"passed": True, "actual_usd": 0.03},
    )
    assert isinstance(result, dict)

    ledger_rows = _read_jsonl(ops_dir / "routing_ledger.jsonl")
    outcome_rows = [r for r in ledger_rows if r.get("conversation_id") == cid]
    assert outcome_rows, f"Expected routing_outcome row for {cid}, got: {ledger_rows}"

    latest = outcome_rows[-1]
    assert latest.get("model") == MODEL_SLUG_GEMINI_4_NEON_HIGH
    assert latest.get("role") == "coordinator"
    assert latest.get("role") != "unknown"
    task_family = str(latest.get("task_family") or "").strip()
    assert task_family
    assert task_family != "*"
    assert task_family.lower() != "general"

    econ_summary = result["closed_loop_outcomes"]["routing_economy"]
    assert econ_summary["recorded"] is True
    assert econ_summary["n"] > 0

    state_path = ops_dir / "routing_economy_state.json"
    assert state_path.is_file()
    econ = RoutingEconomy(state_path=state_path)
    assert econ.arm_observations(econ_summary["arm_id"]) > 0


# ---------------------------------------------------------------------------
# 3. Non-Zero exit_code Propagation to WAL and friction_candidates.jsonl
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "tool_response", "expected_exit_code"),
    [
        ("structured", {"exit_code": 2}, 2),
        ("nested", {"result": {"returncode": 1}}, 1),
        (
            "antigravity_text",
            "Command exited with code 2\nTraceback (most recent call last):\nValueError: boom",
            2,
        ),
    ],
)
def test_nonzero_exit_code_propagates_to_wal_and_friction_candidates(
    tmp_path: Path,
    label: str,
    tool_response: Any,
    expected_exit_code: int,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    command = f"pytest -q tests/test_sample_{label}.py"
    payload = _make_run_command_payload(
        tmp_path,
        command=command,
        tool_response=tool_response,
        conversation_id=f"cid-{label}",
    )

    dispatch_post_tool_use(payload)

    wal_rows = _read_jsonl(ops_dir / "trajectory_wal.jsonl")
    assert wal_rows, "Expected trajectory_wal.jsonl to record the command"
    assert wal_rows[-1]["exit_code"] == expected_exit_code
    assert type(wal_rows[-1]["exit_code"]) is int

    cand_rows = _read_jsonl(ops_dir / "runtime" / "friction_candidates.jsonl")
    assert cand_rows, "Expected runtime/friction_candidates.jsonl to record the non-zero failure"
    assert cand_rows[-1]["exit_code"] == expected_exit_code
    assert type(cand_rows[-1]["exit_code"]) is int


# ---------------------------------------------------------------------------
# 4. Harvesting & Promotion of Repeated Non-Zero Failures
# ---------------------------------------------------------------------------


def test_repeated_nonzero_failures_harvest_promote_and_publish_repel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_STIGMERGY_DIR", str(ops_dir / "stigmergy"))

    command = "pytest -q tests/test_failing_target.py"
    for attempt in range(3):
        payload = _make_run_command_payload(
            tmp_path,
            command=command,
            tool_response="Command exited with code 2\nAssertionError: broken invariant",
            conversation_id=f"cid-repeat-{attempt}",
        )
        dispatch_post_tool_use(payload)

    cand_rows = _read_jsonl(ops_dir / "runtime" / "friction_candidates.jsonl")
    assert len(cand_rows) >= 3
    assert all(r.get("exit_code") == 2 for r in cand_rows)

    harvested = harvest_verified_friction(tmp_path, ops_dir=ops_dir)
    assert len(harvested.active_frictions) > 0
    nonzero_frictions = [
        f for f in harvested.active_frictions if f.raw_context.get("exit_code") == 2
    ]
    assert nonzero_frictions, f"Expected harvested friction with exit_code=2, got: {harvested.active_frictions}"
    sample = nonzero_frictions[0]
    assert sample.title.strip()
    assert sample.symptom.strip()

    promoted = promote_candidates(
        tmp_path,
        min_recurrence=2,
        candidates_path=ops_dir / "runtime" / "friction_candidates.jsonl",
        graveyard_path=ops_dir / "graveyard.jsonl",
        index_path=ops_dir / "graveyard_scars_index.json",
    )
    assert promoted["promoted_count"] > 0
    assert len(promoted["promoted_ids"]) > 0
    assert promoted["active_count"] > 0

    # Confirm the imported worker constant is valid and non-empty (zero banned literals).
    assert MODEL_SLUG_GEMINI_HELIUM_LOW
