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
