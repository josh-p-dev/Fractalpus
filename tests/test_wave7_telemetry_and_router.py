"""Combined Wave 7F test suite: routing bandit (#123), CLI UX (#124), and public hygiene (#125).

Run with:
    python -B -m pytest -q tests/test_wave7_telemetry_and_router.py
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import random
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from scripts import routing_bandit  # noqa: E402
import check_public_hygiene  # noqa: E402

ROUTING_BANDIT_PATH = Path(routing_bandit.__file__).resolve()
CLI_PATH = _SCRIPTS_DIR / "fractalpus_cli.py"

# ===========================================================================
# Slice 123: scripts/routing_bandit.py
# ===========================================================================

EXPECTED_VALID_TIERS = ("l0", "l1", "l2", "l3", "worker", "subagent", "peer_sniper")
EXPECTED_RECOMMEND_KEYS = {
    "recommended_tier",
    "confidence",
    "sample_count",
    "shadow_mode",
    "tier_scores",
    "reason",
}
EXPECTED_RISK_KEYS = {
    "risk_score",
    "escalate",
    "escalation_target",
    "matched_rules",
    "reason",
}
EXPECTED_SUMMARY_KEYS = {
    "ledger_path",
    "exists",
    "total_records",
    "valid_records",
    "skipped_lines",
    "overall_pass_first_try_rate",
    "avg_steps",
    "avg_token_estimate",
    "by_tier",
}
EXPECTED_TIER_SUMMARY_KEYS = {
    "count",
    "pass_first_try_rate",
    "avg_steps",
    "avg_token_estimate",
}


def _run_routing_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(ROUTING_BANDIT_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def _seed_records(
    ledger: Path,
    *,
    tier: str,
    passes: int,
    fails: int,
    steps: int = 12,
    tokens: int = 1000,
    features: dict[str, Any] | None = None,
) -> None:
    feat = features or {"domain": "scripts", "complexity": "medium", "file_count": 2, "diff_lines": 60}
    for _ in range(passes):
        routing_bandit.record_outcome(
            ledger,
            task_features=feat,
            model_tier=tier,
            pass_first_try=True,
            steps=steps,
            token_estimate=tokens,
        )
    for _ in range(fails):
        routing_bandit.record_outcome(
            ledger,
            task_features=feat,
            model_tier=tier,
            pass_first_try=False,
            steps=steps,
            token_estimate=tokens,
        )


# ---------------------------------------------------------------------------
# 1. Constants & Ledger (record_outcome, read_ledger)
# ---------------------------------------------------------------------------


class TestRoutingBanditLedger:
    def test_routing_bandit_constants(self) -> None:
        assert routing_bandit.DEFAULT_LEDGER_REL == ".ops/routing_ledger.jsonl"
        for tier in EXPECTED_VALID_TIERS:
            assert tier in routing_bandit.VALID_TIERS

    def test_routing_bandit_record_and_read_round_trip(self, tmp_path: Path) -> None:
        ledger = tmp_path / "nested" / "dir" / "routing_ledger.jsonl"
        assert not ledger.parent.exists()

        written = routing_bandit.record_outcome(
            ledger,
            task_features={
                "domain": "  Telemetry  ",
                "file_count": 3,
                "diff_lines": 120,
                "has_tests": True,
                "touches_hooks": False,
                "touches_schemas": True,
                "touches_auth": False,
                "touches_contracts": False,
                "complexity": "  HIGH ",
                "extra_flag": "ok",
            },
            model_tier="  Worker ",
            pass_first_try=True,
            steps=14,
            token_estimate=2500,
            issue=123,
            wave="wave7f",
            notes="clean first pass",
        )

        assert ledger.exists()
        assert written["model_tier"] == "worker"
        assert written["pass_first_try"] is True
        assert written["steps"] == 14
        assert written["token_estimate"] == 2500
        assert written["issue"] == 123
        assert written["wave"] == "wave7f"
        assert written["notes"] == "clean first pass"
        assert isinstance(written["timestamp"], str)
        assert "T" in written["timestamp"]
        assert written["timestamp"].endswith(("Z", "+00:00"))

        feat = written["task_features"]
        assert feat["domain"] == "telemetry"
        assert feat["complexity"] == "high"
        assert feat["file_count"] == 3
        assert feat["diff_lines"] == 120
        assert feat["has_tests"] is True
        assert feat["touches_schemas"] is True
        assert feat["touches_hooks"] is False

        records, skipped, exists = routing_bandit.read_ledger(ledger)
        assert exists is True
        assert skipped == 0
        assert len(records) == 1
        assert records[0]["model_tier"] == "worker"
        assert records[0]["pass_first_try"] is True
        assert records[0]["steps"] == 14
        assert records[0]["token_estimate"] == 2500
        assert records[0]["issue"] == 123
        assert records[0]["wave"] == "wave7f"
        assert records[0]["notes"] == "clean first pass"

    def test_routing_bandit_read_missing_file(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.jsonl"
        records, skipped, exists = routing_bandit.read_ledger(missing)
        assert records == []
        assert skipped == 0
        assert exists is False

    def test_routing_bandit_read_utf8_sig_bom(self, tmp_path: Path) -> None:
        ledger = tmp_path / "bom.jsonl"
        entry = {
            "timestamp": "2026-12-19T06:00:00Z",
            "task_features": {"domain": "docs", "file_count": 1, "diff_lines": 10},
            "model_tier": "worker",
            "pass_first_try": True,
            "steps": 5,
            "token_estimate": 400,
        }
        ledger.write_text(json.dumps(entry) + "\n", encoding="utf-8-sig")

        records, skipped, exists = routing_bandit.read_ledger(ledger)
        assert exists is True
        assert skipped == 0
        assert len(records) == 1
        assert records[0]["model_tier"] == "worker"

    def test_routing_bandit_read_skips_blank_corrupt_and_invalid_lines(self, tmp_path: Path) -> None:
        ledger = tmp_path / "messy.jsonl"
        valid_entry = {
            "timestamp": "2026-12-19T06:00:00Z",
            "task_features": {"domain": "scripts", "file_count": 2, "diff_lines": 30},
            "model_tier": "l2",
            "pass_first_try": True,
            "steps": 10,
            "token_estimate": 900,
        }
        bad_lines = [
            "{truncated json",
            "[1, 2, 3]",
            '"just a string"',
            "42",
            json.dumps({**valid_entry, "model_tier": "unknown_tier"}),
            json.dumps({**valid_entry, "pass_first_try": "true"}),
            json.dumps({**valid_entry, "steps": -5}),
            json.dumps({**valid_entry, "steps": True}),
            '{"timestamp": "2026-12-19T06:00:00Z", "model_tier": "worker", "pass_first_try": true, "steps": NaN, "token_estimate": 0, "task_features": {}}',
        ]
        lines = ["", "   ", json.dumps(valid_entry), "", *bad_lines, "\t", json.dumps(valid_entry)]
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

        records, skipped, exists = routing_bandit.read_ledger(ledger)
        assert exists is True
        assert len(records) == 2
        assert skipped == len(bad_lines)


# ---------------------------------------------------------------------------
# 2. Input Validation
# ---------------------------------------------------------------------------


class TestRoutingBanditValidation:
    @pytest.mark.parametrize("bad_tier", ["", "   ", "l4", "gpt-5", "unknown", None, 123])
    def test_routing_bandit_invalid_tier_raises(self, tmp_path: Path, bad_tier: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={},
                model_tier=bad_tier,
                pass_first_try=True,
            )

    @pytest.mark.parametrize("bad_pass", [1, 0, "true", "false", None, []])
    def test_routing_bandit_non_bool_pass_first_try_raises(self, tmp_path: Path, bad_pass: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={},
                model_tier="worker",
                pass_first_try=bad_pass,
            )

    @pytest.mark.parametrize("bad_num", [-1, True, False, float("nan"), float("inf"), float("-inf"), "5", 1.5])
    def test_routing_bandit_invalid_steps_raises(self, tmp_path: Path, bad_num: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={},
                model_tier="worker",
                pass_first_try=True,
                steps=bad_num,
            )

    @pytest.mark.parametrize("bad_num", [-10, True, False, float("nan"), float("inf"), "100", 2.7])
    def test_routing_bandit_invalid_token_estimate_raises(self, tmp_path: Path, bad_num: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={},
                model_tier="worker",
                pass_first_try=True,
                token_estimate=bad_num,
            )

    @pytest.mark.parametrize("feature_key", ["file_count", "diff_lines"])
    @pytest.mark.parametrize("bad_num", [-1, True, float("nan"), float("inf"), "3"])
    def test_routing_bandit_invalid_feature_counts_raise(
        self, tmp_path: Path, feature_key: str, bad_num: Any
    ) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={feature_key: bad_num},
                model_tier="worker",
                pass_first_try=True,
            )

    @pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
    def test_routing_bandit_non_finite_extra_feature_raises(self, tmp_path: Path, bad_float: float) -> None:
        with pytest.raises(ValueError):
            routing_bandit.record_outcome(
                tmp_path / "ledger.jsonl",
                task_features={"custom_metric": bad_float},
                model_tier="worker",
                pass_first_try=True,
            )

    @pytest.mark.parametrize("bad_min", [-1, True, False, float("nan"), float("inf"), "5", 2.5])
    def test_routing_bandit_invalid_min_samples_raises(self, tmp_path: Path, bad_min: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.recommend_tier(tmp_path / "ledger.jsonl", {}, min_samples=bad_min)


# ---------------------------------------------------------------------------
# 3. PILOT-Lite Shadow Router (recommend_tier)
# ---------------------------------------------------------------------------


class TestRoutingBanditRecommendTier:
    def test_routing_bandit_recommend_sparse_fallback_respects_min_samples(self, tmp_path: Path) -> None:
        ledger = tmp_path / "sparse.jsonl"
        _seed_records(ledger, tier="worker", passes=4, fails=0, steps=5, tokens=200)

        rec = routing_bandit.recommend_tier(
            ledger,
            {"domain": "scripts", "complexity": "medium"},
            min_samples=5,
            default_tier="l2",
        )
        assert set(rec.keys()) == EXPECTED_RECOMMEND_KEYS
        assert rec["recommended_tier"] == "l2"
        assert rec["shadow_mode"] is True
        assert 0.0 <= rec["confidence"] <= 1.0
        assert isinstance(rec["sample_count"], int)
        assert rec["sample_count"] < 5
        assert isinstance(rec["tier_scores"], dict)
        assert isinstance(rec["reason"], str) and len(rec["reason"]) > 0

    def test_routing_bandit_recommend_deterministic(self, tmp_path: Path) -> None:
        ledger = tmp_path / "det.jsonl"
        _seed_records(ledger, tier="worker", passes=8, fails=1, steps=12, tokens=1000)
        _seed_records(ledger, tier="l2", passes=7, fails=2, steps=24, tokens=3000)

        features = {"domain": "scripts", "complexity": "medium", "file_count": 2, "diff_lines": 60}
        first = routing_bandit.recommend_tier(ledger, features, min_samples=5)
        second = routing_bandit.recommend_tier(ledger, features, min_samples=5)
        assert first == second
        assert first["shadow_mode"] is True

    def test_routing_bandit_recommend_prefers_higher_passing_cheaper_tier(self, tmp_path: Path) -> None:
        ledger_quality = tmp_path / "quality.jsonl"
        _seed_records(ledger_quality, tier="worker", passes=10, fails=0, steps=10, tokens=800)
        _seed_records(ledger_quality, tier="l2", passes=2, fails=8, steps=30, tokens=4000)

        rec_q = routing_bandit.recommend_tier(
            ledger_quality,
            {"domain": "scripts", "complexity": "medium", "file_count": 2, "diff_lines": 60},
            min_samples=5,
        )
        assert rec_q["recommended_tier"] == "worker"
        assert rec_q["shadow_mode"] is True

        ledger_cost = tmp_path / "cost.jsonl"
        _seed_records(ledger_cost, tier="worker", passes=10, fails=0, steps=10, tokens=800)
        _seed_records(ledger_cost, tier="l2", passes=10, fails=0, steps=80, tokens=16000)

        rec_c = routing_bandit.recommend_tier(
            ledger_cost,
            {"domain": "scripts", "complexity": "medium", "file_count": 2, "diff_lines": 60},
            min_samples=5,
        )
        assert rec_c["recommended_tier"] == "worker"
        assert rec_c["shadow_mode"] is True

    def test_routing_bandit_recommend_escalates_when_worker_fails(self, tmp_path: Path) -> None:
        ledger = tmp_path / "escalate.jsonl"
        _seed_records(ledger, tier="worker", passes=1, fails=9, steps=10, tokens=800)
        _seed_records(ledger, tier="l2", passes=10, fails=0, steps=25, tokens=3500)

        rec = routing_bandit.recommend_tier(
            ledger,
            {"domain": "scripts", "complexity": "medium", "file_count": 2, "diff_lines": 60},
            min_samples=5,
        )
        assert rec["recommended_tier"] == "l2"
        assert rec["shadow_mode"] is True

    def test_routing_bandit_recommend_prefers_feature_matching_records(self, tmp_path: Path) -> None:
        ledger = tmp_path / "features.jsonl"
        docs_feat = {"domain": "docs", "complexity": "low", "touches_hooks": False, "file_count": 1, "diff_lines": 20}
        hook_feat = {"domain": "hooks", "complexity": "high", "touches_hooks": True, "file_count": 3, "diff_lines": 120}

        _seed_records(ledger, tier="worker", passes=20, fails=0, steps=8, tokens=500, features=docs_feat)
        _seed_records(ledger, tier="worker", passes=1, fails=7, steps=12, tokens=1000, features=hook_feat)
        _seed_records(ledger, tier="l2", passes=8, fails=0, steps=20, tokens=2500, features=hook_feat)

        rec = routing_bandit.recommend_tier(ledger, hook_feat, min_samples=5)
        assert rec["recommended_tier"] == "l2"
        assert rec["shadow_mode"] is True


# ---------------------------------------------------------------------------
# 4. SWE-Verifier-Lite Diff Risk Gate (score_diff_risk)
# ---------------------------------------------------------------------------


class TestRoutingBanditScoreDiffRisk:
    @pytest.mark.parametrize(
        ("files", "diff_lines"),
        [
            (["README.md", "docs/guide.md"], 40),
            (["tests/test_example.py"], 80),
            (["scripts/helper_util.py", "styles/main.css"], 35),
            (["docs/release_notes.md"], 600),
        ],
    )
    def test_routing_bandit_routine_diffs_do_not_escalate(self, files: list[str], diff_lines: int) -> None:
        res = routing_bandit.score_diff_risk(files, diff_lines=diff_lines)
        assert set(res.keys()) == EXPECTED_RISK_KEYS
        assert 0.0 <= res["risk_score"] < 0.50
        assert res["escalate"] is False
        assert res["escalation_target"] is None
        assert isinstance(res["matched_rules"], list)
        assert isinstance(res["reason"], str) and len(res["reason"]) > 0

    @pytest.mark.parametrize(
        "path",
        [
            "schemas/config_schema.json",
            "fractalpus.config.json",
            "pyproject.toml",
            "scripts/org_bus.py",
            "org_bus.py",
        ],
    )
    def test_routing_bandit_elevated_diffs_escalate_to_l2(self, path: str) -> None:
        res = routing_bandit.score_diff_risk([path], diff_lines=25)
        assert set(res.keys()) == EXPECTED_RISK_KEYS
        assert 0.0 <= res["risk_score"] <= 1.0
        assert res["escalate"] is True
        assert res["escalation_target"] == "l2"
        assert len(res["matched_rules"]) >= 1

    @pytest.mark.parametrize(
        "path",
        [
            "hooks/pre_commit.py",
            "pkg/hooks/guard.py",
            "scripts/auth_flow.py",
            "scripts/token_store.py",
            "config/secret_loader.py",
            "scripts/credential_check.py",
            "scripts/repo_hygiene.py",
            "scripts/security_audit.py",
            "AGENTS.md",
            "sub/AGENTS.md",
            "pcp/levels/l1.md",
            "pkg/pcp/levels/l2.md",
        ],
    )
    def test_routing_bandit_critical_diffs_escalate_to_peer_sniper(self, path: str) -> None:
        res = routing_bandit.score_diff_risk([path], diff_lines=15)
        assert set(res.keys()) == EXPECTED_RISK_KEYS
        assert 0.0 <= res["risk_score"] <= 1.0
        assert res["escalate"] is True
        assert res["escalation_target"] == "peer_sniper"
        assert len(res["matched_rules"]) >= 1

    def test_routing_bandit_windows_backslash_normalization(self) -> None:
        res_hook = routing_bandit.score_diff_risk([r"hooks\pre_commit.py"])
        assert res_hook["escalate"] is True
        assert res_hook["escalation_target"] == "peer_sniper"

        res_pcp = routing_bandit.score_diff_risk([r".\pcp\levels\l1.md"])
        assert res_pcp["escalate"] is True
        assert res_pcp["escalation_target"] == "peer_sniper"

        res_bus = routing_bandit.score_diff_risk([r".\scripts\org_bus.py"])
        assert res_bus["escalate"] is True
        assert res_bus["escalation_target"] == "l2"

    def test_routing_bandit_synthetic_100_diff_calibration(self) -> None:
        routine_commits = [
            ([f"docs/page_{i}.md"], 20 + (i % 40)) for i in range(32)
        ] + [
            ([f"tests/test_mod_{i}.py"], 30 + (i % 50)) for i in range(32)
        ] + [
            ([f"scripts/feature_{i}.py"], 15 + (i % 60)) for i in range(32)
        ]
        risk_commits = [
            (["hooks/pre_invoke.py"], 20),
            (["scripts/auth_helper.py"], 30),
            (["schemas/output_schema.json"], 25),
            (["AGENTS.md"], 10),
        ]
        assert len(routine_commits) == 96
        assert len(risk_commits) == 4

        routine_escalations = sum(
            1 for files, lines in routine_commits if routing_bandit.score_diff_risk(files, diff_lines=lines)["escalate"]
        )
        risk_escalations = sum(
            1 for files, lines in risk_commits if routing_bandit.score_diff_risk(files, diff_lines=lines)["escalate"]
        )
        total_rate = (routine_escalations + risk_escalations) / 100.0

        assert routine_escalations == 0
        assert risk_escalations == 4
        assert total_rate < 0.05

    def test_routing_bandit_diff_text_counting_and_patterns(self) -> None:
        routine_patch = "\n".join([
            "--- a/scripts/calc.py",
            "+++ b/scripts/calc.py",
            "@@ -1,2 +1,3 @@",
            "-def add(a, b): return a + b",
            "+def add(a: int, b: int) -> int:",
            "+    return a + b",
        ])
        res_clean = routing_bandit.score_diff_risk(["scripts/calc.py"], diff_text=routine_patch)
        assert res_clean["escalate"] is False
        assert res_clean["escalation_target"] is None

        risky_patch = "\n".join([
            "--- a/scripts/runner.py",
            "+++ b/scripts/runner.py",
            "+import subprocess",
            "+eval(user_input)",
            "+cmd = 'rm -rf /tmp/foo --no-verify'",
        ])
        res_risky = routing_bandit.score_diff_risk(["scripts/runner.py"], diff_text=risky_patch)
        assert res_risky["risk_score"] > res_clean["risk_score"]
        assert len(res_risky["matched_rules"]) >= 1

    @pytest.mark.parametrize("bad_lines", [-1, True, False, float("nan"), float("inf"), "10"])
    def test_routing_bandit_score_diff_invalid_diff_lines_raises(self, bad_lines: Any) -> None:
        with pytest.raises(ValueError):
            routing_bandit.score_diff_risk(["README.md"], diff_lines=bad_lines)


# ---------------------------------------------------------------------------
# 5. Summary API (summarize_ledger, format_summary_text)
# ---------------------------------------------------------------------------


class TestRoutingBanditSummary:
    def test_routing_bandit_summary_missing_ledger(self, tmp_path: Path) -> None:
        summary = routing_bandit.summarize_ledger(tmp_path / "missing.jsonl")
        assert set(summary.keys()) == EXPECTED_SUMMARY_KEYS
        assert summary["exists"] is False
        assert summary["total_records"] == 0
        assert summary["valid_records"] == 0
        assert summary["skipped_lines"] == 0
        assert summary["overall_pass_first_try_rate"] == 0.0
        assert summary["avg_steps"] == 0.0
        assert summary["avg_token_estimate"] == 0.0
        assert summary["by_tier"] == {}

    def test_routing_bandit_summary_empty_ledger(self, tmp_path: Path) -> None:
        ledger = tmp_path / "empty.jsonl"
        ledger.write_text("\n  \n", encoding="utf-8")
        summary = routing_bandit.summarize_ledger(ledger)
        assert set(summary.keys()) == EXPECTED_SUMMARY_KEYS
        assert summary["exists"] is True
        assert summary["valid_records"] == 0
        assert summary["skipped_lines"] == 0
        assert summary["overall_pass_first_try_rate"] == 0.0
        assert summary["avg_steps"] == 0.0
        assert summary["avg_token_estimate"] == 0.0

    def test_routing_bandit_summary_multi_tier_and_skipped(self, tmp_path: Path) -> None:
        ledger = tmp_path / "multi.jsonl"
        _seed_records(ledger, tier="worker", passes=2, fails=0, steps=10, tokens=1000)
        _seed_records(ledger, tier="l2", passes=1, fails=1, steps=20, tokens=3000)
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write("{broken\n")
            fh.write("\n")
            fh.write('["not-a-dict"]\n')

        summary = routing_bandit.summarize_ledger(ledger)
        assert set(summary.keys()) == EXPECTED_SUMMARY_KEYS
        assert summary["exists"] is True
        assert summary["valid_records"] == 4
        assert summary["skipped_lines"] == 2
        assert summary["total_records"] == summary["valid_records"] + summary["skipped_lines"]
        assert summary["overall_pass_first_try_rate"] == pytest.approx(0.75)
        assert summary["avg_steps"] == pytest.approx(15.0)
        assert summary["avg_token_estimate"] == pytest.approx(2000.0)

        assert set(summary["by_tier"].keys()) == {"worker", "l2"}
        for tier_stats in summary["by_tier"].values():
            assert set(tier_stats.keys()) == EXPECTED_TIER_SUMMARY_KEYS
        assert summary["by_tier"]["worker"]["count"] == 2
        assert summary["by_tier"]["worker"]["pass_first_try_rate"] == pytest.approx(1.0)
        assert summary["by_tier"]["l2"]["count"] == 2
        assert summary["by_tier"]["l2"]["pass_first_try_rate"] == pytest.approx(0.5)

        text = routing_bandit.format_summary_text(summary)
        assert isinstance(text, str) and len(text.strip()) > 0
        assert "worker" in text
        assert "l2" in text
        assert "4" in text


# ---------------------------------------------------------------------------
# 6. CLI Subcommands
# ---------------------------------------------------------------------------


class TestRoutingBanditCLI:
    @pytest.mark.parametrize("cmd_args", [("--help",), ("summary", "--help"), ("record", "--help"), ("recommend", "--help"), ("score-diff", "--help")])
    def test_routing_bandit_cli_help_exits_zero(self, cmd_args: tuple[str, ...]) -> None:
        proc = _run_routing_cli(*cmd_args)
        assert proc.returncode == 0, proc.stderr
        assert "usage:" in proc.stdout.lower()

    def test_routing_bandit_cli_self_test_passes(self) -> None:
        proc = _run_routing_cli("--self-test")
        assert proc.returncode == 0, proc.stderr
        assert "PASS" in proc.stdout

    def test_routing_bandit_cli_record_summary_recommend_flow(self, tmp_path: Path) -> None:
        ledger = tmp_path / "cli_ledger.jsonl"
        rec_proc = _run_routing_cli(
            "record",
            "--ledger", str(ledger),
            "--tier", "worker",
            "--pass-first-try", "true",
            "--steps", "12",
            "--tokens", "900",
            "--features-json", json.dumps({"domain": "scripts", "complexity": "low", "file_count": 1, "diff_lines": 25}),
            "--issue", "123",
            "--wave", "wave7f",
            "--notes", "cli test",
            "--json",
        )
        assert rec_proc.returncode == 0, rec_proc.stderr
        recorded = json.loads(rec_proc.stdout)
        assert recorded["model_tier"] == "worker"
        assert recorded["pass_first_try"] is True

        sum_text = _run_routing_cli("summary", "--ledger", str(ledger))
        assert sum_text.returncode == 0, sum_text.stderr
        assert "worker" in sum_text.stdout

        sum_json = _run_routing_cli("summary", "--ledger", str(ledger), "--json")
        assert sum_json.returncode == 0, sum_json.stderr
        summary = json.loads(sum_json.stdout)
        assert set(summary.keys()) == EXPECTED_SUMMARY_KEYS
        assert summary["valid_records"] == 1

        adv_proc = _run_routing_cli(
            "recommend",
            "--ledger", str(ledger),
            "--features-json", json.dumps({"domain": "scripts", "complexity": "low"}),
            "--min-samples", "5",
            "--json",
        )
        assert adv_proc.returncode == 0, adv_proc.stderr
        advice = json.loads(adv_proc.stdout)
        assert set(advice.keys()) == EXPECTED_RECOMMEND_KEYS
        assert advice["shadow_mode"] is True

    def test_routing_bandit_cli_score_diff_files_and_diff_file(self, tmp_path: Path) -> None:
        res_files = _run_routing_cli("score-diff", "--files", "hooks/pre_commit.py", "--diff-lines", "10", "--json")
        assert res_files.returncode == 0, res_files.stderr
        data = json.loads(res_files.stdout)
        assert set(data.keys()) == EXPECTED_RISK_KEYS
        assert data["escalate"] is True
        assert data["escalation_target"] == "peer_sniper"

        patch_file = tmp_path / "routine.diff"
        patch_file.write_text("--- a/README.md\n+++ b/README.md\n+hello world\n", encoding="utf-8")
        res_diff = _run_routing_cli("score-diff", "--files", "README.md", "--diff-file", str(patch_file), "--json")
        assert res_diff.returncode == 0, res_diff.stderr
        diff_data = json.loads(res_diff.stdout)
        assert set(diff_data.keys()) == EXPECTED_RISK_KEYS
        assert diff_data["escalate"] is False
        assert diff_data["escalation_target"] is None

    @pytest.mark.parametrize(
        "bad_args",
        [
            ("record", "--tier", "bogus", "--pass-first-try", "true"),
            ("record", "--tier", "worker", "--pass-first-try", "true", "--features-json", "{bad json"),
            ("record", "--tier", "worker", "--pass-first-try", "true", "--steps", "-1"),
            ("score-diff", "--files", "README.md", "--diff-lines", "NaN"),
            ("score-diff", "--diff-file", "does_not_exist_12345.diff"),
        ],
    )
    def test_routing_bandit_cli_invalid_args_exit_two(self, bad_args: tuple[str, ...]) -> None:
        proc = _run_routing_cli(*bad_args)
        assert proc.returncode == 2, f"Expected exit 2 for {bad_args}, got {proc.returncode}: {proc.stderr}"


# ===========================================================================
# Slice 124: CLI UX & Astra Bucket A-CLI (scripts/fractalpus_cli.py)
# ===========================================================================


try:
    from scripts._sibling_loader import load_sibling_module
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _helper_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    _spec = _importlib_util.spec_from_file_location("_sibling_loader_fallback", _helper_path)
    assert _spec is not None and _spec.loader is not None
    _mod = _importlib_util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)
    load_sibling_module = _mod.load_sibling_module


def _load_cli_module() -> Any:
    return load_sibling_module(
        CLI_PATH.stem,
        base_dir=CLI_PATH.parent,
        cache_name="_fractalpus_cli_w7f_124",
    )


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_BANNED_MODELS", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    return _load_cli_module()


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _make_fake_plugin_root(
    base: Path,
    *,
    version: str = "1.2.3",
    banned_universal: list[str] | None = None,
    include_templates: tuple[str, ...] = (
        "MISSION.json.tmpl",
        "CURRENT.md.tmpl",
        "AGENTS.project.md.tmpl",
    ),
) -> Path:
    root = base / "plugin_root"
    root.mkdir(parents=True, exist_ok=True)
    _write_json(root / "plugin.json", {"name": "fractalpus", "version": version})
    _write_json(
        root / "fractalpus.config.json",
        {
            "schema_version": "1.0",
            "models": {
                "l0": "gemini-4-neon-high",
                "l1": "gemini-4-neon-medium",
                "l2": "gemini-helium-high",
                "l3": "gemini-helium-medium",
                "l3_subagent": "gemini-helium-low",
                "worker": "gemini-helium-medium",
                "subagent": "gemini-helium-medium",
                "peer_sniper": "gpt-6.3-astra",
            },
            "banned_models": {
                "universal_substrings": list(banned_universal or []),
                "child_only_substrings": [],
            },
        },
    )
    tmpl_dir = root / "templates"
    tmpl_dir.mkdir(parents=True, exist_ok=True)
    for name in include_templates:
        (tmpl_dir / name).write_text(f"# {name}\n{{{{PROJECT_NAME}}}}\n", encoding="utf-8")
    return root


def _find_check(result: dict[str, Any], name: str) -> dict[str, str]:
    for item in result.get("checks") or []:
        if item.get("name") == name:
            return item
    raise AssertionError(f"Check {name!r} not found in {[c.get('name') for c in result.get('checks') or []]}")


# ---------------------------------------------------------------------------
# 1. CLI Wiring & Slimming
# ---------------------------------------------------------------------------


def test_cli_w7f_train_passthrough_forwards_args_and_exit_code(
    cli: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []

    fake_train = types.SimpleNamespace(
        main=lambda argv=None: (captured.extend(list(argv or [])), 7)[1]
    )
    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_train if name == "merge_train" else None,
    )

    rc = cli.main(["train", "--repo", "josh-p-dev/Fractalpus", "--dry-run"])
    assert rc == 7
    assert captured == ["--repo", "josh-p-dev/Fractalpus", "--dry-run"]


def test_cli_w7f_train_missing_module_errors_cleanly(
    cli: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_load_script_module", lambda name, plugin_root=None: None)

    rc = cli.main(["train", "--status"])
    err = capsys.readouterr().err
    assert rc != 0
    assert "merge_train" in err.lower() or "unavailable" in err.lower() or "missing" in err.lower()


def test_cli_w7f_metrics_routing_text_and_json(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    ledger.write_text(
        json.dumps({"role": "builder", "model": "gemini-helium-medium", "reward": 1.0}) + "\n",
        encoding="utf-8",
    )

    seen_calls: list[list[str]] = []

    def _fake_routing_main(argv: list[str] | None = None) -> int:
        args_list = list(argv or [])
        seen_calls.append(args_list)
        if "--json" in args_list:
            print(json.dumps({"ledger": str(ledger), "arms": [{"model": "gemini-helium-medium"}]}))
        else:
            print(f"Routing summary for {ledger}")
        return 0

    fake_routing = types.SimpleNamespace(main=_fake_routing_main)
    orig_loader = cli._load_script_module
    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_routing
        if name == "routing_bandit"
        else orig_loader(name, plugin_root=plugin_root),
    )

    rc_text = cli.main(["metrics", "--routing", "--ledger", str(ledger)])
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert "routing" in out_text.lower() or str(ledger) in out_text

    rc_json = cli.main(["metrics", "--routing", "--ledger", str(ledger), "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert isinstance(payload, dict)
    assert any("--ledger" in call and str(ledger) in call for call in seen_calls)
    assert any("--json" in call for call in seen_calls)


def test_cli_w7f_metrics_routing_missing_module_text_and_json(
    cli: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "_load_script_module", lambda name, plugin_root=None: None)

    rc_text = cli.main(["metrics", "--routing"])
    cap_text = capsys.readouterr()
    assert rc_text != 0
    assert cap_text.err.strip()

    rc_json = cli.main(["metrics", "--routing", "--json"])
    cap_json = capsys.readouterr()
    assert rc_json != 0
    payload = json.loads(cap_json.out)
    assert "error" in payload


def test_cli_w7f_metrics_forwards_min_samples_and_self_test(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[str] = []
    fake_metrics = types.SimpleNamespace(
        main=lambda argv=None: (captured.extend(list(argv or [])), 0)[1]
    )
    monkeypatch.setattr(cli, "_try_load_rsi_metrics_module", lambda: fake_metrics)

    rc = cli.main(
        ["metrics", "--ops-dir", str(tmp_path), "--min-samples", "5", "--self-test", "--json"]
    )
    assert rc == 0
    assert "--ops-dir" in captured and str(tmp_path) in captured
    assert "--min-samples" in captured and "5" in captured
    assert "--self-test" in captured
    assert "--json" in captured


# ---------------------------------------------------------------------------
# 2. Astra Bucket A-CLI
# ---------------------------------------------------------------------------


def test_cli_w7f_p1_a6_copy_excludes_artifacts_and_envs(cli: Any, tmp_path: Path) -> None:
    expected_dirs = (".ops", "dist", "build", "node_modules", ".tmp", "venv")
    for name in expected_dirs:
        assert name in cli._COPY_EXCLUDED_DIR_NAMES, f"missing {name} in _COPY_EXCLUDED_DIR_NAMES"
        assert name in cli._COPY_IGNORE_PATTERNS, f"missing {name} in _COPY_IGNORE_PATTERNS"
    for pat in ("*.pyo", "*.pyd"):
        assert pat in cli._COPY_IGNORE_PATTERNS, f"missing {pat} in _COPY_IGNORE_PATTERNS"

    src = tmp_path / "src_plugin"
    src.mkdir()
    _write_json(src / "plugin.json", {"name": "fractalpus", "version": "1.0.0"})
    (src / "keep.txt").write_text("ok", encoding="utf-8")
    for d in expected_dirs:
        sub = src / d
        sub.mkdir()
        (sub / "junk.txt").write_text("skip", encoding="utf-8")
    (src / "compiled.pyo").write_bytes(b"x")
    (src / "native.pyd").write_bytes(b"y")

    dst = tmp_path / "plugins" / "fractalpus"
    ok, mode, _msg = cli._install_plugin_target(src, dst, "copy", force=False)
    assert ok is True
    assert mode == "copy"
    assert (dst / "keep.txt").is_file()
    for d in expected_dirs:
        assert not (dst / d).exists(), f"excluded dir {d} was copied!"
    assert not (dst / "compiled.pyo").exists()
    assert not (dst / "native.pyd").exists()


@pytest.mark.parametrize(
    "missing_tmpl",
    ("MISSION.json.tmpl", "CURRENT.md.tmpl", "AGENTS.project.md.tmpl"),
)
def test_cli_w7f_p1_a7_cmd_init_fails_on_missing_templates(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing_tmpl: str,
) -> None:
    all_tmpls = ("MISSION.json.tmpl", "CURRENT.md.tmpl", "AGENTS.project.md.tmpl")
    keep = tuple(t for t in all_tmpls if t != missing_tmpl)
    fake_root = _make_fake_plugin_root(tmp_path, include_templates=keep)
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))

    repo_dir = tmp_path / "target_repo"
    rc = cli.main(["init", str(repo_dir)])
    err = capsys.readouterr().err
    assert rc != 0
    assert missing_tmpl in err or "template" in err.lower()


def test_cli_w7f_p1_a8_upgrade_from_github_no_lockfile_on_migration_error(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path)
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    repo_dir = tmp_path / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    sha = "a" * 40
    monkeypatch.setattr(
        cli,
        "_resolve_github_ref",
        lambda slug, ref: {"ok": True, "commit_sha": sha, "repo": slug, "ref": ref},
    )
    monkeypatch.setattr(cli, "_pip_install_from_github", lambda spec, **kw: (True, "ok"))
    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kw: {"status": "up_to_date", "changed": False, "reason": "ok"},
    )
    fake_mig = types.SimpleNamespace(
        run_repo_upgrade=lambda **kw: {
            "changed": False,
            "config": {"status": "error", "error": "corrupt config"},
            "agents_md": {"status": "ok"},
        }
    )
    monkeypatch.setattr(cli, "_try_load_migrations_module", lambda: fake_mig)

    rc = cli.main(
        [
            "upgrade",
            "--from-github",
            "--repo",
            str(repo_dir),
            "--plugins-dir",
            str(plugins_dir),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload.get("lockfile_written") is False
    assert not (repo_dir / ".ops" / "fractalpus.lock.json").exists()


def test_cli_w7f_p1_a8_upgrade_from_github_all_repos(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path)
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    good_repo = tmp_path / "good_repo"
    bad_repo = tmp_path / "bad_repo"
    (good_repo / ".ops").mkdir(parents=True)
    (bad_repo / ".ops").mkdir(parents=True)
    _write_json(good_repo / ".ops" / "fractalpus.json", {"schema_version": "1.0"})

    sha = "b" * 40
    monkeypatch.setattr(
        cli,
        "_resolve_github_ref",
        lambda slug, ref: {"ok": True, "commit_sha": sha, "repo": slug, "ref": ref},
    )
    monkeypatch.setattr(cli, "_pip_install_from_github", lambda spec, **kw: (True, "ok"))
    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kw: {"status": "up_to_date", "changed": False, "reason": "ok"},
    )
    monkeypatch.setattr(
        cli,
        "_run_doctor_subprocess",
        lambda repo_dir, plugins_dir: {"ok": True, "checks": []},
    )

    def _run_repo_upgrade(*, repo_dir: Path, **kw: Any) -> dict[str, Any]:
        if repo_dir.resolve() == bad_repo.resolve():
            return {
                "changed": False,
                "config": {"status": "error", "error": "boom"},
                "agents_md": {"status": "ok"},
            }
        return {
            "changed": True,
            "config": {"status": "ok", "config_path": str(repo_dir / ".ops" / "fractalpus.json")},
            "agents_md": {"status": "ok"},
        }

    fake_mig = types.SimpleNamespace(
        run_repo_upgrade=_run_repo_upgrade,
        list_fleet_repos=lambda: {
            "registry_path": str(tmp_path / "fleet.json"),
            "repos": [
                {"name": "good", "path": str(good_repo), "exists": True},
                {"name": "bad", "path": str(bad_repo), "exists": True},
            ],
        },
    )
    monkeypatch.setattr(cli, "_try_load_migrations_module", lambda: fake_mig)

    rc = cli.main(
        [
            "upgrade",
            "--from-github",
            "--all-repos",
            "--plugins-dir",
            str(plugins_dir),
            "--json",
        ]
    )
    _out = capsys.readouterr().out
    assert rc == 1
    assert (good_repo / ".ops" / "fractalpus.lock.json").is_file()
    assert not (bad_repo / ".ops" / "fractalpus.lock.json").exists()


def test_cli_w7f_p2_fallback_default_config_keys(cli: Any) -> None:
    cfg = cli._FALLBACK_DEFAULT_CONFIG
    models = cfg["models"]
    for key in ("l3", "l3_subagent", "role_overrides"):
        assert key in models, f"missing models.{key}"

    assert "level:l3" in cfg["github"]["labels"]["level"]

    topo = cfg["topology"]
    assert "L3" in topo["fanout_law"]
    for key in (
        "max_parallel_l3_per_l2",
        "max_subagents_per_l3",
        "l2_direct_edit_soft_limit",
        "l2_enforce_mode",
    ):
        assert key in topo, f"missing topology.{key}"

    for top_key in ("planning", "routing", "chief_of_staff"):
        assert top_key in cfg, f"missing top-level {top_key}"


def test_cli_w7f_p2_preset_blocks_banned_models_without_writing(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path, banned_universal=["plugin-ban"])
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))

    preset_plugin = _write_json(
        tmp_path / "preset_plugin_ban.json",
        {"models": {"worker": "my-plugin-ban-model"}},
    )
    target1 = tmp_path / "out1.json"
    rc1 = cli.main(["preset", str(preset_plugin), "--config", str(target1)])
    err1 = capsys.readouterr().err
    assert rc1 != 0
    assert "banned" in err1.lower() or "plugin-ban" in err1.lower()
    assert not target1.exists()

    monkeypatch.setenv("FRACTALPUS_BANNED_MODELS", "env-banned-xyz")
    preset_env = _write_json(
        tmp_path / "preset_env_ban.json",
        {"models": {"l2": "use-env-banned-xyz-now"}},
    )
    target2 = tmp_path / "out2.json"
    rc2 = cli.main(["preset", str(preset_env), "--config", str(target2)])
    err2 = capsys.readouterr().err
    assert rc2 != 0
    assert "banned" in err2.lower() or "env-banned-xyz" in err2.lower()
    assert not target2.exists()


# ---------------------------------------------------------------------------
# 3. UX #3
# ---------------------------------------------------------------------------


def test_cli_w7f_upgrade_atomic_updates_config_and_lockfile(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path, version="2.0.0")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    repo_dir = tmp_path / "repo"
    cfg_path = _write_json(repo_dir / ".ops" / "fractalpus.json", {"schema_version": "1.0"})
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"

    def _run_upgrade(*, repo_dir: Path, dry_run: bool, **kw: Any) -> dict[str, Any]:
        if not dry_run:
            _write_json(cfg_path, {"schema_version": "1.0", "upgraded": True})
        return {
            "repo_dir": str(repo_dir),
            "changed": True,
            "config": {"status": "upgraded", "config_path": str(cfg_path), "changes": ["upgraded"]},
            "agents_md": {"status": "up_to_date", "reason": "ok"},
            "legacy_plugins": [],
            "actions": ["updated config"],
            "warnings": [],
        }

    fake_mig = types.SimpleNamespace(run_repo_upgrade=_run_upgrade)
    monkeypatch.setattr(cli, "_try_load_migrations_module", lambda: fake_mig)
    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kw: {"status": "up_to_date", "changed": False, "reason": "ok"},
    )

    rc_dry = cli.main(
        ["upgrade", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir), "--dry-run"]
    )
    _dry_out = capsys.readouterr().out
    assert rc_dry == 0
    assert json.loads(cfg_path.read_text(encoding="utf-8")).get("upgraded") is None
    assert not lock_path.exists()

    rc_live = cli.main(["upgrade", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir)])
    live_out = capsys.readouterr().out
    assert rc_live == 0
    assert json.loads(cfg_path.read_text(encoding="utf-8")).get("upgraded") is True
    assert lock_path.is_file()
    assert "Modified files to commit:" in live_out


def test_cli_w7f_upgrade_lockfile_failure_rolls_back_config(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path, version="2.0.0")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    repo_dir = tmp_path / "repo"
    orig_payload = {"schema_version": "1.0", "marker": "original"}
    cfg_path = _write_json(repo_dir / ".ops" / "fractalpus.json", orig_payload)

    def _run_upgrade(*, repo_dir: Path, dry_run: bool, **kw: Any) -> dict[str, Any]:
        if not dry_run:
            _write_json(cfg_path, {"schema_version": "1.0", "marker": "mutated"})
        return {
            "repo_dir": str(repo_dir),
            "changed": True,
            "config": {"status": "upgraded", "config_path": str(cfg_path), "changes": ["marker"]},
            "agents_md": {"status": "up_to_date", "reason": "ok"},
            "legacy_plugins": [],
            "actions": [],
            "warnings": [],
        }

    fake_mig = types.SimpleNamespace(run_repo_upgrade=_run_upgrade)
    monkeypatch.setattr(cli, "_try_load_migrations_module", lambda: fake_mig)
    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kw: {"status": "up_to_date", "changed": False, "reason": "ok"},
    )

    orig_write_json = cli._atomic_write_json

    def _fail_on_lock(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "fractalpus.lock.json":
            raise OSError("disk full")
        orig_write_json(path, payload)

    monkeypatch.setattr(cli, "_atomic_write_json", _fail_on_lock)

    rc = cli.main(["upgrade", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir)])
    assert rc != 0
    assert json.loads(cfg_path.read_text(encoding="utf-8")) == orig_payload


def test_cli_w7f_upgrade_optional_prune_cards(
    cli: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path, version="2.0.0")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    repo_dir = tmp_path / "repo"
    _write_json(repo_dir / ".ops" / "fractalpus.json", {"schema_version": "1.0"})

    monkeypatch.setattr(
        cli,
        "_refresh_plugin_install",
        lambda **kw: {"status": "up_to_date", "changed": False, "reason": "ok"},
    )

    def _run_upgrade(**kw: Any) -> dict[str, Any]:
        return {
            "repo_dir": str(repo_dir),
            "changed": False,
            "config": {"status": "up_to_date", "config_path": str(repo_dir / ".ops" / "fractalpus.json")},
            "agents_md": {"status": "up_to_date", "reason": "ok"},
            "legacy_plugins": [],
            "actions": [],
            "warnings": [],
        }

    # Missing prune_cards on both migrations and org_bus -> skipped gracefully
    orig_loader = cli._load_script_module
    monkeypatch.setattr(
        cli,
        "_try_load_migrations_module",
        lambda: types.SimpleNamespace(run_repo_upgrade=_run_upgrade),
    )
    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name, plugin_root=None: types.SimpleNamespace()
        if name == "org_bus"
        else orig_loader(name, plugin_root=plugin_root),
    )
    assert cli.main(["upgrade", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir)]) == 0

    # Present prune_cards on org_bus -> called cleanly without error
    pruned: list[bool] = []
    fake_bus = types.SimpleNamespace(
        prune_cards=lambda *a, **kw: (pruned.append(True), {"pruned": 0})[1]
    )
    monkeypatch.setattr(
        cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_bus
        if name == "org_bus"
        else orig_loader(name, plugin_root=plugin_root),
    )
    assert cli.main(["upgrade", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir)]) == 0
    assert pruned == [True]


def test_cli_w7f_doctor_config_lock_sync(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path, version="2.0.0")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    # 1. Both synced -> PASS
    r_sync = tmp_path / "sync"
    _write_json(r_sync / ".ops" / "fractalpus.json", {"schema_version": "1.0"})
    _write_json(
        r_sync / ".ops" / "fractalpus.lock.json",
        {"schema_version": "1.0", "installed_version": "2.0.0"},
    )
    chk = _find_check(cli._run_doctor_checks(r_sync, plugins_dir), "config_lock_sync")
    assert chk["status"] == "PASS"

    # 2. Only one exists -> WARN
    r_one = tmp_path / "one"
    _write_json(r_one / ".ops" / "fractalpus.json", {"schema_version": "1.0"})
    chk_one = _find_check(cli._run_doctor_checks(r_one, plugins_dir), "config_lock_sync")
    assert chk_one["status"] == "WARN"

    # 3. Version drifts -> WARN
    r_drift = tmp_path / "drift"
    _write_json(r_drift / ".ops" / "fractalpus.json", {"schema_version": "1.0"})
    _write_json(
        r_drift / ".ops" / "fractalpus.lock.json",
        {"schema_version": "1.0", "installed_version": "1.0.0"},
    )
    chk_drift = _find_check(cli._run_doctor_checks(r_drift, plugins_dir), "config_lock_sync")
    assert chk_drift["status"] == "WARN"

    # 4. Invalid JSON -> FAIL
    r_bad_json = tmp_path / "bad_json"
    _write_json(r_bad_json / ".ops" / "fractalpus.json", {"schema_version": "1.0"})
    (r_bad_json / ".ops" / "fractalpus.lock.json").write_text("{broken", encoding="utf-8")
    chk_bad = _find_check(cli._run_doctor_checks(r_bad_json, plugins_dir), "config_lock_sync")
    assert chk_bad["status"] == "FAIL"

    # 5. Incompatible schema_version mismatch -> FAIL
    r_schema = tmp_path / "schema_mismatch"
    _write_json(r_schema / ".ops" / "fractalpus.json", {"schema_version": "2.0"})
    _write_json(
        r_schema / ".ops" / "fractalpus.lock.json",
        {"schema_version": "1.0", "installed_version": "2.0.0"},
    )
    chk_schema = _find_check(cli._run_doctor_checks(r_schema, plugins_dir), "config_lock_sync")
    assert chk_schema["status"] == "FAIL"


def test_cli_w7f_doctor_topology_config_l2_soft_limit_zero_and_l3_zero(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path)
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    r_ok = tmp_path / "ok_topo"
    _write_json(
        r_ok / ".ops" / "fractalpus.json",
        {"schema_version": "1.0", "topology": {"l2_direct_edit_soft_limit": 0}},
    )
    assert _find_check(cli._run_doctor_checks(r_ok, plugins_dir), "topology_config")["status"] == "PASS"

    r_ok_zero = tmp_path / "ok_topo_zero"
    _write_json(
        r_ok_zero / ".ops" / "fractalpus.json",
        {"schema_version": "1.0", "topology": {"max_parallel_l3_per_l2": 0}},
    )
    assert _find_check(cli._run_doctor_checks(r_ok_zero, plugins_dir), "topology_config")["status"] == "PASS"

    r_fail = tmp_path / "fail_topo"
    _write_json(
        r_fail / ".ops" / "fractalpus.json",
        {"schema_version": "1.0", "topology": {"max_parallel_l3_per_l2": -1}},
    )
    assert _find_check(cli._run_doctor_checks(r_fail, plugins_dir), "topology_config")["status"] == "FAIL"


def test_cli_w7f_install_cleans_up_staged_dir_on_inplace_fallback(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _write_json(src / "plugin.json", {"name": "fractalpus", "version": "1.0.0"})
    (src / "hello.txt").write_text("hi", encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"
    dst.mkdir(parents=True)
    _write_json(dst / "plugin.json", {"name": "fractalpus", "version": "0.9.0"})

    orig_rename = os.rename
    fired = {"done": False}

    def _locking_rename(a: Any, b: Any) -> None:
        if not fired["done"]:
            fired["done"] = True
            raise PermissionError(13, "sharing violation")
        orig_rename(a, b)

    monkeypatch.setattr(os, "rename", _locking_rename)

    ok, mode, _msg = cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert mode == "copy"
    leftovers = [p for p in plugins_dir.iterdir() if ".staging-" in p.name]
    assert leftovers == []


def test_cli_w7f_plugin_conflicts_ignores_staging_and_backup_dirs(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = _make_fake_plugin_root(tmp_path)
    monkeypatch.setenv("FRACTALPUS_ROOT", str(fake_root))
    plugins_dir = tmp_path / "plugins"
    for name in (".fractalpus.staging-abc123", ".fractalpus.backup-42-deadbeef"):
        d = plugins_dir / name
        d.mkdir(parents=True)
        _write_json(d / "plugin.json", {"name": "fractalpus", "version": "1.0.0"})

    assert cli._detect_legacy_plugins(plugins_dir) == []

    # Also verify doctor filters them even if migrations_mod.detect_legacy_plugins returns them.
    fake_mig = types.SimpleNamespace(
        detect_legacy_plugins=lambda plugins_dir: [
            {"name": ".fractalpus.staging-abc123", "path": str(plugins_dir / ".fractalpus.staging-abc123")},
            {"name": ".fractalpus.backup-42-deadbeef", "path": str(plugins_dir / ".fractalpus.backup-42-deadbeef")},
        ]
    )
    monkeypatch.setattr(cli, "_try_load_migrations_module", lambda: fake_mig)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    chk = _find_check(cli._run_doctor_checks(repo_dir, plugins_dir), "plugin_conflicts")
    assert chk["status"] == "PASS"


# ---------------------------------------------------------------------------
# 4. UX #5 (fractalpus top)
# ---------------------------------------------------------------------------


def _build_synthetic_ops_tree(base: Path) -> Path:
    ops = base / "ops"
    ops.mkdir(parents=True, exist_ok=True)
    wave = ops / "wave7"
    wave.mkdir(parents=True, exist_ok=True)
    now = _dt.datetime.now(_dt.timezone.utc)

    active_dir = wave / "l1_active"
    active_dir.mkdir()
    _write_json(
        active_dir / "manifest_telemetry_cid-active-001.json",
        {
            "conversations": [
                {
                    "conversation_id": "cid-active-001",
                    "steps": 40,
                    "compactions": 0,
                    "ops_steps": 10,
                    "strategy_steps": 30,
                }
            ]
        },
    )

    retired_dir = wave / "l1_retired"
    retired_dir.mkdir()
    _write_json(retired_dir / "DONE.json", {"status": "done"})
    _write_json(
        retired_dir / "manifest_telemetry_cid-retired-002.json",
        {
            "conversations": [
                {
                    "conversation_id": "cid-retired-002",
                    "steps": 290,
                    "compactions": 3,
                    "ops_steps": 50,
                    "strategy_steps": 240,
                }
            ]
        },
    )

    yellow_dir = wave / "l2_yellow"
    yellow_dir.mkdir()
    _write_json(
        yellow_dir / "manifest_telemetry_cid-yellow-003.json",
        {
            "conversations": [
                {
                    "conversation_id": "cid-yellow-003",
                    "steps": 180,
                    "compactions": 1,
                    "ops_steps": 30,
                    "strategy_steps": 150,
                }
            ]
        },
    )

    unknown_dir = wave / "l2_unknown"
    unknown_dir.mkdir()

    _write_json(
        ops / "MANIFEST_wave7.json",
        {
            "wave": "wave7",
            "conversations": [
                {
                    "slot": "l1_active",
                    "title": "Active L1",
                    "level": "L1",
                    "role": "coordinator",
                    "conversation_id": "cid-active-001",
                    "parent_conversation_id": None,
                    "epic_issue": 121,
                    "ticket_issue": 124,
                    "output_dir": str(active_dir),
                    "done_sentinel": str(active_dir / "DONE.json"),
                    "launch_utc": (now - _dt.timedelta(minutes=12)).isoformat().replace("+00:00", "Z"),
                    "status": "active",
                },
                {
                    "slot": "l1_retired",
                    "title": "Retired L1",
                    "level": "L1",
                    "role": "builder",
                    "conversation_id": "cid-retired-002",
                    "parent_conversation_id": None,
                    "epic_issue": 121,
                    "ticket_issue": 122,
                    "output_dir": str(retired_dir),
                    "done_sentinel": str(retired_dir / "DONE.json"),
                    "launch_utc": (now - _dt.timedelta(days=2)).isoformat().replace("+00:00", "Z"),
                    "status": "retired",
                },
                {
                    "slot": "l2_yellow",
                    "title": "Yellow L2",
                    "level": "L2",
                    "role": "builder",
                    "conversation_id": "cid-yellow-003",
                    "parent_conversation_id": "cid-active-001",
                    "epic_issue": 121,
                    "ticket_issue": 124,
                    "output_dir": str(yellow_dir),
                    "done_sentinel": str(yellow_dir / "DONE.json"),
                    "launch_utc": (now - _dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
                    "status": "active",
                },
                {
                    "slot": "l2_unknown",
                    "title": "Unknown Telemetry L2",
                    "level": "L2",
                    "role": "researcher",
                    "conversation_id": "cid-unknown-004",
                    "parent_conversation_id": "cid-active-001",
                    "epic_issue": 121,
                    "ticket_issue": 124,
                    "output_dir": str(unknown_dir),
                    "done_sentinel": str(unknown_dir / "DONE.json"),
                    "launch_utc": (now - _dt.timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
                    "status": "active",
                },
            ],
        },
    )
    return ops


def test_cli_w7f_top_active_only_and_all(
    cli: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = _build_synthetic_ops_tree(tmp_path)

    rc_active = cli.main(["top", "--ops-dir", str(ops)])
    out_active = capsys.readouterr().out
    assert rc_active == 0
    assert "l1_active" in out_active
    assert "l1_retired" not in out_active

    rc_all = cli.main(["top", "--ops-dir", str(ops), "--all"])
    out_all = capsys.readouterr().out
    assert rc_all == 0
    assert "l1_active" in out_all
    assert "l1_retired" in out_all


def test_cli_w7f_top_manifest_flag(
    cli: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _write_json(
        tmp_path / "MANIFEST_custom.json",
        {
            "conversations": [
                {
                    "slot": "solo_node",
                    "conversation_id": "cid-solo-001",
                    "level": "L2",
                    "role": "builder",
                    "status": "active",
                }
            ]
        },
    )
    rc = cli.main(["top", "--manifest", str(manifest), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    labels = [n.get("slot") or n.get("conversation_id") for n in payload.get("nodes") or []]
    assert "solo_node" in labels or "cid-solo-001" in labels


def test_cli_w7f_top_json_schema(
    cli: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = _build_synthetic_ops_tree(tmp_path)
    rc = cli.main(["top", "--ops-dir", str(ops), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    for key in ("generated_utc", "ops_dir", "active_only", "counts", "nodes", "elapsed_ms"):
        assert key in payload, f"missing key {key} in top --json output"
    assert payload["active_only"] is True
    assert isinstance(payload["nodes"], list)
    assert isinstance(payload["counts"], dict)
    assert isinstance(payload["elapsed_ms"], (int, float))


def test_cli_w7f_top_budget_pills_and_age_formatting(
    cli: Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "missing_user.json"))
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    ops = _build_synthetic_ops_tree(tmp_path)
    rc = cli.main(["top", "--ops-dir", str(ops), "--all", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0

    by_slot = {(n.get("slot") or n.get("conversation_id")): n for n in payload["nodes"]}
    assert by_slot["l1_active"]["budget"] == "GREEN"
    assert by_slot["l2_yellow"]["budget"] == "YELLOW"
    assert by_slot["l1_retired"]["budget"] == "RED"
    assert by_slot["l2_unknown"].get("steps") is None

    # Verify concise age formatting (rendered or helper)
    fmt_age = (
        getattr(cli, "_format_age_short", None)
        or getattr(cli, "_format_age", None)
        or getattr(cli, "_top_format_age", None)
    )
    if callable(fmt_age):
        now_dt = _dt.datetime.now(_dt.timezone.utc)
        assert fmt_age((now_dt - _dt.timedelta(seconds=30)).isoformat().replace("+00:00", "Z"), now_dt=now_dt).endswith("s")
        assert fmt_age((now_dt - _dt.timedelta(seconds=120)).isoformat().replace("+00:00", "Z"), now_dt=now_dt).endswith("m")
        assert fmt_age((now_dt - _dt.timedelta(seconds=7200)).isoformat().replace("+00:00", "Z"), now_dt=now_dt).endswith("h")
        assert fmt_age((now_dt - _dt.timedelta(seconds=172800)).isoformat().replace("+00:00", "Z"), now_dt=now_dt).endswith("d")
        assert fmt_age(None, now_dt=now_dt) == "?"
    else:
        out_rc = cli.main(["top", "--ops-dir", str(ops), "--all"])
        text = capsys.readouterr().out
        assert out_rc == 0
        for token in ("GREEN", "YELLOW", "RED", "?"):
            assert token in text


def test_cli_w7f_top_watch_handles_keyboard_interrupt(
    cli: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = _build_synthetic_ops_tree(tmp_path)

    def _interrupt(_secs: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", _interrupt)
    rc = cli.main(["top", "--ops-dir", str(ops), "--watch", "1"])
    assert rc == 0


def test_cli_w7f_top_latency_under_2s(
    cli: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = tmp_path / "perf_ops"
    ops.mkdir(parents=True, exist_ok=True)
    now = _dt.datetime.now(_dt.timezone.utc)
    for w in range(5):
        wave = ops / f"wave{w}"
        wave.mkdir(parents=True, exist_ok=True)
        conversations = []
        for i in range(5):
            cid = f"cid-{w}-{i}"
            ndir = wave / f"node_{w}_{i}"
            ndir.mkdir()
            _write_json(
                ndir / f"manifest_telemetry_{cid}.json",
                {"conversations": [{"conversation_id": cid, "steps": (i * 50) + w}]},
            )
            _write_json(
                ndir / "pcp_card.json",
                {
                    "conversation_id": cid,
                    "slot": f"node_{w}_{i}",
                    "level": "L2",
                    "role": "builder",
                    "created_utc": (now - _dt.timedelta(minutes=10 + i)).isoformat().replace("+00:00", "Z"),
                },
            )
            conversations.append(
                {
                    "slot": f"node_{w}_{i}",
                    "conversation_id": cid,
                    "level": "L2",
                    "role": "builder",
                    "output_dir": str(ndir),
                    "done_sentinel": str(ndir / "DONE.json"),
                    "launch_utc": (now - _dt.timedelta(minutes=10 + i)).isoformat().replace("+00:00", "Z"),
                    "status": "active",
                }
            )
        _write_json(ops / f"MANIFEST_wave{w}.json", {"wave": f"wave{w}", "conversations": conversations})

    t0 = time.perf_counter()
    rc = cli.main(["top", "--ops-dir", str(ops), "--json"])
    elapsed = time.perf_counter() - t0
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert elapsed < 2.0, f"fractalpus top took {elapsed:.3f}s (>= 2.0s)"
    assert payload["elapsed_ms"] < 2000


# ===========================================================================
# Slice 125: scripts/check_public_hygiene.py
# ===========================================================================


def _copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def _copy_manifest_repo(dest: Path) -> None:
    """Copy minimal manifest, schema, default config, and presets into dest."""
    for rel in (
        "plugin.json",
        "pyproject.toml",
        "fractalpus.config.schema.json",
        "fractalpus.config.json",
    ):
        _copy_file(_REPO_ROOT / rel, dest / rel)

    examples_src = _REPO_ROOT / "examples"
    for preset in sorted(examples_src.glob("preset-*.json")):
        _copy_file(preset, dest / "examples" / preset.name)


def _copy_doc_sync_full_repo(dest: Path) -> None:
    """Copy manifest files plus all doc-sync surface files into dest."""
    _copy_manifest_repo(dest)
    for rel in (
        "README.md",
        "llms.txt",
        "docs/AGENT-SETUP.md",
        "CHANGELOG.md",
        "scripts/fractalpus_cli.py",
        "scripts/pcp_engine.py",
        "scripts/org_bus.py",
    ):
        _copy_file(_REPO_ROOT / rel, dest / rel)

    for role_md in sorted((_REPO_ROOT / "pcp" / "roles").glob("*.md")):
        _copy_file(role_md, dest / "pcp" / "roles" / role_md.name)

    for level_md in sorted((_REPO_ROOT / "pcp" / "levels").glob("*.md")):
        _copy_file(level_md, dest / "pcp" / "levels" / level_md.name)

    for skill_md in sorted((_REPO_ROOT / "skills").glob("*/SKILL.md")):
        _copy_file(skill_md, dest / "skills" / skill_md.parent.name / "SKILL.md")


def _synth_ghp_token() -> str:
    return "ghp" + "_" + ("Z" * 24)


def _synth_glpat_token() -> str:
    return "glpat" + "-" + ("A" * 24)


def _synth_win_path(user: str = "realperson", sep: str = "\\", tail: str = "\\proj") -> str:
    return "c:" + sep + "users" + sep + user + tail


def _synth_linux_path(user: str = "realperson", tail: str = "") -> str:
    return "/" + "home" + "/" + user + tail


def _synth_macos_path(user: str = "realperson", tail: str = "") -> str:
    return "/" + "Users" + "/" + user + tail


def _run_hygiene_cli(repo_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(_SCRIPTS_DIR / "check_public_hygiene.py"), "--repo", str(repo_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_public_hygiene_w7f_utf16le_bom_detects_secret_and_path(tmp_path: Path) -> None:
    _copy_manifest_repo(tmp_path)
    secret = _synth_ghp_token()
    win_path = _synth_win_path(user="realperson", sep="\\", tail="\\secret.txt")
    content = f"token = {secret}\npath = {win_path}\n"
    (tmp_path / "leak_utf16le_bom.log").write_bytes(b"\xff\xfe" + content.encode("utf-16-le"))

    report = check_public_hygiene.scan_repo(tmp_path)
    assert report["ok"] is False
    rules = {f["rule"] for f in report["findings"] if f["path"] == "leak_utf16le_bom.log"}
    assert "github_pat" in rules
    assert "windows_user_path" in rules
    assert secret not in json.dumps(report["findings"])


def test_public_hygiene_w7f_utf16le_bomless_detects_secret_and_path(tmp_path: Path) -> None:
    _copy_manifest_repo(tmp_path)
    secret = _synth_glpat_token()
    win_path = _synth_win_path(user="realperson", sep="\\", tail="\\ps51.txt")
    content = f"export TOKEN={secret}\nDIR={win_path}\n"
    (tmp_path / "leak_utf16le_bomless.log").write_bytes(content.encode("utf-16-le"))

    report = check_public_hygiene.scan_repo(tmp_path)
    assert report["ok"] is False
    rules = {f["rule"] for f in report["findings"] if f["path"] == "leak_utf16le_bomless.log"}
    assert "gitlab_pat" in rules
    assert "windows_user_path" in rules
    assert secret not in json.dumps(report["findings"])


def test_public_hygiene_w7f_utf16be_bom_and_bomless_detect_secret_and_path(tmp_path: Path) -> None:
    _copy_manifest_repo(tmp_path)
    secret = _synth_ghp_token()
    posix_path = _synth_linux_path(user="realperson", tail="/notes.md")
    win_path = _synth_win_path(user="realperson", sep="/", tail="/notes.md")
    content = f"token = {secret}\nposix = {posix_path}\nwin = {win_path}\n"

    (tmp_path / "leak_utf16be_bom.log").write_bytes(b"\xfe\xff" + content.encode("utf-16-be"))
    (tmp_path / "leak_utf16be_bomless.log").write_bytes(content.encode("utf-16-be"))

    report = check_public_hygiene.scan_repo(tmp_path)
    assert report["ok"] is False
    for filename in ("leak_utf16be_bom.log", "leak_utf16be_bomless.log"):
        rules = {f["rule"] for f in report["findings"] if f["path"] == filename}
        assert "github_pat" in rules, f"missing github_pat in {filename}"
        assert "linux_home_path" in rules, f"missing linux_home_path in {filename}"
        assert "windows_user_path" in rules, f"missing windows_user_path in {filename}"
    assert secret not in json.dumps(report["findings"])


def test_public_hygiene_w7f_binary_and_invalid_utf16_safely_skipped(tmp_path: Path) -> None:
    _copy_manifest_repo(tmp_path)
    leak = f"{_synth_ghp_token()} {_synth_linux_path(user='realperson')}".encode("utf-8")

    # Known binary extensions
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n" + leak)
    (tmp_path / "pkg.whl").write_bytes(b"PK\x03\x04" + leak)
    (tmp_path / "archive.zip").write_bytes(b"PK\x03\x04" + leak)

    # Deterministic random bytes containing NULs
    rng = random.Random(12345)
    random_blob = bytes(rng.randrange(0, 256) for _ in range(512))
    assert b"\x00" in random_blob
    (tmp_path / "random.dat").write_bytes(random_blob)

    # Single NUL followed by UTF-8 leak (binary header)
    (tmp_path / "single_nul.dat").write_bytes(b"header\x00" + leak)

    # Odd-length bytes with UTF-16LE BOM prefix
    odd_utf16 = b"\xff\xfe\x80" + leak
    if len(odd_utf16) % 2 == 0:
        odd_utf16 += b"x"
    assert len(odd_utf16) % 2 == 1
    (tmp_path / "odd_utf16.dat").write_bytes(odd_utf16)

    # UTF-32LE BOM payload (must not be mis-decoded as UTF-16)
    utf32_text = f"token = {_synth_ghp_token()}\npath = {_synth_linux_path(user='realperson')}\n"
    (tmp_path / "utf32_le.dat").write_bytes(b"\xff\xfe\x00\x00" + utf32_text.encode("utf-32-le"))

    report = check_public_hygiene.scan_repo(tmp_path)
    assert report["ok"] is True
    assert report["findings"] == []


def test_public_hygiene_w7f_missing_pcp_levels_fails_closed(tmp_path: Path) -> None:
    _copy_doc_sync_full_repo(tmp_path)
    levels_dir = tmp_path / "pcp" / "levels"
    assert levels_dir.is_dir()
    shutil.rmtree(levels_dir)

    findings = check_public_hygiene.check_doc_sync_parity(tmp_path)
    rules = {f["rule"] for f in findings}
    assert "missing_or_empty_pcp_levels" in rules

    proc = _run_hygiene_cli(tmp_path)
    assert proc.returncode == 1


def test_public_hygiene_w7f_windows_path_case_and_separators() -> None:
    fwd_real = _synth_win_path(user="realperson", sep="/", tail="/proj")
    bs_real = _synth_win_path(user="realperson", sep="\\", tail="\\proj")
    fwd_user = _synth_win_path(user="user", sep="/", tail="/proj")
    fwd_yourname = _synth_win_path(user="yourname", sep="/", tail="/proj")

    findings_fwd = check_public_hygiene.scan_file_text("a.md", fwd_real)
    assert [f["rule"] for f in findings_fwd] == ["windows_user_path"]

    findings_bs = check_public_hygiene.scan_file_text("b.md", bs_real)
    assert [f["rule"] for f in findings_bs] == ["windows_user_path"]

    assert check_public_hygiene.scan_file_text("c.md", fwd_user) == []
    assert check_public_hygiene.scan_file_text("d.md", fwd_yourname) == []


def test_public_hygiene_w7f_gitlab_pat_detected_and_redacted() -> None:
    token = _synth_glpat_token()
    findings = check_public_hygiene.scan_file_text("ci.env", f"GITLAB_TOKEN={token}\n")
    assert len(findings) == 1
    finding = findings[0]
    assert finding["rule"] == "gitlab_pat"
    assert token not in json.dumps(finding)
    assert "..." in finding["match"]


def test_public_hygiene_w7f_trailing_punctuation_placeholders() -> None:
    allowed_samples = [
        _synth_linux_path(user="user", tail="."),
        _synth_linux_path(user="user", tail=","),
        _synth_linux_path(user="user", tail=")"),
        _synth_macos_path(user="user", tail="."),
        _synth_win_path(user="user", sep="/", tail="."),
        _synth_linux_path(user="<user>", tail="."),
    ]
    for sample in allowed_samples:
        assert check_public_hygiene.scan_file_text("docs.md", f"See {sample} for details.\n") == [], sample

    for flagged_user in ("realperson", "j.doe"):
        sample = _synth_linux_path(user=flagged_user, tail=".")
        findings = check_public_hygiene.scan_file_text("docs.md", f"See {sample} for details.\n")
        assert len(findings) == 1, sample
        assert findings[0]["rule"] == "linux_home_path"


def test_public_hygiene_w7f_live_repo_cli_passes() -> None:
    proc = _run_hygiene_cli(_REPO_ROOT)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
