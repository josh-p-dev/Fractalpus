"""Behavioral tests for MG04: 13-cell THE_LEGIBLE_NET gate, Anti-Spoon & LLM token/history cap guard."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from fractalpus import anti_theater_guard
from fractalpus.auditor_cells import (
    _constants,
    cli,
    consequential_gate,
    hard_cap_ast,
    hard_cap_scan,
    repo_audit,
)


def _init_temp_repo(tmp_path: Path, *, with_git: bool = False) -> Path:
    """Create a minimal repo with unlimited topology config."""
    cfg = {
        "topology": {
            "max_parallel_l1": None,
            "max_parallel_l2_per_l1": None,
            "max_workers_per_l2": None,
            "max_parallel_l3_per_l2": None,
            "max_subagents_per_l3": None,
        }
    }
    (tmp_path / "fractalpus.config.json").write_text(
        json.dumps(cfg, indent=2), encoding="utf-8"
    )
    clean_py = tmp_path / "clean_module.py"
    clean_py.write_text(
        "def compute_sum(values: list[int]) -> int:\n    return sum(values)\n",
        encoding="utf-8",
    )
    if with_git:
        subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=str(tmp_path),
            check=True,
            capture_output=True,
        )
    return tmp_path


def _make_jev_transport(score: float):
    """Return a deterministic fake Jev 1.16 transport returning fixed axis scores."""

    def _transport(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "scores": {
                q["id"]: score
                for q in payload.get("questions", [])
                if isinstance(q, dict) and "id" in q
            }
        }

    return _transport


class TestConsequentialGateAndWiring:
    def test_anti_theater_guard_pre_pr_quality_gate_clean_and_dirty(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _init_temp_repo(tmp_path)
        clean_py = repo / "clean_module.py"

        clean_res = anti_theater_guard.run_pre_pr_quality_gate(
            repo, target_paths=[clean_py], live_jev=False
        )
        assert clean_res["framework"] == "THE_LEGIBLE_NET"
        assert clean_res["decision"] == "act"
        assert clean_res["evaluation_source"] == "deterministic_offline_fallback"
        assert clean_res["counts"]["anti_theater"] == 0
        assert clean_res["counts"]["anti_spoon_ast"] == 0

        dirty_py = repo / "dirty_spoon.py"
        dirty_py.write_text("MAX_STEPS = 25\n", encoding="utf-8")

        dirty_res = anti_theater_guard.run_pre_pr_quality_gate(
            repo, target_paths=[dirty_py], live_jev=False
        )
        assert dirty_res["decision"] == "hold"
        assert dirty_res["counts"]["anti_spoon_ast"] >= 1

        rc = anti_theater_guard.main(
            ["--consequential-gate", "--repo-root", str(repo), "--json"]
        )
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["framework"] == "THE_LEGIBLE_NET"
        assert out["decision"] == "hold"

    def test_run_auditor_cells_gate_and_cli_invoke_all_13_cells(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo = _init_temp_repo(tmp_path, with_git=True)
        clean_py = repo / "clean_module.py"

        gate_res = consequential_gate.run_auditor_cells_gate(
            repo,
            diff_base="HEAD",
            target_paths=[clean_py],
            live_jev=False,
        )
        assert gate_res["framework"] == "THE_LEGIBLE_NET"
        assert gate_res["decision"] == "act"
        expected_cells = {
            "anti_fossilization_jev",
            "cellular_taste",
            "cli",
            "config_and_io",
            "consequential_gate",
            "hard_cap_ast",
            "hard_cap_scan",
            "helplessness",
            "intent_expansion",
            "tdd_slop_extractor",
            "tdd_slop_guard",
            "tdd_slop_helpers",
            "tdd_theater",
        }
        assert expected_cells.issubset(set(gate_res["cells_invoked"]))
        assert gate_res["gate_fingerprint"]

        rc = cli.main(
            [
                "--consequential-gate",
                "--repo",
                str(repo),
                "--target",
                str(clean_py),
                "--json",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["decision"] == "act"
        assert payload["framework"] == "THE_LEGIBLE_NET"

    def test_the_legible_net_tri_state_precision(self) -> None:
        # Clean AST + clean Jev 1.16 -> act
        act_res = consequential_gate.evaluate_consequential_gate(
            diff_text="+def helper():\n+    return 1\n",
            live_jev=True,
            jev_transport=_make_jev_transport(0.10),
        )
        assert act_res["decision"] == "act"
        assert act_res["evaluation_source"] != "deterministic_offline_fallback"

        # Clean AST + borderline Jev 1.16 (0.55) -> escalate
        esc_res = consequential_gate.evaluate_consequential_gate(
            diff_text="+def helper():\n+    return 1\n",
            live_jev=True,
            jev_transport=_make_jev_transport(0.55),
        )
        assert esc_res["decision"] == "escalate"

        # Clean AST + flagged Jev 1.16 (0.85) -> hold
        hold_jev = consequential_gate.evaluate_consequential_gate(
            diff_text="+def helper():\n+    return 1\n",
            live_jev=True,
            jev_transport=_make_jev_transport(0.85),
        )
        assert hold_jev["decision"] == "hold"

        # Dirty AST (Anti-Spoon / TDD slop / anti-theater) -> hold
        hold_ast = consequential_gate.evaluate_consequential_gate(
            ast_hard_cap_evidence=[{"kind": "invented_step_cap", "symbol": "MAX_STEPS"}],
            live_jev=False,
        )
        assert hold_ast["decision"] == "hold"
        assert hold_ast["evaluation_source"] == "deterministic_offline_fallback"

        hold_slop = consequential_gate.evaluate_consequential_gate(
            tdd_slop_findings=[{"kind": "mock_tautology"}],
            live_jev=False,
        )
        assert hold_slop["decision"] == "hold"

        hold_theater = consequential_gate.evaluate_consequential_gate(
            anti_theater_findings=[{"kind": "fake_test"}],
            live_jev=False,
        )
        assert hold_theater["decision"] == "hold"


class TestAntiSpoonAndLlmTokenHistoryGuard:
    def test_anti_spoon_step_budget_spend_and_clamp_caps(self) -> None:
        source = (
            "MAX_STEPS = 25\n"
            "HARD_BUDGET_CAP = 50\n"
            "daily_budget_usd = 5.0\n"
            "cfg = {'daily_budget_usd': 10.0}\n"
            "def run(concurrency):\n"
            "    return min(concurrency, 4)\n"
            "def clamp_steps(n):\n"
            "    return min(n, 25)\n"
        )
        evidence = hard_cap_ast.extract_hard_cap_ast_evidence(source, path="sample.py")
        kinds = {ev["kind"] for ev in evidence}
        assert "invented_step_cap" in kinds
        assert "invented_budget_cap" in kinds or "invented_spend_cap" in kinds
        assert "silent_downward_clamp" in kinds
        assert "clamp_budget_or_step_function" in kinds

    def test_invented_llm_token_and_history_amnesia_caps(self, tmp_path: Path) -> None:
        bad_source = (
            "MAX_TOKENS = 4096\n"
            "def call_llm(client, transcript, history, messages):\n"
            "    client.create(max_tokens=4096)\n"
            "    client.create(max_tokens=280)\n"
            "    payload = {'max_tokens': 320}\n"
            "    a = transcript[-10:]\n"
            "    b = history[-5:]\n"
            "    c = messages[-20:]\n"
            "    return payload, a, b, c\n"
        )
        ev = hard_cap_ast.extract_hard_cap_ast_evidence(bad_source, path="llm_caller.py")
        detectors = {item.get("detector") for item in ev}
        kinds = [item.get("kind") for item in ev]
        assert _constants.DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP in detectors
        assert kinds.count("invented_llm_token_cap") >= 4
        assert kinds.count("invented_history_amnesia_slice") >= 3

        # Verify repo_audit blocks when target_paths is passed
        repo = _init_temp_repo(tmp_path)
        bad_py = repo / "llm_caller.py"
        bad_py.write_text(bad_source, encoding="utf-8")
        res = repo_audit.audit_repo(repo, target_paths=[bad_py], strict=True)
        assert res["passed"] is False
        assert any(
            f["detector"] == _constants.DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP
            for f in res["findings"]
        )

    def test_health_probes_none_and_inline_exemptions_allowed(self) -> None:
        ok_source = (
            "def probe(client, transcript):\n"
            "    client.create(max_tokens=16)\n"
            "    client.create(max_tokens=1)\n"
            "    client.create(max_tokens=None)\n"
            "    client.create(max_tokens=512)  # health-probe: connectivity check\n"
            "    MAX_STEPS = 10  # anti-spoon-exempt: protocol retry bound\n"
            "    recent = transcript[-5:]  # anti-spoon-exempt: UI preview\n"
            "    return MAX_STEPS, recent\n"
        )
        ev = hard_cap_ast.extract_hard_cap_ast_evidence(ok_source, path="ok.py")
        assert ev == []

    def test_anti_spoon_text_patterns_and_negation_guard(self) -> None:
        dirty_text = (
            "Use max 25 steps for this agent.\n"
            "Enforce a hard budget cap of 10.\n"
        )
        dirty_findings = hard_cap_scan._scan_text_for_invented_caps(
            dirty_text, path="policy.md"
        )
        assert len(dirty_findings) >= 2

        clean_text = "Never invent a max 25 steps cap or hard budget cap of 10.\n"
        clean_findings = hard_cap_scan._scan_text_for_invented_caps(
            clean_text, path="policy.md"
        )
        assert clean_findings == []

    def test_astra_p1_p2_regressions(self, tmp_path: Path) -> None:
        # P1 #1: Invalid diff_base under strict=True must fail closed (hold).
        repo = _init_temp_repo(tmp_path, with_git=True)
        clean_py = repo / "clean_module.py"
        bad_diff_res = consequential_gate.run_auditor_cells_gate(
            repo,
            diff_base="nonexistent_ref_xyz",
            target_paths=[clean_py],
            strict=True,
            live_jev=False,
        )
        assert bad_diff_res["decision"] == "hold"

        # P1 #3: Empty hosted Jev response must escalate, never act.
        empty_jev = consequential_gate.evaluate_consequential_gate(
            diff_text="+x = 1\n",
            live_jev=True,
            jev_transport=lambda _p: {},
        )
        assert empty_jev["decision"] == "escalate"
        assert empty_jev["jev"]["jev_status"] == "malformed"

        # P2 #5: min(requested_workers, config.MAX_WORKERS) must still be caught.
        cfg_clamp_src = "def f(requested_workers, config):\n    return min(requested_workers, config.MAX_WORKERS)\n"
        cfg_ev = hard_cap_ast.extract_hard_cap_ast_evidence(cfg_clamp_src, path="cfg_clamp.py")
        assert any(ev["kind"] == "silent_downward_clamp" for ev in cfg_ev)

