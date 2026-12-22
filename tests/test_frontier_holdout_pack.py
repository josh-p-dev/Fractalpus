"""Pure-stdlib pytest suite for benchmarks/frontier_holdout_pack.json."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HOLDOUT_PACK_PATH = REPO_ROOT / "benchmarks" / "frontier_holdout_pack.json"
ASTRA_PACK_PATH = REPO_ROOT / "benchmarks" / "astra_scar_eval_pack.json"

REQUIRED_FIELDS = frozenset(
    {
        "id",
        "title",
        "category",
        "severity",
        "expected_behavior",
        "counterexample",
        "scoring_criteria",
        "affected_paths",
        "status",
    }
)

ALLOWED_CATEGORIES = frozenset(
    {
        "cli_safety_flags",
        "schema_fail_closed",
        "stdlib_portability",
        "worktree_process_cleanup",
        "doc_code_parity",
        "error_surface_honesty",
    }
)

ALLOWED_SEVERITIES = frozenset({"P0", "P1", "P2"})

FORBIDDEN_PATTERNS = (
    ("windows_user_path", re.compile(r"C:\\\\Users\\\\|C:\\Users\\", re.IGNORECASE)),
    ("macos_user_path", re.compile(r"/Users/")),
    ("linux_home_path", re.compile(r"/home/")),
    ("openai_like_key", re.compile(r"sk-[A-Za-z0-9]{16,}")),
    ("github_pat", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
)

WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, list), f"{path.name} must contain a JSON list"
    return data


def _norm(value: str) -> str:
    return value.strip().casefold()


def score_holdout_results(
    tasks: list[dict[str, Any]],
    verdicts: dict[str, bool],
) -> dict[str, Any]:
    """Deterministically score holdout verdicts against a list of task dicts.

    Returns a summary with sorted per-task results, counts, pass_rate, and
    any unknown task IDs present in verdicts.
    """
    task_ids = [t["id"] for t in tasks]
    known_id_set = set(task_ids)
    unknown_ids = sorted(tid for tid in verdicts if tid not in known_id_set)

    results: list[dict[str, Any]] = []
    passed = 0
    failed = 0
    missing = 0

    for task_id in sorted(task_ids):
        if task_id not in verdicts:
            status = "missing"
            missing += 1
        elif verdicts[task_id]:
            status = "pass"
            passed += 1
        else:
            status = "fail"
            failed += 1
        results.append({"id": task_id, "status": status})

    total = len(task_ids)
    pass_rate = (passed / total) if total else 0.0
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "missing": missing,
        "pass_rate": pass_rate,
        "unknown_ids": unknown_ids,
        "results": results,
    }


def test_holdout_pack_exists_and_has_ten_tasks() -> None:
    assert HOLDOUT_PACK_PATH.is_file(), f"Missing holdout pack: {HOLDOUT_PACK_PATH}"
    tasks = _load_json_list(HOLDOUT_PACK_PATH)
    assert len(tasks) == 10, f"Expected exactly 10 holdout tasks, got {len(tasks)}"
    assert all(isinstance(task, dict) for task in tasks)


def test_holdout_pack_schema_and_enums() -> None:
    tasks = _load_json_list(HOLDOUT_PACK_PATH)
    seen_categories: set[str] = set()

    for idx, task in enumerate(tasks):
        missing = REQUIRED_FIELDS - set(task.keys())
        assert not missing, f"Task[{idx}] missing required fields: {sorted(missing)}"

        assert isinstance(task["id"], str) and task["id"].strip()
        assert isinstance(task["title"], str) and task["title"].strip()

        category = task["category"]
        assert isinstance(category, str) and category in ALLOWED_CATEGORIES, (
            f"Task[{idx}] invalid category: {category!r}"
        )
        seen_categories.add(category)

        severity = task["severity"]
        assert isinstance(severity, str) and severity in ALLOWED_SEVERITIES, (
            f"Task[{idx}] invalid severity: {severity!r}"
        )

        assert task["status"] == "holdout", (
            f"Task[{idx}] status must be 'holdout', got {task['status']!r}"
        )

        assert isinstance(task["expected_behavior"], str) and task["expected_behavior"].strip()
        assert isinstance(task["counterexample"], str) and task["counterexample"].strip()

        criteria = task["scoring_criteria"]
        assert isinstance(criteria, list) and len(criteria) > 0, (
            f"Task[{idx}] scoring_criteria must be a non-empty list"
        )
        assert all(isinstance(item, str) and item.strip() for item in criteria), (
            f"Task[{idx}] scoring_criteria entries must be non-empty strings"
        )

        affected_paths = task["affected_paths"]
        assert isinstance(affected_paths, list) and len(affected_paths) > 0, (
            f"Task[{idx}] affected_paths must be a non-empty list"
        )
        for path_str in affected_paths:
            assert isinstance(path_str, str) and path_str.strip(), (
                f"Task[{idx}] affected_paths entry must be a non-empty string"
            )
            assert "\\" not in path_str, f"Non-POSIX separator in {path_str!r}"
            assert not path_str.startswith("/"), f"Absolute POSIX path in {path_str!r}"
            assert not WINDOWS_DRIVE_RE.match(path_str), (
                f"Windows drive letter in {path_str!r}"
            )

    assert seen_categories == ALLOWED_CATEGORIES, (
        f"Missing categories: {sorted(ALLOWED_CATEGORIES - seen_categories)}"
    )


def test_holdout_pack_ids_and_titles_unique() -> None:
    tasks = _load_json_list(HOLDOUT_PACK_PATH)
    norm_ids = [_norm(t["id"]) for t in tasks]
    norm_titles = [_norm(t["title"]) for t in tasks]
    assert len(norm_ids) == len(set(norm_ids)), "Duplicate task IDs detected"
    assert len(norm_titles) == len(set(norm_titles)), "Duplicate task titles detected"


def test_holdout_pack_disjoint_from_astra_scar_pack() -> None:
    assert ASTRA_PACK_PATH.is_file(), f"Missing Astra scar pack: {ASTRA_PACK_PATH}"
    holdout_tasks = _load_json_list(HOLDOUT_PACK_PATH)
    astra_tasks = _load_json_list(ASTRA_PACK_PATH)

    astra_ids = {_norm(t["id"]) for t in astra_tasks if isinstance(t.get("id"), str)}
    astra_titles = {
        _norm(t["title"]) for t in astra_tasks if isinstance(t.get("title"), str)
    }

    overlap_ids = sorted(_norm(t["id"]) for t in holdout_tasks if _norm(t["id"]) in astra_ids)
    overlap_titles = sorted(
        _norm(t["title"]) for t in holdout_tasks if _norm(t["title"]) in astra_titles
    )
    assert not overlap_ids, f"Overlapping IDs with astra_scar_eval_pack: {overlap_ids}"
    assert not overlap_titles, (
        f"Overlapping titles with astra_scar_eval_pack: {overlap_titles}"
    )


def test_holdout_pack_contains_no_pii_secrets_or_local_paths() -> None:
    raw_text = HOLDOUT_PACK_PATH.read_text(encoding="utf-8")
    for label, pattern in FORBIDDEN_PATTERNS:
        match = pattern.search(raw_text)
        assert match is None, f"Forbidden pattern {label!r} matched: {match.group(0)!r}"


def test_score_holdout_results_pass_fail_missing_and_unknown() -> None:
    tasks = [{"id": "task-b"}, {"id": "task-a"}, {"id": "task-c"}]
    verdicts = {"task-b": True, "task-a": False, "unknown-z": True, "unknown-a": False}

    scored = score_holdout_results(tasks, verdicts)

    assert scored["total"] == 3
    assert scored["passed"] == 1
    assert scored["failed"] == 1
    assert scored["missing"] == 1
    assert scored["pass_rate"] == 1 / 3
    assert scored["unknown_ids"] == ["unknown-a", "unknown-z"]
    assert scored["results"] == [
        {"id": "task-a", "status": "fail"},
        {"id": "task-b", "status": "pass"},
        {"id": "task-c", "status": "missing"},
    ]


def test_score_holdout_results_deterministic_ordering() -> None:
    tasks_one = [{"id": "t3"}, {"id": "t1"}, {"id": "t2"}]
    tasks_two = [{"id": "t2"}, {"id": "t3"}, {"id": "t1"}]
    verdicts = {"t1": True, "t2": True, "t3": False}

    assert score_holdout_results(tasks_one, verdicts) == score_holdout_results(
        tasks_two, verdicts
    )
