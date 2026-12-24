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


def _load_triage_module():
    spec = importlib.util.spec_from_file_location("ci_failure_triage_ext", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_pytest_failures_extracts_nodeids_summaries_and_hints() -> None:
    """parse_pytest_failures extracts FAILED nodeids, summaries, E hints, and repro commands."""
    mod = _load_triage_module()
    log_text = (
        "=================================== FAILURES ===================================\n"
        "__________________________________ test_alpha __________________________________\n"
        "    def test_alpha():\n"
        ">       assert 1 == 2\n"
        "E       AssertionError: assert 1 == 2\n"
        "E       assert 1 == 2\n"
        "tests/test_alpha.py:12: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_alpha.py::test_alpha - AssertionError: assert 1 == 2\n"
        "FAILED tests/test_beta.py::TestSuite::test_two - ValueError: bad input\n"
    )
    parsed = mod.parse_pytest_failures(log_text)
    assert parsed["failure_count"] == 2
    assert parsed["nodeids"] == [
        "tests/test_alpha.py::test_alpha",
        "tests/test_beta.py::TestSuite::test_two",
    ]
    first = parsed["failures"][0]
    assert first["nodeid"] == "tests/test_alpha.py::test_alpha"
    assert "assert 1 == 2" in first["summary"]
    assert any("AssertionError" in h for h in first["hints"])
    assert first["repro_command"] == "pytest tests/test_alpha.py::test_alpha -q"


def test_cli_ingest_graveyard_creates_jsonl_and_index(tmp_path: Path) -> None:
    """--stdin --ingest-graveyard --repo-root creates graveyard.jsonl and compiled index."""
    log_text = (
        "FAILED tests/test_sample.py::test_boom - AssertionError: assert 1 == 2\n"
        '  File "tests/test_sample.py", line 42, in test_boom\n'
    )
    proc = _run_cli(
        "--stdin",
        "--format",
        "json",
        "--ingest-graveyard",
        "--repo-root",
        str(tmp_path),
        stdin_text=log_text,
    )
    assert proc.returncode == 0, f"Unexpected exit {proc.returncode}: stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    ing = payload["ingestion"]
    assert ing["scar_id"].startswith("scar-")
    assert ing["fingerprint"].startswith("sha256:") and len(ing["fingerprint"]) == 71
    assert ing["falsifying_receipt"].startswith("sha256:") and len(ing["falsifying_receipt"]) == 71
    assert ing["hit_count"] == 1
    assert ing["antibody_state"] == "active"
    assert ing["index_compiled"] is True
    assert ing["nodeids"] == ["tests/test_sample.py::test_boom"]
    assert ing["failure_count"] == 1

    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    idx_path = tmp_path / ".ops" / "graveyard_scars_index.json"
    assert gy_path.is_file()
    assert idx_path.is_file()

    records = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 1
    assert records[0]["schema_version"] == "2.0"
    assert records[0]["fingerprint"] == ing["fingerprint"]
    assert records[0]["falsifying_receipt"] == ing["falsifying_receipt"]

    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    assert idx["schema_version"] == "2.0"
    assert idx["active_count"] == 1
    assert idx["max_active_cap"] == 200
    assert "run_command" in idx["by_tool"]
    assert ing["scar_id"] in idx["by_tool"]["run_command"]


def test_cli_ingest_graveyard_dedups_and_promotes_on_repeat(tmp_path: Path) -> None:
    """Running twice with the same failure deduplicates scar_id, increments hit_count to 2, and activates."""
    log_text = "scripts/foo.py:12:1: F401 'os' imported but unused\n"
    first_proc = _run_cli(
        "--stdin",
        "--format",
        "json",
        "--ingest-graveyard",
        "--repo-root",
        str(tmp_path),
        stdin_text=log_text,
    )
    assert first_proc.returncode == 0, f"stderr={first_proc.stderr!r}"
    first_ing = json.loads(first_proc.stdout)["ingestion"]
    assert first_ing["hit_count"] == 1
    assert first_ing["antibody_state"] == "candidate"

    second_proc = _run_cli(
        "--stdin",
        "--format",
        "json",
        "--ingest-graveyard",
        "--repo-root",
        str(tmp_path),
        stdin_text=log_text,
    )
    assert second_proc.returncode == 0, f"stderr={second_proc.stderr!r}"
    second_ing = json.loads(second_proc.stdout)["ingestion"]
    assert second_ing["scar_id"] == first_ing["scar_id"]
    assert second_ing["fingerprint"] == first_ing["fingerprint"]
    assert second_ing["falsifying_receipt"] == first_ing["falsifying_receipt"]
    assert second_ing["hit_count"] == 2
    assert second_ing["antibody_state"] == "active"

    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    records = [json.loads(line) for line in gy_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 2
    assert records[1]["event"] == "hit"
    assert records[1]["hit_count"] == 2
    assert records[1]["antibody_state"] == "active"

    idx = json.loads((tmp_path / ".ops" / "graveyard_scars_index.json").read_text(encoding="utf-8"))
    assert idx["active_count"] == 1
    assert idx["scars"][0]["scar_id"] == first_ing["scar_id"]
    assert idx["scars"][0]["hit_count"] == 2


def test_fingerprint_and_receipt_determinism() -> None:
    """compute_fingerprint normalizes line numbers/hex tokens and produces deterministic sha256 hashes."""
    mod = _load_triage_module()
    fp1 = mod.compute_fingerprint(
        'File "scripts/a.py", line 12 at 0xdeadbeef id 123456',
        file_globs=["scripts/a.py"],
        tools=["run_command"],
        symbols=["ValueError"],
    )
    fp2 = mod.compute_fingerprint(
        'File "scripts/a.py", line 99 at 0xcafebabe id 987654',
        file_globs=["scripts/a.py"],
        tools=["run_command"],
        symbols=["ValueError"],
    )
    assert fp1.startswith("sha256:") and len(fp1) == 71
    assert fp1 == fp2
    receipt = mod.compute_falsifying_receipt("AssertionError:  boom\n")
    assert receipt.startswith("sha256:") and len(receipt) == 71
    assert receipt == mod.compute_falsifying_receipt("AssertionError: boom")

