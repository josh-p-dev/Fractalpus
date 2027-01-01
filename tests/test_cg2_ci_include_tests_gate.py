"""Gate test ensuring CI workflow PR anti_theater_guard.py step passes --include-tests and --strict.

Pure stdlib only (no PyYAML dependency).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _validate_and_extract_steps(yaml_text: str) -> list[dict[str, str]]:
    """Validate basic YAML workflow structure using stdlib and extract step metadata."""
    lines = yaml_text.splitlines()
    if not lines:
        raise ValueError("Workflow YAML is empty")

    has_jobs = False
    has_steps = False
    steps: list[dict[str, str]] = []
    current_step: dict[str, str] | None = None
    step_indent: int | None = None

    i = 0
    while i < len(lines):
        line = lines[i]
        if "\t" in line:
            raise ValueError(f"Tab character found on line {i + 1}")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        indent = len(line) - len(line.lstrip(" "))
        if re.match(r"^jobs:\s*(#.*)?$", line):
            has_jobs = True
        if re.match(r"^\s+steps:\s*(#.*)?$", line):
            has_steps = True

        step_start = re.match(r"^(\s*)-\s+(.*)$", line)
        if step_start and has_steps:
            if current_step is not None:
                steps.append(current_step)
            step_indent = len(step_start.group(1))
            current_step = {"name": "", "if": "", "run": ""}
            rest = step_start.group(2).strip()
            if rest.startswith("name:"):
                current_step["name"] = rest.split(":", 1)[1].strip()
            i += 1
            continue

        if current_step is not None and step_indent is not None and indent > step_indent:
            if stripped.startswith("name:"):
                current_step["name"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("if:"):
                current_step["if"] = stripped.split(":", 1)[1].strip()
            else:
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
                        current_step["run"] = "\n".join(block_lines)
                        continue
                    current_step["run"] = rhs

        i += 1

    if current_step is not None:
        steps.append(current_step)

    if not has_jobs:
        raise ValueError("Workflow YAML missing top-level 'jobs:' section")
    if not has_steps:
        raise ValueError("Workflow YAML missing 'steps:' section")

    return steps


def _find_pr_anti_theater_offenders(yaml_text: str) -> list[str]:
    """Return any pull_request anti_theater_guard.py invocations missing --include-tests or --strict."""
    steps = _validate_and_extract_steps(yaml_text)
    offenders: list[str] = []
    for step in steps:
        cond = step["if"]
        if "github.event_name == 'pull_request'" not in cond:
            continue
        for line in step["run"].splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "scripts/anti_theater_guard.py" in stripped and (
                "--include-tests" not in stripped or "--strict" not in stripped
            ):
                offenders.append(stripped)
    return offenders


def test_ci_workflow_pr_anti_theater_guard_includes_tests_and_strict() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    offenders = _find_pr_anti_theater_offenders(text)
    assert not offenders, (
        "Found pull_request anti_theater_guard.py invocations in ci.yml missing "
        f"--include-tests or --strict: {offenders}"
    )


def test_ci_workflow_has_pr_anti_theater_guard_invocation() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    steps = _validate_and_extract_steps(text)
    hits = [
        line.strip()
        for step in steps
        if "github.event_name == 'pull_request'" in step["if"]
        for line in step["run"].splitlines()
        if not line.strip().startswith("#") and "scripts/anti_theater_guard.py" in line
    ]
    assert len(hits) >= 1, f"Expected at least 1 pull_request anti_theater_guard.py invocation, got {hits}"
    assert any("--include-tests" in h and "--strict" in h for h in hits), (
        f"Expected pull_request anti_theater_guard.py invocation with --include-tests and --strict, got {hits}"
    )


def test_validator_rejects_missing_include_tests_on_pr_step() -> None:
    synthetic_workflow = """\
name: Synthetic CI
on: pull_request
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - name: Anti-theater PR
        if: github.event_name == 'pull_request'
        run: |
          PYTHONPATH="" python -B scripts/anti_theater_guard.py --files foo.py --strict --format text
"""
    offenders = _find_pr_anti_theater_offenders(synthetic_workflow)
    assert len(offenders) == 1
    assert "scripts/anti_theater_guard.py" in offenders[0]
