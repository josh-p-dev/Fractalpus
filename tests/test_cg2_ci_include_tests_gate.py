"""Gate test ensuring CI workflow passes --include-tests to anti_theater_guard.py.

Pure stdlib only (no PyYAML dependency).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _validate_and_extract_run_blocks(yaml_text: str) -> list[str]:
    """Validate basic YAML workflow structure using stdlib and extract run: blocks."""
    lines = yaml_text.splitlines()
    if not lines:
        raise ValueError("Workflow YAML is empty")

    has_jobs = False
    has_steps = False
    run_blocks: list[str] = []

    i = 0
    while i < len(lines):
        line = lines[i]
        if "\t" in line:
            raise ValueError(f"Tab character found on line {i + 1}")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        if re.match(r"^jobs:\s*(#.*)?$", line):
            has_jobs = True
        if re.match(r"^\s+steps:\s*(#.*)?$", line):
            has_steps = True

        run_match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if run_match:
            base_indent = len(run_match.group(1))
            rhs = run_match.group(2).strip()
            if rhs in {"|", "|-", "|+", ">", ">-", ">+"}:
                block_lines: list[str] = []
                i += 1
                while i < len(lines):
                    next_line = lines[i]
                    if not next_line.strip():
                        block_lines.append("")
                        i += 1
                        continue
                    next_indent = len(next_line) - len(next_line.lstrip(" "))
                    if next_indent <= base_indent:
                        break
                    block_lines.append(next_line)
                    i += 1
                run_blocks.append("\n".join(block_lines))
                continue
            run_blocks.append(rhs)

        i += 1

    if not has_jobs:
        raise ValueError("Workflow YAML missing top-level 'jobs:' section")
    if not has_steps:
        raise ValueError("Workflow YAML missing 'steps:' section")

    return run_blocks


def _find_missing_include_tests(yaml_text: str) -> list[str]:
    """Return any anti_theater_guard.py invocations missing --include-tests."""
    run_blocks = _validate_and_extract_run_blocks(yaml_text)
    offenders: list[str] = []
    for block in run_blocks:
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "scripts/anti_theater_guard.py" in stripped and "--include-tests" not in stripped:
                offenders.append(stripped)
    return offenders


def test_ci_workflow_anti_theater_guard_includes_tests() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    offenders = _find_missing_include_tests(text)
    assert not offenders, (
        "Found anti_theater_guard.py invocations in ci.yml missing --include-tests: "
        f"{offenders}"
    )


def test_ci_workflow_has_anti_theater_guard_invocations() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    run_blocks = _validate_and_extract_run_blocks(text)
    hits = [
        line.strip()
        for block in run_blocks
        for line in block.splitlines()
        if not line.strip().startswith("#") and "scripts/anti_theater_guard.py" in line
    ]
    assert len(hits) >= 2, f"Expected at least 2 anti_theater_guard.py invocations, got {hits}"


def test_validator_rejects_missing_include_tests() -> None:
    synthetic_workflow = """\
name: Synthetic CI
on: push
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - name: Anti-theater
        run: |
          PYTHONPATH="" python -B scripts/anti_theater_guard.py --strict --format json
"""
    offenders = _find_missing_include_tests(synthetic_workflow)
    assert len(offenders) == 1
    assert "scripts/anti_theater_guard.py" in offenders[0]
