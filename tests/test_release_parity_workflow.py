"""Stdlib-only test asserting CI wires release parity check in fast-gate."""

from pathlib import Path
import re


REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def _extract_job_block(yaml_text: str, job_name: str) -> str:
    """Return lines belonging to `jobs.<job_name>` using indentation."""
    lines = yaml_text.splitlines()
    pattern = re.compile(rf"^  {re.escape(job_name)}:\s*$")
    start_idx = None
    for idx, line in enumerate(lines):
        if pattern.match(line):
            start_idx = idx + 1
            break
    assert start_idx is not None, f"Job {job_name!r} not found in {CI_WORKFLOW}"

    collected: list[str] = []
    for line in lines[start_idx:]:
        if line.strip() and not line.startswith("    ") and re.match(r"^  [A-Za-z0-9_-]+:\s*$", line):
            break
        collected.append(line)
    return "\n".join(collected)


def test_fast_gate_runs_release_parity_dry_run() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    fast_gate_static = _extract_job_block(text, "fast-gate-static")
    assert "python -B scripts/check_release_parity.py --dry-run" in fast_gate_static
