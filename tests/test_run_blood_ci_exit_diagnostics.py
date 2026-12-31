"""Behavioral tests for exit-code diagnostic preservation in run_blood_ci.sh.

Verifies that under `set -euo pipefail`, non-zero exits from `blood lint` and
`blood test` in both Track A (workspace) and Track C (extra packages) print
their captured diagnostic output before exiting with the original non-zero code,
and that clean exit 0 runs succeed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_BLOOD_CI = REPO_ROOT / "fractalpus-native" / "ci" / "run_blood_ci.sh"


def _find_bash() -> str | None:
    """Return a usable bash executable (prefers Git Bash over the WSL shim on Windows)."""
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    if git_bash.exists():
        return str(git_bash)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


BASH = _find_bash()


def _extract_shell_snippet(start_marker: str, end_marker: str) -> str:
    """Extract a snippet from run_blood_ci.sh by exact line markers."""
    text = RUN_BLOOD_CI.read_text(encoding="utf-8")
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_track_a_lint_nonzero_surfaces_diagnostics(tmp_path: Path) -> None:
    """Non-zero workspace blood lint prints stdout+stderr diagnostics and exits rc."""
    snippet = _extract_shell_snippet(
        '  echo "=== blood lint --format=json (workspace) ==="',
        '  assert_strict_lint_json "workspace"',
    )
    fake_blood = tmp_path / "blood"
    fake_blood.write_text(
        "#!/usr/bin/env bash\n"
        'echo "LINT_STDOUT_DIAG: unused_var"\n'
        'echo "LINT_STDERR_DIAG: fatal_lint_rule" >&2\n'
        "exit 42\n",
        encoding="utf-8",
    )
    fake_blood.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f'NATIVE_ROOT="{tmp_path.as_posix()}"\n'
        f'BLOOD_EXE="{fake_blood.as_posix()}"\n'
        f'SHARED_DB="{(tmp_path / "db").as_posix()}"\n'
        + snippet
    )
    proc = subprocess.run([BASH, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 42
    combined = proc.stdout + proc.stderr
    assert "LINT_STDOUT_DIAG: unused_var" in combined
    assert "LINT_STDERR_DIAG: fatal_lint_rule" in combined


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_track_a_test_nonzero_surfaces_diagnostics(tmp_path: Path) -> None:
    """Non-zero workspace blood test prints failing test output and exits rc."""
    snippet = _extract_shell_snippet(
        '  echo "=== blood test (workspace) ==="',
        '  ws_tests="$(parse_test_count',
    )
    fake_blood = tmp_path / "blood"
    fake_blood.write_text(
        "#!/usr/bin/env bash\n"
        'echo "test my_pkg::boom ... FAILED"\n'
        'echo "assertion failed: left != right" >&2\n'
        "exit 7\n",
        encoding="utf-8",
    )
    fake_blood.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f'NATIVE_ROOT="{tmp_path.as_posix()}"\n'
        f'BLOOD_EXE="{fake_blood.as_posix()}"\n'
        f'SHARED_DB="{(tmp_path / "db").as_posix()}"\n'
        + snippet
    )
    proc = subprocess.run([BASH, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 7
    combined = proc.stdout + proc.stderr
    assert "test my_pkg::boom ... FAILED" in combined
    assert "assertion failed: left != right" in combined


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_track_a_lint_and_test_exit_zero_succeed(tmp_path: Path) -> None:
    """Clean exit 0 runs for lint and test succeed without failing."""
    lint_snippet = _extract_shell_snippet(
        '  echo "=== blood lint --format=json (workspace) ==="',
        '  assert_strict_lint_json "workspace"',
    )
    test_snippet = _extract_shell_snippet(
        '  echo "=== blood test (workspace) ==="',
        '  ws_tests="$(parse_test_count',
    )
    fake_blood = tmp_path / "blood"
    fake_blood.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "lint" ]; then\n'
        '  echo \'{"diagnostics":[]}\'\n'
        "else\n"
        '  echo "test result: ok. 10 passed; 0 failed"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_blood.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f'NATIVE_ROOT="{tmp_path.as_posix()}"\n'
        f'BLOOD_EXE="{fake_blood.as_posix()}"\n'
        f'SHARED_DB="{(tmp_path / "db").as_posix()}"\n'
        + lint_snippet
        + "\n"
        + test_snippet
    )
    proc = subprocess.run([BASH, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert '{"diagnostics":[]}' in proc.stdout or 'test result: ok. 10 passed' in proc.stdout


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_track_c_extra_lint_and_test_nonzero_surface_diagnostics(tmp_path: Path) -> None:
    """Non-zero extra package lint/test print diagnostics and exit with original rc."""
    lint_snippet = _extract_shell_snippet(
        "    extra_lint_rc=0",
        '    assert_strict_lint_json "${rel}"',
    )
    test_snippet = _extract_shell_snippet(
        "    extra_test_rc=0",
        '    extra_tests="$(parse_test_count',
    )
    for label, snippet, expected_rc in (
        ("extra_lint", lint_snippet, 23),
        ("extra_test", test_snippet, 19),
    ):
        fake_blood = tmp_path / f"blood_{label}"
        fake_blood.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "{label}_DIAG_MARKER"\n'
            f"exit {expected_rc}\n",
            encoding="utf-8",
        )
        fake_blood.chmod(0o755)
        script = (
            "set -euo pipefail\n"
            f'pkg_dir="{tmp_path.as_posix()}"\n'
            f'rel="extra_pkg"\n'
            f'BLOOD_EXE="{fake_blood.as_posix()}"\n'
            f'extra_db="{(tmp_path / "extra_db").as_posix()}"\n'
            + snippet
        )
        proc = subprocess.run([BASH, "-c", script], capture_output=True, text=True, check=False)
        assert proc.returncode == expected_rc
        assert f"{label}_DIAG_MARKER" in (proc.stdout + proc.stderr)
