"""Stdlib-only tests for the ci-local GITHUB_STEP_SUMMARY step in ci.yml."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

CI_WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
STEP_NAME = "Append ci-local receipt summary to GITHUB_STEP_SUMMARY"


def _extract_step_block_and_python() -> tuple[str, str]:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    marker = f"- name: {STEP_NAME}"
    idx = text.find(marker)
    assert idx != -1, f"Missing step {STEP_NAME!r} in {CI_WORKFLOW}"
    rest = text[idx:]
    next_step = rest.find("\n      - name:", len(marker))
    block = rest[:next_step] if next_step != -1 else rest

    match = re.search(r"python3 - <<'PY'\n(.*?)\n\s+PY\b", block, flags=re.DOTALL)
    assert match is not None, "Could not extract inline python3 heredoc from step block"
    script = textwrap.dedent(match.group(1))
    return block, script


def _run_snippet(script: str, runner_temp: Path, summary_path: Path | None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["RUNNER_TEMP"] = str(runner_temp)
    if summary_path is None:
        env.pop("GITHUB_STEP_SUMMARY", None)
    else:
        env["GITHUB_STEP_SUMMARY"] = str(summary_path)
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_ci_workflow_contains_step_summary_step() -> None:
    block, _ = _extract_step_block_and_python()
    assert "if: always()" in block
    assert "GITHUB_STEP_SUMMARY" in block
    assert "ci-local-receipt.json" in block


def test_step_summary_missing_receipt_is_noop(tmp_path: Path) -> None:
    _, script = _extract_step_block_and_python()
    summary = tmp_path / "summary.md"
    result = _run_snippet(script, tmp_path, summary)
    assert result.returncode == 0
    assert not summary.exists()


def test_step_summary_unset_env_is_noop(tmp_path: Path) -> None:
    _, script = _extract_step_block_and_python()
    (tmp_path / "ci-local-receipt.json").write_text(json.dumps({"passed": 5}), encoding="utf-8")
    result = _run_snippet(script, tmp_path, None)
    assert result.returncode == 0


def test_step_summary_valid_receipt_appends_markdown_table(tmp_path: Path) -> None:
    _, script = _extract_step_block_and_python()
    summary = tmp_path / "summary.md"
    receipt = {
        "status": "ok",
        "passed": 12,
        "failed": 1,
        "skipped": 2,
        "duration_s": 3.45,
        "timing_delta_s": -0.15,
    }
    (tmp_path / "ci-local-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    result = _run_snippet(script, tmp_path, summary)
    assert result.returncode == 0
    content = summary.read_text(encoding="utf-8")
    assert "### ci-local receipt summary" in content
    assert "| Metric | Value |" in content
    assert "| Passed | `12` |" in content
    assert "| Failed | `1` |" in content
    assert "| Skipped | `2` |" in content
    assert "| Duration (s) | `3.45` |" in content
    assert "| Timing delta (s) | `-0.15` |" in content


def test_step_summary_malformed_json_exits_zero(tmp_path: Path) -> None:
    _, script = _extract_step_block_and_python()
    summary = tmp_path / "summary.md"
    (tmp_path / "ci-local-receipt.json").write_text("{not-valid-json", encoding="utf-8")
    result = _run_snippet(script, tmp_path, summary)
    assert result.returncode == 0
    assert not summary.exists()
