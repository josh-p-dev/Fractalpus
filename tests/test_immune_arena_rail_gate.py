"""Behavioral tests for immune arena runner and fail-closed rail gate."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.immune import arena_runner, rail_gate
from fractalpus.immune.pipeline_core import EXIT_ERROR
from fractalpus.rsi.immutable_rails import ImmutableRailViolation


def _make_receipt(
    target_files: tuple[str, ...] = ("fractalpus/example.py",),
    repro_commands: tuple[str, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        bug_id="5986",
        title="Immune arena & rail-gate hardening",
        source_kind="test",
        severity="high",
        observed_evidence="unit test",
        expected_behavior="fail closed",
        target_files=target_files,
        repro_commands=repro_commands,
    )


class TestRailGateDiffParsing:
    def test_valid_unified_diff_extracts_paths(self) -> None:
        diff = (
            "diff --git a/fractalpus/a.py b/fractalpus/a.py\n"
            "--- a/fractalpus/a.py\n"
            "+++ b/fractalpus/a.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-x = 1\n"
            "+x = 2\n"
        )
        paths, errors = rail_gate.extract_diff_paths_strict(diff)
        assert errors == []
        assert paths == ["fractalpus/a.py"]

    def test_malformed_diff_headers_report_errors(self) -> None:
        bad_diffs = [
            'diff --git "unclosed a/b.py\n',
            "---\n",
            'diff --git "a/\\xZZ.py" "b/x.py"\n',
            "diff --git a/foo.py b/foo.py extra_token\n",
        ]
        for diff in bad_diffs:
            _, errors = rail_gate.extract_diff_paths_strict(diff)
            assert errors, f"Expected parse error for: {diff!r}"


class TestRailGatePathAndSurfaceSafety:
    def test_rejects_null_byte_and_traversal(self, tmp_path: Path) -> None:
        with pytest.raises(ImmutableRailViolation):
            rail_gate.validate_target_path_safety("fractalpus/a\x00.py", tmp_path)
        with pytest.raises(ImmutableRailViolation):
            rail_gate.validate_target_path_safety("../outside.py", tmp_path)

    def test_rejects_absolute_path_without_root_and_escape(self, tmp_path: Path) -> None:
        abs_target = str(tmp_path / "safe.py")
        with pytest.raises(ImmutableRailViolation):
            rail_gate.validate_target_path_safety(abs_target, None)
        other = tmp_path.parent / "outside_repo_file.py"
        with pytest.raises(ImmutableRailViolation):
            rail_gate.validate_target_path_safety(str(other), tmp_path)

    def test_accepts_relative_path_inside_root(self, tmp_path: Path) -> None:
        assert rail_gate.validate_target_path_safety("fractalpus/module.py", tmp_path) == "fractalpus/module.py"

    @pytest.mark.parametrize(
        "target",
        [
            "scripts/eval_firewall.py",
            "fractalpus/rsi/immutable_rails.py",
            ".github/workflows/ci.yml",
            "fractalpus/safety_rails/rules.py",
            "fractalpus/guards/gate.py",
        ],
    )
    def test_surface_segments_reject_protected_targets(self, target: str) -> None:
        with pytest.raises(ImmutableRailViolation):
            rail_gate.check_path_surface_segments(target)

    def test_surface_segments_allow_normal_target(self) -> None:
        rail_gate.check_path_surface_segments("fractalpus/immune/arena_runner.py")


class TestRailGateFailClosed:
    def test_rejects_non_empty_diff_with_zero_paths(self, tmp_path: Path) -> None:
        receipt = SimpleNamespace(target_files=("fractalpus/ok.py",))
        res = rail_gate.check_immutable_rails_fail_closed(
            receipt,
            proposed_diff="just some junk text\nno headers here\n",
            repo_root=tmp_path,
        )
        assert res.allowed is False
        assert res.exit_code == rail_gate.EXIT_IMMUTABLE_RAIL

    def test_rejects_protected_target(self, tmp_path: Path) -> None:
        receipt = SimpleNamespace(target_files=("fractalpus/rsi/immutable_rails.py",))
        res = rail_gate.check_immutable_rails_fail_closed(receipt, repo_root=tmp_path)
        assert res.allowed is False
        assert res.exit_code == rail_gate.EXIT_IMMUTABLE_RAIL

    def test_allows_clean_target_and_diff(self, tmp_path: Path) -> None:
        receipt = SimpleNamespace(target_files=("fractalpus/sample_mod.py",))
        diff = (
            "diff --git a/fractalpus/sample_mod.py b/fractalpus/sample_mod.py\n"
            "--- a/fractalpus/sample_mod.py\n"
            "+++ b/fractalpus/sample_mod.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-a = 1\n"
            "+a = 2\n"
        )
        res = rail_gate.check_immutable_rails_fail_closed(
            receipt,
            proposed_diff=diff,
            repo_root=tmp_path,
        )
        assert res.allowed is True
        assert res.exit_code == rail_gate.EXIT_OK
        assert res.receipt_sha256


class TestArenaRunnerFailClosed:
    def test_empty_argv_fails_closed(self, tmp_path: Path) -> None:
        code, _, err, _, kind = arena_runner._run_argv_detailed([], tmp_path, 5.0)
        assert code == EXIT_ERROR
        assert kind == "infra"
        assert "Empty command argv" in err

    def test_run_argv_real_subprocess_and_timeout(self, tmp_path: Path) -> None:
        code, out, _, _, kind = arena_runner._run_argv_detailed(
            [sys.executable, "-c", "print('arena_ok')"],
            tmp_path,
            10.0,
        )
        assert code == 0
        assert kind == ""
        assert "arena_ok" in out

        tcode, _, terr, _, tkind = arena_runner._run_argv_detailed(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            tmp_path,
            0.2,
        )
        assert tcode == 124
        assert tkind == "timeout"
        assert "TimeoutExpired" in terr

    def test_confirm_failing_repro_invalid_timeout_fails_closed(self, tmp_path: Path) -> None:
        res = arena_runner.confirm_failing_repro(_make_receipt(), tmp_path, timeout_s=0.0)
        assert res.repro_confirmed is False
        assert res.status == "REPRO_INFRA_ERROR"
        assert res.exit_code == EXIT_ERROR

    def test_confirm_failing_repro_no_commands_not_confirmed(self, tmp_path: Path) -> None:
        res = arena_runner.confirm_failing_repro(_make_receipt(repro_commands=()), tmp_path)
        assert res.repro_confirmed is False
        assert res.status == "REPRO_NOT_CONFIRMED"

    def test_confirm_failing_repro_non_empty_sandbox_fails_closed(self, tmp_path: Path) -> None:
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        (sandbox / "existing.txt").write_text("occupied", encoding="utf-8")
        res = arena_runner.confirm_failing_repro(
            _make_receipt(repro_commands=(f"{sys.executable} -c 'exit(1)'",)),
            tmp_path,
            sandbox_dir=sandbox,
        )
        assert res.repro_confirmed is False
        assert res.status == "SANDBOX_DIR_NOT_EMPTY"
        assert res.exit_code == EXIT_ERROR

    def test_all_subprocess_run_calls_pass_windows_silent_kwargs(self) -> None:
        src = Path(arena_runner.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(arena_runner.__file__))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ]
        assert calls, "Expected at least one subprocess.run call in arena_runner.py"
        for call in calls:
            has_silent_unpack = any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and isinstance(kw.value.func, ast.Name)
                and kw.value.func.id == "windows_silent_subprocess_kwargs"
                for kw in call.keywords
            )
            assert has_silent_unpack, f"subprocess.run at line {call.lineno} missing windows_silent_subprocess_kwargs()"
