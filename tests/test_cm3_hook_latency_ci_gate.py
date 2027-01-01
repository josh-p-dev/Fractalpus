"""Behavioral & adversarial tests for the CM-3 real subprocess hook latency crucible & 3-OS CI gate."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "blood-fastpath.yml"


def _run_crucible(hooks_json: Path, output_path: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.hooks_bench.native_hook_crucible",
            "--hooks-json",
            str(hooks_json),
            "--output",
            str(output_path),
            *extra_args,
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_crucible_pass_within_budget_emits_atomic_receipt(tmp_path: Path) -> None:
    hooks_json = tmp_path / "hooks.json"
    receipt_path = tmp_path / "receipt.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": [sys.executable, "-c", "pass"]},
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    proc = _run_crucible(hooks_json, receipt_path, "--iterations", "3", "--max-p99-ms", "5000.0", "--max-p50-ms", "5000.0")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert receipt_path.is_file()

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == "hook_crucible.v1"
    assert receipt["status"] == "pass"
    for field in ("p50_ms", "p95_ms", "p99_ms", "cold_ms", "warm_ms"):
        assert isinstance(receipt[field], (int, float))
        assert receipt[field] >= 0.0


def test_crucible_fails_when_hook_exceeds_p99_budget(tmp_path: Path) -> None:
    hooks_json = tmp_path / "hooks.json"
    receipt_path = tmp_path / "receipt.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": [sys.executable, "-c", "import time; time.sleep(0.05)"]},
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    proc = _run_crucible(hooks_json, receipt_path, "--iterations", "3", "--max-p99-ms", "10.0", "--max-p50-ms", "10.0")
    assert proc.returncode == 1
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == "hook_crucible.v1"
    assert receipt["status"] == "fail"
    assert receipt["p99_ms"] > 10.0


def test_crucible_fails_closed_on_missing_binary(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does_not_exist_hook_bin"
    hooks_json = tmp_path / "hooks.json"
    receipt_path = tmp_path / "receipt.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": [str(missing_bin), "pre-tool-use"]},
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    proc = _run_crucible(hooks_json, receipt_path, "--iterations", "2", "--max-p99-ms", "10.0", "--max-p50-ms", "4.0")
    assert proc.returncode != 0
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == "hook_crucible.v1"
    assert receipt["status"] == "failed_missing_binary"
    assert len(receipt["missing_binaries"]) == 1


def test_blood_fastpath_workflow_wires_three_os_crucible_gate() -> None:
    assert WORKFLOW_PATH.is_file()
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert re.search(r"^  detect-blood-only:\s*$", text, re.MULTILINE)
    assert re.search(r"^  blood-fastpath:\s*$", text, re.MULTILINE)
    crucible_match = re.search(r"^  hook-latency-crucible:\s*$", text, re.MULTILINE)
    assert crucible_match is not None

    crucible_section = text[crucible_match.start() :]
    next_job_match = re.search(r"^  [a-zA-Z0-9_-]+:\s*$", crucible_section[len(crucible_match.group(0)) :], re.MULTILINE)
    if next_job_match is not None:
        crucible_section = crucible_section[: len(crucible_match.group(0)) + next_job_match.start()]

    for os_name, max_p50, max_p99 in (
        ("ubuntu-latest", "4.0", "10.0"),
        ("macos-latest", "20.0", "40.0"),
        ("windows-latest", "50.0", "80.0"),
    ):
        assert os_name in crucible_section
        os_match = re.search(
            rf"- os: {re.escape(os_name)}\b.*?max_p50_ms: \"{re.escape(max_p50)}\".*?max_p99_ms: \"{re.escape(max_p99)}\"",
            crucible_section,
            re.DOTALL,
        )
        assert os_match is not None, f"Missing tight budget {max_p50}/{max_p99} for {os_name}"
    assert "fractalpus.hooks_bench.native_hook_crucible" in crucible_section
    assert "--max-p99-ms ${{ matrix.max_p99_ms }}" in crucible_section
    assert "--max-p50-ms ${{ matrix.max_p50_ms }}" in crucible_section
