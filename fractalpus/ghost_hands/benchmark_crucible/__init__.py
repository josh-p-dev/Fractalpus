"""Ghost Hands Benchmark Crucible — multi-app desktop/browser benchmark suite and scorecards."""

from __future__ import annotations

from .runner import (
    DEFAULT_CAPTURES_RELPATH,
    PrivacyRailError,
    compute_percentiles,
    resolve_repo_root,
    run_benchmark,
    validate_captures_dir,
)
from .scenarios import (
    FocusSnapshot,
    MultiAppFixtureServer,
    ScenarioContext,
    ScenarioSpec,
    ScenarioStep,
    StepExecutionResult,
    capture_focus_snapshot,
    get_scenario,
    is_pid_alive,
    list_scenarios,
    terminate_pid,
)
from .scorecard import (
    REQUIRED_SCORECARD_KEYS,
    SCHEMA_VERSION,
    anonymize_payload,
    anonymize_text,
    build_scorecard,
    load_scorecard,
    render_markdown_scorecard,
    write_scorecards,
)

__all__ = [
    "DEFAULT_CAPTURES_RELPATH",
    "REQUIRED_SCORECARD_KEYS",
    "SCHEMA_VERSION",
    "FocusSnapshot",
    "MultiAppFixtureServer",
    "PrivacyRailError",
    "ScenarioContext",
    "ScenarioSpec",
    "ScenarioStep",
    "StepExecutionResult",
    "anonymize_payload",
    "anonymize_text",
    "build_scorecard",
    "capture_focus_snapshot",
    "compute_percentiles",
    "get_scenario",
    "is_pid_alive",
    "list_scenarios",
    "load_scorecard",
    "render_markdown_scorecard",
    "resolve_repo_root",
    "run_benchmark",
    "terminate_pid",
    "validate_captures_dir",
    "write_scorecards",
]
