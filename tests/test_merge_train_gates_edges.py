"""Edge-case behavioral tests for speculative_merge_tree and subset_eval_gates."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.merge_train_cells import subset_eval_gates
from fractalpus.merge_train_cells.speculative_merge_tree import (
    run_speculative_cumulative_gate,
    synthesize_cumulative_merge_tree,
    verify_cumulative_tree,
)
from fractalpus.merge_train_cells.subset_eval_gates import (
    _run_subset_immutable_and_ast_gates,
    _run_subset_risk_and_astra_gates,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_ephemeral_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a real ephemeral git repo with a base commit and one feature branch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "edge-tester")
    _git(repo, "config", "user.email", "edge-tester@example.invalid")

    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "initial commit")
    base_tree = _git(repo, "rev-parse", "main^{tree}")

    _git(repo, "checkout", "-b", "feat/add-file")
    (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-m", "add feature")
    _git(repo, "checkout", "main")

    return repo, base_tree, "feat/add-file"


def _make_gate_result() -> SimpleNamespace:
    return SimpleNamespace(
        risk_score=0,
        high_risk_files=[],
        failure_stage=None,
        error_summary="",
        immutable_rail_violations=[],
        ast_findings=[],
        jev_drift_result=None,
        risk_gate_result={},
        astra_audit_result=None,
        jev_pr_risk_result=None,
    )


def _patch_facade(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, Any]) -> None:
    """Patch `_common._facade_attr` so subset_eval_gates resolves test doubles cleanly."""
    from fractalpus.merge_train_cells import _common

    def fake_facade_attr(name: str, default: Any) -> Any:
        return mapping.get(name, default)

    monkeypatch.setattr(_common, "_facade_attr", fake_facade_attr)


class TestSpeculativeMergeTreeEdges:
    def test_gate_allows_empty_pr_list_on_valid_repo(self, tmp_path: Path) -> None:
        repo, base_tree, _branch = _init_ephemeral_repo(tmp_path)
        res = run_speculative_cumulative_gate(repo, "main", [], verify_cmd=lambda _p: (0, "", ""))
        assert res.ok is True
        assert res.verified_tree_oid == base_tree
        assert res.requested_prs == []

    @pytest.mark.parametrize(
        "bad_pr_refs",
        [
            "main",
            [123],
            ["feat/ok", None],
            [""],
            ["   "],
            ["feat/ok", "\t\n"],
        ],
    )
    def test_gate_rejects_malformed_pr_refs(self, tmp_path: Path, bad_pr_refs: Any) -> None:
        res = run_speculative_cumulative_gate(tmp_path, "main", bad_pr_refs)
        assert res.ok is False
        assert res.failure_stage == "invalid_input"

    @pytest.mark.parametrize("bad_base_ref", ["", "   ", "\t", None, 42])
    def test_all_entrypoints_reject_invalid_base_ref(self, tmp_path: Path, bad_base_ref: Any) -> None:
        mt = synthesize_cumulative_merge_tree(tmp_path, bad_base_ref, ["feat/a"])
        assert mt.ok is False
        assert "base_ref" in mt.stderr

        vr = verify_cumulative_tree(tmp_path, bad_base_ref, ["feat/a"])
        assert vr.ok is False
        assert vr.failure_stage == "invalid_input"

        gr = run_speculative_cumulative_gate(tmp_path, bad_base_ref, ["feat/a"])
        assert gr.ok is False
        assert gr.failure_stage == "invalid_input"

    @pytest.mark.parametrize(
        "bad_timeout",
        [True, False, float("nan"), float("inf"), float("-inf"), 0, -1, "10"],
    )
    def test_all_entrypoints_reject_invalid_timeout(self, tmp_path: Path, bad_timeout: Any) -> None:
        mt = synthesize_cumulative_merge_tree(tmp_path, "main", ["feat/a"], timeout=bad_timeout)
        assert mt.ok is False
        assert "timeout" in mt.stderr

        vr = verify_cumulative_tree(tmp_path, "main", ["feat/a"], timeout=bad_timeout)
        assert vr.ok is False
        assert vr.failure_stage == "invalid_input"

        gr = run_speculative_cumulative_gate(tmp_path, "main", ["feat/a"], timeout=bad_timeout)
        assert gr.ok is False
        assert gr.failure_stage == "invalid_input"

    def test_synthesize_cumulative_merge_tree_valid_ephemeral_repo(self, tmp_path: Path) -> None:
        repo, base_tree, feat_branch = _init_ephemeral_repo(tmp_path)

        empty_res = synthesize_cumulative_merge_tree(repo, "main", [])
        assert empty_res.ok is True
        assert empty_res.tree_oid == base_tree
        assert empty_res.merged_refs == []

        merged_res = synthesize_cumulative_merge_tree(repo, "main", [feat_branch])
        assert merged_res.ok is True
        assert merged_res.tree_oid
        assert merged_res.tree_oid != base_tree
        assert merged_res.commit_oid
        assert merged_res.merged_refs == [feat_branch]


class TestSubsetEvalGatesEdges:
    @pytest.mark.parametrize(
        "bad_score",
        [True, False, float("nan"), float("inf"), float("-inf"), "5"],
    )
    def test_immutable_and_ast_rejects_bad_risk_score(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_score: Any
    ) -> None:
        _patch_facade(
            monkeypatch,
            {
                "_get_changed_files_status": lambda wt, sha: [("M", "a.py")],
                "_resolve_configured_high_risk_globs": lambda root: [],
                "assess_risk": lambda files, high_risk_globs, repo_root: (bad_score, []),
                "_run_git": lambda args, cwd, check=False: SimpleNamespace(
                    returncode=0, stdout="diff", stderr=""
                ),
                "_check_pr_immutable_rails": lambda **kw: (True, []),
                "validate_ast_drift": lambda wt, sha: [],
                "evaluate_jev_semantic_drift_gate": lambda **kw: {"blocked": False, "verdict": "pass"},
            },
        )
        res = _make_gate_result()
        ok, *_ = _run_subset_immutable_and_ast_gates(
            result=res,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base_sha="abc123",
            branches=["feat/a"],
            labels=[],
            enforce_immutable_rails=True,
        )
        assert ok is False
        assert res.failure_stage

    @pytest.mark.parametrize(
        "bad_jev_result",
        [
            "not-a-dict",
            ["list"],
            123,
            None,
            {"blocked": False, "verdict": 123},
            {"blocked": False, "verdict": ["pass"]},
        ],
    )
    def test_immutable_and_ast_jev_gate_fails_closed_on_malformed_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_jev_result: Any
    ) -> None:
        _patch_facade(
            monkeypatch,
            {
                "_get_changed_files_status": lambda wt, sha: [("M", "a.py")],
                "_resolve_configured_high_risk_globs": lambda root: [],
                "assess_risk": lambda files, high_risk_globs, repo_root: (1, []),
                "_run_git": lambda args, cwd, check=False: SimpleNamespace(
                    returncode=0, stdout="diff", stderr=""
                ),
                "_check_pr_immutable_rails": lambda **kw: (True, []),
                "validate_ast_drift": lambda wt, sha: [],
                "evaluate_jev_semantic_drift_gate": lambda **kw: bad_jev_result,
            },
        )
        res = _make_gate_result()
        ok, *_ = _run_subset_immutable_and_ast_gates(
            result=res,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base_sha="abc123",
            branches=["feat/a"],
            labels=[],
            enforce_immutable_rails=True,
            jev_drift_policy="gate",
        )
        assert ok is False
        assert res.failure_stage == "jev_semantic_drift"

    @pytest.mark.parametrize(
        "bad_value",
        [True, float("nan"), float("inf"), float("-inf")],
    )
    def test_risk_and_astra_rejects_bad_risk_score_and_threshold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_value: Any
    ) -> None:
        _patch_facade(
            monkeypatch,
            {
                "_run_cmd_with_pg_kill": lambda *a, **kw: (0, "ok", ""),
                "_parse_astra_output": lambda text, rc: {
                    "ok": True,
                    "reason": "clean",
                    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
                },
            },
        )
        res_score = _make_gate_result()
        ok_score = _run_subset_risk_and_astra_gates(
            result=res_score,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base="main",
            branches=["feat/a"],
            touched_files=["a.py"],
            high_risk_files=[],
            risk_score=bad_value,
            diff_text="diff",
            risk_gate=True,
            risk_threshold=5,
            astra_cmd="astra-stub",
            effective_astra={"enabled": False},
            branch_shas=None,
            astra_dedup_cache=None,
            jev_advisory=None,
            jev_advisory_attempted=[],
            timeout=30,
        )
        assert ok_score is False
        assert res_score.failure_stage

        res_thresh = _make_gate_result()
        ok_thresh = _run_subset_risk_and_astra_gates(
            result=res_thresh,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base="main",
            branches=["feat/a"],
            touched_files=["a.py"],
            high_risk_files=[],
            risk_score=1,
            diff_text="diff",
            risk_gate=True,
            risk_threshold=bad_value,
            astra_cmd="astra-stub",
            effective_astra={"enabled": False},
            branch_shas=None,
            astra_dedup_cache=None,
            jev_advisory=None,
            jev_advisory_attempted=[],
            timeout=30,
        )
        assert ok_thresh is False
        assert res_thresh.failure_stage

    @pytest.mark.parametrize(
        "bad_parsed",
        [
            "not-a-dict",
            None,
            {"reason": "missing-ok", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}},
            {"ok": "yes", "reason": "non-bool-ok", "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0}},
            {"ok": True, "reason": "bad-counts-type", "severity_counts": "invalid"},
            {"ok": True, "reason": "bool-count", "severity_counts": {"P0": True, "P1": 0, "P2": 0, "P3": 0}},
            {"ok": True, "reason": "neg-count", "severity_counts": {"P0": -1, "P1": 0, "P2": 0, "P3": 0}},
            {"ok": True, "reason": "float-count", "severity_counts": {"P0": 0.5, "P1": 0, "P2": 0, "P3": 0}},
            {"ok": True, "reason": "str-count", "severity_counts": {"P0": "0", "P1": 0, "P2": 0, "P3": 0}},
        ],
    )
    def test_risk_and_astra_fails_closed_on_malformed_parse_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_parsed: Any
    ) -> None:
        monkeypatch.setattr(
            subset_eval_gates,
            "_invoke_astra_cmd",
            lambda **kw: (0, "out", "", "out", 0.1, "sess-1", "m", "low", True),
        )
        _patch_facade(
            monkeypatch,
            {
                "_parse_astra_output": lambda text, rc: bad_parsed,
            },
        )
        res = _make_gate_result()
        ok = _run_subset_risk_and_astra_gates(
            result=res,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base="main",
            branches=["feat/a"],
            touched_files=["a.py"],
            high_risk_files=["a.py"],
            risk_score=10,
            diff_text="diff",
            risk_gate=True,
            risk_threshold=5,
            astra_cmd="astra-stub",
            effective_astra={"enabled": False},
            branch_shas=None,
            astra_dedup_cache=None,
            jev_advisory=None,
            jev_advisory_attempted=[],
            timeout=30,
        )
        assert ok is False
        assert res.failure_stage == "risk_gate"

    def test_subset_eval_gates_valid_pass_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_facade(
            monkeypatch,
            {
                "_get_changed_files_status": lambda wt, sha: [("M", "a.py")],
                "_resolve_configured_high_risk_globs": lambda root: [],
                "assess_risk": lambda files, high_risk_globs, repo_root: (1, []),
                "_run_git": lambda args, cwd, check=False: SimpleNamespace(
                    returncode=0, stdout="diff", stderr=""
                ),
                "_check_pr_immutable_rails": lambda **kw: (True, []),
                "validate_ast_drift": lambda wt, sha: [],
                "evaluate_jev_semantic_drift_gate": lambda **kw: {
                    "blocked": False,
                    "verdict": "pass",
                },
            },
        )
        res = _make_gate_result()
        ok_ir, touched, score, high_risk, diff_text = _run_subset_immutable_and_ast_gates(
            result=res,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base_sha="abc123",
            branches=["feat/a"],
            labels=[],
            enforce_immutable_rails=True,
            jev_drift_policy="gate",
        )
        assert ok_ir is True
        assert touched == ["a.py"]
        assert score == 1
        assert high_risk == []
        assert diff_text == "diff"

        ok_rg = _run_subset_risk_and_astra_gates(
            result=res,
            repo_root=tmp_path,
            wt_path=tmp_path,
            base="main",
            branches=["feat/a"],
            touched_files=touched,
            high_risk_files=high_risk,
            risk_score=score,
            diff_text=diff_text,
            risk_gate=True,
            risk_threshold=5,
            astra_cmd="astra-stub",
            effective_astra={"enabled": False},
            branch_shas=None,
            astra_dedup_cache=None,
            jev_advisory=None,
            jev_advisory_attempted=[],
            timeout=30,
        )
        assert ok_rg is True
        assert res.failure_stage is None
