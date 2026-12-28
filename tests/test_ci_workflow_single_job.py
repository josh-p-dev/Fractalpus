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
    assert list(jobs.keys()) == ["fast-gate"]
    assert jobs["fast-gate"].get("name") == "Fast gate (ubuntu-latest / Python 3.12)"


def test_oss_shield_workflow_has_no_pull_request_trigger() -> None:
    parsed = _load_workflow("oss-shield.yml")
    triggers = _get_triggers(parsed)
    assert "pull_request" not in triggers


def test_blood_ci_workflow_scopes_pr_trigger_and_uses_single_pr_job() -> None:
    parsed = _load_workflow("blood-ci.yml")
    triggers = _get_triggers(parsed)
    pr_cfg = triggers.get("pull_request") or {}
    paths = pr_cfg.get("paths") or []
    assert "fractalpus-native/**/*.blood" in paths
    assert "fractalpus-native/**" not in paths

    jobs = parsed.get("jobs") or {}
    assert "blood-native-pr" in jobs
    assert "quarantine-hazard-scan" not in jobs
    assert "select-platforms" not in jobs
