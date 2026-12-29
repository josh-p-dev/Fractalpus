"""Fast read-only autopilot tick cell for ``fractalpus.speculative``.

Inspects ``.ops/speculative/lessons.jsonl`` using ``load_recent_lessons`` with
zero network calls and zero mutations.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from fractalpus.speculative import (
    evaluate_speculation_k,
    load_recent_lessons,
)
from fractalpus.speculative.lesson_harvester import DEFAULT_LESSONS_PATH

DEFAULT_LESSONS_LIMIT = 20


def run_speculative_tick(
    repo_dir: Path,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Report speculative lesson harvester readiness and recent lesson count."""
    root = Path(repo_dir).resolve()
    dry_run = bool(context.get("dry_run", False))
    lessons_path = root / DEFAULT_LESSONS_PATH
    lessons_exists = lessons_path.is_file()

    recent_count = 0
    if lessons_exists:
        lessons = load_recent_lessons(lessons_path, limit=DEFAULT_LESSONS_LIMIT)
        recent_count = len(lessons)

    return {
        "status": "active" if lessons_exists else "uninitialized",
        "dry_run": dry_run,
        "lessons_exists": lessons_exists,
        "recent_lessons_count": recent_count,
        "lessons_path": str(lessons_path),
        "apis_ready": callable(load_recent_lessons) and callable(evaluate_speculation_k),
    }


TICK_SPEC: dict[str, Any] = {
    "name": "speculative",
    "cadence_sec": 300.0,
    "budget_sec": 1.5,
    "run": run_speculative_tick,
}

__all__ = ["TICK_SPEC", "run_speculative_tick"]
