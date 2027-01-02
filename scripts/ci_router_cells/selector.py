"""Diff-impact test selection, direct-PR routing, and native bridge enforcement."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ci_router_cells import graph_loader, polyglot
from ci_router_cells import rules_and_discovery as rules
from ci_router_cells.wave_state import (
    DEFAULT_GH_TIMEOUT_SECONDS,
    RunnerFn,
    default_runner,
)


def select_direct_pr_targets(repo_root: Path, changed_files: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Select only direct pytest targets for a PR with zero transitive AST fan-out.

    Returns a single-shard routing dict:
    - If ``changed_files`` is non-empty and every normalized path is passive docs,
      returns ``ci_path="docs_only"`` and empty ``pytest_targets`` / ``smoke_imports``.
    - Otherwise collects only directly changed ``tests/*.py`` files (excluding
      ``tests/fixtures/``) and direct stem-matched ``tests/test_<stem>.py`` files
      for changed non-test ``.py`` files that exist on disk. If no direct tests
      match, populates ``smoke_imports`` with the changed non-test ``.py`` files
      that exist on disk.
    """
    norm_files = sorted({p for raw in changed_files if (p := rules._normalize_repo_path(raw))})
    if norm_files and all(rules._is_direct_pr_docs_only_path(p) for p in norm_files):
        return {
            "ci_path": "docs_only",
            "full_matrix_required": False,
            "native_interop_required": False,
            "packaging_changed": False,
            "pytest_targets": [],
            "selected_tests": [],
            "selected_test_count": 0,
            "shard_count": 1,
            "shard_matrix": "[1]",
            "smoke_imports": [],
        }

    targets: set[str] = set()
    non_test_py: set[str] = set()
    for p in norm_files:
        if not p.endswith(".py"):
            continue
        full_path = repo_root / p
        if p.startswith("tests/"):
            if not p.startswith("tests/fixtures/") and full_path.is_file():
                targets.add(p)
        else:
            if full_path.is_file():
                non_test_py.add(p)
            stem = Path(p).stem
            if stem and not stem.startswith("__"):
                candidate = f"tests/test_{stem}.py"
                if (repo_root / candidate).is_file():
                    targets.add(candidate)

    sorted_targets = sorted(targets)
    smoke_imports = sorted(non_test_py) if not sorted_targets else []
    return {
        "ci_path": "direct_pr",
        "full_matrix_required": False,
        "native_interop_required": False,
        "packaging_changed": False,
        "pytest_targets": sorted_targets,
        "selected_tests": sorted_targets,
        "selected_test_count": len(sorted_targets),
        "shard_count": 1,
        "shard_matrix": "[1]",
        "smoke_imports": smoke_imports,
    }


def _select_direct_pr_tests(
    root: Path,
    changed_files: list[str],
    inc_result: dict[str, Any],
    fast_targets: set[str],
    all_targets: set[str],
) -> set[str]:
    """Tighten PR ``ast_scoped`` selection to direct affected tests (no transitive explosion).

    Keeps:
    - Changed ``tests/*.py`` files that exist on disk.
    - ``fast_targets`` (explicit config/schema/metadata fast-path targets).
    - Direct 1-hop tests from ``incremental_ci`` (non-transitive selection reasons).
    - Direct stem-matched test files for changed non-test modules.
    """
    direct: set[str] = set(fast_targets)
    changed_stems: set[str] = set()
    for rel in changed_files:
        if rel.startswith("tests/") and rel.endswith(".py") and (root / rel).is_file():
            direct.add(rel)
        elif rel.endswith(".py"):
            stem = Path(rel).stem.lower()
            if stem and stem != "__init__":
                changed_stems.add(stem)

    selection_reasons = inc_result.get("selection_reasons")
    if isinstance(selection_reasons, dict):
        for test_path, reasons in selection_reasons.items():
            if test_path not in all_targets:
                continue
            reason_list = [str(r).lower() for r in (reasons or ())]
            if any(
                r.startswith(("direct", "changed", "asset_rule:", "stem", "explicit"))
                for r in reason_list
            ) and not all("transitive" in r for r in reason_list):
                direct.add(test_path)

    if changed_stems:
        for test_path in all_targets:
            t_stem = Path(test_path).stem.lower()
            if any(stem in t_stem for stem in changed_stems):
                direct.add(test_path)

    return {t for t in direct if (root / t).is_file()}


def _receipt_fields_from_inc(inc_result: dict[str, Any] | None) -> dict[str, Any]:
    """Extract Receipt v2.0 fields from an incremental_ci selection result."""
    res = inc_result or {}
    return {
        "schema_version": res.get("schema_version"),
        "selected_tests": list(res.get("selected_tests") or []),
        "total_tests": res.get("total_tests"),
        "selection_ratio": res.get("selection_ratio"),
        "full_suite": bool(res.get("full_suite", res.get("fallback_full_suite", False))),
        "fail_closed_reason": res.get("fail_closed_reason"),
        "kill_switch_active": res.get("kill_switch_active"),
        "selection_reasons": res.get("selection_reasons"),
        "graph_hash": res.get("graph_hash"),
        "cache_key": res.get("cache_key"),
        "cache_hit": res.get("cache_hit"),
        "deleted_tests": list(res.get("deleted_tests") or []),
    }


def _build_selection_result(
    *,
    ci_path: str,
    full_matrix_required: bool,
    reason: str,
    changed_files: list[str],
    pytest_targets: list[str],
    high_risk_matches: list[str],
    impacted_packages: list[str],
    polyglot_commands: list[str],
    ecosystem_checks: dict[str, list[str]],
    receipt: dict[str, Any],
    repo_graph_used: bool,
    repo_graph_tests: list[str],
    version_only_metadata_files: list[str],
) -> dict[str, Any]:
    packaging_changed = rules._compute_packaging_changed(
        changed_files,
        full_matrix_required=full_matrix_required,
    )
    should_omit_wheel_smoke = (
        not packaging_changed
        and not full_matrix_required
        and not rules._is_non_pr_ci_event()
        and rules._WHEEL_SMOKE_TEST_PATH not in changed_files
    )
    if should_omit_wheel_smoke:
        pytest_targets = [t for t in pytest_targets if t != rules._WHEEL_SMOKE_TEST_PATH]
        if isinstance(receipt.get("selected_tests"), list):
            receipt = {
                **receipt,
                "selected_tests": [
                    t for t in receipt["selected_tests"] if t != rules._WHEEL_SMOKE_TEST_PATH
                ],
            }
    should_omit_release_living_docs = (
        not packaging_changed
        and not full_matrix_required
        and not rules._is_non_pr_ci_event()
        and not any(rules._is_release_or_living_docs_path(p) for p in changed_files)
    )
    if should_omit_release_living_docs:
        changed_set = set(changed_files)
        pytest_targets = [
            t
            for t in pytest_targets
            if t not in rules._RELEASE_AND_LIVING_DOCS_TESTS or t in changed_set
        ]
        if isinstance(receipt.get("selected_tests"), list):
            receipt = {
                **receipt,
                "selected_tests": [
                    t
                    for t in receipt["selected_tests"]
                    if t not in rules._RELEASE_AND_LIVING_DOCS_TESTS or t in changed_set
                ],
            }
    shard_count, shard_matrix = rules._shard_policy(ci_path, len(pytest_targets))
    return {
        "ci_path": ci_path,
        "shard_count": shard_count,
        "shard_matrix": shard_matrix,
        "selected_test_count": len(pytest_targets),
        "packaging_changed": packaging_changed,
        "repo_graph_used": repo_graph_used,
        "repo_graph_tests": list(repo_graph_tests),
        "version_only_metadata_files": list(version_only_metadata_files),
        "full_matrix_required": full_matrix_required,
        "reason": reason,
        "changed_files": changed_files,
        "pytest_targets": pytest_targets,
        "high_risk_matches": high_risk_matches,
        "impacted_packages": impacted_packages,
        "polyglot_commands": polyglot_commands,
        "ecosystem_checks": ecosystem_checks,
        **receipt,
    }


def _collect_scoped_override_targets(
    root: Path,
    normalized: list[str],
    remaining_files: list[str],
    fast_targets: set[str],
    repo_graph_tests: list[str],
) -> list[str]:
    """Collect existing targeted test files for a scoped blast-radius override."""
    candidates: set[str] = set()
    for p in normalized:
        if p.startswith("tests/") and p.endswith(".py") and (root / p).is_file():
            candidates.add(p)
    for p in remaining_files:
        if p.endswith(".py"):
            is_test = p.startswith("tests/") or p.rsplit("/", 1)[-1].startswith("test_")
            if not is_test:
                matching_test = f"tests/test_{Path(p).stem}.py"
                if (root / matching_test).is_file():
                    candidates.add(matching_test)
        else:
            stem = Path(p).stem
            if len(stem) >= 4:
                for t in rules._discover_tests(root, keywords=(stem,)):
                    candidates.add(t)
    for t in repo_graph_tests:
        if (root / t).is_file():
            candidates.add(t)
    for t in fast_targets:
        if (root / t).is_file():
            candidates.add(t)
    for t in rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS):
        candidates.add(t)
    return sorted(candidates)


def _can_override_init_blast_radius(
    root: Path,
    normalized: list[str],
    remaining_files: list[str],
    configured_globs: list[str],
    base_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff it is safe to override an __init__.py blast-radius fallback."""
    if "fractalpus/__init__.py" in normalized or "fractalpus/__init__.py" in remaining_files:
        return False
    allowed_doc_suffixes = (".md", ".txt", ".rst", ".svg")
    for p in remaining_files:
        if rules._is_high_risk_path(p, configured_globs) or rules._is_conftest_path(p):
            return False
        if not (p.endswith(".py") or p.endswith(allowed_doc_suffixes)):
            return False
        if p.endswith(".py"):
            is_test = p.startswith("tests/") or p.rsplit("/", 1)[-1].startswith("test_")
            if not is_test and not (root / p).is_file():
                if base_ref:
                    if rules._is_path_in_git_ref(root, base_ref, p, runner=runner):
                        return False
                else:
                    matching_test = f"tests/test_{Path(p).stem}.py"
                    if matching_test not in normalized:
                        return False
    return True


def _apply_native_bridge_targets(repo_root: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Ensure native Blood bridge/security requirement and targets are always emitted and fail closed."""
    changed_files = list(result.get("changed_files") or [])
    pytest_targets = list(result.get("pytest_targets") or [])
    native_needed = rules._needs_native_bridge_tests(changed_files)
    full_matrix = bool(result.get("full_matrix_required"))
    native_interop_required = (
        native_needed
        or full_matrix
        or ("tests/test_bb6_native_security_concurrency_interop.py" in pytest_targets)
    )
    missing_targets = rules._missing_native_bridge_test_targets(repo_root) if native_interop_required else []

    updated: dict[str, Any] = dict(result)
    updated["native_interop_required"] = native_interop_required
    updated["missing_native_bridge_targets"] = missing_targets

    if not native_needed:
        return updated
    if result.get("kill_switch_active"):
        return updated
    if pytest_targets == ["tests"]:
        return updated

    # Retain mandatory targets even when missing on disk so pytest/CI fails loudly.
    bridge_targets = rules._native_bridge_test_targets(repo_root)
    merged_targets = sorted(set(pytest_targets) | set(bridge_targets))
    updated["pytest_targets"] = merged_targets
    updated["selected_test_count"] = len(merged_targets)
    shard_count, shard_matrix = rules._shard_policy(str(result.get("ci_path") or ""), len(merged_targets))
    updated["shard_count"] = shard_count
    updated["shard_matrix"] = shard_matrix
    existing_selected = result.get("selected_tests")
    if isinstance(existing_selected, list):
        updated["selected_tests"] = sorted(set(existing_selected) | set(bridge_targets))
    return updated


def select_impacted_tests(
    repo_root: Path | str,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    runner: RunnerFn = default_runner,
    _inc_loader: Callable[[Path], Any] | None = None,
    _rg_query: Callable[[Path, list[str]], tuple[list[str], list[str]]] | None = None,
) -> dict[str, Any]:
    """Select minimal impacted pytest targets for a set of changed repo-relative paths."""
    root = Path(repo_root)
    result = _select_impacted_tests_impl(
        root,
        changed_files,
        base_ref=base_ref,
        head_ref=head_ref,
        runner=runner,
        _inc_loader=_inc_loader,
        _rg_query=_rg_query,
    )
    return _apply_native_bridge_targets(root, result)


def _select_impacted_tests_impl(
    root: Path,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    runner: RunnerFn = default_runner,
    _inc_loader: Callable[[Path], Any] | None = None,
    _rg_query: Callable[[Path, list[str]], tuple[list[str], list[str]]] | None = None,
) -> dict[str, Any]:
    """Core diff-impact test selector implementation."""
    normalized: list[str] = []
    seen_files: set[str] = set()
    for raw in changed_files:
        norm = rules._normalize_repo_path(raw)
        if norm and norm not in seen_files:
            seen_files.add(norm)
            normalized.append(norm)

    kill_switch, kill_switch_val = rules._is_full_suite_env_enabled()
    if kill_switch:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "kill_switch_active": True,
            "fail_closed_reason": f"env_override:FRACTALPUS_CI_FULL={kill_switch_val}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"FRACTALPUS_CI_FULL={kill_switch_val} kill switch active; running full matrix.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    full_ci_marker, marker_env = rules._is_full_ci_marker_enabled()
    if full_ci_marker:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "kill_switch_active": True,
            "fail_closed_reason": f"env_override:{marker_env}=[full-ci]",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"[full-ci] marker found in {marker_env}; running full matrix.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    if not normalized:
        receipt = {**_receipt_fields_from_inc(None), "full_suite": True}
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason="No changed files detected; defaulting to full test matrix.",
            changed_files=[],
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    repo_config = rules._load_repo_config(root)
    configured_globs = rules._load_high_risk_globs(repo_config)
    (
        polyglot_ecosystems,
        impacted_packages,
        polyglot_commands,
        ecosystem_checks,
        has_python_changes,
    ) = polyglot._route_polyglot_changes(normalized, repo_config)

    conftest_matches = [p for p in normalized if rules._is_conftest_path(p)]
    if conftest_matches:
        hr_pytest_targets = (
            ["tests"]
            if (has_python_changes or not polyglot_ecosystems or (root / "tests").is_dir())
            else []
        )
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "fail_closed_reason": f"conftest:{','.join(conftest_matches)}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"conftest.py changed ({', '.join(conftest_matches)}); failing closed to full matrix.",
            changed_files=normalized,
            pytest_targets=hr_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    security_rail_matches = [
        p
        for p in normalized
        if rules._is_security_rail_path(p) and not rules._is_markdown_governance_doc(p)
    ]
    if security_rail_matches:
        sec_targets = list(rules._discover_tests(root, keywords=rules._SECURITY_RAILS_KEYWORDS)) or list(
            rules.SECURITY_RAILS_PACK
        )
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(sec_targets),
            "full_suite": False,
            "fail_closed_reason": f"security_rails:{','.join(security_rail_matches)}",
        }
        return _build_selection_result(
            ci_path="security_rails_fast",
            full_matrix_required=False,
            reason=(
                f"Security/immutable rail files changed ({', '.join(security_rail_matches)}); "
                f"running 1-shard Security & Rails Pack ({len(sec_targets)} files)."
            ),
            changed_files=normalized,
            pytest_targets=sec_targets,
            high_risk_matches=security_rail_matches,
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    high_risk_matches = [p for p in normalized if rules._is_high_risk_path(p, configured_globs)]
    cli_additive_bypass = False
    if high_risk_matches == ["fractalpus/cli.py"] and rules._is_additive_only_cli_diff(
        root, base_ref, head_ref, runner=runner
    ):
        cli_additive_bypass = True
        high_risk_matches = []
    if high_risk_matches:
        scoped_targets = _collect_scoped_override_targets(
            root, normalized, normalized, set(), []
        )
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(scoped_targets),
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=(
                f"Core files changed ({', '.join(high_risk_matches)}); "
                f"running 1-shard scoped + Core Safety Pack ({len(scoped_targets)} files)."
            ),
            changed_files=normalized,
            pytest_targets=scoped_targets,
            high_risk_matches=high_risk_matches,
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    if (
        rules._is_explicit_pr_ci_event()
        and not polyglot_ecosystems
        and all(rules._is_pure_docs_only_path(p) for p in normalized)
    ):
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": [],
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path="docs_only",
            full_matrix_required=False,
            reason=f"Pure docs/prose PR ({len(normalized)} file(s)); running fast stdlib hygiene/docs/parity checks only.",
            changed_files=normalized,
            pytest_targets=[],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    version_only_metadata_files: list[str] = []
    unverified_metadata_files: list[str] = []
    if "pyproject.toml" in normalized:
        if rules._is_version_only_pyproject_diff(root, base_ref, head_ref, runner=runner):
            version_only_metadata_files.append("pyproject.toml")
        else:
            unverified_metadata_files.append("pyproject.toml")
    if "plugin.json" in normalized:
        if rules._is_version_only_plugin_json_diff(root, base_ref, head_ref, runner=runner):
            version_only_metadata_files.append("plugin.json")
        else:
            unverified_metadata_files.append("plugin.json")
    version_only_metadata_files.sort()

    is_explicit_pr = rules._is_explicit_pr_ci_event()
    if unverified_metadata_files and not is_explicit_pr:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "fail_closed_reason": f"unverified_metadata:{','.join(unverified_metadata_files)}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=(
                f"Unverified metadata/manifest files changed ({', '.join(unverified_metadata_files)}); "
                "failing closed to full matrix."
            ),
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    if "fractalpus.config.json" in normalized and not rules._is_safe_config_schema_diff(
        root, base_ref, head_ref, runner=runner
    ):
        sec_set = set(rules._discover_tests(root, keywords=rules._SECURITY_RAILS_KEYWORDS)) or {
            p for p in rules.SECURITY_RAILS_PACK if (root / p).is_file()
        }
        for p in normalized:
            if p.startswith("tests/") and p.endswith(".py") and (root / p).is_file():
                sec_set.add(p)
        if is_explicit_pr and "plugin.json" in unverified_metadata_files:
            for t in rules._discover_tests(root, keywords=("plugin",)):
                sec_set.add(t)
        sec_targets = sorted(sec_set)
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(sec_targets),
            "full_suite": False,
            "fail_closed_reason": "config_safety_rail_weakened",
        }
        return _build_selection_result(
            ci_path="security_rails_fast",
            full_matrix_required=False,
            reason=(
                "fractalpus.config.json safety_rails or banned_models weakened "
                "(or diff/JSON check failed); running 1-shard Security & Rails Pack."
            ),
            changed_files=normalized,
            pytest_targets=sec_targets,
            high_risk_matches=["fractalpus.config.json"],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    version_only_set = set(version_only_metadata_files)
    unverified_metadata_set = set(unverified_metadata_files) if is_explicit_pr else set()
    fast_targets: set[str] = set()
    remaining_files: list[str] = []
    has_config_schema_files = False
    for path_str in normalized:
        if path_str in unverified_metadata_set:
            for candidate in rules._discover_tests(root, keywords=rules._FAST_PATH_CONFIG_SCHEMA_KEYWORDS):
                fast_targets.add(candidate)
            for candidate in rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS):
                fast_targets.add(candidate)
            if path_str == "plugin.json":
                for candidate in rules._discover_tests(root, keywords=("plugin",)):
                    fast_targets.add(candidate)
            if (root / rules._WHEEL_SMOKE_TEST_PATH).is_file():
                fast_targets.add(rules._WHEEL_SMOKE_TEST_PATH)
            continue
        if cli_additive_bypass and path_str == "fractalpus/cli.py":
            if (root / "tests/test_fractalpus_config_and_cli.py").is_file():
                fast_targets.add("tests/test_fractalpus_config_and_cli.py")
            continue
        if path_str in rules._CONFIG_SCHEMA_FILES:
            has_config_schema_files = True
        mapped = rules._fast_path_targets_for_file(path_str, version_only_set, repo_root=root)
        if mapped is not None:
            for candidate in mapped:
                if (root / candidate).is_file():
                    fast_targets.add(candidate)
        else:
            if path_str == "scripts/config_loader.py":
                for candidate in rules._discover_tests(root, keywords=rules._FAST_PATH_CONFIG_SCHEMA_KEYWORDS):
                    fast_targets.add(candidate)
            remaining_files.append(path_str)

    if not remaining_files and not polyglot_ecosystems:
        if cli_additive_bypass:
            for invariant_test in rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS):
                fast_targets.add(invariant_test)
            selected_fast = sorted(fast_targets)
            receipt = {
                **_receipt_fields_from_inc(None),
                "selected_tests": list(selected_fast),
                "full_suite": False,
            }
            return _build_selection_result(
                ci_path="ast_scoped",
                full_matrix_required=False,
                reason=(
                    "Additive-only fractalpus/cli.py subcommand diff bypassed full matrix; "
                    f"running {len(selected_fast)} targeted test(s)."
                ),
                changed_files=normalized,
                pytest_targets=selected_fast,
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=receipt,
                repo_graph_used=False,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        fast_ci_path = (
            "ast_scoped"
            if unverified_metadata_set
            else ("config_schema_fast" if has_config_schema_files else "docs_release_fast")
        )
        if fast_targets:
            selected_fast = sorted(fast_targets)
            if unverified_metadata_set:
                reason = (
                    f"PR metadata/manifest files changed ({', '.join(unverified_metadata_files)}); "
                    f"running {len(selected_fast)} scoped packaging/config/core-safety test(s) on 1 shard."
                )
            else:
                label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
                reason = f"{label} fast path matched {len(selected_fast)} test file(s)."
        elif is_explicit_pr:
            selected_fast = list(rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS)) or [
                p for p in rules.CORE_SAFETY_PACK if (root / p).is_file()
            ]
            label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
            reason = (
                f"{label} PR fast path found no targeted tests; "
                f"running {len(selected_fast)} Core Safety Pack test(s) on 1 shard."
            )
        else:
            selected_fast = ["tests"] if (root / "tests").is_dir() else []
            label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
            reason = f"{label} fast path found no targeted tests; falling back to tests directory."
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(selected_fast),
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path=fast_ci_path,
            full_matrix_required=False,
            reason=reason,
            changed_files=normalized,
            pytest_targets=selected_fast,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    # Pre-validate changed Python files with ast.parse so syntax errors fail closed immediately.
    changed_py: list[str] = []
    for path_str in remaining_files:
        if not path_str.endswith(".py"):
            continue
        changed_py.append(path_str)
        full_py = root / path_str
        if full_py.is_file():
            try:
                ast.parse(full_py.read_bytes().decode("utf-8"), filename=path_str)
            except (SyntaxError, UnicodeDecodeError, ValueError, OSError) as exc:
                receipt = {
                    **_receipt_fields_from_inc(None),
                    "full_suite": True,
                    "fail_closed_reason": f"ast_parse_error:{path_str}",
                }
                return _build_selection_result(
                    ci_path="full_matrix",
                    full_matrix_required=True,
                    reason=f"AST parse error in {path_str} ({type(exc).__name__}); failing closed to full matrix.",
                    changed_files=normalized,
                    pytest_targets=["tests"],
                    high_risk_matches=[],
                    impacted_packages=impacted_packages,
                    polyglot_commands=polyglot_commands,
                    ecosystem_checks=ecosystem_checks,
                    receipt=receipt,
                    repo_graph_used=False,
                    repo_graph_tests=[],
                    version_only_metadata_files=version_only_metadata_files,
                )

    inc_loader = _inc_loader if _inc_loader is not None else graph_loader._load_incremental_ci
    inc = inc_loader(root)
    inc_result = inc.select_affected_tests(root, remaining_files) if remaining_files else {}
    receipt = _receipt_fields_from_inc(inc_result)
    fallback_full = bool(inc_result.get("fallback_full_suite"))
    selected_tests = list(inc_result.get("selected_tests") or [])
    rationale = str(inc_result.get("rationale") or "")

    targets: set[str] = set(selected_tests) | set(fast_targets)
    if changed_py and not is_explicit_pr:
        for invariant_test in rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS):
            targets.add(invariant_test)
    showcase_test = root / "tests" / "test_svg_readme_showcase.py"
    for path_str in remaining_files:
        if path_str.endswith(".svg") and showcase_test.is_file():
            targets.add("tests/test_svg_readme_showcase.py")

    if polyglot_ecosystems and not is_explicit_pr:
        if fallback_full:
            pg_pytest_targets = ["tests"] if (has_python_changes or (root / "tests").is_dir()) else []
        else:
            pg_pytest_targets = sorted(targets) if targets else (["tests"] if has_python_changes else [])
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=(
                f"Non-Python ecosystem changes detected ({', '.join(polyglot_ecosystems)}); "
                "routing polyglot checks."
            ),
            changed_files=normalized,
            pytest_targets=pg_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    repo_graph_used = False
    repo_graph_tests: list[str] = []
    if changed_py:
        rg_query = _rg_query if _rg_query is not None else graph_loader._query_repo_graph_tests
        try:
            rg_tests, rg_parse_errors = rg_query(root, changed_py)
        except Exception as exc:  # noqa: BLE001 - fail closed to full_matrix on any RepoGraph failure
            fail_receipt = {
                **receipt,
                "full_suite": True,
                "fail_closed_reason": f"repo_graph_error:{type(exc).__name__}",
            }
            return _build_selection_result(
                ci_path="full_matrix",
                full_matrix_required=True,
                reason=f"RepoGraph impact query failed ({type(exc).__name__}: {exc}); failing closed to full matrix.",
                changed_files=normalized,
                pytest_targets=["tests"],
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=fail_receipt,
                repo_graph_used=False,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        if rg_parse_errors:
            fail_receipt = {
                **receipt,
                "full_suite": True,
                "fail_closed_reason": f"repo_graph_parse_errors:{','.join(rg_parse_errors)}",
            }
            return _build_selection_result(
                ci_path="full_matrix",
                full_matrix_required=True,
                reason=(
                    f"RepoGraph reported parse errors ({', '.join(rg_parse_errors)}); "
                    "failing closed to full matrix."
                ),
                changed_files=normalized,
                pytest_targets=["tests"],
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=fail_receipt,
                repo_graph_used=True,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        repo_graph_used = True
        repo_graph_tests = rg_tests
        targets.update(rg_tests)

    if polyglot_ecosystems and is_explicit_pr:
        if fallback_full:
            pg_pytest_targets = _collect_scoped_override_targets(
                root, normalized, remaining_files, fast_targets, repo_graph_tests
            )
        else:
            pg_pytest_targets = sorted(targets)
        if not pg_pytest_targets:
            pg_pytest_targets = list(rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS)) or [
                p for p in rules.CORE_SAFETY_PACK if (root / p).is_file()
            ]
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=(
                f"PR non-Python ecosystem changes detected ({', '.join(polyglot_ecosystems)}); "
                f"routing polyglot checks + {len(pg_pytest_targets)} scoped pytest target(s) on 1 shard."
            ),
            changed_files=normalized,
            pytest_targets=pg_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt={
                **receipt,
                "full_suite": False,
                "selected_tests": list(pg_pytest_targets),
            },
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if fallback_full:
        override_targets = _collect_scoped_override_targets(
            root, normalized, remaining_files, fast_targets, repo_graph_tests
        )
        if not override_targets:
            override_targets = list(rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS)) or list(
                rules.CORE_SAFETY_PACK
            )
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=(
                "Scoped 1-shard routing avoided fan-out full_matrix fallback "
                f"({receipt.get('fail_closed_reason') or rationale}); "
                f"running {len(override_targets)} targeted + Core Safety Pack test(s)."
            ),
            changed_files=normalized,
            pytest_targets=override_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt={
                **receipt,
                "full_suite": False,
                "selected_tests": list(override_targets),
            },
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if not targets:
        if is_explicit_pr:
            pr_fallback_targets = list(rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS)) or [
                p for p in rules.CORE_SAFETY_PACK if (root / p).is_file()
            ]
            return _build_selection_result(
                ci_path="ast_scoped",
                full_matrix_required=False,
                reason=(
                    rationale
                    or f"PR matched no specific tests; running {len(pr_fallback_targets)} Core Safety Pack test(s) on 1 shard."
                ),
                changed_files=normalized,
                pytest_targets=pr_fallback_targets,
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt={
                    **receipt,
                    "full_suite": False,
                    "selected_tests": list(pr_fallback_targets),
                },
                repo_graph_used=repo_graph_used,
                repo_graph_tests=repo_graph_tests,
                version_only_metadata_files=version_only_metadata_files,
            )
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=rationale or "No specific test files matched; falling back to tests directory.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if is_explicit_pr:
        direct_targets = _select_direct_pr_tests(root, normalized, inc_result, fast_targets, targets)
        if direct_targets:
            targets = direct_targets
        else:
            targets = set(rules._discover_tests(root, keywords=rules._CORE_SAFETY_KEYWORDS)) or {
                p for p in rules.CORE_SAFETY_PACK if (root / p).is_file()
            }

    return _build_selection_result(
        ci_path="ast_scoped",
        full_matrix_required=False,
        reason=rationale or f"Scoped change matched {len(targets)} test file(s).",
        changed_files=normalized,
        pytest_targets=sorted(targets),
        high_risk_matches=[],
        impacted_packages=impacted_packages,
        polyglot_commands=polyglot_commands,
        ecosystem_checks=ecosystem_checks,
        receipt=receipt,
        repo_graph_used=repo_graph_used,
        repo_graph_tests=repo_graph_tests,
        version_only_metadata_files=version_only_metadata_files,
    )


def _git_changed_files(
    repo_root: Path,
    base: str,
    head: str,
    runner: RunnerFn = default_runner,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
) -> list[str]:
    cmd = ["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", f"{base}...{head}"]
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        fallback_cmd = ["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", base, head]
        proc = runner(fallback_cmd, timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"git diff failed for {base}..{head}: {proc.stderr.strip() or proc.stdout.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
