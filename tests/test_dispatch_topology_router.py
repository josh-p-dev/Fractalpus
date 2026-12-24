"""Unit tests for scripts/dispatch_topology_router.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "dispatch_topology_router.py"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import dispatch_topology_router as dtr  # noqa: E402


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class TestDispatchTopologyRouter(unittest.TestCase):
    def test_single_file_low_coupling_prefers_flat_dag(self) -> None:
        res = dtr.predict_topology(
            {
                "files": 1,
                "shared_contracts": 0,
                "prior_art_hit": True,
                "estimated_steps": 6,
                "risk": "low",
            }
        )
        self.assertEqual(res["topology"], "flat_dag_successor")
        self.assertEqual(res["sample_size_honesty"], "low_confidence_few_samples")
        self.assertGreaterEqual(res["prediction_overhead_ms"], 0.0)
        self.assertIn("flat_dag_successor", res["rationale"])

    def test_high_coupling_multi_contract_prefers_heterarchy_or_4tier(self) -> None:
        res_peer = dtr.predict_topology(
            {
                "files": 8,
                "shared_contracts": 3,
                "prior_art_hit": False,
                "estimated_steps": 25,
                "risk": "medium",
            }
        )
        self.assertIn(res_peer["topology"], {"heterarchy", "fractalpus_4tier"})
        self.assertEqual(res_peer["topology"], "heterarchy")

        res_high_risk = dtr.predict_topology(
            {
                "files": 8,
                "shared_contracts": 3,
                "prior_art_hit": False,
                "estimated_steps": 50,
                "risk": "high",
            }
        )
        self.assertEqual(res_high_risk["topology"], "fractalpus_4tier")

    def test_zero_leakage_rejects_post_hoc_fields_in_predict(self) -> None:
        for field in ("elapsed_seconds", "winner", "rank", "outcomes", "pass_rate", "regret_seconds"):
            with self.assertRaises(dtr.LeakageError):
                dtr.predict_topology({"files": 1, field: 103.6})

        proc = _run_cli(
            "predict",
            "--features-json",
            json.dumps({"files": 1, "elapsed_seconds": 103.6}),
            "--json",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("zero-leakage violation", proc.stderr)

    def test_zero_leakage_rejects_unexpected_cli_flag_in_predict(self) -> None:
        proc = _run_cli("predict", "--files", "1", "--elapsed-seconds", "103.6")
        self.assertNotEqual(proc.returncode, 0)

    def test_zero_leakage_rejects_post_hoc_fields_in_record_features(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            with self.assertRaises(dtr.LeakageError):
                dtr.record_outcome(
                    ledger,
                    task_id="bad-1",
                    features={"files": 1, "winner": "flat_dag_successor"},
                    outcomes={"flat_dag_successor": 10.0},
                )
            self.assertFalse(ledger.exists())

    def test_record_and_evaluate_regret_on_1413(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "races.jsonl"
            entry = dtr.record_outcome(
                ledger,
                task_id="1413",
                features={
                    "files": 1,
                    "shared_contracts": 0,
                    "prior_art_hit": True,
                    "estimated_steps": 8,
                    "risk": "low",
                },
                outcomes={
                    "flat_dag_successor": 103.6,
                    "fractalpus_4tier": 152.39,
                    "heterarchy": 222.268,
                },
            )
            self.assertEqual(entry["winner"], "flat_dag_successor")
            self.assertEqual(entry["outcomes"]["flat_dag_successor"]["rank"], 1)
            self.assertEqual(entry["outcomes"]["fractalpus_4tier"]["rank"], 2)
            self.assertEqual(entry["outcomes"]["heterarchy"]["rank"], 3)

            report = dtr.evaluate_ledger(ledger)
            self.assertEqual(report["total_races"], 1)
            self.assertEqual(report["hit_rate"], 1.0)
            self.assertEqual(report["avg_regret_seconds"], 0.0)
            self.assertEqual(report["per_topology_wins"]["flat_dag_successor"], 1)
            self.assertEqual(report["sample_size_honesty"], "low_confidence_few_samples")

    def test_coupled_medium_risk_prefers_4tier_and_2race_eval(self) -> None:
        race2_features = {
            "files": 2,
            "shared_contracts": 1,
            "prior_art_hit": True,
            "estimated_steps": 15,
            "risk": "medium",
        }
        pred = dtr.predict_topology(race2_features)
        self.assertEqual(pred["topology"], "fractalpus_4tier")
        self.assertEqual(pred["rule_id"], "rule_coupled_medium_risk_4tier")
        self.assertLessEqual(pred["confidence"], 0.65)
        self.assertEqual(pred["sample_size_honesty"], "low_confidence_few_samples")

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "races_2.jsonl"
            dtr.record_outcome(
                ledger,
                task_id="1413",
                features={
                    "files": 1,
                    "shared_contracts": 0,
                    "prior_art_hit": True,
                    "estimated_steps": 10,
                    "risk": "low",
                },
                outcomes={
                    "flat_dag_successor": 103.6,
                    "fractalpus_4tier": 152.39,
                    "heterarchy": 222.268,
                },
            )
            dtr.record_outcome(
                ledger,
                task_id="1430",
                features=race2_features,
                outcomes={
                    "fractalpus_4tier": 35.94,
                    "heterarchy": 38.84,
                    "flat_dag_successor": 49.00,
                },
            )

            report = dtr.evaluate_ledger(ledger)
            self.assertEqual(report["total_races"], 2)
            self.assertEqual(report["hit_rate"], 1.0)
            self.assertEqual(report["avg_regret_seconds"], 0.0)
            self.assertEqual(report["sample_size_honesty"], "low_confidence_few_samples")
            self.assertEqual(
                report["per_topology_wins"],
                {
                    "flat_dag_successor": 1,
                    "fractalpus_4tier": 1,
                    "heterarchy": 0,
                },
            )

    def test_sample_size_honesty_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            for i in range(9):
                dtr.record_outcome(
                    ledger,
                    task_id=f"r-{i}",
                    features={"files": 1, "shared_contracts": 0, "risk": "low"},
                    outcomes={"flat_dag_successor": 100.0 + i, "fractalpus_4tier": 150.0},
                )
            recs_9 = dtr.load_ledger(ledger)
            self.assertEqual(
                dtr.predict_topology({"files": 1}, ledger_records=recs_9)["sample_size_honesty"],
                "low_confidence_few_samples",
            )

            dtr.record_outcome(
                ledger,
                task_id="r-9",
                features={"files": 1, "shared_contracts": 0, "risk": "low"},
                outcomes={"flat_dag_successor": 110.0, "fractalpus_4tier": 150.0},
            )
            recs_10 = dtr.load_ledger(ledger)
            self.assertEqual(
                dtr.predict_topology({"files": 1}, ledger_records=recs_10)["sample_size_honesty"],
                "calibrated_sufficient_samples",
            )


if __name__ == "__main__":
    unittest.main()
