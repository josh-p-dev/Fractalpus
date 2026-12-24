from __future__ import annotations

import pathlib
import unittest


WORKFLOW_PATH = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _extract_fast_gate_job(text: str) -> str:
    lines = text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines):
        if line == "  fast-gate-static:":
            start_idx = idx
            break
    if start_idx is None:
        raise AssertionError("fast-gate job not found in .github/workflows/ci.yml")

    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        line = lines[idx]
        if line.startswith("  ") and not line.startswith("   ") and line.rstrip().endswith(":"):
            end_idx = idx
            break
    return "\n".join(lines[start_idx:end_idx])


def _extract_step_block(job_text: str, step_name: str) -> str:
    marker = f"      - name: {step_name}"
    lines = job_text.splitlines()
    start_idx = None
    for idx, line in enumerate(lines):
        if line == marker:
            start_idx = idx
            break
    if start_idx is None:
        raise AssertionError(f"Step {step_name!r} not found in fast-gate job")

    end_idx = len(lines)
    for idx in range(start_idx + 1, len(lines)):
        if lines[idx].startswith("      - name: "):
            end_idx = idx
            break
    return "\n".join(lines[start_idx:end_idx])


class TestCiWorkflowReceiptArtifact(unittest.TestCase):
    def test_fast_gate_writes_and_uploads_ci_local_receipt_artifact(self) -> None:
        workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        fast_gate = _extract_fast_gate_job(workflow_text)

        preflight_step = _extract_step_block(
            fast_gate,
            "Run ci-local incremental & elegance preflight (advisory)",
        )
        self.assertIn("${RUNNER_TEMP:-/tmp}/ci-local-receipt.json", preflight_step)

        upload_step = _extract_step_block(
            fast_gate,
            "Upload ci-local receipt artifact (advisory)",
        )
        self.assertIn("if: always()", upload_step)
        self.assertIn("uses: actions/upload-artifact@v4", upload_step)
        self.assertIn("name: ci-local-receipt", upload_step)
        self.assertIn("path: ${{ runner.temp }}/ci-local-receipt.json", upload_step)
        self.assertIn("if-no-files-found: ignore", upload_step)
        self.assertIn("retention-days: 7", upload_step)


if __name__ == "__main__":
    unittest.main()
