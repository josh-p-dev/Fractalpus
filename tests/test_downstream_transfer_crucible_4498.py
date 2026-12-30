"""End-to-end tests for the Downstream Transfer Crucible (#4498).

Exercises real crucible execution across python, typescript, and rust starter
repositories outside the Fractalpus source tree, the live CLI entrypoint, the
standalone script wrapper, and fail-closed negative paths.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.quality.downstream_crucible import (
    FORBIDDEN_HOST_TOKENS,
    SCHEMA_VERSION,
    SUPPORTED_STACKS,
    DownstreamTransferCrucibleReceiptV1,
    create_starter_repo,
    run_auto_upgrade_canary_rollback_drill,
    run_downstream_transfer_crucible,
    run_stack_crucible,
    scan_for_host_leaks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_STAGES = (
    "import_and_cli_smoke",
    "init_onboarding",
    "doctor_health",
    "swarm_plan_and_pr_hygiene",
    "auto_upgrade_canary_rollback",
)


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def test_full_crucible_run_all_stacks_passes_without_leaks(tmp_path: Path) -> None:
    receipt = run_downstream_transfer_crucible(
        stacks=SUPPORTED_STACKS,
        base_dir=tmp_path,
    )

    assert isinstance(receipt, DownstreamTransferCrucibleReceiptV1)
    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.ok is True, f"Crucible failed: {receipt.to_json()}"
    assert receipt.stacks == list(SUPPORTED_STACKS)
    assert receipt.leaks == []
    assert len(receipt.results) == len(SUPPORTED_STACKS)

    for stack_result in receipt.results:
        assert stack_result.ok is True, f"Stack {stack_result.stack} failed: {stack_result.to_dict()}"
        assert stack_result.leaks == []
        stage_names = [s.stage for s in stack_result.stages]
        assert stage_names == list(EXPECTED_STAGES)
        for stage in stack_result.stages:
            assert stage.ok is True, f"{stack_result.stack}.{stage.stage} failed: {stage.detail}"
            assert stage.exit_code == 0
            assert stage.leaks == []

    json_text = receipt.to_json()
    parsed = json.loads(json_text)
    assert parsed["schema_version"] == SCHEMA_VERSION
    assert parsed["ok"] is True
    assert parsed["stacks"] == list(SUPPORTED_STACKS)
    assert scan_for_host_leaks(json_text) == []

    markdown_text = receipt.to_markdown()
    assert isinstance(markdown_text, str)
    assert markdown_text.strip()
    assert scan_for_host_leaks(markdown_text) == []


def test_cli_transfer_crucible_run_all_stacks(tmp_path: Path) -> None:
    output_dir = tmp_path / "out"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus",
            "transfer-crucible",
            "run",
            "--stacks",
            "python,typescript,rust",
            "--json",
            "--output-dir",
            str(output_dir),
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert proc.returncode == 0, f"CLI failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["ok"] is True
    assert payload["stacks"] == ["python", "typescript", "rust"]
    assert payload["leaks"] == []
    assert scan_for_host_leaks(proc.stdout) == []

    receipt_json_path = output_dir / "receipt.json"
    receipt_md_path = output_dir / "receipt.md"
    assert receipt_json_path.is_file()
    assert receipt_md_path.is_file()

    receipt_json_text = receipt_json_path.read_text(encoding="utf-8")
    receipt_md_text = receipt_md_path.read_text(encoding="utf-8")

    disk_payload = json.loads(receipt_json_text)
    assert disk_payload["ok"] is True
    assert disk_payload["schema_version"] == SCHEMA_VERSION

    assert scan_for_host_leaks(receipt_json_text) == []
    assert scan_for_host_leaks(receipt_md_text) == []


def test_standalone_script_python_stack() -> None:
    script_path = REPO_ROOT / "scripts" / "run_downstream_transfer_crucible.py"
    assert script_path.is_file()

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(script_path),
            "--stacks",
            "python",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert proc.returncode == 0, f"Script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["ok"] is True
    assert payload["stacks"] == ["python"]
    assert len(payload["results"]) == 1
    assert [s["stage"] for s in payload["results"][0]["stages"]] == list(EXPECTED_STAGES)
    assert scan_for_host_leaks(proc.stdout) == []


def test_stage5_tampered_checksum_fails_closed(tmp_path: Path) -> None:
    result = run_auto_upgrade_canary_rollback_drill(
        work_dir=tmp_path / "tamper",
        tamper_checksum=True,
    )

    assert result.stage == "auto_upgrade_canary_rollback"
    assert result.ok is False
    assert result.exit_code != 0
    assert "checksum" in result.detail.lower()
    if "baseline_unchanged" in result.evidence:
        assert result.evidence["baseline_unchanged"] is True


def test_stage5_zip_slip_fails_closed(tmp_path: Path) -> None:
    result = run_auto_upgrade_canary_rollback_drill(
        work_dir=tmp_path / "zipslip",
        inject_zip_slip=True,
    )

    assert result.stage == "auto_upgrade_canary_rollback"
    assert result.ok is False
    assert result.exit_code != 0
    detail_lower = result.detail.lower()
    assert "zip-slip" in detail_lower or "unsafe" in detail_lower
    assert not (tmp_path / "escape.txt").exists()


def test_broken_starter_repo_fails_cleanly(tmp_path: Path) -> None:
    result = run_stack_crucible(
        "python",
        base_dir=tmp_path,
        broken_starter=True,
    )

    assert result.ok is False
    failing_stages = [s for s in result.stages if not s.ok]
    assert len(failing_stages) >= 1
    assert any(s.detail.strip() for s in failing_stages)


def test_injected_host_path_leak_fails_cleanly(tmp_path: Path) -> None:
    result = run_stack_crucible(
        "python",
        base_dir=tmp_path,
        inject_leak=True,
    )

    assert result.ok is False
    all_leaks = list(result.leaks) + [
        leak for stage in result.stages for leak in stage.leaks
    ]
    assert len(all_leaks) > 0


@pytest.mark.parametrize(
    "sample_leak",
    [
        r"D:\Fractalpus\secret.py",
        "scripts/org_bus.py",
        "C:\\" + "Users" + "\\someone\\x",
        "/" + "Users" + "/alice/x",
        "/" + "home" + "/bob/x",
    ],
)
def test_scan_for_host_leaks_detects_forbidden_and_home_paths(sample_leak: str) -> None:
    findings = scan_for_host_leaks(f"log entry referencing {sample_leak} here")
    assert len(findings) >= 1


def test_scan_for_host_leaks_never_allowlists_forbidden_tokens() -> None:
    for token in FORBIDDEN_HOST_TOKENS:
        findings = scan_for_host_leaks(
            f"path={token}/file.py",
            allow_paths=(token, f"{token}/file.py"),
        )
        assert len(findings) >= 1, f"Forbidden token {token!r} was erroneously allowlisted!"

    # Personal home paths may be allowlisted when explicitly passed, but
    # forbidden Fractalpus tokens inside the same text must still be flagged.
    alice_work = "/" + "Users" + "/alice/work"
    mixed = f"ok={alice_work} bad=" + r"D:\Fractalpus\secret.py"
    findings = scan_for_host_leaks(mixed, allow_paths=(alice_work, r"D:\Fractalpus\secret.py"))
    assert len(findings) >= 1
    assert any("fractalpus" in f.lower() for f in findings)


def test_scan_for_host_leaks_allows_exact_host_home_but_rejects_foreign_and_prefix_collision() -> None:
    host_home = Path.home()
    own_path = str(host_home / ".gemini" / "config" / "plugins")
    assert scan_for_host_leaks(f"plugins_dir={own_path}", allow_paths=(host_home,)) == []

    # Prefix-colliding neighbor user must still fail closed.
    neighbor = f"{host_home}2/secret"
    neighbor_findings = scan_for_host_leaks(f"path={neighbor}", allow_paths=(host_home,))
    assert len(neighbor_findings) >= 1

    # Foreign user home path and forbidden Fractalpus token must still fail closed.
    foreign = "/" + "home" + "/other_user/repo"
    bad = f"own={own_path} foreign={foreign} internal=scripts/org_bus.py"
    findings = scan_for_host_leaks(bad, allow_paths=(host_home,))
    assert any("other_user" in f for f in findings)
    assert any("org_bus.py" in f for f in findings)


def test_unsupported_stack_raises_value_error() -> None:
    with pytest.raises(ValueError):
        run_stack_crucible("cobol")

    with pytest.raises(ValueError):
        create_starter_repo("fortran")


def test_create_starter_refuses_inside_repo_tree() -> None:
    inside_repo = REPO_ROOT / "fractalpus"
    with pytest.raises(RuntimeError):
        create_starter_repo(
            "python",
            base_dir=inside_repo,
            repo_root_to_avoid=REPO_ROOT,
        )
