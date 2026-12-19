"""Unit and E2E tests for Wave 6D.1 L3 & depth telemetry in scripts/rsi_metrics.py."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import rsi_metrics  # noqa: E402


class TestWave6L3Telemetry(unittest.TestCase):
    """Comprehensive tests for 4-tier depth, L3 delegation, verifier separation, and PILOT/MAST telemetry."""

    @staticmethod
    def _write_json(path: Path, payload: object, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding=encoding)
        return path

    def test_full_four_tier_tree_and_markdown_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_runtime"
            ops.mkdir()

            # Root L0 shift (cost unit 8).
            self._write_json(
                ops / "MANIFEST_L0.json",
                {
                    "project_id": "proj-w6",
                    "conversations": [
                        {
                            "slot": "l0_shift1",
                            "conversation_id": "cid-l0",
                            "effective_model_arg": "gemini-4-neon-high",
                            "launch_utc": "2026-12-19T00:00:00Z",
                            "output_dir": str(ops / "shifts" / "l0_shift1"),
                            "pcp_level": "L0",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "shifts" / "l0_shift1" / "pcp_card.json",
                {
                    "schema_version": "1.0",
                    "conversation_id": "cid-l0",
                    "pcp_level": "L0",
                    "pcp_role": "coordinator",
                    "slot": "l0_shift1",
                    "created_utc": "2026-12-19T00:00:00Z",
                },
            )

            # Wave6 L1 coordinator (cost unit 4).
            self._write_json(
                ops / "MANIFEST_WAVE6_L1.json",
                {
                    "project_id": "proj-w6",
                    "conversations": [
                        {
                            "slot": "l1_w6",
                            "conversation_id": "cid-l1",
                            "parent_conversation_id": "cid-l0",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave6" / "l1_w6"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )

            # Three L2 shifts under L1 (each cost unit 2):
            # - cid-l2-a: Mode A parent of L3 child + completed + tier_escalated=True + role_override=False
            # - cid-l2-b: Mode B reporter (l3_subagents_count=2, independent_verifier_used=True) + completed
            # - cid-l2-c: No L3 delegation, completed, unverified (wait: sibling verifier exists? No, verifier is child of l2-a!)
            #   So l2-a has child verifier (verified), l2-b has independent_verifier_used=True (verified),
            #   l2-c has NO child verifier and NO sibling verifier under cid-l1 (unverified).
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_registry.json",
                {
                    "project_id": "proj-w6",
                    "parent_conversation_id": "cid-l1",
                    "conversations": [
                        {
                            "slot": "l2_mode_a",
                            "conversation_id": "cid-l2-a",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:01:00Z",
                            "output_dir": str(ops / "wave6" / "l1_w6" / "l2_mode_a"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                            "tier_escalated": True,
                            "role_override_applied": False,
                            "mast_failure_bucket": "coordination_drift",
                        },
                        {
                            "slot": "l2_mode_b",
                            "conversation_id": "cid-l2-b",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:01:00Z",
                            "output_dir": str(ops / "wave6" / "l1_w6" / "l2_mode_b"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                            "tier_escalated": False,
                            "role_override_applied": True,
                            "mast_tags": ["scope_leak", "coordination_drift"],
                        },
                        {
                            "slot": "l2_plain",
                            "conversation_id": "cid-l2-c",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:01:00Z",
                            "output_dir": str(ops / "wave6" / "l1_w6" / "l2_plain"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        },
                    ],
                },
            )

            # L2 DONE files.
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_mode_a" / "DONE.json",
                {
                    "slot": "l2_mode_a",
                    "status": "completed",
                    "conversation_id": "cid-l2-a",
                    "parent_conversation_id": "cid-l1",
                    "completed_utc": "2026-12-19T01:10:00Z",
                    "l3_children_count": 2,
                    "delegation_mode": "mode_a",
                    "compactions": 0,
                    "ci_passed": True,
                },
            )
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_mode_b" / "DONE.json",
                {
                    "slot": "l2_mode_b",
                    "status": "completed",
                    "conversation_id": "cid-l2-b",
                    "parent_conversation_id": "cid-l1",
                    "completed_utc": "2026-12-19T01:08:00Z",
                    "l3_subagents_count": 2,
                    "independent_verifier_used": True,
                    "delegation_mode": "mode_b",
                    "compactions": 0,
                    "ci_passed": True,
                },
            )
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_plain" / "DONE.json",
                {
                    "slot": "l2_plain",
                    "status": "completed",
                    "conversation_id": "cid-l2-c",
                    "parent_conversation_id": "cid-l1",
                    "completed_utc": "2026-12-19T01:09:00Z",
                    "delegation_mode": "direct",
                    "compactions": 0,
                    "ci_passed": True,
                },
            )

            # L3 child 1 under cid-l2-a: verifier role via DONE + pcp_card (cost unit 1).
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_mode_a" / "l3_verifier" / "pcp_card.json",
                {
                    "schema_version": "1.0",
                    "conversation_id": "cid-l3-ver",
                    "parent_conversation_id": "cid-l2-a",
                    "slot": "l3_verifier",
                    "level": "L3",
                    "role": "verifier",
                    "model": "gemini-helium-medium",
                    "created_utc": "2026-12-19T01:02:00Z",
                },
            )
            self._write_json(
                ops / "wave6" / "l1_w6" / "l2_mode_a" / "l3_verifier" / "DONE.json",
                {
                    "slot": "l3_verifier",
                    "status": "completed",
                    "conversation_id": "cid-l3-ver",
                    "parent_conversation_id": "cid-l2-a",
                    "pcp_level": "L3",
                    "pcp_role": "verifier",
                    "completed_utc": "2026-12-19T01:06:00Z",
                    "delegation_mode": "mode_a",
                    "mast_failure_buckets": {"missing_verification": 2},
                },
            )

            # L3 child 2 under cid-l2-a: ONLY present as a flat shifts/<cid>.json card!
            # Must inherit wave="wave6" from parent chain cid-l2-a -> wave6.
            self._write_json(
                ops / "shifts" / "cid-l3-flat.json",
                {
                    "schema_version": "1.0",
                    "conversation_id": "cid-l3-flat",
                    "parent_conversation_id": "cid-l2-a",
                    "slot": "l3_flat_builder",
                    "pcp_level": "L3",
                    "pcp_role": "builder",
                    "effective_model_arg": "gemini-helium-medium",
                    "created_utc": "2026-12-19T01:03:00Z",
                    "delegation_mode": "mode_a",
                },
            )

            report = rsi_metrics.build_report(ops)
            w6 = report["waves"]["wave6"]
            w6_dt = w6["depth_telemetry"]
            ov_dt = report["overall"]["depth_telemetry"]

            # Flat L3 inherited wave6 cleanly.
            self.assertIn("L3", w6["by_level"])
            self.assertEqual(w6["by_level"]["L3"], 2)
            self.assertEqual(w6["conversations_total"], 6)  # 1 L1 + 3 L2 + 2 L3

            # Tree depth & L3 counts.
            self.assertEqual(w6_dt["max_tree_depth"], 3)
            self.assertEqual(w6_dt["cycles_detected"], 0)
            self.assertEqual(w6_dt["l3_conversations_count"], 2)
            self.assertEqual(w6_dt["l2_total_count"], 3)
            self.assertEqual(w6_dt["l2_with_l3_count"], 2)  # l2-a (Mode A + l3_children_count) + l2-b (l3_subagents_count)
            self.assertEqual(w6_dt["completed_l2_count"], 3)
            self.assertAlmostEqual(w6_dt["l3_utilization_pct"], 66.7, places=1)
            self.assertEqual(w6_dt["l3_children_total"], 2)
            self.assertEqual(w6_dt["l3_subagents_total"], 2)

            # Verifier separation:
            # Completed L2/L3 in wave6: l2-a, l2-b, l2-c, l3-ver (4 total).
            # - l2-a: has child verifier (cid-l3-ver) -> separated
            # - l2-b: independent_verifier_used=True -> separated
            # - l2-c: no child verifier, no sibling verifier -> NOT separated
            # - l3-ver: no child verifier, no sibling verifier (only l3-flat is builder) -> NOT separated
            self.assertEqual(w6_dt["completed_l2_l3_count"], 4)
            self.assertEqual(w6_dt["verifier_separated_count"], 2)
            self.assertAlmostEqual(w6_dt["verifier_separation_rate"], 50.0, places=1)

            # Cost units:
            # wave6: L1(4) + 3*L2(6) + 2*L3(2) = 12; completed_done_count=4 -> 3.0
            # overall: root L0(8) + wave6(12) = 20; completed_done_count=4 -> 5.0
            self.assertEqual(w6_dt["total_tier_cost_units"], 12)
            self.assertEqual(w6_dt["cost_per_verified_slice"], 3.0)
            self.assertEqual(ov_dt["total_tier_cost_units"], 20)
            self.assertEqual(ov_dt["cost_per_verified_slice"], 5.0)

            # Delegation modes breakdown (l2-a, l2-b, l2-c, l3-ver, l3-flat).
            self.assertEqual(w6_dt["delegation_mode_recorded_count"], 5)
            self.assertEqual(w6_dt["delegation_modes"], {"direct": 1, "mode_a": 3, "mode_b": 1})

            # PILOT/MAST routing fields.
            self.assertEqual(w6_dt["tier_escalation_recorded_count"], 2)
            self.assertEqual(w6_dt["tier_escalated_count"], 1)
            self.assertAlmostEqual(w6_dt["tier_escalation_rate"], 0.5, places=4)
            self.assertEqual(w6_dt["role_override_recorded_count"], 2)
            self.assertEqual(w6_dt["role_override_count"], 1)
            self.assertAlmostEqual(w6_dt["role_override_rate"], 0.5, places=4)
            self.assertEqual(
                w6_dt["mast_failure_buckets"],
                {"coordination_drift": 2, "missing_verification": 2, "scope_leak": 1},
            )

            # Shifts summary includes depth & L3 fields.
            shifts_by_cid = {s["conversation_id"]: s for s in report["shifts"]}
            self.assertEqual(shifts_by_cid["cid-l0"]["tree_depth"], 0)
            self.assertEqual(shifts_by_cid["cid-l1"]["tree_depth"], 1)
            self.assertEqual(shifts_by_cid["cid-l1"]["parent_conversation_id"], "cid-l0")
            self.assertEqual(shifts_by_cid["cid-l2-a"]["tree_depth"], 2)
            self.assertEqual(shifts_by_cid["cid-l2-a"]["l3_children_count"], 2)
            self.assertEqual(shifts_by_cid["cid-l2-a"]["delegation_mode"], "mode_a")
            self.assertEqual(shifts_by_cid["cid-l2-b"]["l3_subagents_count"], 2)
            self.assertTrue(shifts_by_cid["cid-l2-b"]["independent_verifier_used"])
            self.assertEqual(shifts_by_cid["cid-l2-b"]["delegation_mode"], "mode_b")
            self.assertEqual(shifts_by_cid["cid-l3-ver"]["tree_depth"], 3)
            self.assertEqual(shifts_by_cid["cid-l3-flat"]["tree_depth"], 3)
            self.assertEqual(shifts_by_cid["cid-l3-flat"]["wave"], "wave6")
            self.assertEqual(shifts_by_cid["cid-l3-flat"]["model_tier"], "l3")

            # Markdown includes Depth & L3 Delegation Telemetry section & MAST line.
            md = rsi_metrics.render_markdown(report)
            self.assertIn("## Depth & L3 Delegation Telemetry", md)
            self.assertIn("`wave6`", md)
            self.assertIn("MAST Failure Buckets (Overall):", md)
            self.assertIn("coordination_drift", md)

    def test_sibling_verifier_separation_counts_for_l2_and_l3(self) -> None:
        recs: dict[str, dict[str, Any]] = {
            "p": {**rsi_metrics._new_record("p"), "level": "L1"},
            "b": {
                **rsi_metrics._new_record("b"),
                "level": "L2",
                "role": "builder",
                "parent_conversation_id": "p",
                "has_done": True,
                "status": "completed",
            },
            "v": {
                **rsi_metrics._new_record("v"),
                "level": "L2",
                "role": "skeptic",
                "parent_conversation_id": "p",
                "has_done": True,
                "status": "completed",
            },
        }
        depths, cyc = rsi_metrics._compute_tree_depths(recs)
        dt = rsi_metrics._compute_depth_telemetry(
            list(recs.values()),
            all_records_by_cid=recs,
            depths_by_cid=depths,
            cycles_detected=cyc,
            completed_done=2,
        )
        # "b" has sibling verifier "v" -> separated; "v" is the only verifier under "p" -> not separated by another verifier.
        self.assertEqual(dt["completed_l2_l3_count"], 2)
        self.assertEqual(dt["verifier_separated_count"], 1)
        self.assertAlmostEqual(dt["verifier_separation_rate"], 50.0, places=1)

    def test_lateral_shift_rotations_do_not_inflate_depth(self) -> None:
        nodes = {
            "l0-1": {**rsi_metrics._new_record("l0-1"), "level": "L0", "parent_conversation_id": ""},
            "l0-2": {**rsi_metrics._new_record("l0-2"), "level": "L0", "parent_conversation_id": "l0-1"},
            "l0-3": {**rsi_metrics._new_record("l0-3"), "level": "L0", "parent_conversation_id": "l0-2"},
            "l1-1": {**rsi_metrics._new_record("l1-1"), "level": "L1", "parent_conversation_id": "l0-3"},
            "l2-1": {**rsi_metrics._new_record("l2-1"), "level": "L2", "parent_conversation_id": "l1-1"},
            "l3-1": {**rsi_metrics._new_record("l3-1"), "level": "L3", "parent_conversation_id": "l2-1"},
        }
        depths, cycles = rsi_metrics._compute_tree_depths(nodes)
        self.assertEqual(cycles, 0)
        self.assertEqual(depths["l0-1"], 0)
        self.assertEqual(depths["l0-2"], 0)
        self.assertEqual(depths["l0-3"], 0)
        self.assertEqual(depths["l1-1"], 1)
        self.assertEqual(depths["l2-1"], 2)
        self.assertEqual(depths["l3-1"], 3)

    def test_cycle_safety_self_two_and_three_node(self) -> None:
        # 1. Self-loop
        self_loop = {
            "s": {**rsi_metrics._new_record("s"), "level": "L2", "parent_conversation_id": "s"},
        }
        d1, c1 = rsi_metrics._compute_tree_depths(self_loop)
        self.assertGreaterEqual(c1, 1)
        self.assertEqual(d1["s"], 2)

        # 2. 2-node cycle
        two_cycle = {
            "a": {**rsi_metrics._new_record("a"), "level": "L1", "parent_conversation_id": "b"},
            "b": {**rsi_metrics._new_record("b"), "level": "L2", "parent_conversation_id": "a"},
        }
        d2, c2 = rsi_metrics._compute_tree_depths(two_cycle)
        self.assertGreaterEqual(c2, 1)
        self.assertEqual(d2["a"], 1)
        self.assertEqual(d2["b"], 2)

        # 3. 3-node cycle
        three_cycle = {
            "x": {**rsi_metrics._new_record("x"), "level": "L1", "parent_conversation_id": "y"},
            "y": {**rsi_metrics._new_record("y"), "level": "L2", "parent_conversation_id": "z"},
            "z": {**rsi_metrics._new_record("z"), "level": "L3", "parent_conversation_id": "x"},
        }
        d3, c3 = rsi_metrics._compute_tree_depths(three_cycle)
        self.assertGreaterEqual(c3, 1)
        self.assertEqual(d3["x"], 1)
        self.assertEqual(d3["y"], 2)
        self.assertEqual(d3["z"], 3)

    def test_l3_underutilization_recommendation_thresholds(self) -> None:
        def _make_wave(completed_l2: int, util_pct: float) -> dict[str, Any]:
            return {
                "parallelism_factor": 2.0,
                "completed_done_count": completed_l2,
                "conversations_total": completed_l2,
                "depth_telemetry": {
                    "completed_l2_count": completed_l2,
                    "l3_utilization_pct": util_pct,
                    "max_tree_depth": 2 if util_pct == 0.0 else 3,
                },
            }

        empty_overall: dict[str, Any] = {
            "compactions": {"recorded_count": 3, "total_count": 3},
            "ci_catch_rate": {"reported_count": 3, "total_count": 3, "text_failure_mentions": 0},
            "ops_to_strategy_ratio": {"method": "explicit_steps", "total_count": 3},
            "_text_signals": {},
        }

        # >= 3 completed L2s with 0.0% L3 utilization in L3-epoch wave (wave6+) -> triggers P1 l3_underutilization
        recs_hit = rsi_metrics._build_recommendations(
            {"wave6": _make_wave(3, 0.0)}, {}, empty_overall, []
        )
        hits = [r for r in recs_hit if r["category"] == "l3_underutilization"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["priority"], "P1")
        self.assertIn("Mode A", hits[0]["action"])
        self.assertIn("Mode B", hits[0]["action"])

        # Pre-L3 historical waves (wave1..wave5) -> skipped even with >= 3 completed L2s at 0.0%
        for pre_wave in ("wave1", "wave2", "wave3", "wave4", "wave5"):
            recs_pre = rsi_metrics._build_recommendations(
                {pre_wave: _make_wave(4, 0.0)}, {}, empty_overall, []
            )
            self.assertFalse(
                any(r["category"] == "l3_underutilization" for r in recs_pre),
                msg=f"Unexpected l3_underutilization on pre-L3 wave {pre_wave}",
            )

        # Non-numbered wave WITH explicit L3 schema record -> triggers P1 l3_underutilization
        l3_schema_rec = {
            **rsi_metrics._new_record("c-l3-schema"),
            "wave": "wave_custom",
            "level": "L2",
            "l3_children_count": 0,
        }
        recs_schema = rsi_metrics._build_recommendations(
            {"wave_custom": _make_wave(3, 0.0)}, {}, empty_overall, [l3_schema_rec]
        )
        self.assertEqual(
            len([r for r in recs_schema if r["category"] == "l3_underutilization"]), 1
        )

        # < 3 completed L2s with 0.0% -> does NOT trigger
        recs_few = rsi_metrics._build_recommendations(
            {"wave6": _make_wave(2, 0.0)}, {}, empty_overall, []
        )
        self.assertFalse(any(r["category"] == "l3_underutilization" for r in recs_few))

        # >= 3 completed L2s with > 0.0% -> does NOT trigger
        recs_used = rsi_metrics._build_recommendations(
            {"wave6": _make_wave(4, 25.0)}, {}, empty_overall, []
        )
        self.assertFalse(any(r["category"] == "l3_underutilization" for r in recs_used))

    def test_null_vs_zero_and_empty_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_empty"
            ops.mkdir()
            report = rsi_metrics.build_report(ops)
            dt = report["overall"]["depth_telemetry"]

            self.assertEqual(dt["max_tree_depth"], 0)
            self.assertEqual(dt["cycles_detected"], 0)
            self.assertEqual(dt["l3_utilization_pct"], 0.0)
            self.assertEqual(dt["verifier_separation_rate"], 0.0)
            self.assertIsNone(dt["cost_per_verified_slice"])
            self.assertIsNone(dt["tier_escalation_rate"])
            self.assertIsNone(dt["role_override_rate"])
            self.assertEqual(dt["mast_failure_buckets"], {})

        # Non-empty uncompleted L1/L2 records without routing telemetry keep rates None.
        rec = {**rsi_metrics._new_record("c1"), "level": "L2", "model": "gemini-helium-high"}
        dt2 = rsi_metrics._compute_depth_telemetry(
            [rec],
            all_records_by_cid={"c1": rec},
            depths_by_cid={"c1": 2},
            cycles_detected=0,
            completed_done=0,
        )
        self.assertEqual(dt2["total_tier_cost_units"], 2)
        self.assertIsNone(dt2["cost_per_verified_slice"])
        self.assertIsNone(dt2["tier_escalation_rate"])
        self.assertIsNone(dt2["role_override_rate"])
        self.assertEqual(dt2["l3_utilization_pct"], 0.0)
        self.assertEqual(dt2["verifier_separation_rate"], 0.0)

    def test_level_tier_helpers_and_role_overrides_allow_l3(self) -> None:
        self.assertEqual(rsi_metrics._norm_level("l3"), "L3")
        self.assertEqual(rsi_metrics._norm_level(" worker "), "WORKER")
        self.assertEqual(rsi_metrics._classify_model_tier("l3"), "l3")
        self.assertEqual(rsi_metrics._classify_model_tier("l3_subagent"), "l3_subagent")
        self.assertEqual(rsi_metrics._classify_model_tier("l3-subagent"), "l3_subagent")
        self.assertEqual(rsi_metrics._classify_model_tier("gemini-helium-medium", level="L3"), "l3")
        self.assertEqual(rsi_metrics._classify_model_tier("gemini-helium-low", level="L3"), "l3")
        self.assertEqual(rsi_metrics._classify_model_tier("gemini-helium-medium"), "worker")

        # recommend_role_overrides allows "l3" and "l3_subagent" when not banned.
        scorecards = {
            "builder": {
                "role": "builder",
                "sample_size": 4,
                "terminal_count": 4,
                "success_rate": 1.0,
                "recommended_tier": "l3",
            },
            "verifier": {
                "role": "verifier",
                "sample_size": 4,
                "terminal_count": 4,
                "success_rate": 1.0,
                "recommended_tier": "l3_subagent",
            },
        }
        cfg = {
            "models": {
                "l3": "gemini-helium-medium",
                "l3_subagent": "gemini-helium-low",
            }
        }
        out = rsi_metrics.recommend_role_overrides(scorecards, min_samples=3, cfg=cfg)
        self.assertEqual(out["role_overrides"], {"builder": "l3", "verifier": "l3_subagent"})
        self.assertEqual(out["skipped_low_confidence"], [])

    def test_p1_e4_non_completed_verifiers_excluded_from_separation_rate(self) -> None:
        for bad_status in ("failed", "blocked", "error", "aborted", "cancelled", "canceled"):
            recs: dict[str, dict[str, Any]] = {
                "p": {**rsi_metrics._new_record("p"), "level": "L1"},
                "b": {
                    **rsi_metrics._new_record("b"),
                    "level": "L2",
                    "role": "builder",
                    "parent_conversation_id": "p",
                    "has_done": True,
                    "status": "completed",
                },
                "v_sib": {
                    **rsi_metrics._new_record("v_sib"),
                    "level": "L2",
                    "role": "verifier",
                    "parent_conversation_id": "p",
                    "has_done": True,
                    "status": bad_status,
                },
                "v_child": {
                    **rsi_metrics._new_record("v_child"),
                    "level": "L3",
                    "role": "skeptic",
                    "parent_conversation_id": "b",
                    "has_done": True,
                    "status": bad_status,
                },
            }
            depths, cyc = rsi_metrics._compute_tree_depths(recs)
            dt = rsi_metrics._compute_depth_telemetry(
                list(recs.values()),
                all_records_by_cid=recs,
                depths_by_cid=depths,
                cycles_detected=cyc,
                completed_done=1,
            )
            self.assertEqual(
                dt["verifier_separated_count"],
                0,
                msg=f"Verifier with status={bad_status!r} must not count toward separation",
            )
            self.assertEqual(dt["verifier_separation_rate"], 0.0)

    def test_p1_e8_third_party_llama_l3_not_classified_as_l3(self) -> None:
        for model in ("llama-l3-8b", "llama-l3-70b-instruct", "meta-llama/llama3-8b", "llama_l3"):
            self.assertNotEqual(
                rsi_metrics._classify_model_tier(model),
                "l3",
                msg=f"{model!r} must not be classified as Fractalpus l3 tier",
            )
        self.assertEqual(rsi_metrics._classify_model_tier("tier-l3"), "l3")
        self.assertEqual(rsi_metrics._classify_model_tier("l3_subagent"), "l3_subagent")

    def test_p2_iterative_compute_tree_depths_1100_nodes_no_recursion_error(self) -> None:
        # 1100-node lateral L0 shift chain.
        lateral: dict[str, dict[str, Any]] = {}
        prev = ""
        for i in range(1100):
            cid = f"lat-{i}"
            lateral[cid] = {
                **rsi_metrics._new_record(cid),
                "level": "L0",
                "parent_conversation_id": prev,
            }
            prev = cid
        depths_lat, cycles_lat = rsi_metrics._compute_tree_depths(lateral)
        self.assertEqual(cycles_lat, 0)
        self.assertEqual(depths_lat["lat-0"], 0)
        self.assertEqual(depths_lat["lat-1099"], 0)

        # 1100-node chain with alternating/unleveled nodes + trailing cycle.
        deep: dict[str, dict[str, Any]] = {}
        prev = ""
        for i in range(1100):
            cid = f"deep-{i}"
            deep[cid] = {
                **rsi_metrics._new_record(cid),
                "level": "",
                "parent_conversation_id": prev,
            }
            prev = cid
        deep["deep-0"]["parent_conversation_id"] = "deep-1099"
        depths_deep, cycles_deep = rsi_metrics._compute_tree_depths(deep)
        self.assertGreaterEqual(cycles_deep, 1)
        self.assertEqual(len(depths_deep), 1100)


if __name__ == "__main__":
    unittest.main()
