"""Behavioral tests for unified native parity_oracle.py & 5 unwired Blood crates (#4200)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from fractalpus.native.parity_oracle import (
    UNWIRED_BLOOD_CRATES,
    ParityCase,
    default_hook_parity_corpus,
    main as parity_oracle_main,
    normalize_hook_decision,
    run_hook_guard_parity,
    verify_blood_crates,
)
from fractalpus.native_cutover.blood_path import (
    locate_blood,
    locate_fractalpus_native,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_unwired_blood_crates_manifests_exist() -> None:
    """All 5 unwired Blood crate directories and package.blood manifests exist."""
    assert len(UNWIRED_BLOOD_CRATES) == 5
    native_root = REPO_ROOT / "fractalpus-native"
    workspace_text = (native_root / "workspace.blood").read_text(encoding="utf-8")

    for crate_name, rel_path in UNWIRED_BLOOD_CRATES:
        crate_dir = native_root / rel_path
        manifest = crate_dir / "package.blood"
        assert crate_dir.is_dir(), f"Missing crate directory: {crate_dir}"
        assert manifest.is_file(), f"Missing package.blood: {manifest}"
        assert f'"{rel_path}"' in workspace_text, (
            f"Crate {rel_path!r} ({crate_name}) not registered in workspace.blood"
        )


def test_normalize_hook_decision_fail_closed() -> None:
    """Decision normalization handles allow/deny variants and fails closed on errors."""
    assert normalize_hook_decision('{"decision":"allow"}', 0) == "allow"
    assert normalize_hook_decision('{"decision":"deny","reason":"blocked"}', 0) == "deny"
    assert (
        normalize_hook_decision(
            '{"hookSpecificOutput":{"permissionDecision":"deny"}}', 0
        )
        == "deny"
    )
    assert normalize_hook_decision("{}", 0) == "allow"
    assert normalize_hook_decision("", 0) == "allow"
    assert normalize_hook_decision("not-json-at-all", 0) == "deny"
    assert normalize_hook_decision('{"decision":"allow"}', 1) == "deny"


def test_hook_parity_detects_mismatch_fail_closed(tmp_path: Path) -> None:
    """Parity oracle fails closed when native and Python decisions disagree."""
    py_hook = tmp_path / "py_hook.py"
    py_hook.write_text(
        "import json, sys\n"
        "data = json.loads(sys.stdin.read())\n"
        "cmd = data.get('tool_input', {}).get('CommandLine', '')\n"
        "dec = 'deny' if 'force' in cmd else 'allow'\n"
        "print(json.dumps({'decision': dec}))\n",
        encoding="utf-8",
    )

    # Discrepant native runner that always allows even on deny case.
    fake_native = tmp_path / "fake_native.py"
    fake_native.write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )

    corpus = (
        ParityCase(
            case_id="benign",
            description="Benign command",
            expected_decision="allow",
            payload={"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}},
        ),
        ParityCase(
            case_id="force_push",
            description="Force push command",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push --force origin main"},
            },
        ),
    )

    report = run_hook_guard_parity(
        corpus=corpus,
        repo_root=REPO_ROOT,
        native_bin=sys.executable,
        native_args=("-B", str(fake_native)),
        python_hook=py_hook,
    )
    assert report.parity_ok is False
    assert report.status == "failed"
    assert report.total_cases == 2
    assert report.matched_cases == 1
    assert len(report.mismatches) == 1
    assert report.mismatches[0].case_id == "force_push"
    assert report.mismatches[0].python_decision == "deny"
    assert report.mismatches[0].native_decision == "allow"


def test_hook_parity_passes_when_aligned(tmp_path: Path) -> None:
    """Parity oracle passes with 100% agreement when both engines match."""
    hook_script = tmp_path / "aligned_hook.py"
    hook_script.write_text(
        "import json, sys\n"
        "data = json.loads(sys.stdin.read())\n"
        "cmd = data.get('tool_input', {}).get('CommandLine', '')\n"
        "dec = 'deny' if 'force' in cmd else 'allow'\n"
        "print(json.dumps({'decision': dec}))\n",
        encoding="utf-8",
    )
    corpus = (
        ParityCase(
            case_id="benign",
            description="Benign",
            expected_decision="allow",
            payload={"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}},
        ),
        ParityCase(
            case_id="force_push",
            description="Force push",
            expected_decision="deny",
            payload={
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "git push --force origin main"},
            },
        ),
    )
    report = run_hook_guard_parity(
        corpus=corpus,
        repo_root=REPO_ROOT,
        native_bin=sys.executable,
        native_args=("-B", str(hook_script)),
        python_hook=hook_script,
    )
    assert report.parity_ok is True
    assert report.status == "passed"
    assert report.matched_cases == 2
    assert report.mismatches == ()


def test_live_hook_guard_parity_when_native_available() -> None:
    """Run real live hook parity against fractalpus-native when installed on host."""
    native_bin = locate_fractalpus_native(repo_root=REPO_ROOT)
    if native_bin is None:
        pytest.skip("fractalpus-native binary not installed on this host")

    report = run_hook_guard_parity(
        corpus=default_hook_parity_corpus(),
        repo_root=REPO_ROOT,
        native_bin=native_bin,
    )
    assert report.total_cases >= 10
    assert report.parity_ok is True, f"Hook parity mismatches: {report.mismatches}"
    assert report.native_ms > 0.0
    assert report.python_ms > 0.0


def test_verify_blood_crates_unavailable_clean_receipt(tmp_path: Path) -> None:
    """When blood binary is absent, verify_blood_crates returns clean unavailable receipts."""
    missing_blood = tmp_path / "nonexistent_blood_bin"
    report = verify_blood_crates(
        repo_root=REPO_ROOT,
        blood_bin=missing_blood,
    )
    assert report.all_ok is False
    assert report.status == "unavailable"
    assert len(report.receipts) == 5
    assert all(r.status == "skipped" for r in report.receipts)


def test_live_verify_blood_crate_when_blood_available() -> None:
    """Run live blood check + blood test on smartscripts_verify when blood is installed."""
    blood_bin = locate_blood(repo_root=REPO_ROOT)
    if blood_bin is None:
        pytest.skip("blood compiler not installed on this host")

    report = verify_blood_crates(
        crates=(("smartscripts_verify", "smartscripts/verify_proofs"),),
        repo_root=REPO_ROOT,
        blood_bin=blood_bin,
        run_tests=True,
    )
    assert report.all_ok is True, f"Crate verification failed: {report.receipts}"
    assert report.status == "passed"
    assert len(report.receipts) == 1
    assert report.receipts[0].check_ok is True
    assert report.receipts[0].test_ok is True
    assert report.receipts[0].exit_code == 0


def test_cli_json_output_contract(capsys: pytest.CaptureFixture[str]) -> None:
    """CLI --hooks-only --json emits valid structured JSON contract."""
    rc = parity_oracle_main(["--hooks-only", "--json", "--repo-root", str(REPO_ROOT)])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "overall_ok" in payload
    assert "hooks" in payload
    assert payload["crates"] is None
    assert isinstance(payload["hooks"], dict)
    assert "parity_ok" in payload["hooks"]
    assert "total_cases" in payload["hooks"]
    assert rc in (0, 1)
