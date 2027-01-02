"""Behavioral guards ensuring PR CI stays a single fast job with scoped triggers."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_workflow(filename: str) -> dict:
    yaml = pytest.importorskip("yaml")
    path = ROOT / ".github" / "workflows" / filename
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict), f"{filename} must parse to a YAML mapping"
    return parsed


def _get_triggers(workflow: dict) -> dict:
    # YAML 1.1 safe_load parses the bare `on:` key as boolean True.
    triggers = workflow.get("on")
    if triggers is None:
        triggers = workflow.get(True)
    if isinstance(triggers, dict):
        return triggers
    if isinstance(triggers, list):
        return {name: None for name in triggers}
    if isinstance(triggers, str):
        return {triggers: None}
    return {}


def test_ci_workflow_is_single_fast_gate_job() -> None:
    parsed = _load_workflow("ci.yml")
    jobs = parsed.get("jobs") or {}
    assert len(jobs) == 1
    job_cfg = next(iter(jobs.values()))
    assert isinstance(job_cfg, dict) and job_cfg.get("steps")


def _extract_python_script_flags(run_cmd: str, script_path: str) -> set[str]:
    """Return CLI flags passed to a Python script invocation inside a shell block."""
    import shlex

    flags: set[str] = set()
    for raw_line in run_cmd.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or script_path not in line:
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            tokens = line.split()
        if script_path not in tokens:
            continue
        idx = tokens.index(script_path)
        for tok in tokens[idx + 1 :]:
            if tok.startswith("--"):
                flags.add(tok)
    return flags


def _references_step_output(step: dict, output_name: str) -> bool:
    """Return True if a parsed workflow step emits or conditions on a step output."""
    cond = step.get("if") or ""
    run_cmd = step.get("run") or ""
    return (
        f"outputs.{output_name}" in cond
        or f"{output_name}=" in run_cmd
        or f"outputs.{output_name}" in run_cmd
    )


def test_ci_workflow_pr_gate_avoids_doc_sync_cement_and_uses_diff_scoped_guards() -> None:
    parsed = _load_workflow("ci.yml")
    steps = (parsed.get("jobs") or {}).get("fast-gate", {}).get("steps") or []
    assert steps

    docs_only_steps = []
    anti_theater_steps = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        run_cmd = step.get("run") or ""
        cond = step.get("if") or ""
        assert not _extract_python_script_flags(run_cmd, "scripts/sync_living_docs.py")
        assert not _references_step_output(step, "doc_sync_needed")
        if "ci_path == 'docs_only'" in cond:
            docs_only_steps.append(step)
        if _extract_python_script_flags(run_cmd, "scripts/anti_theater_guard.py") and "github.event_name == 'pull_request'" in cond:
            anti_theater_steps.append(step)

    assert len(docs_only_steps) == 1
    docs_step = docs_only_steps[0]
    docs_run = docs_step.get("run") or ""
    docs_env = docs_step.get("env") or {}
    assert {"BASE_REF", "HEAD_SHA"}.issubset(docs_env)
    oss_flags = _extract_python_script_flags(docs_run, "scripts/oss_shield_check.py")
    assert {"--base", "--head"}.issubset(oss_flags)
    hygiene_flags = _extract_python_script_flags(docs_run, "scripts/check_public_hygiene.py")
    assert {"--git-diff"}.issubset(hygiene_flags)

    assert len(anti_theater_steps) == 1
    at_flags = _extract_python_script_flags(anti_theater_steps[0].get("run") or "", "scripts/anti_theater_guard.py")
    assert {"--diff-base", "--strict"}.issubset(at_flags)


def test_ci_workflow_runs_core_selftests_on_pull_requests() -> None:
    parsed = _load_workflow("ci.yml")
    steps = (parsed.get("jobs") or {}).get("fast-gate", {}).get("steps") or []
    assert steps

    selftest_scripts = (
        "scripts/gh_board.py",
        "hooks/guard_universal_safety.py",
    )
    for script in selftest_scripts:
        matching_steps = [
            step
            for step in steps
            if isinstance(step, dict)
            and "--self-test" in _extract_python_script_flags(step.get("run") or "", script)
        ]
        assert matching_steps, f"{script} --self-test missing from ci.yml"
        non_pr_only = [
            step
            for step in matching_steps
            if "github.event_name != 'pull_request'" in (step.get("if") or "")
            and "||" not in (step.get("if") or "")
        ]
        assert not non_pr_only, f"{script} --self-test must not be restricted to non-PR events"


def test_oss_shield_workflow_has_no_pull_request_trigger() -> None:
    parsed = _load_workflow("oss-shield.yml")
    triggers = _get_triggers(parsed)
    assert triggers.get("pull_request") is None


def test_blood_ci_workflow_scopes_pr_trigger_and_uses_single_pr_job() -> None:
    parsed = _load_workflow("blood-ci.yml")
    triggers = _get_triggers(parsed)
    pr_cfg = triggers.get("pull_request") or {}
    paths = pr_cfg.get("paths") or []
    assert any(p.endswith(".blood") for p in paths)
    assert not any(p == "fractalpus-native/**" for p in paths)

    jobs = parsed.get("jobs") or {}
    assert any(isinstance(cfg, dict) and cfg.get("steps") for cfg in jobs.values())
    assert jobs.get("quarantine-hazard-scan") is None
    assert jobs.get("select-platforms") is None
