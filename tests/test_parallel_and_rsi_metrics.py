"""Tests for parallel launch, lifecycle tooling, and empirical RSI metrics (Epic #19)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import rsi_metrics  # noqa: E402


class TestRsiMetrics(unittest.TestCase):
    """Unit and CLI tests for scripts/rsi_metrics.py (Issue #26)."""

    @staticmethod
    def _write_json(path: Path, payload: object, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding=encoding)
        return path

    def test_multi_wave_exact_metrics_and_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_runtime"
            ops.mkdir()

            # Root L0 shift (MUST stay separated from wave1 wall-clock & parallelism).
            self._write_json(
                ops / "MANIFEST_L0_SHIFTS.json",
                {
                    "project_id": "proj-1",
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
                ops / "shifts" / "l0_shift1" / "SHIFT_HANDOFF.json",
                {
                    "shift_id": "l0_shift1",
                    "role_level": "L0",
                    "conversation_id": "cid-l0",
                    "parent_conversation_id": "founder",
                    "handoff_utc": "2026-12-19T02:00:00Z",
                    "trigger_level": "yellow",
                    "trigger_reasons": ["steps=100 >= 80"],
                    "steps": 100,
                    "ops_steps": 30,
                    "strategy_steps": 70,
                    "compactions": 2,
                },
            )

            # Wave-1 manifest + two variable-named registries (l2_stage1_registry + l2_pr_registry).
            self._write_json(
                ops / "MANIFEST_WAVE1_L1.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l1_alpha",
                            "conversation_id": "cid-l1-a",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_stage1_registry.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l2_one",
                            "conversation_id": "cid-l2-1",
                            "requested_model": "gemini-helium-high",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_one"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_pr_registry.json",
                {
                    "project_id": "proj-1",
                    "conversations": [
                        {
                            "slot": "l2_two",
                            "conversation_id": "cid-l2-2",
                            "effective_model_arg": "gemini-helium-medium",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_two"),
                            "pcp_level": "L2",
                            "pcp_role": "verifier",
                        },
                        # Repeat cid-l2-1 to verify zero double-counting across registries.
                        {
                            "slot": "l2_one",
                            "conversation_id": "cid-l2-1",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "l1_alpha" / "l2_one"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        },
                    ],
                },
            )

            # Duplicate PCP cards in both wave dir and flat shifts/<cid>.json.
            card_l1 = {
                "schema_version": "1.0",
                "conversation_id": "cid-l1-a",
                "level": "L1",
                "role": "coordinator",
                "slot": "l1_alpha",
                "created_utc": "2026-12-19T01:00:00Z",
            }
            self._write_json(ops / "wave1" / "l1_alpha" / "pcp_card.json", card_l1)
            self._write_json(ops / "shifts" / "cid-l1-a.json", card_l1)

            # DONE files with explicit telemetry.
            self._write_json(
                ops / "wave1" / "l1_alpha" / "DONE.json",
                {
                    "slot": "l1_alpha",
                    "status": "completed",
                    "conversation_id": "cid-l1-a",
                    "completed_utc": "2026-12-19T01:10:00Z",  # 600s
                    "issues": [1, 2],
                    "steps": 50,
                    "ops_steps": 20,
                    "strategy_steps": 30,
                    "compactions": 0,
                    "ci_caught": False,
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_one" / "DONE.json",
                {
                    "slot": "l2_one",
                    "status": "completed",
                    "conversation_id": "cid-l2-1",
                    "completed_utc": "2026-12-19T01:05:00Z",  # 300s
                    "issues": [1],
                    "compactions": 1,
                    "ci_caught": True,
                },
            )
            self._write_json(
                ops / "wave1" / "l1_alpha" / "l2_two" / "DONE.json",
                {
                    "slot": "l2_two",
                    "status": "completed",
                    "conversation_id": "cid-l2-2",
                    "completed_utc": "2026-12-19T01:05:00Z",  # 300s
                    "issues": [2],
                    "compactions": 0,
                    "ci_passed": True,
                },
            )

            report = rsi_metrics.build_report(ops)

            # Discovery & dedupe.
            disc = report["discovery"]
            self.assertEqual(disc["unique_conversations"], 4)
            self.assertEqual(disc["pcp_cards_raw_files"], 2)
            self.assertEqual(disc["pcp_cards_deduped_count"], 1)
            self.assertEqual(disc["pcp_duplicates_removed"], 1)
            self.assertEqual(disc["registries_scanned"], 4)
            self.assertEqual(disc["warnings"], [])

            # Wave1 strictly isolated from L0 root window (01:00 -> 01:10 = 600s, NOT 00:00 -> 02:00).
            w1 = report["waves"]["wave1"]
            self.assertEqual(w1["conversations_total"], 3)
            self.assertEqual(w1["wall_clock_seconds"], 600.0)
            self.assertEqual(w1["sum_child_duration_seconds"], 1200.0)
            self.assertEqual(w1["parallelism_factor"], 2.0)
            self.assertEqual(w1["max_concurrent_shifts"], 3)

            # Root isolated cleanly.
            root = report["root"]
            self.assertEqual(root["conversations_total"], 1)
            self.assertEqual(root["wall_clock_seconds"], 7200.0)
            self.assertEqual(root["rotation"]["shift_handoffs_count"], 1)
            self.assertEqual(root["rotation"]["trigger_levels"], {"yellow": 1})

            # Overall metrics.
            ov = report["overall"]
            self.assertIsNone(ov["wall_clock_seconds"])
            self.assertEqual(ov["sum_wave_wall_clock_seconds"], 600.0)
            self.assertEqual(ov["completed_done_count"], 3)
            self.assertEqual(ov["completed_issue_ids_count"], 2)
            self.assertEqual(ov["compactions"]["recorded_count"], 4)
            self.assertEqual(ov["compactions"]["avg_per_shift"], 0.75)
            self.assertEqual(ov["ci_catch_rate"]["source"], "explicit")
            self.assertEqual(ov["ci_catch_rate"]["reported_count"], 3)
            self.assertEqual(ov["ci_catch_rate"]["caught_count"], 1)
            self.assertAlmostEqual(ov["ci_catch_rate"]["value"], 0.3333, places=4)
            self.assertEqual(ov["l0_l1_step_efficiency"]["l0_l1_steps_total"], 150.0)
            self.assertAlmostEqual(ov["l0_l1_step_efficiency"]["value"], 3 / 150.0, places=4)
            self.assertEqual(ov["ops_to_strategy_ratio"]["method"], "explicit_steps")
            self.assertAlmostEqual(ov["ops_to_strategy_ratio"]["value"], 0.5, places=4)

            tiers = ov["model_tier_mix"]["by_tier"]
            self.assertEqual(tiers["l0"]["count"], 1)
            self.assertEqual(tiers["l1"]["count"], 1)
            self.assertEqual(tiers["l2"]["count"], 1)
            self.assertEqual(tiers["worker"]["count"], 1)
            self.assertEqual(tiers["l0"]["pct"], 25.0)

    def test_wave1_shaped_sparse_data_no_fabrication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_w1"
            ops.mkdir()

            # Non-manifest JSON must be ignored cleanly.
            self._write_json(ops / "wave2_issues.json", {"issues": [{"number": 1}]})

            self._write_json(
                ops / "shifts" / "l0_shift1" / "SHIFT_HANDOFF.json",
                {
                    "shift_id": "l0_shift1",
                    "role_level": "L0",
                    "conversation_id": "cid-l0-s1",
                    "parent_conversation_id": "founder",
                    "handoff_utc": "2026-12-19T01:20:00Z",
                    "trigger_level": "yellow",
                    "trigger_reasons": [
                        "Shift-staleness watchdog triggered YELLOW (steps=163 >= 160) cleanly"
                    ],
                    "unresolved_tensions": [
                        "main is currently red on Windows CI (3/3 failed for BOM/symlink bugs)"
                    ],
                },
            )
            self._write_json(
                ops / "MANIFEST_WAVE1_L1.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "l1_ci_release",
                            "conversation_id": "cid-l1-ci",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T00:53:27Z",
                            "output_dir": str(ops / "wave1" / "l1_ci_release"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
            )
            # Sparse Wave-1 DONE.json: lacks model, launch_utc, steps, compactions, ci_caught.
            self._write_json(
                ops / "wave1" / "l1_ci_release" / "DONE.json",
                {
                    "slot": "l1_ci_release",
                    "status": "completed",
                    "conversation_id": "cid-l1-ci",
                    "completed_utc": "2026-12-19T01:13:00Z",
                    "open_tensions": [
                        "pyproject.toml does not yet bundle wheel/sdist data files."
                    ],
                },
            )

            report = rsi_metrics.build_report(ops)
            md = rsi_metrics.render_markdown(report)

            # Step count extracted from trigger_reasons.
            root_st = report["root"]["l0_l1_step_efficiency"]
            self.assertEqual(root_st["l0_l1_steps_total"], 163.0)
            self.assertEqual(root_st["step_sources"], {"trigger_reason": 1})

            # Missing optional metrics are strictly None / N/A, never fabricated 0.
            ov = report["overall"]
            self.assertIsNone(ov["compactions"]["avg_per_shift"])
            self.assertEqual(ov["compactions"]["recorded_count"], 0)
            self.assertIn("N/A (not recorded, 0/2)", md)

            self.assertIsNone(ov["ci_catch_rate"]["value"])
            self.assertEqual(ov["ci_catch_rate"]["reported_count"], 0)
            self.assertEqual(ov["ci_catch_rate"]["source"], "none")
            self.assertGreaterEqual(ov["ci_catch_rate"]["text_failure_mentions"], 1)

            self.assertEqual(ov["ops_to_strategy_ratio"]["method"], "conversation_proxy")
            self.assertIn("conversation_proxy", md)

            cats = {r["category"] for r in report["recommendations"]}
            self.assertIn("shift_rotation", cats)
            self.assertIn("telemetry_gap", cats)
            self.assertIn("cross_os_ci", cats)
            self.assertIn("packaging", cats)
            self.assertIn("cost_routing", cats)

    def test_malformed_json_utf8_bom_and_in_progress_wave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_edge"
            ops.mkdir()

            # Corrupt registry file.
            bad = ops / "wave1" / "l2_registry.json"
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_text("{broken json", encoding="utf-8")

            # Valid UTF-8-sig BOM manifest for an in-progress wave2.
            self._write_json(
                ops / "MANIFEST_WAVE2.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "l1_active",
                            "conversation_id": "cid-w2-1",
                            "effective_model_arg": "gemini-4-neon-medium",
                            "launch_utc": "2026-12-19T01:23:59Z",
                            "output_dir": str(ops / "wave2" / "l1_active"),
                            "pcp_level": "L1",
                            "pcp_role": "coordinator",
                        }
                    ],
                },
                encoding="utf-8-sig",
            )

            # DONE file without conversation_id.
            self._write_json(
                ops / "wave1" / "orphan" / "DONE.json",
                {
                    "slot": "orphan_slot",
                    "status": "completed",
                    "completed_utc": "2026-12-19T01:00:00Z",
                },
                encoding="utf-8-sig",
            )

            report = rsi_metrics.build_report(ops)
            self.assertTrue(any("malformed_json" in w for w in report["discovery"]["warnings"]))
            self.assertTrue(any("missing_conversation_id" in w for w in report["discovery"]["warnings"]))

            w2 = report["waves"]["wave2"]
            self.assertEqual(w2["conversations_total"], 1)
            self.assertEqual(w2["completed_done_count"], 0)
            self.assertIsNone(w2["wall_clock_seconds"])
            self.assertIsNone(w2["parallelism_factor"])
            self.assertTrue(any(r["category"] == "in_progress" for r in report["recommendations"]))

    def test_cli_json_markdown_out_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops_cli"
            ops.mkdir()
            self._write_json(
                ops / "MANIFEST_WAVE1.json",
                {
                    "project_id": "p",
                    "conversations": [
                        {
                            "slot": "s1",
                            "conversation_id": "cid-1",
                            "effective_model_arg": "gemini-helium-high",
                            "launch_utc": "2026-12-19T01:00:00Z",
                            "output_dir": str(ops / "wave1" / "s1"),
                            "pcp_level": "L2",
                            "pcp_role": "builder",
                        }
                    ],
                },
            )
            self._write_json(
                ops / "wave1" / "s1" / "DONE.json",
                {
                    "slot": "s1",
                    "status": "completed",
                    "conversation_id": "cid-1",
                    "completed_utc": "2026-12-19T01:02:00Z",
                },
            )

            # --json stdout.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["waves"]["wave1"]["wall_clock_seconds"], 120.0)

            # --markdown --out file.
            out_md = Path(tmp) / "reports" / "rsi.md"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rsi_metrics.main(["--ops-dir", str(ops), "--markdown", "--out", str(out_md)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_md.exists())
            self.assertIn("Fractalpus RSI Telemetry Report", out_md.read_text(encoding="utf-8"))

            # Missing --ops-dir path -> exit 2.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = rsi_metrics.main(["--ops-dir", str(Path(tmp) / "does_not_exist")])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
