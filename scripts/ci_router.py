#!/usr/bin/env python3
"""Single deterministic CI router for Fractalpus wave pull requests.

Thin compatibility facade delegating to ``scripts/ci_router_cells/`` and
``fractalpus.strangler_cells.ci_router_helpers``. Preserves 100% of existing
public symbols, monkeypatch hooks, and CLI entry points.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
for _entry in (_REPO_ROOT, _SCRIPTS_DIR):
    if _entry not in sys.path:
        sys.path = [_entry, *sys.path]

from ci_router_cells import cli as _cli
from ci_router_cells import graph_loader as _graph_loader
from ci_router_cells import selector as _selector
from ci_router_cells.cli import (  # noqa: F401
    _SHELL_METACHAR_TOKENS,
    _parse_notify_cmd,
    _parse_pr_arg,
    build_parser,
)
from ci_router_cells.graph_loader import (  # noqa: F401
    _INCREMENTAL_CI_FILE_CACHE,
    _REPO_GRAPH_FILE_CACHE,
    _REPO_GRAPH_IGNORED_DIRS,
    _REPO_GRAPH_IMPACT_MAX_DEPTH,
    _REPO_GRAPH_INSTANCE_CACHE,
    _REPO_GRAPH_QUERY_CACHE,
    _REPO_GRAPH_TEMP_DIRS,
    _cleanup_repo_graph_resources,
    _extract_impact_tests_result,
    _is_repo_graph_test_file,
    _load_incremental_ci,
    _load_incremental_ci_from_file,
    _load_repo_graph,
    _load_repo_graph_from_file,
    _repo_py_fingerprint,
    _run_graph_impact_query,
)
from ci_router_cells.polyglot import (  # noqa: F401
    _ECOSYSTEM_CMD_TOKENS,
    _ECOSYSTEM_DEFAULT_TEST_CMD,
    _EXT_TO_ECOSYSTEM,
    _MANIFEST_TO_ECOSYSTEM,
    _detect_file_ecosystem,
    _match_package_for_path,
    _route_polyglot_changes,
)
from ci_router_cells.rules_and_discovery import (  # noqa: F401
    _CLI_ADDITIVE_MAX_LINES,
    _CLI_ADDITIVE_UNSAFE_TOKENS,
    _CONFIG_SCHEMA_FILES,
    _CORE_SAFETY_KEYWORDS,
    _DEFAULT_REPO_ROOT,
    _DOCS_ASSET_PREFIXES,
    _FAST_PATH_CONFIG_SCHEMA_KEYWORDS,
    _FAST_PATH_CONFIG_SCHEMA_TESTS,
    _FAST_PATH_DOCS_FILES,
    _FAST_PATH_DOCS_KEYWORDS,
    _FAST_PATH_DOCS_TESTS,
    _FAST_PATH_PCP_KEYWORDS,
    _FAST_PATH_PCP_TESTS,
    _FAST_PATH_RULES_KEYWORDS,
    _FAST_PATH_RULES_TESTS,
    _FAST_PATH_SKILLS_KEYWORDS,
    _FAST_PATH_SKILLS_TESTS,
    _FAST_PATH_TEMPLATES_KEYWORDS,
    _FAST_PATH_TEMPLATES_TESTS,
    _FAST_PATH_VERSION_METADATA_KEYWORDS,
    _FAST_PATH_VERSION_METADATA_TESTS,
    _FULL_CI_BODY_LINE_RE,
    _HIGH_RISK_EXACT,
    _HIGH_RISK_PREFIXES,
    _IMMUTABLE_RAIL_EXACT,
    _IMMUTABLE_RAIL_PREFIXES,
    _NATIVE_BRIDGE_TEST_TARGETS,
    _NATIVE_BRIDGE_TRIGGER_EXACT,
    _NATIVE_BRIDGE_TRIGGER_PREFIXES,
    _PACKAGING_EXACT_FILES,
    _PACKAGING_METADATA_FILES,
    _PACKAGING_METADATA_KEYWORDS,
    _PACKAGING_METADATA_TESTS,
    _PASSIVE_DOCS_ROOT_EXACT,
    _PLUGIN_JSON_SAFE_TOP_KEYS,
    _PYPROJECT_SAFE_PROJECT_KEYS,
    _RELEASE_AND_LIVING_DOCS_EXACT,
    _RELEASE_AND_LIVING_DOCS_TESTS,
    _SECURITY_RAIL_KEYWORDS,
    _SECURITY_RAILS_EXTRA_KEYWORDS,
    _SECURITY_RAILS_KEYWORDS,
    _TRUTHY_ENV_VALUES,
    _WAVE_SNAPSHOT_TEST_RE,
    _WHEEL_SMOKE_TEST_PATH,
    ALWAYS_ON_INVARIANT_TESTS,
    CORE_SAFETY_PACK,
    SCOPED_SINGLE_SHARD_MAX_TESTS,
    SECURITY_RAILS_PACK,
    _compute_packaging_changed,
    _discover_tests,
    _fast_path_targets_for_file,
    _glob_match_path,
    _is_additive_only_cli_diff,
    _is_blast_radius_or_deleted_fallback,
    _is_conftest_path,
    _is_direct_pr_docs_only_path,
    _is_explicit_pr_ci_event,
    _is_full_ci_marker_enabled,
    _is_full_suite_env_enabled,
    _is_high_risk_path,
    _is_immutable_rail_path,
    _is_markdown_governance_doc,
    _is_non_pr_ci_event,
    _is_packaging_path,
    _is_path_in_git_ref,
    _is_pure_docs_only_path,
    _is_release_or_living_docs_path,
    _is_safe_config_schema_diff,
    _is_security_rail_path,
    _is_version_only_plugin_json_diff,
    _is_version_only_pyproject_diff,
    _load_high_risk_globs,
    _load_repo_config,
    _missing_native_bridge_test_targets,
    _native_bridge_test_targets,
    _needs_native_bridge_tests,
    _normalize_repo_path,
    _shard_policy,
    tomllib,
)
from ci_router_cells.selector import (  # noqa: F401
    _apply_native_bridge_targets,
    _build_selection_result,
    _can_override_init_blast_radius,
    _collect_scoped_override_targets,
    _git_changed_files,
    _receipt_fields_from_inc,
    _select_direct_pr_tests,
    select_direct_pr_targets,
)
from ci_router_cells.wave_state import (  # noqa: F401
    DEFAULT_GH_TIMEOUT_SECONDS,
    RunnerFn,
    _state_file_lock,
    default_runner,
    fetch_failing_log,
    fetch_pr_status,
    load_manifest,
    load_state,
    route_wave_ci,
    save_state,
)

from fractalpus.strangler_cells.ci_router_helpers import (  # noqa: F401
    _BENCHMARK_CASES,
    _GENERIC_FILE_LINE_RE,
    _PY_TRACEBACK_RE,
    _PYTEST_FAILED_RE,
    _RUST_ERR_RE,
    _RUST_LOC_RE,
    _RUST_TEST_FAIL_RE,
    CI_FAILURE_CATEGORIES,
    DEFAULT_EXCERPT_LINES,
    DEFAULT_EXCERPT_MAX_CHARS,
    STRIKE_ESCALATION_THRESHOLD,
    _attempt_fingerprint,
    _build_remediation,
    _check_name,
    _deterministic_classify,
    _extract_pinpoint,
    _extract_run_id,
    _norm_state,
    classify_checks,
    classify_ci_failure,
    extract_failure_excerpt,
    filter_failures_only,
    format_benchmark_triage_summary,
    format_select_tests_github_summary,
    format_select_tests_summary,
    format_triage_log_summary,
    format_wave_summary,
    is_pr_merged,
    run_benchmark_triage,
)


def _query_repo_graph_tests(
    repo_root: Path,
    changed_py: list[str],
) -> tuple[list[str], list[str]]:
    """Facade wrapper respecting monkeypatches to ``_load_repo_graph``."""
    return _graph_loader._query_repo_graph_tests(
        repo_root,
        changed_py,
        loader=_load_repo_graph,
    )


def select_impacted_tests(
    repo_root: Path | str,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Facade wrapper respecting monkeypatches to graph/incremental loaders."""
    return _selector.select_impacted_tests(
        repo_root,
        changed_files,
        base_ref=base_ref,
        head_ref=head_ref,
        runner=runner,
        _inc_loader=_load_incremental_ci,
        _rg_query=_query_repo_graph_tests,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint delegating to ``ci_router_cells.cli.main`` with facade resolution."""
    return _cli.main(argv, _facade=sys.modules.get(__name__))


__all__ = [name for name in list(globals().keys()) if not name.startswith("__")]

if __name__ == "__main__":
    sys.exit(main())
