"""Structural and behavioral invariants for CI fast-gate workflows (#8122)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
BLOOD_FASTPATH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "blood-fastpath.yml"


def _load_workflow(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} must parse to a YAML mapping"
    return data


def _find_steps(workflow: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "workflow must define a jobs mapping"
    job = jobs.get(job_name)
    assert isinstance(job, dict), f"workflow missing job {job_name!r}"
    steps = job.get("steps")
    assert isinstance(steps, list), f"job {job_name!r} must define a steps list"
    return steps


def test_workflows_parse_with_expected_jobs() -> None:
    ci = _load_workflow(CI_WORKFLOW)
    blood = _load_workflow(BLOOD_FASTPATH_WORKFLOW)

    assert "fast-gate" in ci["jobs"]
    assert "detect-blood-only" in blood["jobs"]
    assert "blood-fastpath" in blood["jobs"]


def test_ci_pr_anti_theater_includes_tests_and_guards_empty_list() -> None:
    ci = _load_workflow(CI_WORKFLOW)
    steps = _find_steps(ci, "fast-gate")

    pr_steps = [
        step
        for step in steps
        if "anti_theater_guard.py" in str(step.get("run", ""))
        and "== 'pull_request'" in str(step.get("if", ""))
    ]
    assert len(pr_steps) == 1, "expected exactly one PR diff-scoped anti_theater_guard step"

    run_script = str(pr_steps[0]["run"])
    assert "--files" in run_script
    assert "--include-tests" in run_script
    assert "exit 0" in run_script


def test_ci_push_anti_theater_does_not_force_include_tests() -> None:
    ci = _load_workflow(CI_WORKFLOW)
    steps = _find_steps(ci, "fast-gate")

    push_steps = [
        step
        for step in steps
        if "anti_theater_guard.py" in str(step.get("run", ""))
        and "!= 'pull_request'" in str(step.get("if", ""))
    ]
    assert len(push_steps) == 1, "expected a non-PR anti_theater_guard step"

    for line in str(push_steps[0]["run"]).splitlines():
        if "anti_theater_guard.py" in line:
            assert "--include-tests" not in line


def test_blood_fastpath_uses_shallow_fetch_with_merge_base_fallback() -> None:
    blood = _load_workflow(BLOOD_FASTPATH_WORKFLOW)
    steps = _find_steps(blood, "detect-blood-only")

    checkout_steps = [
        step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkout_steps, "detect-blood-only must have a checkout step"
    checkout_with = checkout_steps[0].get("with") or {}
    fetch_depth = checkout_with.get("fetch-depth")
    assert isinstance(fetch_depth, int) and fetch_depth >= 1, (
        f"expected shallow positive fetch-depth, got {fetch_depth!r}"
    )

    classify_steps = [step for step in steps if step.get("id") == "classify"]
    assert len(classify_steps) == 1, "expected classify step in detect-blood-only"
    run_script = str(classify_steps[0]["run"])
    assert "git fetch" in run_script
    assert "git merge-base" in run_script
    assert "${BASE_SHA}...${HEAD_SHA}" in run_script
    assert "blood_only=" in run_script
    assert "changed_count=" in run_script
