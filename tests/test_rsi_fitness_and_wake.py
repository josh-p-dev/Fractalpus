"""Tests for P0-C RSI fitness metrics (unique accepted goals, cost integrity, reliability signals)."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import rsi_metrics  # noqa: E402


def _make_rec(
    cid: str,
    *,
    level: str = "L3",
    role: str = "builder",
    status: str = "completed",
    has_done: bool = True,
    issues: list[int] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    rec = rsi_metrics._new_record(cid)
    rec["level"] = level
    rec["role"] = role
    rec["status"] = status
    rec["has_done"] = has_done
    if issues is not None:
        rec["issues"] = list(issues)
    rec.update(extra)
    return rec


def _compute(recs: list[dict[str, Any]]) -> dict[str, Any]:
    return rsi_metrics._compute_group_metrics(
        recs,
        scope="wave",
        all_records_by_cid={r["conversation_id"]: r for r in recs},
    )


class TestRsiFitnessMetrics(unittest.TestCase):
    """P0-C: Prevent DONE.json inflation from artificially lowering cost per verified slice."""

    def test_extra_done_reports_on_same_goal_increase_cost_not_goals(self) -> None:
        # Mirrors rsi_roi_probe.py: 1 fixed goal (issues=[1]).
        # count=1: L1(4) + L2(2) + 1*L3(1) = 7 cost units across 3 completed rows.
        base_1 = [
            _make_rec("l1", level="L1", role="coordinator", issues=[1]),
            _make_rec("l2", level="L2", role="coordinator", issues=[1]),
            _make_rec("l3_1", level="L3", role="builder", issues=[1]),
        ]
        m1 = _compute(base_1)
        dt1 = m1["depth_telemetry"]

        self.assertEqual(m1["completed_done_count"], 3)
        self.assertEqual(dt1["total_tier_cost_units"], 7)
        self.assertEqual(dt1["unique_accepted_goals"], 1)
        self.assertEqual(m1["unique_accepted_goals"], 1)
        self.assertEqual(dt1["cost_per_accepted_goal"], 7.0)
        self.assertEqual(m1["cost_per_accepted_goal"], 7.0)
        self.assertEqual(dt1["cost_per_verified_slice"], 7.0)

        # count=7: L1(4) + L2(2) + 7*L3(1) = 13 cost units across 9 completed rows.
        base_7 = [
            _make_rec("l1", level="L1", role="coordinator", issues=[1]),
            _make_rec("l2", level="L2", role="coordinator", issues=[1]),
            *[_make_rec(f"l3_{i}", level="L3", role="builder", issues=[1]) for i in range(1, 8)],
        ]
        m7 = _compute(base_7)
        dt7 = m7["depth_telemetry"]

        self.assertEqual(m7["completed_done_count"], 9)
        self.assertEqual(dt7["total_tier_cost_units"], 13)
        self.assertEqual(dt7["unique_accepted_goals"], 1)
        self.assertEqual(m7["unique_accepted_goals"], 1)
        self.assertEqual(dt7["cost_per_accepted_goal"], 13.0)
        self.assertEqual(m7["cost_per_accepted_goal"], 13.0)
        self.assertEqual(dt7["cost_per_verified_slice"], 13.0)
        self.assertGreater(dt7["cost_per_accepted_goal"], dt1["cost_per_accepted_goal"])
        self.assertGreaterEqual(dt7["cost_per_verified_slice"], dt1["cost_per_verified_slice"])

    def test_failed_challengers_verifiers_retries_deployment_add_cost_zero_goals(self) -> None:
        base = [
            _make_rec("builder_ok", level="L2", role="builder", issues=[10]),
        ]
        m_base = _compute(base)
        dt_base = m_base["depth_telemetry"]
        self.assertEqual(dt_base["total_tier_cost_units"], 2)
        self.assertEqual(dt_base["unique_accepted_goals"], 1)
        self.assertEqual(dt_base["cost_per_accepted_goal"], 2.0)

        with_overhead = base + [
            _make_rec("challenger_fail", level="L3", role="skeptic", status="failed", has_done=False, issues=[10]),
            _make_rec("verifier_pending", level="L3", role="verifier", status="in_progress", has_done=False, issues=[10]),
            _make_rec("verifier_pass", level="L3", role="verifier", status="completed", has_done=True, issues=[10]),
            _make_rec("retry_1", level="L2", role="builder", status="failed", has_done=False, issues=[10]),
            _make_rec("deploy_job", level="L3", role="integrator", status="completed", has_done=True, issues=[10]),
        ]
        m_over = _compute(with_overhead)
        dt_over = m_over["depth_telemetry"]
        # Added costs: L3(1) + L3(1) + L3(1) + L2(2) + L3(1) = +6 -> 8 total.
        self.assertEqual(dt_over["total_tier_cost_units"], 8)
        self.assertEqual(dt_over["unique_accepted_goals"], 1)
        self.assertEqual(dt_over["cost_per_accepted_goal"], 8.0)
        self.assertEqual(dt_over["cost_per_verified_slice"], 8.0)

    def test_reliability_counters_and_verified_goals_per_hour(self) -> None:
        recs_with_ts = [
            _make_rec(
                "g1",
                level="L2",
                issues=[1],
                launch_utc="2026-12-20T00:00:00Z",
                completed_utc="2026-12-20T00:30:00Z",
                wrong_effect=True,
                reopened=True,
                human_intervention=True,
            ),
            _make_rec(
                "g2",
                level="L2",
                issues=[2],
                launch_utc="2026-12-20T00:30:00Z",
                completed_utc="2026-12-20T02:00:00Z",
                wrong_effects=2,
                reopens=3,
                human_interventions=1,
            ),
        ]
        m_ts = _compute(recs_with_ts)
        dt_ts = m_ts["depth_telemetry"]

        self.assertEqual(dt_ts["unique_accepted_goals"], 2)
        self.assertEqual(dt_ts["wrong_effects"], 3)
        self.assertEqual(dt_ts["reopens"], 4)
        self.assertEqual(dt_ts["human_interventions"], 2)
        self.assertEqual(m_ts["wrong_effects"], 3)
        self.assertEqual(m_ts["reopens"], 4)
        self.assertEqual(m_ts["human_interventions"], 2)
        # Span = 2.0 hours, 2 accepted goals -> 1.0 verified_goals_per_hour.
        self.assertIsNotNone(dt_ts["verified_goals_per_hour"])
        self.assertEqual(dt_ts["verified_goals_per_hour"], 1.0)
        self.assertEqual(m_ts["verified_goals_per_hour"], 1.0)

        recs_no_ts = [
            _make_rec("g1", level="L2", issues=[1]),
            _make_rec("g2", level="L2", issues=[2]),
        ]
        m_no_ts = _compute(recs_no_ts)
        dt_no_ts = m_no_ts["depth_telemetry"]
        self.assertEqual(dt_no_ts["unique_accepted_goals"], 2)
        self.assertIsNone(dt_no_ts["verified_goals_per_hour"])
        self.assertIsNone(m_no_ts["verified_goals_per_hour"])
        self.assertEqual(dt_no_ts["wrong_effects"], 0)
        self.assertEqual(dt_no_ts["reopens"], 0)
        self.assertEqual(dt_no_ts["human_interventions"], 0)

    def test_distinct_goals_and_fallbacks(self) -> None:
        m_two = _compute([
            _make_rec("a", level="L2", issues=[1]),
            _make_rec("b", level="L2", issues=[2]),
        ])
        self.assertEqual(m_two["depth_telemetry"]["unique_accepted_goals"], 2)
        self.assertEqual(m_two["depth_telemetry"]["cost_per_accepted_goal"], 2.0)

        # No issue/goal/epic -> 0 accepted goals, None cost_per_accepted_goal, legacy slice fallback = 3/2 = 1.5.
        m_untagged = _compute([
            _make_rec("u1", level="L2"),
            _make_rec("u2", level="L3"),
        ])
        self.assertEqual(m_untagged["depth_telemetry"]["unique_accepted_goals"], 0)
        self.assertIsNone(m_untagged["depth_telemetry"]["cost_per_accepted_goal"])
        self.assertEqual(m_untagged["depth_telemetry"]["cost_per_verified_slice"], 1.5)

        # Explicit goal_id and epic_issue fallbacks deduplicate cleanly.
        m_fallback = _compute([
            _make_rec("f1", level="L2", goal_id="goal-alpha"),
            _make_rec("f2", level="L3", goal_id="goal-alpha"),
            _make_rec("f3", level="L2", epic_issue="258"),
        ])
        self.assertEqual(m_fallback["depth_telemetry"]["unique_accepted_goals"], 2)
        # Cost: L2(2) + L3(1) + L2(2) = 5; / 2 = 2.5.
        self.assertEqual(m_fallback["depth_telemetry"]["cost_per_accepted_goal"], 2.5)

    def test_disk_done_ingestion_preserves_fitness_evidence_and_rejects_bool_plurals(self) -> None:
        # #16: Disk-backed DONE.json via build_report(ops_dir) matches in-memory _new_record().
        with tempfile.TemporaryDirectory() as tmpdir:
            ops_dir = pathlib.Path(tmpdir) / "ops"
            slot_dir = ops_dir / "wave_1" / "slot_a"
            slot_dir.mkdir(parents=True)
            done_payload = {
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "level": "L2",
                "role": "builder",
                "status": "completed",
                "goal_id": "goal-disk-1",
                "wrong_effects": 3,
                "reopens": 2,
                "human_interventions": 1,
                "ci_passed": True,
                "accepted": True,
            }
            (slot_dir / "DONE.json").write_text(json.dumps(done_payload), encoding="utf-8")

            report = rsi_metrics.build_report(ops_dir, brain_dir=pathlib.Path(tmpdir) / "empty_brain")
            dt_disk = report["overall"]["depth_telemetry"]

            in_mem = _make_rec(
                "11111111-1111-1111-1111-111111111111",
                level="L2",
                role="builder",
                status="completed",
                goal_id="goal-disk-1",
                wrong_effects=3,
                reopens=2,
                human_interventions=1,
                ci_passed=True,
                accepted=True,
            )
            dt_mem = _compute([in_mem])["depth_telemetry"]

            self.assertEqual(dt_disk["wrong_effects"], 3)
            self.assertEqual(dt_disk["reopens"], 2)
            self.assertEqual(dt_disk["human_interventions"], 1)
            self.assertEqual(dt_disk["unique_accepted_goals"], 1)
            self.assertEqual(dt_disk["wrong_effects"], dt_mem["wrong_effects"])
            self.assertEqual(dt_disk["reopens"], dt_mem["reopens"])
            self.assertEqual(dt_disk["human_interventions"], dt_mem["human_interventions"])
            self.assertEqual(dt_disk["unique_accepted_goals"], dt_mem["unique_accepted_goals"])

        # Boolean values on plural keys must be strictly rejected.
        with tempfile.TemporaryDirectory() as tmpdir:
            ops_dir = pathlib.Path(tmpdir) / "ops"
            slot_dir = ops_dir / "wave_2" / "slot_b"
            slot_dir.mkdir(parents=True)
            (slot_dir / "DONE.json").write_text(
                json.dumps({
                    "conversation_id": "22222222-2222-2222-2222-222222222222",
                    "level": "L3",
                    "role": "builder",
                    "status": "completed",
                    "goal_id": "goal-bool-reject",
                    "wrong_effects": True,
                    "reopens": True,
                    "human_interventions": False,
                }),
                encoding="utf-8",
            )
            report_bool = rsi_metrics.build_report(ops_dir, brain_dir=pathlib.Path(tmpdir) / "empty_brain")
            dt_bool = report_bool["overall"]["depth_telemetry"]
            self.assertEqual(dt_bool["wrong_effects"], 0)
            self.assertEqual(dt_bool["reopens"], 0)
            self.assertEqual(dt_bool["human_interventions"], 0)

        m_mem_bool = _compute([
            _make_rec("b1", level="L3", goal_id="g", wrong_effects=True, reopens=True, human_interventions=True)
        ])
        self.assertEqual(m_mem_bool["depth_telemetry"]["wrong_effects"], 0)
        self.assertEqual(m_mem_bool["depth_telemetry"]["reopens"], 0)
        self.assertEqual(m_mem_bool["depth_telemetry"]["human_interventions"], 0)

    def test_rejected_or_failed_verification_earns_zero_accepted_goals(self) -> None:
        # #17: Completed verifier with ci_passed=False and 3 issue refs -> 0 accepted goals, None costs.
        m_ci_fail = _compute([
            _make_rec("v_fail", level="L3", role="verifier", status="completed", has_done=True, issues=[1, 2, 3], ci_passed=False),
        ])
        dt_ci = m_ci_fail["depth_telemetry"]
        self.assertEqual(dt_ci["unique_accepted_goals"], 0)
        self.assertIsNone(dt_ci["cost_per_accepted_goal"])
        self.assertIsNone(dt_ci["cost_per_verified_slice"])

        m_acc_fail = _compute([
            _make_rec("a_fail", level="L2", status="completed", has_done=True, issues=[10], accepted=False),
        ])
        self.assertEqual(m_acc_fail["depth_telemetry"]["unique_accepted_goals"], 0)
        self.assertIsNone(m_acc_fail["depth_telemetry"]["cost_per_accepted_goal"])
        self.assertIsNone(m_acc_fail["depth_telemetry"]["cost_per_verified_slice"])

        m_ver_fail = _compute([
            _make_rec("ver_fail", level="L2", status="completed", has_done=True, issues=[11], verification_passed=False),
        ])
        self.assertEqual(m_ver_fail["depth_telemetry"]["unique_accepted_goals"], 0)
        self.assertIsNone(m_ver_fail["depth_telemetry"]["cost_per_accepted_goal"])
        self.assertIsNone(m_ver_fail["depth_telemetry"]["cost_per_verified_slice"])

    def test_canonical_goal_id_deduplicates_aliases(self) -> None:
        # #17: issue:258, epic:258, #258, "258", 258 all canonicalize to 1 goal.
        m_aliases = _compute([
            _make_rec("c1", level="L2", goal_id="issue:258"),
            _make_rec("c2", level="L3", epic_issue="epic:258"),
            _make_rec("c3", level="L3", goal_id="#258"),
            _make_rec("c4", level="L3", goal_id="258"),
            _make_rec("c5", level="L3", issues=[258]),
        ])
        dt = m_aliases["depth_telemetry"]
        self.assertEqual(dt["unique_accepted_goals"], 1)
        # Cost: L2(2) + 4*L3(1) = 6.
        self.assertEqual(dt["cost_per_accepted_goal"], 6.0)
        self.assertEqual(dt["cost_per_verified_slice"], 6.0)

    def test_throughput_window_ignores_unrelated_failed_rows(self) -> None:
        # #30: One untimed completed goal + one unrelated 1-second failed row -> None (not 3600.0).
        m_window = _compute([
            _make_rec("ok_untimed", level="L2", status="completed", has_done=True, issues=[42]),
            _make_rec(
                "fail_1s",
                level="L3",
                status="failed",
                has_done=False,
                issues=[99],
                launch_utc="2026-12-20T01:00:00Z",
                completed_utc="2026-12-20T01:00:01Z",
            ),
        ])
        dt = m_window["depth_telemetry"]
        self.assertEqual(dt["unique_accepted_goals"], 1)
        self.assertIsNone(dt["verified_goals_per_hour"])
        self.assertIsNone(m_window["verified_goals_per_hour"])


if __name__ == "__main__":
    unittest.main()
