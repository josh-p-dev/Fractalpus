"""Unit tests for merge_train.py run --summary compact JSON output flag."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import merge_train  # noqa: E402


def _sample_receipt(*, status: str = "pass", error_summary: str = "") -> dict:
    return {
        "status": status,
        "base": "main",
        "branches": ["feat/a", "feat/b"],
        "clean_branches": ["feat/a", "feat/b"] if status == "pass" else ["feat/a"],
        "culprit_branches": [] if status == "pass" else ["feat/b"],
        "failure_stage": None if status == "pass" else "tests",
        "risk_score": 2,
        "high_risk_files": ["scripts/merge_train.py"],
        "ast_findings": [{"kind": "sig_change"}],
        "test_returncode": 0 if status == "pass" else 1,
        "bisect_steps": 0 if status == "pass" else 2,
        "leaked_worktrees": 0,
        "leaked_refs": 0,
        "error_summary": error_summary,
    }


def test_build_parser_has_run_summary_flag() -> None:
    parser = merge_train.build_parser()
    args = parser.parse_args(["run", "--branches", "feat/a", "--summary"])
    assert args.command == "run"
    assert args.summary is True
    assert args.json is False


def test_run_summary_outputs_compact_single_line_json(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--base", "main", "--summary"])

    assert rc == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    data = json.loads(lines[0])
    assert data == {
        "status": "pass",
        "base": "main",
        "branch_count": 2,
        "clean_count": 2,
        "culprit_count": 0,
        "failure_stage": None,
        "risk_score": 2,
        "high_risk_count": 1,
        "ast_findings_count": 1,
        "test_returncode": 0,
        "bisect_steps": 0,
        "leaked_worktrees": 0,
        "leaked_refs": 0,
    }


def test_run_summary_includes_truncated_error_summary(capsys: pytest.CaptureFixture[str]) -> None:
    long_err = "E" * 350
    receipt = _sample_receipt(status="fail", error_summary=long_err)
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--summary"])

    assert rc == 1
    data = json.loads(capsys.readouterr().out.strip())
    assert data["status"] == "fail"
    assert data["culprit_count"] == 1
    assert data["error_summary"] == "E" * 200


def test_run_default_output_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--base", "main"])

    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip() == merge_train._format_human_summary(receipt)


def test_run_json_output_takes_precedence_over_summary(capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _sample_receipt(status="pass")
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "feat/a", "feat/b", "--json", "--summary"])

    assert rc == 0
    out = capsys.readouterr().out
    assert json.loads(out) == receipt
    assert len(out.splitlines()) > 1


def test_evaluate_crosscheck_gate_unknown_policy_fails_closed() -> None:
    passed, reason = merge_train.evaluate_crosscheck_gate(
        {"verdict": "no_interaction_in_probes"},
        policy="bogus_policy",
    )
    assert passed is False
    assert reason == "unknown_crosscheck_policy"


def test_sanitize_ranking_fallback_reason_preserves_distinct_safe_tokens() -> None:
    assert merge_train._sanitize_ranking_fallback_reason("jev_http_429") == "jev_http_429"
    assert merge_train._sanitize_ranking_fallback_reason("empty_diff") == "empty_diff"
    assert merge_train._sanitize_ranking_fallback_reason("jev_transport_timeout") == "jev_transport_timeout"
    assert merge_train._sanitize_ranking_fallback_reason("api_key_leaked") == "ranking_fallback"
    assert merge_train._sanitize_ranking_fallback_reason("bad reason with spaces") == "ranking_fallback"
    assert merge_train._sanitize_ranking_fallback_reason(None) is None


def test_count_leaks_respects_path_boundaries(tmp_path: Path) -> None:
    wt_out = (
        "worktree /tmp/repo\n"
        "worktree /tmp/wt/_train_run10_batch\n"
        "worktree /tmp/wt/prefix_train_run1_batch\n"
        "worktree /tmp/wt/_train_run1_batch\n"
    )
    ref_out = (
        "refs/heads/_train/run10_batch\n"
        "refs/heads/_train/run1_batch\n"
    )

    def _fake_git(args: list[str], **_kwargs: object) -> object:
        class _Proc:
            returncode = 0
            stdout = wt_out if args[0] == "worktree" else ref_out

        return _Proc()

    with mock.patch.object(merge_train, "_run_git", side_effect=_fake_git):
        leaked_wt, leaked_refs = merge_train._count_leaks(tmp_path, "_train_run1", "_train/run1")

    assert leaked_wt == 1
    assert leaked_refs == 1


def test_jev_pr_risk_prescreen_caps_diff_and_skips_duplicate_live_call(tmp_path: Path) -> None:
    import types

    calls: list[dict] = []
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"jev": {"live_hooks": {"pr_risk": True}}}), encoding="utf-8")

    fake_cl = types.ModuleType("config_loader")
    fake_cl.load_config = lambda cwd=None: {}  # type: ignore[attr-defined]
    fake_adapter = types.ModuleType("jev_adapter")
    fake_adapter.is_configured = lambda: True  # type: ignore[attr-defined]
    fake_gates = types.ModuleType("jev_gates")

    def _eval(**kwargs: object) -> dict:
        calls.append(dict(kwargs))
        return {"status": "ok"}

    fake_gates.evaluate_pr_gate = _eval  # type: ignore[attr-defined]

    with mock.patch.dict(sys.modules, {"config_loader": fake_cl, "jev_adapter": fake_adapter, "jev_gates": fake_gates}):
        res = merge_train._run_jev_pr_risk_prescreen(
            repo_root=tmp_path,
            touched_files=["a.py"],
            diff_text="x" * 12000,
        )
        assert res == {"status": "ok"}
        assert len(calls) == 1
        assert len(calls[0]["diff_text"]) == 8000

        res_dup = merge_train._run_jev_pr_risk_prescreen(
            repo_root=tmp_path,
            touched_files=["a.py"],
            diff_text="x" * 12000,
            skip_live_if_attempted=True,
        )
        assert res_dup is None
        assert len(calls) == 1


def test_lazy_subcommands_forward_argv_to_fractalpus_modules() -> None:
    import types

    recorded: list[tuple[str, list[str]]] = []

    fake_ta = types.ModuleType("fractalpus.train_autopilot")
    fake_ta.run_drain_cli = lambda argv: (recorded.append(("drain", list(argv))) or 11)  # type: ignore[attr-defined]
    fake_ta.run_stream_cli = lambda argv: (recorded.append(("stream", list(argv))) or 12)  # type: ignore[attr-defined]

    fake_ts = types.ModuleType("fractalpus.train_state")
    fake_ts.run_recover_cli = lambda argv: (recorded.append(("recover", list(argv))) or 13)  # type: ignore[attr-defined]
    fake_ts.run_lock_status_cli = lambda argv: (recorded.append(("lock-status", list(argv))) or 14)  # type: ignore[attr-defined]

    fake_rt = types.ModuleType("fractalpus.release_train")
    fake_rt.status_main = lambda argv: (recorded.append(("release-status", list(argv))) or 15)  # type: ignore[attr-defined]

    with mock.patch.dict(sys.modules, {
        "fractalpus.train_autopilot": fake_ta,
        "fractalpus.train_state": fake_ts,
        "fractalpus.release_train": fake_rt,
    }):
        assert merge_train.main(["drain", "--prs", "1", "2", "--dry-run"]) == 11
        assert merge_train.main(["stream", "--once"]) == 12
        assert merge_train.main(["recover", "--force"]) == 13
        assert merge_train.main(["lock-status", "--json"]) == 14
        assert merge_train.main(["release-status", "--version", "1.0.0"]) == 15

    assert recorded == [
        ("drain", ["--prs", "1", "2", "--dry-run"]),
        ("stream", ["--once"]),
        ("recover", ["--force"]),
        ("lock-status", ["--json"]),
        ("release-status", ["--version", "1.0.0"]),
    ]


def test_split_cmd_argv_handles_quoted_arguments() -> None:
    argv = merge_train._split_cmd_argv([sys.executable, "-c", "print('ok')"])
    assert len(argv) == 3
    assert argv[1] == "-c"
    assert argv[2] == "print('ok')"

    str_cmd = merge_train._cmd_from_argv([sys.executable, "-B", "-c", 'assert "a" == "a"'])
    parsed = merge_train._split_cmd_argv(str_cmd)
    assert parsed[1:3] == ["-B", "-c"]
    assert parsed[3] == 'assert "a" == "a"'


def test_load_fractalpus_submodule_prefers_sibling_worktree_over_sys_path(tmp_path: Path) -> None:
    import importlib.util

    fake_other_root = tmp_path / "other_repo"
    fake_other_pkg = fake_other_root / "fractalpus"
    fake_other_pkg.mkdir(parents=True)
    (fake_other_pkg / "__init__.py").write_text("SOURCE = 'other'\n", encoding="utf-8")
    (fake_other_pkg / "train_autopilot.py").write_text("ORIGIN = 'other'\n", encoding="utf-8")
    (fake_other_pkg / "train_state.py").write_text("ORIGIN = 'other'\n", encoding="utf-8")
    (fake_other_pkg / "release_train.py").write_text("ORIGIN = 'other'\n", encoding="utf-8")

    script_path = REPO_ROOT / "scripts" / "merge_train.py"
    code = (
        "import importlib.util, json, sys\n"
        f"sys.path.insert(0, {str(fake_other_root)!r})\n"
        "import fractalpus\n"
        f"spec = importlib.util.spec_from_file_location('mt_probe', {str(script_path)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['mt_probe'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "ta = mod._load_fractalpus_submodule('train_autopilot')\n"
        "ts = mod._load_fractalpus_submodule('train_state')\n"
        "rt = mod._load_fractalpus_submodule('release_train')\n"
        "print(json.dumps({'ta': ta.__file__, 'ts': ts.__file__, 'rt': rt.__file__}))\n"
    )
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    )
    resolved = json.loads(proc.stdout.strip().splitlines()[-1])
    expected_pkg_dir = (REPO_ROOT / "fractalpus").resolve()
    for key in ("ta", "ts", "rt"):
        assert Path(resolved[key]).resolve().parent == expected_pkg_dir


def test_high_risk_exact_files_includes_immutable_rails_paths() -> None:
    expected = {
        "fractalpus/rsi/immutable_rails.py",
        "fractalpus/eval_firewall.py",
        "fractalpus/holdout_gate.py",
        ".github/workflows/ci.yml",
        "AGENTS.md",
        "fractalpus.config.json",
    }
    assert expected.issubset(merge_train.HIGH_RISK_EXACT_FILES)


def test_check_pr_immutable_rails_blocks_immutable_targets() -> None:
    for entry in (
        ("M", "fractalpus/rsi/immutable_rails.py"),
        ("M", "hooks/guard_universal_safety.py"),
    ):
        ok, violations = merge_train._check_pr_immutable_rails(
            changed_files=[entry],
            branches=["rsi/auto-fix"],
        )
        assert ok is False
        assert violations
        assert violations[0]["exit_code"] == 3

        ok_enforced, violations_enforced = merge_train._check_pr_immutable_rails(
            changed_files=[entry],
            branches=["feat/regular"],
            enforce_immutable_rails=True,
        )
        assert ok_enforced is False
        assert violations_enforced
        assert violations_enforced[0]["exit_code"] == 3


def test_check_pr_immutable_rails_fails_closed_on_import_error() -> None:
    with mock.patch.object(
        merge_train,
        "_load_immutable_rails",
        side_effect=ImportError("missing module"),
    ):
        ok, violations = merge_train._check_pr_immutable_rails(
            changed_files=[("M", "foo.py")],
            branches=["feat/a"],
        )
    assert ok is False
    assert len(violations) == 1
    assert violations[0]["violation_code"] == "NC-RAIL-IMPORT"
    assert violations[0]["exit_code"] == 3


def test_check_pr_immutable_rails_catches_diff_bypass_vectors() -> None:
    for diff_text in ("+SKIP_SAFETY=1\n", "+enforce_topology_hook = False\n"):
        ok_rsi, violations_rsi = merge_train._check_pr_immutable_rails(
            changed_files=[("M", "scripts/example.py")],
            branches=["rsi/auto-fix"],
            diff_text=diff_text,
            enforce_immutable_rails=True,
        )
        assert ok_rsi is False
        assert violations_rsi

        ok_std, violations_std = merge_train._check_pr_immutable_rails(
            changed_files=[("M", "scripts/example.py")],
            branches=["feat/normal"],
            diff_text=diff_text,
            enforce_immutable_rails=False,
        )
        assert ok_std is False
        assert violations_std


def test_run_cli_exits_nonzero_on_immutable_rail_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt = _sample_receipt(status="fail")
    receipt["failure_stage"] = "immutable_rail"
    receipt["immutable_rail_violations"] = [
        {
            "violation_code": "NC-RAIL-01",
            "target": "fractalpus/rsi/immutable_rails.py",
            "reason": "blocked",
            "exit_code": 3,
        }
    ]
    with mock.patch.object(merge_train, "run_merge_train", return_value=receipt):
        rc = merge_train.main(["run", "--branches", "rsi/x", "--summary"])

    assert rc == 3
    data = json.loads(capsys.readouterr().out.strip())
    assert data["failure_stage"] == "immutable_rail"
    assert data["immutable_rail_violations_count"] == 1

