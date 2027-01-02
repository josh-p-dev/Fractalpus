"""Path classification rules, safety-rail guards, diff checks, and test discovery."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from ci_router_cells.wave_state import (
    DEFAULT_GH_TIMEOUT_SECONDS,
    RunnerFn,
    default_runner,
)

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - Python 3.10 fail-closed fallback
    tomllib = None  # type: ignore[assignment]

_HIGH_RISK_EXACT = {
    "scripts/live_activation_verify.py",
    "fractalpus/__init__.py",
    "fractalpus/cli.py",
    "fractalpus/_paths.py",
    "fractalpus/incremental_ci.py",
    "fractalpus/ci_local.py",
}
_HIGH_RISK_PREFIXES = (
    "hooks/",
    "scripts/org_bus",
    ".github/workflows/",
)
_IMMUTABLE_RAIL_EXACT = frozenset(
    {
        "fractalpus/eval_firewall.py",
        "fractalpus/holdout_gate.py",
        "benchmarks/frontier_holdout_pack.json",
        "AGENTS.md",
        ".ops/fractalpus.json",
        "hooks.json",
        "pytest.ini",
        "setup.cfg",
    }
)
_CONFIG_SCHEMA_FILES = frozenset(
    {
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
    }
)
_WAVE_SNAPSHOT_TEST_RE = re.compile(r"^test_(?:w\d+|wave\d+|s\d+)_", re.IGNORECASE)
_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _discover_tests(
    repo_root: Path,
    *,
    keywords: tuple[str, ...] = (),
    exact_names: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Dynamically discover matching test files under ``repo_root / 'tests'``.

    Skips ``tests/fixtures/`` and wave-snapshot test files matching
    ``^test_(w\\d+|wave\\d+|s\\d+)_`` (case-insensitive). Returns sorted
    repo-relative POSIX paths.
    """
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return ()
    kw_lower = tuple(k.lower() for k in keywords if k)
    exact_lower = {e.lower() for e in exact_names if e}
    matched: list[str] = []
    for path in tests_dir.rglob("*.py"):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if rel.startswith("tests/fixtures/"):
            continue
        name = path.name
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        if _WAVE_SNAPSHOT_TEST_RE.match(name):
            continue
        stem_lower = path.stem.lower()
        if name.lower() in exact_lower or (kw_lower and any(k in stem_lower for k in kw_lower)):
            matched.append(rel)
    return tuple(sorted(set(matched)))


_CORE_SAFETY_KEYWORDS: tuple[str, ...] = (
    "no_sys_path",
    "no_bare_scripts",
    "packaging_and_hygiene",
    "hook_contract_parity",
    "ops_config_override",
    "truth_privacy_hygiene",
    "wheel_smoke",
    "config_and_cli",
    "config_validation",
)
_SECURITY_RAILS_EXTRA_KEYWORDS: tuple[str, ...] = (
    "oss_shield",
    "immutable_rails",
    "rsi_spine_and_rails",
    "eval_firewall",
    "anti_sandbag",
    "guard_parity",
)
_SECURITY_RAILS_KEYWORDS: tuple[str, ...] = (
    *_CORE_SAFETY_KEYWORDS,
    *_SECURITY_RAILS_EXTRA_KEYWORDS,
)
_FAST_PATH_CONFIG_SCHEMA_KEYWORDS: tuple[str, ...] = (
    "config_validation",
    "config_and_cli",
    "ops_config_override",
    "mutable_model_bans",
    "gear_shifting",
    "worktree_config",
    "packaging_and_hygiene",
    "anti_sandbag",
)
_FAST_PATH_TEMPLATES_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_PACKAGING_METADATA_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "onboarding",
)
_FAST_PATH_DOCS_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_VERSION_METADATA_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "release_parity",
    "svg_readme_showcase",
)
_FAST_PATH_SKILLS_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_RULES_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_PCP_KEYWORDS: tuple[str, ...] = (
    "pcp",
    "research_and_planning",
    "packaging_and_hygiene",
    "svg_readme_showcase",
)

CORE_SAFETY_PACK: tuple[str, ...] = _discover_tests(_DEFAULT_REPO_ROOT, keywords=_CORE_SAFETY_KEYWORDS)
SECURITY_RAILS_PACK: tuple[str, ...] = _discover_tests(_DEFAULT_REPO_ROOT, keywords=_SECURITY_RAILS_KEYWORDS)
ALWAYS_ON_INVARIANT_TESTS: tuple[str, ...] = CORE_SAFETY_PACK
_SECURITY_RAIL_KEYWORDS = ("safety_rails", "banned_models", "oss_shield")
_FAST_PATH_CONFIG_SCHEMA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_CONFIG_SCHEMA_KEYWORDS
)
_FAST_PATH_TEMPLATES_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_TEMPLATES_KEYWORDS
)
_IMMUTABLE_RAIL_PREFIXES = (
    "hooks/",
    "schemas/",
    ".github/workflows/",
    "fractalpus/rsi/",
)
_NATIVE_BRIDGE_TRIGGER_PREFIXES = (
    "fractalpus-native/",
    "fractalpus/native_cutover/",
    "skills/blood/",
)
_NATIVE_BRIDGE_TEST_TARGETS = (
    "tests/test_r50_native_blood_runner.py",
    "tests/test_r53_2_unified_native_blood_binary.py",
    "tests/test_bb6_native_security_concurrency_interop.py",
)
_NATIVE_BRIDGE_RUNTIME_FILES = frozenset(
    {
        "fractalpus/native_blood_runner.py",
        "hooks/native_hook_shim.py",
        "scripts/dual_mode_dispatch.py",
    }
)
_NATIVE_BRIDGE_WORKFLOW_FILES = frozenset(
    {
        ".github/workflows/blood-ci.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
    }
)
_NATIVE_BRIDGE_PCP_BUS_FILES = frozenset(
    {
        "pcp/roles/blood_worker.md",
        "pcp/roles/registry.json",
        "scripts/pcp_engine.py",
        "fractalpus/bus_cells/_shared.py",
    }
)
_NATIVE_BRIDGE_TRIGGER_EXACT = (
    _NATIVE_BRIDGE_RUNTIME_FILES
    | _NATIVE_BRIDGE_WORKFLOW_FILES
    | _NATIVE_BRIDGE_PCP_BUS_FILES
    | frozenset(_NATIVE_BRIDGE_TEST_TARGETS)
)
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
SCOPED_SINGLE_SHARD_MAX_TESTS = 25

_PYPROJECT_SAFE_PROJECT_KEYS = frozenset(
    {"version", "description", "keywords", "classifiers", "readme"}
)
_PLUGIN_JSON_SAFE_TOP_KEYS = frozenset(
    {"version", "description", "homepage", "repository", "keywords", "author", "displayName"}
)

_PACKAGING_METADATA_FILES = {
    "pyproject.toml",
    "plugin.json",
    "CHANGELOG.md",
}
_PACKAGING_METADATA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_PACKAGING_METADATA_KEYWORDS
)
_FAST_PATH_DOCS_FILES = frozenset({"README.md", "llms.txt", "CHANGELOG.md"})
_FAST_PATH_DOCS_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_DOCS_KEYWORDS
)
_FAST_PATH_VERSION_METADATA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_VERSION_METADATA_KEYWORDS
)
_FAST_PATH_SKILLS_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_SKILLS_KEYWORDS
)
_FAST_PATH_RULES_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_RULES_KEYWORDS
)
_FAST_PATH_PCP_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_PCP_KEYWORDS
)
_DOCS_ASSET_PREFIXES = ("docs/", "assets/", "skills/", "pcp/", "rules/", "templates/")

_PACKAGING_MANIFEST_FILES = frozenset(
    {
        "pyproject.toml",
        "MANIFEST.in",
        "plugin.json",
        "hooks.json",
    }
)
_PACKAGING_RELEASE_FILES = frozenset(
    {
        "scripts/wheel_smoke_gate.py",
        "fractalpus/_build_backend.py",
        "fractalpus/local_self_upgrade.py",
        "fractalpus/release_train.py",
        "fractalpus/__init__.py",
    }
)
_PACKAGING_EXACT_FILES = _PACKAGING_MANIFEST_FILES | _PACKAGING_RELEASE_FILES
_PASSIVE_DOCS_ROOT_EXACT = frozenset(
    {
        "readme.md",
        "changelog.md",
        "contributing.md",
        "security.md",
        "code_of_conduct.md",
        "llms.txt",
    }
)
_WHEEL_SMOKE_TEST_PATH = "tests/test_wheel_smoke_gate.py"
_RELEASE_AND_LIVING_DOCS_TESTS = frozenset(
    {
        "tests/test_release_parity_workflow.py",
        "tests/test_packaging_and_hygiene.py",
        "tests/test_exorcise_presets_and_living_docs_ssot.py",
    }
)
_RELEASE_AND_LIVING_DOCS_EXACT = frozenset(
    {
        "pyproject.toml",
        "plugin.json",
        "scripts/sync_living_docs.py",
        "scripts/check_release_parity.py",
    }
)

_FULL_CI_BODY_LINE_RE = re.compile(r"^\s*\[full-ci\]\s*$", re.IGNORECASE | re.MULTILINE)

_CLI_ADDITIVE_MAX_LINES = 80
_CLI_ADDITIVE_UNSAFE_TOKENS: tuple[str, ...] = (
    "subprocess",
    "os.system",
    "eval(",
    "exec(",
    "hooks/",
    "org_bus",
    "safety_rails",
    "immutable_rails",
)


def _normalize_repo_path(path_str: str) -> str:
    p = path_str.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _glob_match_path(path: str, pattern: str) -> bool:
    """Pure stdlib path glob matcher supporting *, ?, **, **/, and /**."""
    norm_path = _normalize_repo_path(path)
    norm_pat = _normalize_repo_path(pattern)
    if not norm_pat:
        return False
    parts: list[str] = ["^"]
    i = 0
    n = len(norm_pat)
    while i < n:
        if norm_pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif norm_pat.startswith("/**", i):
            parts.append("(?:/.*)?")
            i += 3
        elif norm_pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm_pat[i]))
            i += 1
    parts.append("$")
    rx = "".join(parts)
    if "/" not in norm_pat:
        basename = norm_path.rsplit("/", 1)[-1]
        return bool(re.match(rx, norm_path) or re.match(rx, basename))
    return bool(re.match(rx, norm_path))


def _load_repo_config(repo_root: Path) -> dict[str, Any]:
    """Load merged repo config (.ops/fractalpus.json with .ops/fractalpus.local.json override)."""
    merged: dict[str, Any] = {}
    for cfg_path in (
        repo_root / ".ops" / "fractalpus.json",
        repo_root / ".ops" / "fractalpus.local.json",
    ):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
    return merged


def _load_high_risk_globs(repo_config: dict[str, Any]) -> list[str]:
    """Return configured merge_train.high_risk_globs strings, if any."""
    mt = repo_config.get("merge_train")
    if not isinstance(mt, dict):
        return []
    raw_globs = mt.get("high_risk_globs")
    if not isinstance(raw_globs, (list, tuple)):
        return []
    return [g.strip() for g in raw_globs if isinstance(g, str) and g.strip()]


def _is_full_suite_env_enabled() -> tuple[bool, str | None]:
    """Return ``(enabled, raw_value)`` for the ``FRACTALPUS_CI_FULL`` kill switch."""
    raw = os.environ.get("FRACTALPUS_CI_FULL")
    if raw is None:
        return False, None
    val = str(raw).strip()
    if val.lower() in _TRUTHY_ENV_VALUES:
        return True, val
    return False, None


def _is_full_ci_marker_enabled() -> tuple[bool, str | None]:
    """Return ``(enabled, source_env)`` when PR/commit/event env vars require 4-shard ``full_matrix``."""
    for env_name in ("PR_TITLE", "HEAD_COMMIT_MSG"):
        raw = os.environ.get(env_name)
        if raw and "[full-ci]" in raw.lower():
            return True, env_name
    pr_body = os.environ.get("PR_BODY")
    if pr_body and _FULL_CI_BODY_LINE_RE.search(pr_body):
        return True, "PR_BODY"
    pr_labels = os.environ.get("PR_LABELS")
    if pr_labels:
        low_labels = pr_labels.lower()
        if "[full-ci]" in low_labels or '"full-ci"' in low_labels or low_labels.strip() == "full-ci":
            return True, "PR_LABELS"
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    ref = os.environ.get("GITHUB_REF", "").strip()
    if event_name == "schedule":
        return True, "GITHUB_EVENT_NAME=schedule"
    if event_name == "push" and ref == "refs/heads/main":
        return True, "GITHUB_REF=refs/heads/main"
    if ref.startswith("refs/tags/v"):
        return True, f"GITHUB_REF={ref}"
    return False, None


def _is_security_rail_path(posix_path: str) -> bool:
    """Return True if path touches a security rail (`safety_rails`, `banned_models`, `oss_shield`) or immutable rail."""
    low = posix_path.lower()
    if any(kw in low for kw in _SECURITY_RAIL_KEYWORDS):
        return True
    return _is_immutable_rail_path(posix_path)


def _is_safe_config_schema_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``fractalpus.config.json`` does not weaken safety rails or model bans.

    Fails closed (returns False) on git diff/show errors, JSON parse errors, removed/flipped
    ``safety_rails`` entries, weakened ``forbidden_path_patterns`` or ``max_staged_blob_mb``,
    or removed entries from ``banned_models.universal_substrings`` / ``child_only_substrings``.
    """
    if not base_ref or not head_ref:
        return True
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:fractalpus.config.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:fractalpus.config.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_cfg = json.loads(base_proc.stdout)
        head_cfg = json.loads(head_proc.stdout)
        if not isinstance(base_cfg, dict) or not isinstance(head_cfg, dict):
            return False

        base_safety = base_cfg.get("safety_rails")
        if isinstance(base_safety, dict):
            head_safety = head_cfg.get("safety_rails")
            if not isinstance(head_safety, dict):
                return False
            for key, base_val in base_safety.items():
                if key not in head_safety:
                    return False
                head_val = head_safety[key]
                if isinstance(base_val, bool):
                    if base_val is True and head_val is not True:
                        return False
                elif key == "forbidden_path_patterns" and isinstance(base_val, list):
                    if not isinstance(head_val, list):
                        return False
                    base_set = {str(x) for x in base_val}
                    head_set = {str(x) for x in head_val}
                    if not base_set.issubset(head_set):
                        return False
                elif (
                    key == "max_staged_blob_mb"
                    and isinstance(base_val, (int, float))
                    and not isinstance(base_val, bool)
                    and (
                        not isinstance(head_val, (int, float))
                        or isinstance(head_val, bool)
                        or head_val > base_val
                    )
                ):
                    return False

        base_banned = base_cfg.get("banned_models")
        if isinstance(base_banned, dict):
            head_banned = head_cfg.get("banned_models")
            if not isinstance(head_banned, dict):
                return False
            for subkey in ("universal_substrings", "child_only_substrings"):
                base_list = base_banned.get(subkey)
                if isinstance(base_list, list):
                    head_list = head_banned.get(subkey)
                    if not isinstance(head_list, list):
                        return False
                    base_tokens = {str(x).strip().lower() for x in base_list if str(x).strip()}
                    head_tokens = {str(x).strip().lower() for x in head_list if str(x).strip()}
                    if not base_tokens.issubset(head_tokens):
                        return False

        return True
    except Exception:  # noqa: BLE001 - fail closed on git/JSON errors
        return False


def _is_conftest_path(posix_path: str) -> bool:
    return posix_path.rsplit("/", 1)[-1] == "conftest.py"


def _is_immutable_rail_path(posix_path: str) -> bool:
    """Return True if path touches an immutable rail file, prefix, lockfile, or requirements file."""
    if posix_path in _IMMUTABLE_RAIL_EXACT:
        return True
    if any(posix_path.startswith(prefix) for prefix in _IMMUTABLE_RAIL_PREFIXES):
        return True
    basename = posix_path.rsplit("/", 1)[-1]
    if basename.startswith("requirements") and basename.endswith(".txt"):
        return True
    return basename.endswith(".lock")


def _is_release_or_living_docs_path(posix_path: str) -> bool:
    """Return True if path touches release/living-docs/version files."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if norm in _RELEASE_AND_LIVING_DOCS_EXACT or norm in _FAST_PATH_DOCS_FILES:
        return True
    return norm.startswith("docs/")


def _is_markdown_governance_doc(posix_path: str) -> bool:
    """Return True if path is a markdown governance/skills/PCP doc."""
    norm = _normalize_repo_path(posix_path)
    return norm.endswith(".md") and norm.startswith(("rules/", "skills/", "pcp/"))


def _is_explicit_pr_ci_event() -> bool:
    """Return True only when GITHUB_EVENT_NAME is explicitly a pull_request event."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    return event_name in {"pull_request", "pull_request_target"}


def _is_non_pr_ci_event() -> bool:
    """Return True when GITHUB_EVENT_NAME is explicitly set to a non-PR event."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    return bool(event_name and event_name not in {"pull_request", "pull_request_target"})


def _is_pure_docs_only_path(posix_path: str) -> bool:
    """Return True iff path is genuinely passive prose eligible for docs_only fast path.

    Strictly allowlists root prose files (README.md, CHANGELOG.md, CONTRIBUTING.md,
    SECURITY.md, CODE_OF_CONDUCT.md, llms.txt, LICENSE*.txt/LICENSE*.md) and
    docs/**/*.md or docs/**/*.txt. Never matches operational Markdown under rules/,
    pcp/, skills/, AGENTS.md, or arbitrary paths.
    """
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    lower = norm.lower()
    basename = lower.rsplit("/", 1)[-1]
    if "/" not in lower:
        is_allowed_root_license = basename.startswith("license") and basename.endswith((".txt", ".md"))
        if lower not in _PASSIVE_DOCS_ROOT_EXACT and not is_allowed_root_license:
            return False
    elif lower.startswith("docs/"):
        if not basename.endswith((".md", ".txt")):
            return False
    else:
        return False
    return not (_is_security_rail_path(norm) or _is_high_risk_path(norm) or _needs_native_bridge_tests([norm]))


def _is_direct_pr_docs_only_path(posix_path: str) -> bool:
    """Return True iff path is passive docs for direct-PR fast path."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if _is_pure_docs_only_path(norm):
        return True
    lower = norm.lower()
    return lower.startswith(".github/") and not lower.startswith(".github/workflows/") and lower.endswith(".md")


def _is_packaging_path(posix_path: str) -> bool:
    """Return True if path affects wheel/package build, install, or release workflows."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if norm in _PACKAGING_EXACT_FILES:
        return True
    if norm.startswith(".github/workflows/"):
        return True
    if "/" not in norm and norm.startswith("install."):
        return True
    return norm.startswith("scripts/") and "packaging" in norm.rsplit("/", 1)[-1]


def _compute_packaging_changed(
    changed_files: list[str],
    *,
    full_matrix_required: bool,
) -> bool:
    """Return True when wheel smoke packaging verification is required."""
    if _is_non_pr_ci_event() or full_matrix_required:
        return True
    return any(_is_packaging_path(p) for p in changed_files)


def _is_high_risk_path(posix_path: str, configured_globs: list[str] | None = None) -> bool:
    if posix_path in _HIGH_RISK_EXACT:
        return True
    if any(posix_path.startswith(prefix) for prefix in _HIGH_RISK_PREFIXES):
        return True
    if _is_immutable_rail_path(posix_path):
        return True
    if configured_globs:
        return any(_glob_match_path(posix_path, pat) for pat in configured_globs)
    return False


def _is_version_only_pyproject_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``pyproject.toml`` changed only safe metadata fields under ``[project]``."""
    if not base_ref or not head_ref or tomllib is None:
        return False
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:pyproject.toml"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:pyproject.toml"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_data = tomllib.loads(base_proc.stdout)
        head_data = tomllib.loads(head_proc.stdout)
        if not isinstance(base_data, dict) or not isinstance(head_data, dict):
            return False
        base_stripped = copy.deepcopy(base_data)
        head_stripped = copy.deepcopy(head_data)
        if isinstance(base_stripped.get("project"), dict):
            for key in _PYPROJECT_SAFE_PROJECT_KEYS:
                base_stripped["project"].pop(key, None)
        if isinstance(head_stripped.get("project"), dict):
            for key in _PYPROJECT_SAFE_PROJECT_KEYS:
                head_stripped["project"].pop(key, None)
        return base_stripped == head_stripped
    except Exception:  # noqa: BLE001 - fail closed on git/JSON errors
        return False


def _is_version_only_plugin_json_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``plugin.json`` changed only safe top-level metadata keys."""
    if not base_ref or not head_ref:
        return False
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:plugin.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:plugin.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_data = json.loads(base_proc.stdout)
        head_data = json.loads(head_proc.stdout)
        if not isinstance(base_data, dict) or not isinstance(head_data, dict):
            return False
        base_stripped = copy.deepcopy(base_data)
        head_stripped = copy.deepcopy(head_data)
        for key in _PLUGIN_JSON_SAFE_TOP_KEYS:
            base_stripped.pop(key, None)
            head_stripped.pop(key, None)
        return base_stripped == head_stripped
    except Exception:  # noqa: BLE001 - fail closed on git/JSON errors
        return False


def _fast_path_targets_for_file(
    posix_path: str,
    version_only_set: set[str],
    repo_root: Path | None = None,
) -> tuple[str, ...] | None:
    """Return targeted fast-path tests for a docs/asset/rules/pcp/templates/config/version-only file, or None."""
    keywords: tuple[str, ...] | None = None
    fallback: tuple[str, ...] | None = None
    if posix_path in version_only_set:
        keywords = _FAST_PATH_VERSION_METADATA_KEYWORDS
        fallback = _FAST_PATH_VERSION_METADATA_TESTS
    elif posix_path in _CONFIG_SCHEMA_FILES:
        keywords = _FAST_PATH_CONFIG_SCHEMA_KEYWORDS
        fallback = _FAST_PATH_CONFIG_SCHEMA_TESTS
    elif posix_path in _FAST_PATH_DOCS_FILES or posix_path.startswith(("docs/", "assets/")):
        keywords = _FAST_PATH_DOCS_KEYWORDS
        fallback = _FAST_PATH_DOCS_TESTS
    elif posix_path.startswith("skills/"):
        keywords = _FAST_PATH_SKILLS_KEYWORDS
        fallback = _FAST_PATH_SKILLS_TESTS
    elif posix_path.startswith("rules/"):
        keywords = _FAST_PATH_RULES_KEYWORDS
        fallback = _FAST_PATH_RULES_TESTS
    elif posix_path.startswith("pcp/"):
        keywords = _FAST_PATH_PCP_KEYWORDS
        fallback = _FAST_PATH_PCP_TESTS
    elif posix_path.startswith("templates/"):
        keywords = _FAST_PATH_TEMPLATES_KEYWORDS
        fallback = _FAST_PATH_TEMPLATES_TESTS
    if keywords is None:
        return None
    if repo_root is not None:
        return _discover_tests(repo_root, keywords=keywords)
    return fallback


def _shard_policy(ci_path: str, selected_test_count: int) -> tuple[int, str]:
    """Return ``(shard_count, shard_matrix)`` for a given routing path and test count.

    4-shard full_matrix is strictly reserved for explicit ``[full-ci]``, ``push`` to ``main``,
    ``schedule``, and ``v*`` release tags. PR fast paths parallelize across 2-4 shards
    whenever ``selected_test_count > 8`` so scoped selections finish in ~30-45s.
    """
    if ci_path == "full_matrix":
        return 4, "[1,2,3,4]"
    if selected_test_count > 8:
        shards = min(4, max(1, (selected_test_count + 7) // 8))
        matrix = "[" + ",".join(str(i) for i in range(1, shards + 1)) + "]"
        return shards, matrix
    return 1, "[1]"


def _is_path_in_git_ref(
    repo_root: Path,
    git_ref: str,
    rel_path: str,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True if rel_path exists at git_ref (fails closed to True on error)."""
    try:
        proc = runner(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{git_ref}:{rel_path}"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001 - fail closed to True on git error
        return True


def _is_blast_radius_or_deleted_fallback(fail_closed_reason: str | None) -> bool:
    """Return True for init blast-radius, deleted_module, or config_loader core_entrypoint fail-closed reasons."""
    if not isinstance(fail_closed_reason, str):
        return False
    return fail_closed_reason.startswith((
        "blast_radius_tests:fractalpus/__init__.py:",
        "deleted_module:",
    )) or fail_closed_reason == "core_entrypoint:scripts/config_loader.py"


def _is_additive_only_cli_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff fractalpus/cli.py diff is strictly additive, small, and token-safe."""
    if not base_ref or not head_ref:
        return False
    try:
        proc = runner(
            [
                "git",
                "-C",
                str(repo_root),
                "diff",
                "-U0",
                f"{base_ref}...{head_ref}",
                "--",
                "fractalpus/cli.py",
            ],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - fail closed on git/JSON errors
        return False
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    added_lines = 0
    deleted_lines = 0
    for line in proc.stdout.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added_lines += 1
            content = line[1:]
            if any(token in content for token in _CLI_ADDITIVE_UNSAFE_TOKENS):
                return False
        elif line.startswith("-"):
            deleted_lines += 1
    return deleted_lines == 0 and (0 < added_lines <= _CLI_ADDITIVE_MAX_LINES)


def _needs_native_bridge_tests(normalized: list[str]) -> bool:
    """Return True if any normalized changed path touches native Blood bridge/security surfaces."""
    for path_str in normalized:
        if path_str in _NATIVE_BRIDGE_TRIGGER_EXACT:
            return True
        if any(path_str.startswith(prefix) for prefix in _NATIVE_BRIDGE_TRIGGER_PREFIXES):
            return True
    return False


def _native_bridge_test_targets(repo_root: Path) -> list[str]:
    """Return mandatory native Blood bridge/security test targets (retained even if missing)."""
    return list(_NATIVE_BRIDGE_TEST_TARGETS)


def _missing_native_bridge_test_targets(repo_root: Path) -> list[str]:
    """Return mandatory native Blood bridge/security test targets missing under ``repo_root``."""
    return [rel for rel in _NATIVE_BRIDGE_TEST_TARGETS if not (repo_root / rel).is_file()]
