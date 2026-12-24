"""Stdlib-only unit tests for ci-local --output-json persistence in CI workflow."""

from __future__ import annotations

from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _extract_ci_local_step_lines(workflow_text: str) -> list[str]:
    """Extract the lines belonging to the advisory ci-local step in fast-gate."""
    lines = workflow_text.splitlines()
    start_idx: int | None = None
    step_indent = 0
    for idx, line in enumerate(lines):
        if "name: Run ci-local incremental & elegance preflight (advisory)" in line:
            start_idx = idx
            step_indent = len(line) - len(line.lstrip(" "))
            break
    if start_idx is None:
        return []

    collected = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped.startswith("- name:") and indent <= step_indent:
            break
        if stripped and not stripped.startswith("#") and indent < step_indent:
            break
        collected.append(line)
    return collected


class TestCiWorkflowOutputJson(unittest.TestCase):
    """Verify fast-gate persists ci-local receipts via --output-json."""

    def setUp(self) -> None:
        self.workflow_text = CI_WORKFLOW.read_text(encoding="utf-8")
        self.step_lines = _extract_ci_local_step_lines(self.workflow_text)
        self.step_text = "\n".join(self.step_lines)

    def test_ci_local_step_exists_and_is_advisory(self) -> None:
        self.assertTrue(self.step_lines, "ci-local advisory step not found in ci.yml")
        self.assertIn("continue-on-error: true", self.step_text)
        self.assertIn("timeout-minutes: 3", self.step_text)

    def test_ci_local_step_persists_output_json_in_both_branches(self) -> None:
        run_lines = [line.strip() for line in self.step_lines if line.strip().startswith("run:")]
        self.assertEqual(len(run_lines), 1, f"Expected single run line, got {run_lines}")
        run_cmd = run_lines[0]

        self.assertIn("if git rev-parse --verify --quiet origin/main >/dev/null;", run_cmd)
        self.assertIn("; else ", run_cmd)

        then_branch, else_branch = run_cmd.split("; else ", maxsplit=1)
        self.assertIn("--baseline origin/main", then_branch)
        self.assertNotIn("--baseline origin/main", else_branch)

        for branch_name, branch in (("then", then_branch), ("else", else_branch)):
            for flag in ("--changed", "--elegance", "--github-summary", "--json", "--output-json"):
                self.assertIn(flag, branch, f"Missing {flag} in {branch_name} branch")
            self.assertNotIn("--run-tests", branch, f"Unexpected --run-tests in {branch_name} branch")
            self.assertIn("ci-local-receipt.json", branch, f"Missing receipt filename in {branch_name} branch")


if __name__ == "__main__":
    unittest.main()
