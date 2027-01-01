"""Tests for GG-2 (#9102) DLQ Handoff Replay Under 429/Retry-After Backpressure Crucible."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from fractalpus.scale_ops import dlq_backpressure_replay_crucible as crucible_mod
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    CooldownWave,
    DlqBackpressureCrucibleReceipt,
    default_cooldown_waves,
    run_dlq_backpressure_replay_crucible,
)
from fractalpus.scale_ops.global_backpressure_broker import (
    GlobalBackpressureBroker,
)
from fractalpus.scale_ops.global_backpressure_broker import (
    run_dlq_backpressure_replay_crucible as broker_run_crucible,
)


def test_default_250_envelopes_three_waves_exact_once() -> None:
    receipt = run_dlq_backpressure_replay_crucible()

    assert isinstance(receipt, DlqBackpressureCrucibleReceipt)
    assert receipt.passed is True
    assert receipt.failures == ()
    assert receipt.envelope_count == 250
    assert receipt.delivered == 250
    assert receipt.dropped == 0
    assert receipt.duplicates == 0
    assert receipt.wasted_cooldown_retries == 0
    assert receipt.cooldown_waves_triggered == 3
    assert receipt.yielded_cooldown_ticks > 0
    assert receipt.recovery_cycles >= 3
    assert receipt.total_virtual_elapsed_s >= 16.0
    assert receipt.integrity_ok is True


def test_adversarial_duplicate_injection_suppressed() -> None:
    receipt = run_dlq_backpressure_replay_crucible(
        envelope_count=100,
        duplicate_injection_count=40,
        cooldown_waves=(
            CooldownWave(trigger_after_delivered=15, retry_after_s=3.0),
            CooldownWave(trigger_after_delivered=55, retry_after_s=4.0),
            CooldownWave(trigger_after_delivered=85, retry_after_s=2.0),
        ),
    )

    assert receipt.passed is True
    assert receipt.delivered == 100
    assert receipt.dropped == 0
    assert receipt.duplicates == 0
    assert receipt.duplicates_suppressed == 40
    assert receipt.wasted_cooldown_retries == 0
    assert receipt.cooldown_waves_triggered == 3


def test_receipt_json_safe_and_zero_eta_or_invented_caps() -> None:
    receipt = run_dlq_backpressure_replay_crucible(envelope_count=250)
    payload = receipt.to_dict()
    serialized = json.dumps(payload)

    assert json.loads(serialized) == payload
    lowered_keys = [k.lower() for k in payload]
    assert all("eta" not in k for k in lowered_keys)
    assert "eta" not in serialized.lower()

    source = inspect.getsource(crucible_mod)
    assert "HARD_CAP" not in source
    assert "MAX_WORKERS" not in source
    assert "MAX_TABS" not in source
    assert "from datetime import UTC" not in source


def test_default_cooldown_waves_returns_three_waves() -> None:
    waves = default_cooldown_waves(250)
    assert len(waves) == 3
    assert waves[0].trigger_after_delivered < waves[1].trigger_after_delivered < waves[2].trigger_after_delivered


def test_broker_integration_helper_and_method(tmp_path: Path) -> None:
    module_receipt = broker_run_crucible(
        envelope_count=30,
        duplicate_injection_count=5,
        state_dir=tmp_path / "mod_state",
    )
    assert module_receipt.passed is True
    assert module_receipt.delivered == 30
    assert module_receipt.duplicates == 0
    assert module_receipt.wasted_cooldown_retries == 0

    broker = GlobalBackpressureBroker(state_path=tmp_path / "broker.json")
    method_receipt = broker.run_dlq_backpressure_replay_crucible(
        envelope_count=20,
        duplicate_injection_count=4,
        state_dir=tmp_path / "method_state",
    )
    assert method_receipt.passed is True
    assert method_receipt.delivered == 20
    assert method_receipt.dropped == 0
    assert method_receipt.duplicates == 0
    assert method_receipt.duplicates_suppressed == 4
