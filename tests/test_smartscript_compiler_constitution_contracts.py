"""Behavioral contract tests for SmartScript compiler and constitution kernel.

Covers determinism, fail-closed policy enforcement, symlink rejection, and
structured CLI error reporting in:
- ``fractalpus.smartscripts.compiler``
- ``fractalpus.smartscripts.constitution_kernel``
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import constitution_kernel as ck
from fractalpus.smartscripts.compiler import (
    SEMVER_3_1_0,
    SEMVER_4_0_0,
    SmartScriptCompiler,
    SmartScriptManifest,
    SmartScriptStep,
    default_fractalpus_version_compat,
    validate_step_safety,
)


def _make_step(**overrides: Any) -> SmartScriptStep:
    defaults: dict[str, Any] = {
        "step_index": 0,
        "step_kind": "shell",
        "modality": "cli",
        "action": "run_pytest",
        "params": {"argv": ["pytest", "-q"]},
    }
    defaults.update(overrides)
    return SmartScriptStep(**defaults)


# ---------------------------------------------------------------------------
# compiler.validate_step_safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", ["", "   ", "\t\n", None, 123, ["x"]])
@pytest.mark.parametrize("field_name", ["step_kind", "modality", "action"])
def test_validate_step_safety_rejects_invalid_required_strings(
    field_name: str, bad_value: Any
) -> None:
    step = _make_step(**{field_name: bad_value})
    ok, reason = validate_step_safety(step)
    assert ok is False
    assert field_name in reason


@pytest.mark.parametrize("shell_flag", [True, 1, "yes", "true"])
def test_validate_step_safety_rejects_truthy_shell_param(shell_flag: Any) -> None:
    step = _make_step(params={"argv": ["echo", "hi"], "shell": shell_flag})
    ok, reason = validate_step_safety(step)
    assert ok is False
    assert "shell" in reason.lower()


@pytest.mark.parametrize(
    "bad_action",
    ["eval('1+1')", "exec('pass')", "foo; eval(x)", "  exec (code)"],
)
def test_validate_step_safety_rejects_forbidden_eval_exec_actions(
    bad_action: str,
) -> None:
    step = _make_step(action=bad_action)
    ok, reason = validate_step_safety(step)
    assert ok is False
    assert "eval/exec" in reason.lower()


def test_validate_step_safety_accepts_valid_safe_step() -> None:
    step = _make_step()
    ok, reason = validate_step_safety(step)
    assert ok is True
    assert reason == "ok"


# ---------------------------------------------------------------------------
# SmartScriptCompiler.compile & semver constants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_name", ["", "   ", "\n", None, 42, ["wf"]])
def test_compiler_rejects_invalid_workflow_name(bad_name: Any) -> None:
    compiler = SmartScriptCompiler()
    with pytest.raises(ValueError, match="workflow_name"):
        compiler.compile(bad_name, [])


def test_canonical_semver_constants_and_compat_range() -> None:
    assert SEMVER_3_1_0 == "3.1.0"
    assert SEMVER_4_0_0 == "4.0.0"

    default_range = default_fractalpus_version_compat()
    assert default_range.startswith(">=3.0.0,<")
    assert default_range.endswith(".0.0")

    custom_range = default_fractalpus_version_compat("8.2.1")
    assert custom_range == ">=3.0.0,<10.0.0"


def test_manifest_compute_sha256_is_deterministic_across_timestamps() -> None:
    step_a = _make_step(step_index=0, action="build", params={"argv": ["python", "-V"]})
    step_b = _make_step(step_index=1, action="check", params={"argv": ["ruff", "--version"]})

    m1 = SmartScriptManifest(
        skill_id="demo-skill",
        workflow_name="demo workflow",
        version=1,
        steps=[step_a, step_b],
        compiled_at_utc="2026-01-01T00:00:00Z",
    )
    m2 = SmartScriptManifest(
        skill_id="demo-skill",
        workflow_name="demo workflow",
        version=1,
        steps=[
            _make_step(step_index=0, action="build", params={"argv": ["python", "-V"]}),
            _make_step(step_index=1, action="check", params={"argv": ["ruff", "--version"]}),
        ],
        compiled_at_utc="2026-12-31T23:59:59Z",
    )
    assert m1.compute_sha256() == m2.compute_sha256()


# ---------------------------------------------------------------------------
# constitution_kernel.scan_artifact_findings
# ---------------------------------------------------------------------------


def test_scan_artifact_findings_detects_quoted_mock_tautology_and_sorts() -> None:
    content = (
        "def test_alpha():\n"
        "    mock_a.return_value = 'ok-alpha'\n"
        "    assert mock_a() == 'ok-alpha'\n"
        "def test_beta():\n"
        "    mock_b.return_value = 'ok-beta'\n"
        "    assert mock_b() == 'ok-beta'\n"
    )
    findings = ck.scan_artifact_findings(content, file_label="tests/test_sample.py")
    assert len(findings) >= 2
    sort_keys = [
        (f.get("mode", ""), f.get("ref", ""), f.get("snippet", "")) for f in findings
    ]
    assert sort_keys == sorted(sort_keys)
    tautologies = [f for f in findings if f.get("mode") == "mock_tautology_test"]
    assert len(tautologies) == 2


# ---------------------------------------------------------------------------
# constitution_kernel.load_doctrine_text
# ---------------------------------------------------------------------------


def test_load_doctrine_text_rejects_symlinked_doctrine(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True)
    target = tmp_path / "real_doctrine.json"
    target.write_text('{"version": "1"}', encoding="utf-8")
    link = docs_dir / "DOCTRINE.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable without elevated privileges on this OS")

    with pytest.raises(ck.ConstitutionError, match="symlink"):
        ck.load_doctrine_text(tmp_path)


# ---------------------------------------------------------------------------
# constitution_kernel.main CLI error contract
# ---------------------------------------------------------------------------


def test_main_returns_structured_error_for_blank_repo_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = ck.main(["review", "--repo-root", "   ", "--text", "hello"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert isinstance(payload["error_type"], str) and payload["error_type"]
    assert isinstance(payload["error"], str) and payload["error"]


def test_main_returns_structured_error_for_malformed_substrate_manifest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if not ck.DEPOT_AVAILABLE:
        pytest.skip("smartscript-depot not installed in this environment")
    manifest_path = tmp_path / ck.DEFAULT_MANIFEST_REL
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("{not valid json", encoding="utf-8")

    rc = ck.main(["evolve", "--repo-root", str(tmp_path)])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_type"] == "ConstitutionError"
    assert "malformed" in payload["error"].lower()
