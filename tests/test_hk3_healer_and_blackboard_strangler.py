"""Behavioral tests for HK-3 (#9294) Strangler-Fig extractions:
- ``fractalpus/strangler_cells/smartscripts_healer_helpers.py``
- ``fractalpus/strangler_cells/blackboard_g1_helpers.py``
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import blackboard_g1
from fractalpus.smartscripts import healer
from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.strangler_cells import blackboard_g1_helpers as bb_helpers
from fractalpus.strangler_cells import smartscripts_healer_helpers as h_helpers


class TestNoCircularImports:
    @pytest.mark.parametrize(
        "module_name",
        [
            "fractalpus.strangler_cells.smartscripts_healer_helpers",
            "fractalpus.strangler_cells.blackboard_g1_helpers",
            "fractalpus.smartscripts.healer",
            "fractalpus.blackboard_g1",
        ],
    )
    def test_fresh_import(self, module_name: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"Failed importing {module_name}: {proc.stderr}"


class TestHealerStranglerHelpers:
    def test_reexport_identity(self) -> None:
        assert healer.sync_health_record_fields is h_helpers.sync_health_record_fields
        assert healer.bounded_redacted_tail is h_helpers.bounded_redacted_tail
        assert healer._health_lock is h_helpers._health_lock
        assert healer._health_snapshot is h_helpers._health_snapshot
        assert healer._save_health_atomic is h_helpers._save_health_atomic
        assert healer._load_health is h_helpers._load_health
        assert healer._write_json_atomic is h_helpers._write_json_atomic
        assert healer._repair_cli_argv_drift is h_helpers._repair_cli_argv_drift
        assert healer._apply_flag_hints_to_params is h_helpers._apply_flag_hints_to_params
        assert healer._dedupe_cli_argv is h_helpers._dedupe_cli_argv
        assert healer._parse_inputs is h_helpers._parse_inputs
        assert healer._parse_flag_hints is h_helpers._parse_flag_hints

    @pytest.mark.parametrize(
        ("state", "expected_status", "expected_degraded", "expected_q", "expected_r"),
        [
            ("healthy", "active", False, False, False),
            ("cooling", "active", False, False, False),
            ("degraded", "degraded", True, False, False),
            ("quarantined", "quarantined", True, True, False),
            ("retired", "retired", True, False, True),
        ],
    )
    def test_sync_health_record_fields(
        self,
        state: str,
        expected_status: str,
        expected_degraded: bool,
        expected_q: bool,
        expected_r: bool,
    ) -> None:
        rec = h_helpers.sync_health_record_fields({}, state, skill_id="demo-skill")
        assert rec["skill_id"] == "demo-skill"
        assert rec["health_state"] == state
        assert rec["health"] == state
        assert rec["status"] == expected_status
        assert rec["skill_status"] == expected_status
        assert rec["degraded"] is expected_degraded
        assert rec["quarantined"] is expected_q
        assert rec["retired"] is expected_r

    def test_bounded_redacted_tail_truncates_and_preserves_end(self) -> None:
        text = "A" * 50 + "TAIL_MARKER"
        result = h_helpers.bounded_redacted_tail(text, limit=20)
        assert result.startswith("...[truncated ")
        assert result.endswith("TAIL_MARKER")
        assert h_helpers.bounded_redacted_tail("", limit=20) == ""

    def test_health_atomic_save_load_and_snapshot_veto(self, tmp_path: Path) -> None:
        skill_dir = tmp_path / "skill-a"
        with h_helpers._health_lock(skill_dir):
            h_helpers._save_health_atomic(
                skill_dir,
                {"skill_id": "skill-a", "health_state": "degraded", "versions": {}},
            )
            loaded = h_helpers._load_health(skill_dir, "skill-a")
            assert loaded["health_state"] == "degraded"
            state, _, _ = h_helpers._health_snapshot(skill_dir)
            assert state == "degraded"

            h_helpers._write_json_atomic(
                skill_dir / "active.json",
                {"active_version": 2, "quarantined": True},
            )
            veto_state, _, _ = h_helpers._health_snapshot(skill_dir, version=2)
            assert veto_state == "quarantined"

    def test_repair_cli_argv_drift_bus_retire_and_send(self) -> None:
        cid = "11111111-2222-3333-4444-555555555555"
        retire_argv, retire_applied = h_helpers._repair_cli_argv_drift(
            ["fractalpus", "bus", "retire", cid]
        )
        assert retire_argv == ["fractalpus", "bus", "retire", "--conversation-id", cid]
        assert len(retire_applied) == 1

        send_argv, send_applied = h_helpers._repair_cli_argv_drift(
            ["fractalpus", "bus", "send", "--cid", cid, "--body", "hi"]
        )
        assert send_argv == [
            "fractalpus",
            "bus",
            "send",
            "--to",
            cid,
            "--body",
            "hi",
            "--kind",
            "STATUS",
        ]
        assert len(send_applied) == 2

    def test_apply_flag_hints_shell_and_non_shell(self) -> None:
        params, applied, diff = h_helpers._apply_flag_hints_to_params(
            {"argv": ["git", "status", "--old"]},
            {"--old": "--short"},
            "unknown option --old",
        )
        assert params["argv"] == ["git", "status", "--short"]
        assert applied and "params.argv" in diff

        ns_params, ns_applied, ns_diff = h_helpers._apply_flag_hints_to_params(
            {"cmd": "run --old", "args": ["--old", "x"]},
            {"--old": "--new"},
            "--old",
        )
        assert ns_params["cmd"] == "run --new"
        assert ns_params["args"] == ["--new", "x"]
        assert len(ns_applied) == 2
        assert "params.cmd" in ns_diff and "params.args" in ns_diff

    def test_cli_parsing_and_dedupe(self) -> None:
        assert h_helpers._parse_inputs(["a=true", "b=42", "c=3.5", "d=hello"]) == {
            "a": True,
            "b": 42,
            "c": 3.5,
            "d": "hello",
        }
        assert h_helpers._parse_flag_hints(["--old=--new"]) == {"--old": "--new"}
        deduped = h_helpers._dedupe_cli_argv(
            [
                "my-skill",
                "--store-dir",
                "custom/store",
                "--store-dir",
                ".ops/smartscripts",
                "--input",
                "k=1",
                "--jev",
                "--no-jev",
                "--json",
                "--json",
            ]
        )
        assert deduped == [
            "my-skill",
            "--store-dir",
            "custom/store",
            "--input",
            "k=1",
            "--no-jev",
            "--json",
        ]

    def test_propose_deterministic_repair_through_healer(self) -> None:
        step = SmartScriptStep(
            step_index=0,
            modality="cli",
            step_kind="shell",
            action="run_cmd",
            params={"argv": ["fractalpus", "bus", "retire", "{{lane_id}}"]},
            timeout_s=10.0,
            retry_max=0,
        )
        ctx = healer.StepFailureContext(
            skill_id="demo",
            version=1,
            failed_step_index=0,
            failed_step=step,
            resolved_params={},
            inputs={},
            prior_step_outputs=[],
            exit_code=124,
            stderr="timed out",
        )
        proposal = healer.propose_deterministic_repair(ctx)
        assert proposal is not None
        assert "--conversation-id" in proposal.patched_step.params["argv"]
        assert proposal.patched_step.timeout_s > 10.0
        assert proposal.patched_step.retry_max >= 1


class TestBlackboardG1StranglerHelpers:
    def test_reexport_identity(self) -> None:
        assert blackboard_g1.LWWRegister is bb_helpers.LWWRegister
        assert blackboard_g1.ORSet is bb_helpers.ORSet
        assert blackboard_g1.PNCounter is bb_helpers.PNCounter
        assert blackboard_g1.DeltaCRDTState is bb_helpers.DeltaCRDTState
        assert blackboard_g1._require_non_empty_str is bb_helpers._require_non_empty_str
        assert blackboard_g1._require_finite_float is bb_helpers._require_finite_float
        assert blackboard_g1._require_budget is bb_helpers._require_budget
        assert blackboard_g1._epoch_to_utc_iso is bb_helpers._epoch_to_utc_iso
        assert blackboard_g1._tokenize is bb_helpers._tokenize
        assert blackboard_g1._jaccard_distance is bb_helpers._jaccard_distance

    def test_validation_and_token_helpers(self) -> None:
        assert bb_helpers._require_non_empty_str("ok", "f") == "ok"
        with pytest.raises(ValueError):
            bb_helpers._require_non_empty_str("   ", "f")
        with pytest.raises(ValueError):
            bb_helpers._require_finite_float(float("nan"), "f")
        with pytest.raises(ValueError):
            bb_helpers._require_budget(800)
        assert bb_helpers._epoch_to_utc_iso(0.0) == "1970-01-01T00:00:00Z"
        toks_a = bb_helpers._tokenize("Alpha beta!")
        toks_b = bb_helpers._tokenize("beta gamma")
        assert 0.0 < bb_helpers._jaccard_distance(toks_a, toks_b) < 1.0

    def test_lww_register_merge_and_roundtrip(self) -> None:
        a = bb_helpers.LWWRegister()
        b = bb_helpers.LWWRegister()
        assert a.set("v1", 10.0, "n1") is True
        assert a.set("stale", 5.0, "n2") is False
        b.set("v2", 10.0, "n2")
        a.merge(b.delta())
        assert a.value == "v2"
        restored = bb_helpers.LWWRegister.from_dict(a.to_dict())
        assert restored.value == "v2"
        assert restored.node_id == "n2"

    def test_orset_add_wins_and_tombstones(self) -> None:
        a = bb_helpers.ORSet()
        b = bb_helpers.ORSet()
        a.add("x", "n1")
        b.merge(a.delta())
        a.remove("x")
        b.add("x", "n2")
        a.merge(b.delta())
        assert a.elements() == {"x"}
        restored = bb_helpers.ORSet.from_dict(a.to_dict())
        assert restored.elements() == {"x"}

    def test_pncounter_and_delta_crdt_state_persistence(self, tmp_path: Path) -> None:
        state_path = tmp_path / "crdt.json"

        def _mutate(st: bb_helpers.DeltaCRDTState) -> None:
            reg = st.registers.setdefault("status", bb_helpers.LWWRegister())
            reg.set("active", 100.0, "node-a")
            orset = st.sets.setdefault("tags", bb_helpers.ORSet())
            orset.add("alpha", "node-a")
            ctr = st.counters.setdefault("votes", bb_helpers.PNCounter())
            ctr.increment("node-a", 5)
            ctr.decrement("node-b", 2)

        bb_helpers.DeltaCRDTState.transact(state_path, _mutate)
        loaded = blackboard_g1.DeltaCRDTState.load(state_path)
        assert loaded.registers["status"].value == "active"
        assert loaded.sets["tags"].elements() == {"alpha"}
        assert loaded.counters["votes"].value == 3
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        assert raw["version"] == 1

    def test_blackboard_and_graveyard_via_parent_module(self, tmp_path: Path) -> None:
        board = blackboard_g1.StigmergicBlackboard(path=tmp_path / "bb.json")
        entry = blackboard_g1.BlackboardEntry(
            artifact_id="art-1",
            kind="hypothesis",
            author_id="agent-1",
            summary="Check CRDT convergence",
            salience=0.9,
            created_at=1000.0,
            ttl_seconds=600.0,
            scope_tags=("crdt",),
        )
        board.publish(entry)
        ranked = board.query_ranked(now=1100.0, k=5, scope_tags=("crdt",))
        assert [e.artifact_id for e in ranked] == ["art-1"]

        gy = blackboard_g1.CausalGraveyard(path=tmp_path / "gy.json")
        scar = blackboard_g1.CausalScar(
            scar_id="s-1",
            signature="sig:timeout",
            summary="Avoid blocking lock",
            valid_at=1000.0,
        )
        gy.record_scar(scar)
        assert len(gy.query_active(at_time=1050.0)) == 1
