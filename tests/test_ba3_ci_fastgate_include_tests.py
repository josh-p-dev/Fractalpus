"""Structural and behavioral invariants for CI fast-gate workflows (#8122)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
BLOOD_FASTPATH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "blood-fastpath.yml"
_BLOCK_SCALAR_MARKERS = frozenset({"|", "|-", "|+", ">", ">-", ">+"})


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _strip_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or value[idx - 1].isspace()):
            return value[:idx].rstrip()
    return value.rstrip()


def _parse_scalar(raw: str) -> Any:
    text = _strip_comment(raw.strip())
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        inner = text[1:-1]
        return inner.replace("''", "'") if text[0] == "'" else inner
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if text.lstrip("-").isdigit() and text != "-":
        return int(text)
    return text


def _split_kv(text: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double and (idx + 1 == len(text) or text[idx + 1].isspace()):
            return text[:idx].strip(), text[idx + 1 :].strip()
    return None


def _is_ignored(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _consume_block_scalar(lines: list[str], start: int, key_indent: int) -> tuple[str, int]:
    idx = start
    raw_lines: list[str] = []
    block_indent: int | None = None
    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            raw_lines.append("")
            idx += 1
            continue
        indent = _indent_of(line)
        if indent <= key_indent:
            break
        if block_indent is None:
            block_indent = indent
        raw_lines.append(line[block_indent:] if len(line) >= block_indent else line.lstrip(" "))
        idx += 1
    return "\n".join(raw_lines).rstrip("\n"), idx


def _consume_mapping(lines: list[str], start: int, parent_indent: int) -> tuple[dict[str, Any], int]:
    mapping: dict[str, Any] = {}
    idx = start
    while idx < len(lines):
        line = lines[idx]
        if _is_ignored(line):
            idx += 1
            continue
        indent = _indent_of(line)
        if indent <= parent_indent:
            break
        kv = _split_kv(line.strip())
        if kv is None:
            idx += 1
            continue
        sub_key, sub_val = kv
        if sub_val in _BLOCK_SCALAR_MARKERS:
            block, idx = _consume_block_scalar(lines, idx + 1, indent)
            mapping[sub_key] = block
        elif not sub_val:
            nested, idx = _consume_mapping(lines, idx + 1, indent)
            mapping[sub_key] = nested
        else:
            mapping[sub_key] = _parse_scalar(sub_val)
            idx += 1
    return mapping, idx


def _parse_steps(lines: list[str], start: int, steps_indent: int) -> tuple[list[dict[str, Any]], int]:
    steps: list[dict[str, Any]] = []
    idx = start
    step_indent: int | None = None
    while idx < len(lines):
        line = lines[idx]
        if _is_ignored(line):
            idx += 1
            continue
        indent = _indent_of(line)
        stripped = line.strip()
        if indent < steps_indent or (indent == steps_indent and not stripped.startswith("-")):
            break
        if not stripped.startswith("-"):
            idx += 1
            continue
        if step_indent is None:
            step_indent = indent
        if indent != step_indent:
            idx += 1
            continue
        step: dict[str, Any] = {}
        after_dash = stripped[1:].lstrip(" ")
        first_kv_indent = len(line) - len(after_dash)
        idx += 1
        if after_dash:
            kv = _split_kv(after_dash)
            if kv is not None:
                key, val = kv
                if val in _BLOCK_SCALAR_MARKERS:
                    step[key], idx = _consume_block_scalar(lines, idx, step_indent)
                elif not val:
                    step[key], idx = _consume_mapping(lines, idx, first_kv_indent)
                else:
                    step[key] = _parse_scalar(val)
        while idx < len(lines):
            sub_line = lines[idx]
            if _is_ignored(sub_line):
                idx += 1
                continue
            sub_indent = _indent_of(sub_line)
            if sub_indent <= step_indent:
                break
            kv = _split_kv(sub_line.strip())
            if kv is None:
                idx += 1
                continue
            key, val = kv
            if val in _BLOCK_SCALAR_MARKERS:
                step[key], idx = _consume_block_scalar(lines, idx + 1, sub_indent)
            elif not val:
                step[key], idx = _consume_mapping(lines, idx + 1, sub_indent)
            else:
                step[key] = _parse_scalar(val)
                idx += 1
        steps.append(step)
    return steps, idx


def _load_workflow(path: Path) -> dict[str, Any]:
    lines = path.read_text(encoding="utf-8").splitlines()
    jobs: dict[str, dict[str, Any]] = {}
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not _is_ignored(line) and _indent_of(line) == 0 and line.strip() == "jobs:":
            idx += 1
            break
        idx += 1
    job_indent: int | None = None
    while idx < len(lines):
        line = lines[idx]
        if _is_ignored(line):
            idx += 1
            continue
        indent = _indent_of(line)
        if indent == 0:
            break
        if job_indent is None:
            job_indent = indent
        if indent != job_indent:
            idx += 1
            continue
        kv = _split_kv(line.strip())
        if kv is None:
            idx += 1
            continue
        job_name = kv[0]
        job: dict[str, Any] = {}
        idx += 1
        while idx < len(lines):
            sub_line = lines[idx]
            if _is_ignored(sub_line):
                idx += 1
                continue
            sub_indent = _indent_of(sub_line)
            if sub_indent <= job_indent:
                break
            sub_kv = _split_kv(sub_line.strip())
            if sub_kv is not None and sub_kv[0] == "steps" and not sub_kv[1]:
                job["steps"], idx = _parse_steps(lines, idx + 1, sub_indent)
            else:
                idx += 1
        jobs[job_name] = job
    assert jobs, f"{path.name} must define a non-empty jobs mapping"
    return {"jobs": jobs}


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
