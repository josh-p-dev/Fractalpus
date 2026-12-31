"""Behavioral tests for merge-train subset-eval gates and risk classification hardening."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.merge_train_cells import (
    _common,
    ast_drift,
    astra_and_jev,
    git_exec,
    risk_and_tests,
    subset_eval_gates,
)


def _make_result() -> SimpleNamespace:
    return SimpleNamespace(
        risk_score=0,
        high_risk_files=[],
        failure_stage=None,
        immutable_rail_violations=[],
        error_summary="",
        ast_findings=[],
        jev_drift_result=None,
        risk_gate_result={},
        astra_audit_result={},
        jev_pr_risk_result=None,
    )


class TestSubsetImmutableAndAstGates:
    def test_fails_closed_when_git_diff_nonzero_rc(self, tmp_path: Path) -> None:
        result = _make_result()
        diff_proc = subprocess.CompletedProcess(
            args=["git", "diff"], returncode=128, stdout="", stderr="bad revision"
        )
        with (
            patch.object(git_exec, "_get_changed_files_status", return_value=[("M", "a.py")]),
            patch.object(git_exec, "_run_git", return_value=diff_proc),
            patch.object(risk_and_tests, "_resolve_configured_high_risk_globs", return_value=[]),
            patch.object(risk_and_tests, "assess_risk", return_value=(0, [])),
        ):
            ok, touched, risk_score, high_risk, diff_text = (
                subset_eval_gates._run_subset_immutable_and_ast_gates(
                    result=result,
                    repo_root=tmp_path,
                    wt_path=tmp_path,
                    base_sha="deadbeef",
                    branches=["feat/x"],
                    labels=[],
                    enforce_immutable_rails=True,
                )
            )
        assert ok is False
        assert result.failure_stage == "git_diff"
        assert "128" in result.error_summary
        assert touched == ["a.py"]
        assert risk_score == 0
        assert high_risk == []
        assert diff_text == ""

    def test_blocks_on_immutable_rail_violation(self, tmp_path: Path) -> None:
        result = _make_result()
        diff_proc = subprocess.CompletedProcess(
            args=["git", "diff"], returncode=0, stdout="diff --git a/x b/x", stderr=""
        )
        violation = {"violation_code": "NC-TEST", "target": "x.py", "reason": "forbidden edit"}
        with (
            patch.object(git_exec, "_get_changed_files_status", return_value=[("M", "x.py")]),
            patch.object(git_exec, "_run_git", return_value=diff_proc),
            patch.object(risk_and_tests, "_resolve_configured_high_risk_globs", return_value=[]),
            patch.object(risk_and_tests, "assess_risk", return_value=(0, [])),
            patch.object(_common, "_check_pr_immutable_rails", return_value=(False, [violation])),
        ):
            ok, *_ = subset_eval_gates._run_subset_immutable_and_ast_gates(
                result=result,
                repo_root=tmp_path,
                wt_path=tmp_path,
                base_sha="abc123",
                branches=["feat/x"],
                labels=[],
                enforce_immutable_rails=True,
            )
        assert ok is False
        assert result.failure_stage == "immutable_rail"
        assert result.immutable_rail_violations == [violation]
        assert "NC-TEST" in result.error_summary

    def test_blocks_on_ast_drift(self, tmp_path: Path) -> None:
        result = _make_result()
        diff_proc = subprocess.CompletedProcess(
            args=["git", "diff"], returncode=0, stdout="diff", stderr=""
        )
        finding = {"file": "mod.py", "symbol": "removed_fn", "kind": "removed"}
        with (
            patch.object(git_exec, "_get_changed_files_status", return_value=[("M", "mod.py")]),
            patch.object(git_exec, "_run_git", return_value=diff_proc),
            patch.object(risk_and_tests, "_resolve_configured_high_risk_globs", return_value=[]),
            patch.object(risk_and_tests, "assess_risk", return_value=(0, [])),
            patch.object(_common, "_check_pr_immutable_rails", return_value=(True, [])),
            patch.object(ast_drift, "validate_ast_drift", return_value=[finding]),
        ):
            ok, *_ = subset_eval_gates._run_subset_immutable_and_ast_gates(
                result=result,
                repo_root=tmp_path,
                wt_path=tmp_path,
                base_sha="abc123",
                branches=["feat/x"],
                labels=[],
                enforce_immutable_rails=False,
            )
        assert ok is False
        assert result.failure_stage == "ast_drift"
        assert result.ast_findings == [finding]
        assert "removed_fn" in result.error_summary

    def test_blocks_on_jev_semantic_drift_blocked(self, tmp_path: Path) -> None:
        result = _make_result()
        diff_proc = subprocess.CompletedProcess(
            args=["git", "diff"], returncode=0, stdout="diff", stderr=""
        )
        drift = {"blocked": True, "verdict": "fail", "reason": "semantic mismatch"}
        with (
            patch.object(git_exec, "_get_changed_files_status", return_value=[("M", "mod.py")]),
            patch.object(git_exec, "_run_git", return_value=diff_proc),
            patch.object(risk_and_tests, "_resolve_configured_high_risk_globs", return_value=[]),
            patch.object(risk_and_tests, "assess_risk", return_value=(0, [])),
            patch.object(_common, "_check_pr_immutable_rails", return_value=(True, [])),
            patch.object(ast_drift, "validate_ast_drift", return_value=[]),
            patch.object(astra_and_jev, "evaluate_jev_semantic_drift_gate", return_value=drift),
        ):
            ok, *_ = subset_eval_gates._run_subset_immutable_and_ast_gates(
                result=result,
                repo_root=tmp_path,
                wt_path=tmp_path,
                base_sha="abc123",
                branches=["feat/x"],
                labels=[],
                enforce_immutable_rails=False,
                jev_drift_policy="gate",
            )
        assert ok is False
        assert result.failure_stage == "jev_semantic_drift"
        assert "semantic mismatch" in result.error_summary

    def test_malformed_jev_drift_result_fails_closed_on_gate_policy(self, tmp_path: Path) -> None:
        result = _make_result()
        diff_proc = subprocess.CompletedProcess(
            args=["git", "diff"], returncode=0, stdout="diff", stderr=""
        )
        with (
            patch.object(git_exec, "_get_changed_files_status", return_value=[("M", "mod.py")]),
            patch.object(git_exec, "_run_git", return_value=diff_proc),
            patch.object(risk_and_tests, "_resolve_configured_high_risk_globs", return_value=[]),
            patch.object(risk_and_tests, "assess_risk", return_value=(0, [])),
            patch.object(_common, "_check_pr_immutable_rails", return_value=(True, [])),
            patch.object(ast_drift, "validate_ast_drift", return_value=[]),
            patch.object(astra_and_jev, "evaluate_jev_semantic_drift_gate", return_value="not-a-dict"),
        ):
            ok, *_ = subset_eval_gates._run_subset_immutable_and_ast_gates(
                result=result,
                repo_root=tmp_path,
                wt_path=tmp_path,
                base_sha="abc123",
                branches=["feat/x"],
                labels=[],
                enforce_immutable_rails=False,
                jev_drift_policy="gate",
            )
        assert ok is False
        assert result.failure_stage == "jev_semantic_drift"
        assert "malformed" in result.error_summary


class TestInvokeAstraCmd:
    def test_missing_or_corrupt_meta_preserves_9_tuple(self, tmp_path: Path) -> None:
        def _fake_runner(cmd, cwd, timeout, extra_env, shell, tail_output):
            return 0, "stdout ok", ""

        res = subset_eval_gates._invoke_astra_cmd(
            prefix="test_astra_",
            cmd="echo ok",
            wt_path=tmp_path,
            timeout=10,
            extra_env={},
            default_model="default-model",
            default_effort="medium",
            run_cmd_with_pg_kill=_fake_runner,
        )
        assert len(res) == 9
        rc, out, err, output_text, elapsed_s, session_id, model_used, effort_used, meta_stubbed = res
        assert rc == 0
        assert out == "stdout ok"
        assert err == ""
        assert output_text == "stdout ok"
        assert isinstance(elapsed_s, float)
        assert session_id is None
        assert model_used == "default-model"
        assert effort_used == "medium"
        assert meta_stubbed is False


class TestSubsetRiskAndAstraGates:
    def _run_risk_gate(
        self,
        tmp_path: Path,
        *,
        rc: int,
        stdout: str,
        parsed: dict | None,
    ) -> tuple[bool, SimpleNamespace]:
        result = _make_result()
        with (
            patch.object(
                git_exec,
                "_run_cmd_with_pg_kill",
                return_value=(rc, stdout, ""),
            ),
            patch.object(astra_and_jev, "_parse_astra_output", return_value=parsed),
        ):
            ok = subset_eval_gates._run_subset_risk_and_astra_gates(
                result=result,
                repo_root=tmp_path,
                wt_path=tmp_path,
                base="main",
                branches=["feat/risk"],
                touched_files=["critical.py"],
                high_risk_files=["critical.py"],
                risk_score=1,
                diff_text="diff",
                risk_gate=True,
                risk_threshold=1,
                astra_cmd="fake-astra",
                effective_astra={"enabled": False},
                branch_shas=None,
                astra_dedup_cache=None,
                jev_advisory=None,
                jev_advisory_attempted=[],
                timeout=30,
            )
        return ok, result

    def test_fails_closed_on_nonzero_rc(self, tmp_path: Path) -> None:
        ok, res = self._run_risk_gate(
            tmp_path,
            rc=2,
            stdout="boom",
            parsed={"ok": True, "reason": "clean", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}},
        )
        assert ok is False
        assert res.failure_stage == "risk_gate"
        assert "rc=2" in res.error_summary

    def test_fails_closed_on_empty_output(self, tmp_path: Path) -> None:
        ok, res = self._run_risk_gate(
            tmp_path,
            rc=0,
            stdout="   ",
            parsed={"ok": True, "reason": "clean", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}},
        )
        assert ok is False
        assert res.failure_stage == "risk_gate"
        assert res.risk_gate_result["reason"] == "empty_output"

    def test_fails_closed_on_parsed_not_ok(self, tmp_path: Path) -> None:
        ok, res = self._run_risk_gate(
            tmp_path,
            rc=0,
            stdout="unparseable",
            parsed={"ok": False, "reason": "bad_json", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}},
        )
        assert ok is False
        assert res.failure_stage == "risk_gate"
        assert res.risk_gate_result["reason"] == "bad_json"

    def test_fails_closed_on_blocking_p0_or_p1(self, tmp_path: Path) -> None:
        ok, res = self._run_risk_gate(
            tmp_path,
            rc=0,
            stdout="found issue",
            parsed={"ok": True, "reason": "findings", "severity_counts": {"P0": 1, "P1": 0, "P2": 0, "P3": 0}},
        )
        assert ok is False
        assert res.failure_stage == "risk_gate"
        assert "P0=1" in res.risk_gate_result["reason"]


class TestGlobMatchPath:
    def test_wildcards_and_basename_and_empty(self) -> None:
        assert risk_and_tests._glob_match_path("src/app/main.py", "src/**/*.py") is True
        assert risk_and_tests._glob_match_path("main.py", "**/main.py") is True
        assert risk_and_tests._glob_match_path("src/pkg/sub/file.py", "src/pkg/**") is True
        assert risk_and_tests._glob_match_path("src/app/a.py", "src/app/?.py") is True
        assert risk_and_tests._glob_match_path("src/app/ab.py", "src/app/?.py") is False
        assert risk_and_tests._glob_match_path("dir/target.py", "target.py") is True
        assert risk_and_tests._glob_match_path("dir/target.py", "") is False
        assert risk_and_tests._glob_match_path("", "*.py") is False


class TestAssessRisk:
    def test_configured_globs_sorted_and_deduplicated(self) -> None:
        score, files = risk_and_tests.assess_risk(
            ["z/a.py", "a/b.py", "z/a.py", "docs/readme.md"],
            high_risk_globs=["**/*.py"],
        )
        assert score == 2
        assert files == ["a/b.py", "z/a.py"]

    def test_empty_configured_globs_returns_zero(self) -> None:
        score, files = risk_and_tests.assess_risk(
            ["scripts/config_loader.py", "fractalpus/core.py"],
            high_risk_globs=[],
        )
        assert score == 0
        assert files == []

    def test_legacy_fallback_without_repo_root(self) -> None:
        score, files = risk_and_tests.assess_risk(
            ["docs/notes.md", "fractalpus/merge_train_cells/risk_and_tests.py"],
            high_risk_globs=None,
            repo_root=None,
        )
        assert isinstance(score, int)
        assert files == sorted(set(files))


class TestIsStandaloneDefaultPytestCmd:
    def test_accepts_plain_pytest_variants(self) -> None:
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest") is True
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest -q") is True
        assert risk_and_tests._is_standalone_default_pytest_cmd("python -m pytest -q") is True
        assert risk_and_tests._is_standalone_default_pytest_cmd("python -B -m pytest --quiet") is True

    def test_rejects_injection_env_prefixes_and_extra_flags(self) -> None:
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest && echo pwn") is False
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest; ls") is False
        assert risk_and_tests._is_standalone_default_pytest_cmd("FOO=bar pytest -q") is False
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest -k unit") is False
        assert risk_and_tests._is_standalone_default_pytest_cmd("pytest tests/test_one.py") is False
        assert risk_and_tests._is_standalone_default_pytest_cmd("") is False
