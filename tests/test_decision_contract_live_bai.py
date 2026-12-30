"""Real behavioral tests for DecisionContractV1 -> DecisionEffectV1 ledger and ACTIVE BAI racing."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.bus.launch_cells.telemetry import (
    _emit_bus_decision_effect as emit_launch_decision_effect,
)
from fractalpus.bus.retire_cells.decision_effect import (
    _emit_bus_decision_effect as emit_retire_decision_effect,
)
from fractalpus.routing.bandit_cells.thompson_bai import (
    _build_race_snapshot,
    bai_status_snapshot,
    hydrate_bai_from_ledger,
)
from fractalpus.routing.decision_ledger import (
    DECISION_LEDGER_FILENAME,
    SCHEMA_CONTRACT,
    SCHEMA_EFFECT,
    compute_behavioral_delta_score,
    join_decision_ledger,
    record_decision_contract,
    record_decision_effect,
    resolve_decision_ledger_path,
)
from fractalpus.routing.thompson_bandit import ContextualThompsonBandit
from fractalpus.specialization.bai_racing import NormalMixtureBAIRacer


class TestDecisionLedgerScoringAndJoin:
    def test_behavioral_delta_score_ci_latency_cost_and_rework(self) -> None:
        pass_clean = compute_behavioral_delta_score(ci_passed=True)
        fail_clean = compute_behavioral_delta_score(ci_passed=False)
        assert pass_clean == 1.0
        assert fail_clean == -0.75
        assert pass_clean > fail_clean

        slow_pass = compute_behavioral_delta_score(ci_passed=True, latency_ms=120_000.0)
        assert slow_pass < pass_clean
        assert -1.0 <= slow_pass <= 1.0

        costly_pass = compute_behavioral_delta_score(ci_passed=True, token_cost_usd=2.5)
        assert costly_pass < pass_clean
        assert -1.0 <= costly_pass <= 1.0

        rework_pass = compute_behavioral_delta_score(ci_passed=True, rework_reopen=True)
        assert rework_pass < pass_clean
        assert math.isclose(pass_clean - rework_pass, 0.6, abs_tol=1e-6)

        # Clamped to [-1.0, 1.0] even under stacked penalties
        worst = compute_behavioral_delta_score(
            ci_passed=False,
            latency_ms=10_000_000.0,
            token_cost_usd=500.0,
            rework_reopen=True,
        )
        assert worst == -1.0

        # Effective fallback when ci_passed is omitted
        assert compute_behavioral_delta_score(effective=True) == 0.5
        assert compute_behavioral_delta_score(effective=False) == -0.25
        assert compute_behavioral_delta_score() == 0.0

    def test_append_only_contract_effect_roundtrip_and_join(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ledger = resolve_decision_ledger_path(ops_dir)
        assert ledger == ops_dir / DECISION_LEDGER_FILENAME

        c1 = record_decision_contract(
            decision_id="dec-001",
            race_key="code_review",
            arm_id="arm_alpha",
            producer_id="fractalpus.bus.launch",
            identified_consumer="fractalpus.routing.bandit",
            activation_mechanism="bus_launch",
            conversation_id="cid-1",
            ops_dir=ops_dir,
        )
        assert c1["schema_version"] == SCHEMA_CONTRACT
        assert c1["record_type"] == "contract"

        e1 = record_decision_effect(
            decision_id="dec-001",
            ci_passed=True,
            latency_ms=5_000.0,
            token_cost_usd=0.05,
            rework_reopen=False,
            conversation_id="cid-1",
            ops_dir=ops_dir,
        )
        assert e1["schema_version"] == SCHEMA_EFFECT
        assert e1["record_type"] == "effect"
        assert e1["behavioral_delta_score"] == compute_behavioral_delta_score(
            ci_passed=True, latency_ms=5_000.0, token_cost_usd=0.05, rework_reopen=False
        )

        # Ledger is append-only JSONL with 2 lines
        raw_lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(raw_lines) == 2

        summary = join_decision_ledger(ops_dir=ops_dir)
        assert summary["total_lines"] == 2
        assert summary["corrupt_lines"] == 0
        assert summary["contracts_count"] == 1
        assert summary["effects_count"] == 1
        assert summary["joined_count"] == 1
        assert summary["pending_contracts_count"] == 0
        assert summary["orphaned_effects_count"] == 0
        entry = summary["joined"][0]
        assert entry["decision_id"] == "dec-001"
        assert entry["race_key"] == "code_review"
        assert entry["arm_id"] == "arm_alpha"
        assert entry["behavioral_delta_score"] == e1["behavioral_delta_score"]

    def test_resilience_against_corrupt_blank_nondict_invalid_pending_and_orphaned(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        ledger = ops_dir / DECISION_LEDGER_FILENAME

        valid_contract = {
            "schema_version": SCHEMA_CONTRACT,
            "record_type": "contract",
            "decision_id": "dec-ok",
            "race_key": "r1",
            "arm_id": "a1",
        }
        valid_effect = {
            "schema_version": SCHEMA_EFFECT,
            "record_type": "effect",
            "decision_id": "dec-ok",
            "behavioral_delta_score": 0.75,
        }
        pending_contract = {
            "schema_version": SCHEMA_CONTRACT,
            "record_type": "contract",
            "decision_id": "dec-pending",
            "race_key": "r1",
            "arm_id": "a2",
        }
        orphaned_effect = {
            "schema_version": SCHEMA_EFFECT,
            "record_type": "effect",
            "decision_id": "dec-orphan",
            "behavioral_delta_score": -0.5,
        }
        bad_schema = {
            "schema_version": "UnknownSchemaV99",
            "record_type": "mystery",
            "decision_id": "dec-bad-schema",
        }
        mismatched = {
            "schema_version": SCHEMA_CONTRACT,
            "record_type": "effect",
            "decision_id": "dec-mismatch",
        }

        lines = [
            "",
            "   ",
            "{not valid json",
            "[1, 2, 3]",
            '"just a string"',
            json.dumps({"schema_version": SCHEMA_CONTRACT, "record_type": "contract"}),  # missing decision_id
            json.dumps(bad_schema),
            json.dumps(mismatched),
            json.dumps(valid_contract),
            json.dumps(valid_effect),
            json.dumps(pending_contract),
            json.dumps(orphaned_effect),
        ]
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

        summary = join_decision_ledger(ops_dir=ops_dir)
        assert summary["total_lines"] == 10  # 2 blank lines skipped
        assert summary["corrupt_lines"] == 6
        assert summary["contracts_count"] == 2
        assert summary["effects_count"] == 2
        assert summary["joined_count"] == 1
        assert summary["pending_contracts_count"] == 1
        assert summary["orphaned_effects_count"] == 1
        assert summary["joined"][0]["decision_id"] == "dec-ok"
        assert summary["pending_contracts"][0]["decision_id"] == "dec-pending"
        assert summary["orphaned_effects"][0]["decision_id"] == "dec-orphan"

    def test_multiple_effects_same_decision_id_latest_wins_all_counted(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        record_decision_contract(
            decision_id="dec-multi",
            race_key="refactor",
            arm_id="arm_fast",
            ops_dir=ops_dir,
        )
        record_decision_effect(
            decision_id="dec-multi",
            behavioral_delta_score=-0.4,
            ops_dir=ops_dir,
        )
        record_decision_effect(
            decision_id="dec-multi",
            behavioral_delta_score=0.9,
            ops_dir=ops_dir,
        )
        record_decision_effect(
            decision_id="dec-multi",
            behavioral_delta_score=0.25,
            ops_dir=ops_dir,
        )

        summary = join_decision_ledger(ops_dir=ops_dir)
        assert summary["contracts_count"] == 1
        assert summary["effects_count"] == 3
        assert summary["joined_count"] == 1
        assert summary["joined"][0]["behavioral_delta_score"] == 0.25


class TestLiveActiveBAIAndGuards:
    def test_hydrate_bai_active_updates_idempotent_replay_and_mixin(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        samples = [
            ("d1", "arm_a", 0.9),
            ("d2", "arm_a", 0.8),
            ("d3", "arm_b", -0.2),
        ]
        for did, arm, score in samples:
            record_decision_contract(
                decision_id=did,
                race_key="impl_race",
                arm_id=arm,
                ops_dir=ops_dir,
            )
            record_decision_effect(
                decision_id=did,
                behavioral_delta_score=score,
                ops_dir=ops_dir,
            )

        hydrated = hydrate_bai_from_ledger(ops_dir=ops_dir, min_promotion_samples=3)
        assert hydrated["mode"] == "ACTIVE"
        snap = hydrated["race_snapshots"]["impl_race"]
        assert snap["mode"] == "ACTIVE"
        arms_by_id = {a["arm_id"]: a for a in snap["arms"]}
        assert arms_by_id["arm_a"]["n"] == 2
        assert math.isclose(arms_by_id["arm_a"]["mean"], 0.85, abs_tol=1e-6)
        assert arms_by_id["arm_a"]["width"] is not None
        assert arms_by_id["arm_a"]["width"] > 0.0
        assert arms_by_id["arm_b"]["n"] == 1
        assert math.isclose(arms_by_id["arm_b"]["mean"], -0.2, abs_tol=1e-6)

        # Idempotent replay via ThompsonBAIMixin on ContextualThompsonBandit
        bandit = ContextualThompsonBandit(ops_dir=ops_dir)
        first = bandit.hydrate_bai_from_ledger()
        second = bandit.hydrate_bai_from_ledger()
        assert first["mode"] == "ACTIVE"
        assert second["mode"] == "ACTIVE"
        racer = bandit.get_bai_racer("impl_race")
        assert racer is not None
        assert racer.arm_stats("arm_a")["n"] == 2
        assert racer.arm_stats("arm_b")["n"] == 1

        status = bandit.bai_status_snapshot()
        assert status["mode"] == "ACTIVE"
        assert status["total_races"] == 1
        assert status["joined_count"] == 3
        encoded = json.dumps(status, allow_nan=False)
        assert json.loads(encoded)["mode"] == "ACTIVE"

    def test_zero_sample_arm_snapshot_is_strict_json_serializable(self) -> None:
        racer = NormalMixtureBAIRacer(["arm_empty", "arm_one"], sigma=1.0)
        racer.record("arm_one", 0.5, observation_id="obs-1")
        snap = _build_race_snapshot("empty_test", racer, {"arm_empty": [], "arm_one": [0.5]})
        arms_by_id = {a["arm_id"]: a for a in snap["arms"]}
        assert arms_by_id["arm_empty"]["n"] == 0
        assert arms_by_id["arm_empty"]["width"] is None
        assert arms_by_id["arm_empty"]["ci_lower"] is None
        assert arms_by_id["arm_empty"]["ci_upper"] is None

        # Must not raise ValueError for NaN/Infinity
        encoded = json.dumps(snap, allow_nan=False)
        assert json.loads(encoded)["mode"] == "ACTIVE"

    def test_sequential_promotion_guard_below_and_above_min_samples(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        # Below min_promotion_samples (only 2 samples for leader, sigma=1.0 so CS does not eliminate yet)
        for idx, (arm, score) in enumerate([("leader", 1.0), ("leader", 0.95), ("laggard", -0.8), ("laggard", -0.75)]):
            did = f"promo-low-{idx}"
            record_decision_contract(decision_id=did, race_key="promo_race", arm_id=arm, ops_dir=ops_dir)
            record_decision_effect(decision_id=did, behavioral_delta_score=score, ops_dir=ops_dir)

        snap_low = bai_status_snapshot(
            ops_dir=ops_dir,
            race_key="promo_race",
            sigma=1.0,
            min_promotion_samples=5,
        )
        race_low = snap_low["races"]["promo_race"]
        assert snap_low["min_promotion_samples"] == 5
        assert race_low["min_promotion_samples"] == 5
        assert race_low["winner"] is None
        assert race_low["promotion_eligible"] is False
        assert race_low["promoted_arm"] is None

        # Append a corrupt line and confirm corrupt_lines_count propagates to snapshot.
        ledger_file = ops_dir / "decision_ledger.jsonl"
        with ledger_file.open("a", encoding="utf-8") as fh:
            fh.write("{corrupt-json-line\n")
        snap_corrupt = bai_status_snapshot(ops_dir=ops_dir, race_key="promo_race", min_promotion_samples=5)
        assert snap_corrupt["corrupt_lines_count"] == 1

        # Add more clean samples so leader exceeds min_promotion_samples with CI lower bound > runner mean
        for idx in range(2, 12):
            did_l = f"promo-hi-l-{idx}"
            did_g = f"promo-hi-g-{idx}"
            record_decision_contract(decision_id=did_l, race_key="promo_race", arm_id="leader", ops_dir=ops_dir)
            record_decision_effect(decision_id=did_l, behavioral_delta_score=0.95, ops_dir=ops_dir)
            record_decision_contract(decision_id=did_g, race_key="promo_race", arm_id="laggard", ops_dir=ops_dir)
            record_decision_effect(decision_id=did_g, behavioral_delta_score=-0.8, ops_dir=ops_dir)

        snap_hi = bai_status_snapshot(
            ops_dir=ops_dir,
            race_key="promo_race",
            sigma=0.2,
            min_promotion_samples=5,
        )
        race_hi = snap_hi["races"]["promo_race"]
        assert race_hi["promotion_eligible"] is True
        assert race_hi["promoted_arm"] == "leader"

    def test_regression_demotion_guard_flags_and_blocks_promotion(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        # Earlier half strongly positive, later half sharply negative
        scores = [0.95, 0.90, 0.92, -0.6, -0.7, -0.65]
        for idx, score in enumerate(scores):
            did = f"reg-{idx}"
            record_decision_contract(decision_id=did, race_key="reg_race", arm_id="drifting_arm", ops_dir=ops_dir)
            record_decision_effect(decision_id=did, behavioral_delta_score=score, ops_dir=ops_dir)

        snap = bai_status_snapshot(
            ops_dir=ops_dir,
            race_key="reg_race",
            min_promotion_samples=3,
            regression_drop_threshold=0.25,
        )
        race = snap["races"]["reg_race"]
        arm = race["arms"][0]
        assert arm["arm_id"] == "drifting_arm"
        assert arm["regression_alert"] is True
        assert "drifting_arm" in race["regression_alerts"]
        assert "drifting_arm" in race["demoted_arms"]
        assert race["promotion_eligible"] is False
        assert race["promoted_arm"] is None


class TestBusWiringAndCLI:
    def test_launch_and_retire_emit_helpers_pair_in_decision_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

        receipt_id = "rcpt-live-bus-001"
        launch_res = emit_launch_decision_effect(
            action="launch_one",
            consumer_id="worker-lane",
            activation_mechanism="bus_launch",
            before="idle",
            after="launched",
            receipt_id=receipt_id,
            effective=True,
            detail={"race_key": "bus_race", "arm_id": "neon_high", "conversation_id": "cid-bus-1"},
        )
        assert launch_res is not None

        retire_res = emit_retire_decision_effect(
            organ_id="fractalpus.bus.retire",
            action="retire",
            consumer_id="worker-lane",
            activation_mechanism="bus_retire",
            before="running",
            after="retired",
            receipt_id=receipt_id,
            effective=True,
            detail={
                "ci_passed": True,
                "latency_ms": 12_000.0,
                "token_cost_usd": 0.12,
                "rework_reopen": False,
                "conversation_id": "cid-bus-1",
            },
        )
        assert retire_res is not None

        summary = join_decision_ledger(ops_dir=ops_dir)
        assert summary["contracts_count"] == 1
        assert summary["effects_count"] == 1
        assert summary["joined_count"] == 1
        joined = summary["joined"][0]
        assert joined["decision_id"] == receipt_id
        assert joined["race_key"] == "bus_race"
        assert joined["arm_id"] == "neon_high"
        assert joined["behavioral_delta_score"] == compute_behavioral_delta_score(
            ci_passed=True,
            latency_ms=12_000.0,
            token_cost_usd=0.12,
            rework_reopen=False,
        )

    def test_cli_routing_bai_status_json_and_text(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        for idx, (arm, score) in enumerate([("arm_cli_a", 0.9), ("arm_cli_a", 0.85), ("arm_cli_b", 0.1)]):
            did = f"cli-{idx}"
            record_decision_contract(decision_id=did, race_key="cli_race", arm_id=arm, ops_dir=ops_dir)
            record_decision_effect(decision_id=did, behavioral_delta_score=score, ops_dir=ops_dir)

        proc_json = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.cli",
                "routing",
                "bai-status",
                "--json",
                "--ops-dir",
                str(ops_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_json.returncode == 0, f"stderr={proc_json.stderr!r} stdout={proc_json.stdout!r}"
        payload = json.loads(proc_json.stdout)
        assert payload["schema_version"] == "bai_status_snapshot_v1"
        assert payload["mode"] == "ACTIVE"
        assert payload["contracts_count"] == 3
        assert payload["effects_count"] == 3
        assert payload["joined_count"] == 3
        assert payload["total_races"] == 1
        assert "cli_race" in payload["races"]

        proc_text = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.cli",
                "routing",
                "bai-status",
                "--ops-dir",
                str(ops_dir),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_text.returncode == 0, f"stderr={proc_text.stderr!r} stdout={proc_text.stdout!r}"
        assert "ACTIVE" in proc_text.stdout
        assert "contracts=3" in proc_text.stdout
        assert "effects=3" in proc_text.stdout
        assert "joined=3" in proc_text.stdout
        assert "cli_race" in proc_text.stdout
        assert "arm_cli_a" in proc_text.stdout
