"""Tests for scripts/ci_failure_triage.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci_failure_triage.py"


def _run_cli(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run scripts/ci_failure_triage.py as a subprocess."""
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )


def _triage_json(log_text: str) -> dict:
    """Run triage via --stdin --format json and return parsed JSON output."""
    proc = _run_cli("--stdin", "--format", "json", stdin_text=log_text)
    assert proc.returncode == 0, f"Unexpected exit {proc.returncode}: stderr={proc.stderr!r}"
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)
    return data


def _extract_class(payload: dict) -> str:
    """Return the failure class field from a triage JSON payload."""
    for key in ("failure_class", "class", "category", "kind"):
        if key in payload:
            return str(payload[key])
    raise AssertionError(f"No failure class key found in payload: {payload!r}")


def _extract_anchors(payload: dict) -> list[str]:
    """Return normalized anchor strings from a triage JSON payload."""
    raw = payload.get("anchors") or payload.get("file_anchors") or []
    result: list[str] = []
    for item in raw:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict):
            path = item.get("file") or item.get("path") or ""
            line = item.get("line")
            result.append(f"{path}:{line}" if line is not None else str(path))
    return result


def test_module_importable() -> None:
    """Verify the script can be loaded via importlib."""
    spec = importlib.util.spec_from_file_location("ci_failure_triage", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(getattr(mod, "main", None))


@pytest.mark.parametrize(
    ("log_text", "expected_class"),
    [
        (
            "OSS-Shield check failed: PI-001 potential prompt injection detected in tests/fixtures/sample.txt:14",
            "oss_shield_pi001",
        ),
        (
            "Traceback (most recent call last):\n"
            '  File "scripts/helper.py", line 10, in <module>\n'
            "ModuleNotFoundError: No module named 'fractalpus_missing_dep'\n",
            "module_not_found",
        ),
        (
            "Hygiene check failed: scripts/runner.py:8:1 forbidden sys.path.insert(0, str(ROOT)) mutation detected",
            "sys_path_mutation",
        ),
        (
            "file.py:12:1: F401 'os' imported but unused",
            "lint_hygiene",
        ),
        (
            "ERROR: job timed out after 300s (TimeoutError: operation exceeded deadline)",
            "timeout_flake",
        ),
        (
            "FAILED tests/test_example.py::test_x - AssertionError: assert 1 == 2",
            "test_regression",
        ),
        (
            "Completely unrecognized generic build failure with no known signature.",
            "unknown",
        ),
    ],
)
def test_classify_failure_patterns(log_text: str, expected_class: str) -> None:
    """Verify all required failure patterns classify to their expected class."""
    payload = _triage_json(log_text)
    assert _extract_class(payload) == expected_class


def test_json_summary_input_classifies_properly() -> None:
    """Stringified JSON object with message/output/log fields should classify properly."""
    json_input = json.dumps(
        {
            "job": "unit-tests",
            "message": "Step failed",
            "output": "ModuleNotFoundError: No module named 'missing_pkg'",
            "log": 'File "src/app.py", line 27, in main',
        }
    )
    payload = _triage_json(json_input)
    assert _extract_class(payload) == "module_not_found"


def test_anchor_extraction_colon_and_traceback_formats() -> None:
    """Anchors should be extracted from both path/to/file.py:42 and traceback formats."""
    log_text = (
        "FAIL path/to/file.py:42: assertion failed\n"
        "Traceback (most recent call last):\n"
        '  File "other/mod.py", line 99, in run\n'
        "    raise AssertionError('boom')\n"
        "AssertionError: boom\n"
    )
    payload = _triage_json(log_text)
    anchors = _extract_anchors(payload)
    joined = "\n".join(anchors)
    assert "path/to/file.py" in joined
    assert "42" in joined
    assert "other/mod.py" in joined
    assert "99" in joined


def test_cli_stdin_json_schema() -> None:
    """--stdin --format json emits valid JSON with expected schema keys."""
    payload = _triage_json("FAILED tests/test_example.py::test_x - AssertionError")
    assert _extract_class(payload) == "test_regression"
    assert isinstance(payload, dict)
    assert any(k in payload for k in ("anchors", "file_anchors"))
    assert any(
        k in payload
        for k in ("verification_command", "verify_command", "suggested_command", "commands")
    )


def test_cli_file_input_markdown_output(tmp_path: Path) -> None:
    """File input with --format markdown includes class, anchors, verify cmd, and launch-sniper."""
    log_file = tmp_path / "ci.log"
    log_file.write_text(
        "FAILED tests/test_example.py::test_x - AssertionError\n"
        '  File "tests/test_example.py", line 42, in test_x\n',
        encoding="utf-8",
    )
    proc = _run_cli(str(log_file), "--format", "markdown")
    assert proc.returncode == 0, f"Unexpected exit {proc.returncode}: stderr={proc.stderr!r}"
    out = proc.stdout
    assert "test_regression" in out
    assert "tests/test_example.py" in out
    assert "launch-sniper" in out
    assert ("pytest" in out) or ("python" in out) or ("verify" in out.lower())


def test_cli_missing_file_returns_exit_code_2(tmp_path: Path) -> None:
    """Passing a nonexistent file path exits with code 2."""
    missing = tmp_path / "does_not_exist.log"
    proc = _run_cli(str(missing))
    assert proc.returncode == 2


def test_cli_no_input_and_no_stdin_returns_exit_code_2() -> None:
    """Calling the CLI with neither a file argument nor --stdin exits with code 2."""
    proc = _run_cli()
    assert proc.returncode == 2


def test_passing_hygiene_banner_does_not_override_test_regression() -> None:
    """A passing hygiene or OSS-Shield step banner must not mask a later AssertionError."""
    log_text = (
        "Run public hygiene check\n"
        "public hygiene check passed\n"
        "Run OSS-Shield check\n"
        "FAILED tests/test_example.py::test_x - AssertionError: assert 1 == 2\n"
    )
    payload = _triage_json(log_text)
    assert _extract_class(payload) == "test_regression"


def test_launch_command_uses_valid_sniper_cli_flags() -> None:
    """Generated launch-sniper command matches org_bus parser required flags."""
    log_text = (
        'File "scripts/example.py", line 12, in main\n'
        "ModuleNotFoundError: No module named 'missing_dep'\n"
    )
    payload = _triage_json(log_text)
    cmd = payload["sniper_brief"]["launch_command"]
    assert "fractalpus bus launch-sniper" in cmd
    assert "--slot " in cmd
    assert "--title " in cmd
    assert "--brief-file " in cmd
    assert "--sniper-file " in cmd
    assert "--note " not in cmd

