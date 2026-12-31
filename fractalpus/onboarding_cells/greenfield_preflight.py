"""Zero-TTY Greenfield & Brownfield Onboarding Preflight Cell.

Pure Python 3.10+ stdlib read-only workspace inspector emitting both a
JSON-serializable report dict and a crisp plain-English summary with exact
non-interactive next steps.

Guarantees:
- Zero TTY prompts and zero mutation of host ``~/.config``, ``~/.gemini``, or
  ``~/.fractalpus``.
- Presence-only API key inspection: secret values are never stored, returned,
  or logged.
- Every subprocess call passes ``**windows_silent_subprocess_kwargs()`` and an
  explicit timeout.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.onboarding_cells.adapters import (
    build_repo_file_index,
    detect_polyglot_stacks,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

PREFLIGHT_SCHEMA_VERSION = "1.0"

DEFAULT_API_KEY_PROVIDERS: dict[str, tuple[str, ...]] = {
    "openrouter": ("OPENROUTER_API_KEY",),
    "jev": ("JEV_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openai": ("OPENAI_API_KEY",),
}

_OPS_EXCLUDE_PATTERNS: frozenset[str] = frozenset(
    {".ops", ".ops/", "/.ops", "/.ops/"}
)
_WORKTREE_EXCLUDE_PATTERNS: frozenset[str] = frozenset(
    {
        "worktrees",
        "worktrees/",
        "/worktrees",
        "/worktrees/",
        ".worktrees",
        ".worktrees/",
        "/.worktrees",
        "/.worktrees/",
    }
)
_PLUGIN_MANIFEST_REL_CANDIDATES: tuple[str, ...] = (
    "plugin.json",
    "manifest.json",
    ".claude-plugin/plugin.json",
)


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: float = 15.0,
) -> tuple[int | None, str, str]:
    """Run a read-only git command silently with an explicit timeout."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **windows_silent_subprocess_kwargs(),
        )
    except FileNotFoundError:
        return None, "", "git executable not found"
    except subprocess.TimeoutExpired:
        return None, "", f"git timed out after {timeout:.1f}s"
    except OSError as exc:
        return None, "", str(exc)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _resolve_git_dir(repo_root: Path, reported_git_dir: str) -> Path | None:
    """Resolve ``.git`` directory for both normal repos and linked worktrees."""
    if reported_git_dir:
        candidate = Path(reported_git_dir)
        if not candidate.is_absolute():
            candidate = (repo_root / candidate).resolve()
        if candidate.is_dir():
            return candidate
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            return None
        if content.lower().startswith("gitdir:"):
            target = content.split(":", 1)[1].strip()
            candidate = Path(target)
            if not candidate.is_absolute():
                candidate = (repo_root / candidate).resolve()
            if candidate.is_dir():
                return candidate
    return None


def _is_valid_timeout(timeout: Any) -> bool:
    """Return True iff *timeout* is a finite positive int/float (excluding bool)."""
    return (
        isinstance(timeout, (int, float))
        and not isinstance(timeout, bool)
        and math.isfinite(timeout)
        and timeout > 0
    )


def inspect_git_state(
    repo_root: Path | str,
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Inspect repository git initialization, mode, branch, commits, and dirtiness."""
    if not isinstance(repo_root, (str, Path)):
        return {
            "initialized": False,
            "mode": "non_git",
            "branch": None,
            "commit_count": 0,
            "dirty": False,
            "git_dir": None,
            "error": f"repo_root must be a str or Path, got {type(repo_root).__name__}",
        }
    if not _is_valid_timeout(timeout):
        return {
            "initialized": False,
            "mode": "non_git",
            "branch": None,
            "commit_count": 0,
            "dirty": False,
            "git_dir": None,
            "error": f"timeout must be a finite positive number, got {timeout!r}",
        }
    raw_root = str(repo_root).strip()
    if not raw_root:
        return {
            "initialized": False,
            "mode": "non_git",
            "branch": None,
            "commit_count": 0,
            "dirty": False,
            "git_dir": None,
            "error": "repo_root must be a non-empty directory path",
        }
    root = Path(raw_root).expanduser().resolve()
    if not root.is_dir():
        return {
            "initialized": False,
            "mode": "non_git",
            "branch": None,
            "commit_count": 0,
            "dirty": False,
            "git_dir": None,
            "error": f"repo_root does not exist or is not a directory: {root}",
        }
    rc, out, err = _run_git(root, ["rev-parse", "--is-inside-work-tree"], timeout=timeout)
    if rc != 0 or out.lower() != "true":
        return {
            "initialized": False,
            "mode": "non_git",
            "branch": None,
            "commit_count": 0,
            "dirty": False,
            "git_dir": None,
            "error": err or None,
        }

    _, raw_git_dir, _ = _run_git(root, ["rev-parse", "--git-dir"], timeout=timeout)
    resolved_git_dir = _resolve_git_dir(root, raw_git_dir)

    rc_count, out_count, _ = _run_git(root, ["rev-list", "--count", "HEAD"], timeout=timeout)
    if rc_count == 0 and out_count.isdigit():
        commit_count = int(out_count)
    else:
        commit_count = 0

    mode = "brownfield" if commit_count > 0 else "greenfield"

    rc_branch, out_branch, _ = _run_git(
        root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=timeout
    )
    if rc_branch == 0 and out_branch:
        branch: str | None = out_branch
    else:
        rc_sym, out_sym, _ = _run_git(
            root, ["symbolic-ref", "--short", "HEAD"], timeout=timeout
        )
        branch = out_sym if rc_sym == 0 and out_sym else None

    rc_status, out_status, _ = _run_git(root, ["status", "--porcelain"], timeout=timeout)
    dirty = bool(rc_status == 0 and out_status)

    return {
        "initialized": True,
        "mode": mode,
        "branch": branch,
        "commit_count": commit_count,
        "dirty": dirty,
        "git_dir": str(resolved_git_dir) if resolved_git_dir is not None else None,
        "error": None,
    }


def _normalize_exclude_line(line: str) -> str:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    return stripped


def inspect_git_exclude(git_dir: Path | str | None) -> dict[str, Any]:
    """Inspect ``<git_dir>/info/exclude`` for ``.ops/`` and worktree ignore rules."""
    if not isinstance(git_dir, (str, Path)) or not str(git_dir).strip():
        return {
            "path": None,
            "exists": False,
            "ops_ignored": False,
            "worktrees_ignored": False,
            "ready": False,
            "missing_patterns": [".ops/", "worktrees/"],
        }

    exclude_path = Path(git_dir) / "info" / "exclude"
    if not exclude_path.is_file():
        return {
            "path": str(exclude_path),
            "exists": False,
            "ops_ignored": False,
            "worktrees_ignored": False,
            "ready": False,
            "missing_patterns": [".ops/", "worktrees/"],
        }

    try:
        raw_lines = exclude_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {
            "path": str(exclude_path),
            "exists": False,
            "ops_ignored": False,
            "worktrees_ignored": False,
            "ready": False,
            "missing_patterns": [".ops/", "worktrees/"],
        }

    patterns = {_normalize_exclude_line(line) for line in raw_lines}
    patterns.discard("")

    ops_ignored = bool(patterns & _OPS_EXCLUDE_PATTERNS)
    worktrees_ignored = bool(patterns & _WORKTREE_EXCLUDE_PATTERNS)

    missing_patterns: list[str] = []
    if not ops_ignored:
        missing_patterns.append(".ops/")
    if not worktrees_ignored:
        missing_patterns.append("worktrees/")

    return {
        "path": str(exclude_path),
        "exists": True,
        "ops_ignored": ops_ignored,
        "worktrees_ignored": worktrees_ignored,
        "ready": ops_ignored and worktrees_ignored,
        "missing_patterns": missing_patterns,
    }


def inspect_polyglot_stacks(repo_root: Path | str) -> list[dict[str, Any]]:
    """Detect polyglot repository stacks via ``fractalpus.onboarding_cells.adapters``."""
    if not isinstance(repo_root, (str, Path)):
        return []
    raw_root = str(repo_root).strip()
    if not raw_root:
        return []
    try:
        root = Path(raw_root).expanduser().resolve()
    except (OSError, ValueError):
        return []
    if not root.is_dir():
        return []
    try:
        index = build_repo_file_index(root)
        detections = detect_polyglot_stacks(root, index=index)
    except (OSError, ValueError, TypeError):
        return []
    return [det.to_dict() for det in detections]


def _read_secret_key_names_present(secrets_path: Path) -> set[str]:
    """Return ONLY the names of non-empty keys in *secrets_path* (never values)."""
    present: set[str] = set()
    if not secrets_path.is_file():
        return present
    try:
        raw = secrets_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return present

    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            for key, val in data.items():
                if isinstance(key, str) and val is not None and bool(str(val).strip()):
                    present.add(key.strip())
            return present

    for line in raw.splitlines():
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        if item.startswith("export "):
            item = item[len("export ") :].strip()
        key, _, val = item.partition("=")
        key_clean = key.strip()
        val_clean = val.strip().strip('"').strip("'")
        if key_clean and val_clean:
            present.add(key_clean)
    return present


def inspect_api_keys(
    *,
    env: Mapping[str, str] | None = None,
    secrets_path: str | Path | None = None,
    providers: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Inspect API key presence ONLY (never stores, returns, or logs values)."""
    if env is None:
        effective_env: Mapping[str, str] = os.environ
    elif isinstance(env, Mapping):
        effective_env = env
    else:
        effective_env = {}

    if providers is None:
        effective_providers: Mapping[str, Sequence[str]] = DEFAULT_API_KEY_PROVIDERS
    elif isinstance(providers, Mapping):
        effective_providers = providers
    else:
        effective_providers = {}

    sec_path = Path(secrets_path).expanduser() if isinstance(secrets_path, (str, Path)) else None
    secrets_file_exists = bool(sec_path is not None and sec_path.is_file())
    secrets_keys = (
        _read_secret_key_names_present(sec_path) if secrets_file_exists and sec_path is not None else set()
    )

    provider_reports: dict[str, dict[str, Any]] = {}
    present_count = 0

    for provider_id, var_names in effective_providers.items():
        if not isinstance(provider_id, str) or not provider_id.strip():
            continue
        if isinstance(var_names, (str, bytes)) or not isinstance(var_names, Sequence):
            clean_vars: list[str] = []
        else:
            clean_vars = [v for v in var_names if isinstance(v, str) and v.strip()]
        matched_var: str | None = None
        source = "none"
        for var in clean_vars:
            raw_val = effective_env.get(var)
            if raw_val is not None and str(raw_val).strip():
                matched_var = var
                source = "env"
                break
        if matched_var is None:
            for var in clean_vars:
                if var in secrets_keys:
                    matched_var = var
                    source = "secrets_file"
                    break
        is_present = matched_var is not None
        if is_present:
            present_count += 1
        provider_reports[provider_id] = {
            "present": is_present,
            "env_vars_checked": clean_vars,
            "matched_var": matched_var,
            "source": source,
        }

    return {
        "providers": provider_reports,
        "present_count": present_count,
        "total_count": len(provider_reports),
        "any_present": present_count > 0,
        "secrets_file_exists": secrets_file_exists,
    }


def _manifest_mentions_fractalpus(manifest_path: Path) -> bool:
    if any(part.lower() == "fractalpus" for part in manifest_path.parts):
        return True
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig", errors="replace"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    for key in ("name", "id"):
        val = data.get(key)
        if isinstance(val, str) and "fractalpus" in val.lower():
            return True
    return False


def inspect_plugin_manifests(
    *,
    plugins_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read-only inspection of plugin manifests inside an injectable *plugins_dir*."""
    if plugins_dir is None:
        return {
            "checked": False,
            "plugins_dir": None,
            "exists": False,
            "manifests": [],
            "fractalpus_plugin_found": False,
            "count": 0,
        }

    root = Path(plugins_dir).expanduser().resolve()
    if not root.is_dir():
        return {
            "checked": True,
            "plugins_dir": str(root),
            "exists": False,
            "manifests": [],
            "fractalpus_plugin_found": False,
            "count": 0,
        }

    found_paths: list[Path] = []
    search_roots: list[Path] = [root]
    try:
        for child in sorted(root.iterdir()):
            if child.is_dir():
                search_roots.append(child)
    except OSError:
        pass

    seen: set[Path] = set()
    for sroot in search_roots:
        for rel in _PLUGIN_MANIFEST_REL_CANDIDATES:
            candidate = sroot / rel
            if candidate.is_file():
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found_paths.append(candidate)

    manifest_rels = sorted(
        path.relative_to(root).as_posix() for path in found_paths
    )
    fractalpus_found = any(_manifest_mentions_fractalpus(path) for path in found_paths)

    return {
        "checked": True,
        "plugins_dir": str(root),
        "exists": True,
        "manifests": manifest_rels,
        "fractalpus_plugin_found": fractalpus_found,
        "count": len(manifest_rels),
    }


def _build_checks_and_next_steps(
    *,
    mode: str,
    git_info: Mapping[str, Any],
    git_exclude: Mapping[str, Any],
    stacks: Sequence[Mapping[str, Any]],
    api_keys: Mapping[str, Any],
    plugin_manifests: Mapping[str, Any],
) -> tuple[list[dict[str, str]], str, list[str]]:
    checks: list[dict[str, str]] = []
    next_steps: list[str] = []

    if mode == "non_git":
        checks.append(
            {
                "id": "git_repository",
                "status": "fail",
                "detail": str(git_info.get("error") or "Directory is not a git repository."),
            }
        )
        next_steps.append("git init")
        next_steps.append("fractalpus init --non-interactive")
    elif mode == "greenfield":
        branch = git_info.get("branch") or "unborn"
        checks.append(
            {
                "id": "git_repository",
                "status": "pass",
                "detail": f"Git initialized (greenfield, 0 commits, branch={branch}).",
            }
        )
    else:
        branch = git_info.get("branch") or "HEAD"
        commits = int(git_info.get("commit_count", 0))
        dirty_label = "dirty" if git_info.get("dirty") else "clean"
        checks.append(
            {
                "id": "git_repository",
                "status": "pass",
                "detail": f"Git initialized (brownfield, {commits} commits, branch={branch}, {dirty_label}).",
            }
        )

    if mode != "non_git":
        if git_exclude.get("ready"):
            checks.append(
                {
                    "id": "git_exclude",
                    "status": "pass",
                    "detail": ".git/info/exclude ignores .ops/ and worktrees/.",
                }
            )
        else:
            missing = ", ".join(git_exclude.get("missing_patterns") or [".ops/", "worktrees/"])
            checks.append(
                {
                    "id": "git_exclude",
                    "status": "warn",
                    "detail": f".git/info/exclude is missing: {missing}.",
                }
            )
            next_steps.append("fractalpus init --non-interactive")

    if stacks:
        stack_ids = ", ".join(str(s.get("stack_id", "")) for s in stacks if s.get("stack_id"))
        checks.append(
            {
                "id": "polyglot_stacks",
                "status": "pass",
                "detail": f"Detected stack(s): {stack_ids}.",
            }
        )
    else:
        checks.append(
            {
                "id": "polyglot_stacks",
                "status": "warn",
                "detail": "No polyglot stack manifests detected yet.",
            }
        )

    present_count = int(api_keys.get("present_count", 0))
    total_count = int(api_keys.get("total_count", 0))
    if api_keys.get("any_present"):
        checks.append(
            {
                "id": "api_keys",
                "status": "pass",
                "detail": f"{present_count}/{total_count} provider API key(s) present (presence-only).",
            }
        )
    else:
        checks.append(
            {
                "id": "api_keys",
                "status": "warn",
                "detail": f"0/{total_count} provider API keys present.",
            }
        )
        next_steps.append("fractalpus setup-keys")

    if plugin_manifests.get("checked"):
        if int(plugin_manifests.get("count", 0)) > 0:
            fp_note = " (includes fractalpus)" if plugin_manifests.get("fractalpus_plugin_found") else ""
            checks.append(
                {
                    "id": "plugin_manifests",
                    "status": "pass",
                    "detail": f"Found {plugin_manifests['count']} plugin manifest(s){fp_note}.",
                }
            )
        else:
            checks.append(
                {
                    "id": "plugin_manifests",
                    "status": "warn",
                    "detail": "No plugin manifests found in checked plugins directory.",
                }
            )
            next_steps.append("fractalpus doctor --json")

    if mode == "non_git":
        readiness_status = "blocked"
    elif (
        not git_exclude.get("ready")
        or not api_keys.get("any_present")
        or (plugin_manifests.get("checked") and int(plugin_manifests.get("count", 0)) == 0)
    ):
        readiness_status = "needs_setup"
    else:
        readiness_status = "ready"

    # Deduplicate while preserving order.
    deduped_steps = list(dict.fromkeys(next_steps))
    if readiness_status == "ready" and not deduped_steps:
        deduped_steps.append("fractalpus status")

    return checks, readiness_status, deduped_steps


def run_greenfield_preflight(
    repo_root: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    plugins_dir: str | Path | None = None,
    secrets_path: str | Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Run zero-TTY greenfield & brownfield onboarding preflight checks.

    Returns a JSON-serializable report dict. Never mutates the workspace or
    host configuration directories, and never exposes API key values.
    """
    if not isinstance(repo_root, (str, Path)):
        raise TypeError(f"repo_root must be a str or Path, got {type(repo_root).__name__}")
    raw_root = str(repo_root).strip()
    if not raw_root:
        raise ValueError("repo_root must be a non-empty directory path")
    if not _is_valid_timeout(timeout):
        raise ValueError(f"timeout must be a finite positive number, got {timeout!r}")
    root = Path(raw_root).expanduser().resolve()
    git_info = inspect_git_state(root, timeout=timeout)
    mode = str(git_info["mode"])
    git_exclude = inspect_git_exclude(git_info.get("git_dir"))
    stacks = inspect_polyglot_stacks(root)
    api_keys = inspect_api_keys(env=env, secrets_path=secrets_path)
    plugin_manifests = inspect_plugin_manifests(plugins_dir=plugins_dir)

    checks, readiness_status, next_steps = _build_checks_and_next_steps(
        mode=mode,
        git_info=git_info,
        git_exclude=git_exclude,
        stacks=stacks,
        api_keys=api_keys,
        plugin_manifests=plugin_manifests,
    )

    return {
        "schema_version": PREFLIGHT_SCHEMA_VERSION,
        "repo_root": str(root),
        "mode": mode,
        "git": git_info,
        "git_exclude": git_exclude,
        "stacks": stacks,
        "api_keys": api_keys,
        "plugin_manifests": plugin_manifests,
        "checks": checks,
        "readiness_status": readiness_status,
        "next_steps": next_steps,
    }


def render_greenfield_preflight_summary(report: Mapping[str, Any]) -> str:
    """Render a concise plain-English summary of a preflight report."""
    if not isinstance(report, Mapping):
        report = {}
    repo_root = str(report.get("repo_root", ""))
    mode = str(report.get("mode", "unknown"))
    readiness = str(report.get("readiness_status", "unknown"))
    git_info = report.get("git") if isinstance(report.get("git"), Mapping) else {}
    git_exclude = (
        report.get("git_exclude") if isinstance(report.get("git_exclude"), Mapping) else {}
    )
    raw_stacks = report.get("stacks")
    stacks = (
        raw_stacks
        if isinstance(raw_stacks, Sequence) and not isinstance(raw_stacks, (str, bytes))
        else ()
    )
    api_keys = report.get("api_keys") if isinstance(report.get("api_keys"), Mapping) else {}
    plugin_manifests = (
        report.get("plugin_manifests")
        if isinstance(report.get("plugin_manifests"), Mapping)
        else {}
    )
    raw_next_steps = report.get("next_steps")
    next_steps = (
        raw_next_steps
        if isinstance(raw_next_steps, Sequence) and not isinstance(raw_next_steps, (str, bytes))
        else ()
    )

    stack_names = [
        str(item.get("stack_id", ""))
        for item in stacks
        if isinstance(item, Mapping) and item.get("stack_id")
    ]
    stacks_text = ", ".join(stack_names) if stack_names else "none detected"

    branch = git_info.get("branch") or "none"
    raw_commits = git_info.get("commit_count", 0)
    commits = raw_commits if isinstance(raw_commits, int) and not isinstance(raw_commits, bool) else 0
    dirty_text = "dirty" if git_info.get("dirty") else "clean"
    git_text = (
        f"initialized (branch={branch}, commits={commits}, {dirty_text})"
        if git_info.get("initialized")
        else "not initialized"
    )

    if git_exclude.get("ready"):
        exclude_text = "ready (.ops/ and worktrees/ ignored)"
    else:
        raw_missing = git_exclude.get("missing_patterns")
        if isinstance(raw_missing, Sequence) and not isinstance(raw_missing, (str, bytes)):
            missing_list = [str(p) for p in raw_missing if isinstance(p, str) and p.strip()]
        else:
            missing_list = []
        missing = ", ".join(missing_list or [".ops/", "worktrees/"])
        exclude_text = f"incomplete (missing: {missing})"

    providers = (
        api_keys.get("providers") if isinstance(api_keys.get("providers"), Mapping) else {}
    )
    key_parts: list[str] = []
    for name, info in providers.items():
        if isinstance(info, Mapping):
            status = "present" if info.get("present") else "missing"
            key_parts.append(f"{name}={status}")
    keys_text = ", ".join(key_parts) if key_parts else "none checked"

    if plugin_manifests.get("checked"):
        raw_count = plugin_manifests.get("count", 0)
        count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 0
        plugins_text = f"{count} manifest(s)"
        if plugin_manifests.get("fractalpus_plugin_found"):
            plugins_text += " (fractalpus found)"
    else:
        plugins_text = "not checked"

    lines = [
        f"Onboarding Preflight: {readiness.upper()} (mode: {mode})",
        f"  Repo     : {repo_root}",
        f"  Git      : {git_text}",
        f"  Exclude  : {exclude_text}",
        f"  Stacks   : {stacks_text}",
        f"  API Keys : {keys_text}",
        f"  Plugins  : {plugins_text}",
    ]
    if next_steps:
        lines.append("  Next Steps:")
        for step in next_steps:
            lines.append(f"    - {step}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_API_KEY_PROVIDERS",
    "PREFLIGHT_SCHEMA_VERSION",
    "inspect_api_keys",
    "inspect_git_exclude",
    "inspect_git_state",
    "inspect_plugin_manifests",
    "inspect_polyglot_stacks",
    "render_greenfield_preflight_summary",
    "run_greenfield_preflight",
]
