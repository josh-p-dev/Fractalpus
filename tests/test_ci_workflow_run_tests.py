"""Stdlib-only tests verifying ci.yml fast-gate dogfoods `ci-local --run-tests`."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
STEP_NAME = "Run ci-local incremental & elegance preflight (advisory)"


def _extract_fast_gate_job(text: str) -> str:
    match = re.search(r"^  fast-gate-static:\n(.*?)(?=^  [A-Za-z0-9_-]+:|\Z)", text, re.M | re.S)
    if not match:
        raise AssertionError("fast-gate job not found in .github/workflows/ci.yml")
    return match.group(1)


def _extract_advisory_step(job_text: str) -> str:
    pattern = rf"(      - name: {re.escape(STEP_NAME)}\n.*?)(?=\n      - name: |\Z)"
    match = re.search(pattern, job_text, re.S)
    if not match:
        raise AssertionError(f"Advisory step '{STEP_NAME}' not found in fast-gate job")
    return match.group(1)


class TestCiWorkflowRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.fast_gate = _extract_fast_gate_job(self.workflow_text)
        self.step = _extract_advisory_step(self.fast_gate)

    def test_step_is_advisory_with_timeout_cap(self) -> None:
        self.assertRegex(self.step, r"(?m)^        continue-on-error:\s*true\s*$")
        timeout_match = re.search(r"(?m)^        timeout-minutes:\s*(\d+)\s*$", self.step)
        self.assertIsNotNone(timeout_match, "Expected advisory step to define timeout-minutes")
        assert timeout_match is not None
        self.assertGreater(int(timeout_match.group(1)), 0)

    def test_both_fallback_branches_dogfood_run_tests_without_dry_run(self) -> None:
        run_match = re.search(r"(?m)^        run:\s*(.+)$", self.step)
        self.assertIsNotNone(run_match, "Expected single-line run command in advisory step")
        assert run_match is not None
        cmd = run_match.group(1)

        self.assertNotIn("--dry-run", cmd)
        self.assertNotIn("--run-tests", cmd)

        branch_match = re.match(
            r"if git rev-parse --verify --quiet origin/main >/dev/null;\s*then\s+(.+?);\s*else\s+(.+?);\s*fi$",
            cmd,
        )
        self.assertIsNotNone(branch_match, f"Unexpected fallback structure: {cmd}")
        assert branch_match is not None

        with_origin, fallback = branch_match.group(1), branch_match.group(2)

        for branch in (with_origin, fallback):
            self.assertIn("fractalpus ci-local --changed --elegance", branch)
            self.assertNotIn("--run-tests", branch)
            self.assertIn("--github-summary", branch)
            self.assertIn("--json", branch)
            self.assertIn("--output-json", branch)
            self.assertNotIn("--dry-run", branch)

        self.assertIn("--baseline origin/main", with_origin)
        self.assertNotIn("--baseline origin/main", fallback)


if __name__ == "__main__":
    unittest.main()
