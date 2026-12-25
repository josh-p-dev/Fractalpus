"""Tests for Aspect-Decomposed BoN-MAV Weak-to-Strong PR Verification Engine (#2148)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.bon_mav.verifier import (
    AspectVerdict,
    BenchmarkCase,
    benchmark_diff_corpus,
    list_aspects,
    register_aspect,
    unregister_aspect,
    verify_diff,
)
from fractalpus.commands.bon_mav_cmd import COMMAND_SPEC


def _make_diff(file_path: str, added_lines: list[str]) -> str:
    body = "\n".join(f"+{line}" for line in added_lines)
    return (
        f"diff --git a/{file_path} b/{file_path}\n"
        f"--- a/{file_path}\n"
        f"+++ b/{file_path}\n"
        f"@@ -1,2 +1,{len(added_lines)} @@\n"
        f"{body}\n"
    )


def _build_representative_corpus() -> list[BenchmarkCase]:
    """Build 24 representative PR diff cases (>= 20) spanning all 4 orthogonal aspects + clean diffs."""
    return [
        # --- 6 Clean diffs ---
        BenchmarkCase(
            case_id="clean_01_helper",
            diff_text=_make_diff(
                "fractalpus/math_utils.py",
                ["def clamp_ratio(x: float) -> float:", "    return max(0.0, min(1.0, x))"],
            ),
            has_defect=False,
        ),
        BenchmarkCase(
            case_id="clean_02_dataclass",
            diff_text=_make_diff(
                "fractalpus/models.py",
                ["from dataclasses import dataclass", "@dataclass(frozen=True)", "class Item:", "    name: str"],
            ),
            has_defect=False,
        ),
        BenchmarkCase(
            case_id="clean_03_test",
            diff_text=_make_diff(
                "tests/test_math_utils.py",
                ["def test_clamp_ratio():", "    assert clamp_ratio(1.5) == 1.0"],
            ),
            has_defect=False,
        ),
        BenchmarkCase(
            case_id="clean_04_guarded_optional",
            diff_text=_make_diff(
                "fractalpus/optional_feat.py",
                ["try:", "    import numpy as np", "except ImportError:", "    np = None"],
            ),
            has_defect=False,
        ),
        BenchmarkCase(
            case_id="clean_05_command_cell",
            diff_text=_make_diff(
                "fractalpus/commands/sample_cmd.py",
                ["from fractalpus.commands import CommandSpec", "def cmd_sample(args): return 0", "COMMAND_SPEC = CommandSpec(name='sample', handler=cmd_sample)"],
            ),
            has_defect=False,
        ),
        BenchmarkCase(
            case_id="clean_06_env_lookup",
            diff_text=_make_diff(
                "fractalpus/client.py",
                ["import os", "def get_token() -> str:", "    return os.environ.get('API_TOKEN', '')"],
            ),
            has_defect=False,
        ),
        # --- 5 Behavioral invariant defects ---
        BenchmarkCase(
            case_id="beh_01_bare_except",
            diff_text=_make_diff(
                "fractalpus/parser.py",
                ["def parse(x):", "    try:", "        return int(x)", "    except:", "        return 0"],
            ),
            has_defect=True,
            expected_aspect="behavioral_invariants",
        ),
        BenchmarkCase(
            case_id="beh_02_swallowed_exception",
            diff_text=_make_diff(
                "fractalpus/loader.py",
                ["def load(p):", "    try:", "        return p.read_text()", "    except Exception:", "        pass"],
            ),
            has_defect=True,
            expected_aspect="behavioral_invariants",
        ),
        BenchmarkCase(
            case_id="beh_03_mutable_default",
            diff_text=_make_diff(
                "fractalpus/collector.py",
                ["def collect(item, bucket=[]):", "    bucket.append(item)", "    return bucket"],
            ),
            has_defect=True,
            expected_aspect="behavioral_invariants",
        ),
        BenchmarkCase(
            case_id="beh_04_unimplemented_stub",
            diff_text=_make_diff(
                "fractalpus/engine.py",
                ["def run_step(ctx):", "    raise NotImplementedError('later')"],
            ),
            has_defect=True,
            expected_aspect="behavioral_invariants",
        ),
        BenchmarkCase(
            case_id="beh_05_dead_branch",
            diff_text=_make_diff(
                "fractalpus/router.py",
                ["def route(x):", "    if False:", "        return 'never'", "    return x"],
            ),
            has_defect=True,
            expected_aspect="behavioral_invariants",
        ),
        # --- 5 Privacy / Security defects ---
        BenchmarkCase(
            case_id="sec_01_aws_key",
            diff_text=_make_diff(
                "fractalpus/cloud.py",
                ["AWS_KEY = '" + "AKIA" + "1234567890ABCDEF'"],
            ),
            has_defect=True,
            expected_aspect="privacy_security_rails",
        ),
        BenchmarkCase(
            case_id="sec_02_shell_true",
            diff_text=_make_diff(
                "fractalpus/runner.py",
                ["import subprocess", "subprocess.run(cmd, shell=True)"],
            ),
            has_defect=True,
            expected_aspect="privacy_security_rails",
        ),
        BenchmarkCase(
            case_id="sec_03_eval_call",
            diff_text=_make_diff(
                "fractalpus/expr.py",
                ["def calc(s):", "    return eval(s)"],
            ),
            has_defect=True,
            expected_aspect="privacy_security_rails",
        ),
        BenchmarkCase(
            case_id="sec_04_env_file_read",
            diff_text=_make_diff(
                "fractalpus/config_reader.py",
                ["data = open('.env').read()"],
            ),
            has_defect=True,
            expected_aspect="privacy_security_rails",
        ),
        BenchmarkCase(
            case_id="sec_05_local_path_leak",
            diff_text=_make_diff(
                "fractalpus/paths.py",
                ["DEFAULT_DIR = '" + "/Users" + "/alice/private/workspace'"],
            ),
            has_defect=True,
            expected_aspect="privacy_security_rails",
        ),
        # --- 4 Anti-cement hygiene defects ---
        BenchmarkCase(
            case_id="cement_01_count_pin",
            diff_text=_make_diff(
                "tests/test_registry.py",
                ["def test_skills():", "    assert len(skills) == 42"],
            ),
            has_defect=True,
            expected_aspect="anti_cement_hygiene",
        ),
        BenchmarkCase(
            case_id="cement_02_workflow_grep",
            diff_text=_make_diff(
                "tests/test_ci.py",
                ["def test_ci():", "    text = Path('.github/workflows/ci.yml').read_text()"],
            ),
            has_defect=True,
            expected_aspect="anti_cement_hygiene",
        ),
        BenchmarkCase(
            case_id="cement_03_invented_cap",
            diff_text=_make_diff(
                "fractalpus/pool.py",
                ["HARD_CAP_WORKERS = 4"],
            ),
            has_defect=True,
            expected_aspect="anti_cement_hygiene",
        ),
        BenchmarkCase(
            case_id="cement_04_ssot_price_dup",
            diff_text=_make_diff(
                "fractalpus/pricing_helper.py",
                ["JEV_INPUT_PRICE = 0.042"],
            ),
            has_defect=True,
            expected_aspect="anti_cement_hygiene",
        ),
        # --- 4 Packaging compatibility defects ---
        BenchmarkCase(
            case_id="pkg_01_sys_path_hack",
            diff_text=_make_diff(
                "fractalpus/bootstrap.py",
                ["import sys", "sys.path.insert(0, '/opt/local')"],
            ),
            has_defect=True,
            expected_aspect="packaging_compat",
        ),
        BenchmarkCase(
            case_id="pkg_02_unguarded_optional",
            diff_text=_make_diff(
                "fractalpus/vision_helper.py",
                ["import cv2", "def blur(img): return cv2.blur(img, (3, 3))"],
            ),
            has_defect=True,
            expected_aspect="packaging_compat",
        ),
        BenchmarkCase(
            case_id="pkg_03_missing_command_spec",
            diff_text=_make_diff(
                "fractalpus/commands/broken_cmd.py",
                ["def cmd_broken(args):", "    return 0"],
            ),
            has_defect=True,
            expected_aspect="packaging_compat",
        ),
        BenchmarkCase(
            case_id="pkg_04_local_dep_pyproject",
            diff_text=_make_diff(
                "pyproject.toml",
                ["dependencies = ['helper @ file:///tmp/helper']"],
            ),
            has_defect=True,
            expected_aspect="packaging_compat",
        ),
    ]


def test_benchmark_corpus_recall_and_token_efficiency() -> None:
    """BoN-MAV achieves >= monolithic recall at <= 50% verification token cost over >= 20 cases."""
    corpus = _build_representative_corpus()
    assert len(corpus) >= 20

    summary = benchmark_diff_corpus(corpus, use_jev=False)
    assert summary.total_cases == len(corpus)
    assert summary.bon_mav_recall >= summary.monolithic_recall
    assert summary.bon_mav_recall == 1.0
    assert summary.bon_mav_fpr == 0.0
    assert summary.token_cost_ratio <= 0.50


def test_security_privacy_orthogonal_veto_blocks_approval() -> None:
    """Security/privacy failure cleanly vetoes approval even when the other 3 aspects pass."""
    diff = _make_diff(
        "fractalpus/clean_looking.py",
        [
            "import subprocess",
            "def run_cmd(cmd: str) -> int:",
            "    return subprocess.run(cmd, shell=True).returncode",
        ],
    )
    report = verify_diff(diff, use_jev=False)
    assert report.approved is False
    assert report.outcome == "VETOED"
    assert "privacy_security_rails" in report.vetoed_by

    by_aspect = {v.aspect: v for v in report.verdicts}
    assert by_aspect["privacy_security_rails"].passed is False
    assert by_aspect["behavioral_invariants"].passed is True
    assert by_aspect["anti_cement_hygiene"].passed is True
    assert by_aspect["packaging_compat"].passed is True


def test_extensible_aspect_registry() -> None:
    """Custom orthogonal aspects can be registered, executed, and unregistered."""
    def _custom_aspect(chunks, diff_text):
        return AspectVerdict(
            aspect="custom_doc_check",
            passed=True,
            score=1.0,
            confidence=0.95,
            findings=(),
            tokens_used=20,
            cost_usd=0.0,
            backend="deterministic",
        )

    register_aspect("custom_doc_check", _custom_aspect, hard_veto=False)
    try:
        assert "custom_doc_check" in list_aspects()
        diff = _make_diff("fractalpus/ok.py", ["X = 1"])
        report = verify_diff(diff, use_jev=False)
        assert any(v.aspect == "custom_doc_check" for v in report.verdicts)
        assert report.approved is True
    finally:
        unregister_aspect("custom_doc_check")
    assert "custom_doc_check" not in list_aspects()


def test_unkeyed_ci_safety_deterministic_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engine runs cleanly with JEV_API_KEY='' and falls back to deterministic backend."""
    monkeypatch.setenv("JEV_API_KEY", "")
    diff = _make_diff("fractalpus/ok.py", ["def add(a: int, b: int) -> int:", "    return a + b"])
    report = verify_diff(diff, use_jev=True)
    assert report.approved is True
    assert all(v.backend == "deterministic" for v in report.verdicts)
    assert report.total_cost_usd == 0.0


def test_cli_bon_mav_command_spec_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Cellular CLI `fractalpus bon-mav verify --diff-file ... --json --no-jev` outputs valid JSON."""
    diff_path = tmp_path / "sample.diff"
    diff_path.write_text(
        _make_diff("fractalpus/ok.py", ["def greet(name: str) -> str:", "    return f'hi {name}'"]),
        encoding="utf-8",
    )

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    COMMAND_SPEC.register_parser(subparsers)
    args = parser.parse_args(["bon-mav", "verify", "--diff-file", str(diff_path), "--json", "--no-jev"])
    rc = args.func(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["approved"] is True
    assert payload["outcome"] == "APPROVED"
    assert len(payload["verdicts"]) == 4


def test_cli_bon_mav_real_subprocess_invocation(tmp_path: Path) -> None:
    """Real CLI subprocess invocation via `scripts/fractalpus_cli.py bon-mav verify`."""
    diff_path = tmp_path / "veto.diff"
    diff_path.write_text(
        _make_diff("fractalpus/leak.py", ["TOKEN = '" + "AKIA" + "1234567890ABCDEF'"]),
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "fractalpus_cli.py"),
            "bon-mav",
            "verify",
            "--diff-file",
            str(diff_path),
            "--json",
            "--no-jev",
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["approved"] is False
    assert payload["outcome"] == "VETOED"
    assert "privacy_security_rails" in payload["vetoed_by"]
