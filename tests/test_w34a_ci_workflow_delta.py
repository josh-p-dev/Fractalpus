"""Stdlib-only tests verifying ci.yml wires --baseline elegance delta with shallow-clone fallback."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


class TestCIWorkflowDelta(unittest.TestCase):
    def setUp(self) -> None:
        self.text = CI_WORKFLOW.read_text(encoding="utf-8")

    def test_workflow_exists(self) -> None:
        self.assertTrue(CI_WORKFLOW.is_file(), f"Missing workflow file: {CI_WORKFLOW}")

    def test_ci_local_step_is_advisory_and_runs_baseline_delta(self) -> None:
        match = re.search(
            r"-\s+name:\s+Run ci-local incremental & elegance preflight \(advisory\)\s+"
            r"(?P<body>(?:[ ]{8,}.*\n?)+)",
            self.text,
        )
        self.assertIsNotNone(match, "Missing ci-local advisory preflight step in ci.yml")
        body = match.group("body")

        self.assertIn("continue-on-error: true", body)
        self.assertIn("--changed", body)
        self.assertIn("--elegance", body)
        self.assertIn("--baseline origin/main", body)
        self.assertIn("--github-summary", body)

    def test_shallow_clone_fallback_present(self) -> None:
        self.assertRegex(
            self.text,
            r"if\s+git\s+rev-parse\s+--verify\s+--quiet\s+origin/main",
        )
        self.assertIn(
            "fractalpus ci-local --changed --elegance --run-tests --github-summary",
            self.text,
        )


if __name__ == "__main__":
    unittest.main()
