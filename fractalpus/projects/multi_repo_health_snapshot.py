"""Read-only Multi-Repo Workspace Health Snapshot."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.projects.discovery import discover_projects, normalize_workspace_path
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.fleet_upgrade_convergence import normalize_version

MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION = "multi_repo_health_snapshot.v1"

_VERSION_KEYS = (
    "plugin_version",
    "fractalpus_version",
    "wheel_version",
    "installed_version",
    "version",
)
_WORKSPACE_DICT_KEYS = ("path", "root", "workspace_root")
_FRACTALPUS_PIN_RE = re.compile(r"\bfractalpus\s*==\s*([A-Za-z0-9_.+-]+)", re.IGNORECASE)
_GIT_TIMEOUT_SECONDS = 15


def is_forbidden_path(path: str | Path) -> bool:
    """Return True if any path segment or filename matches a forbidden secret pattern."""
    raw = str(path or "").strip()
    if not raw:
        return False
    normalized = raw.replace("\\", "/")
    for segment in normalized.split("/"):
        low = segment.strip().lower()
        if not low:
            continue
        if (
            low == ".env"
            or low == "id_rsa"
            or low.startswith((".env.", "id_rsa."))
            or low.endswith((".pem", ".key"))
            or "keystore" in low
            or "credentials" in low
            or "secret" in low
        ):
            return True
    return False


def _read_json_safe(path: Path) -> Any:
    if is_forbidden_path(path) or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _extract_workspace_entries(data: Any) -> list[str]:
    items: list[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, Mapping):
        for key in ("registered_workspaces", "workspaces"):
            val = data.get(key)
            if isinstance(val, list):
                items.extend(val)

    result: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            result.append(item.strip())
        elif isinstance(item, Mapping):
            for key in _WORKSPACE_DICT_KEYS:
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    result.append(val.strip())
                    break
    return result


def _deduplicate_paths(raw_paths: Sequence[str | Path]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in raw_paths:
        text = str(raw or "").strip()
        if not text:
            continue
        if is_forbidden_path(text):
            resolved_str = text
            norm_key = normalize_workspace_path(text)
        else:
            try:
                resolved_str = str(Path(text).expanduser().resolve())
            except OSError:
                resolved_str = text
            norm_key = normalize_workspace_path(resolved_str)
        if not norm_key or norm_key in seen:
            continue
        seen.add(norm_key)
        ordered.append(resolved_str)
    return ordered


def resolve_registered_workspaces(
    workspace_paths: Sequence[str | Path] | None = None,
    *,
    include_discovered: bool = False,
    call_cs: Callable[[str, dict[str, Any]], Any] | None = None,
    config_path: str | Path | None = None,
    global_workspaces_path: str | Path | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve and deduplicate workspace paths without mutating any state."""
    discovery_warnings: list[str] = []
    raw_paths: list[str | Path] = []

    if workspace_paths:
        raw_paths.extend(workspace_paths)
        return _deduplicate_paths(raw_paths), discovery_warnings

    local_cfg = (
        Path(config_path)
        if config_path is not None
        else Path.cwd() / ".ops" / "fractalpus.json"
    )
    local_data = _read_json_safe(local_cfg)
    raw_paths.extend(_extract_workspace_entries(local_data))

    global_cfg = (
        Path(global_workspaces_path)
        if global_workspaces_path is not None
        else Path.home() / ".config" / "fractalpus" / "workspaces.json"
    )
    global_data = _read_json_safe(global_cfg)
    raw_paths.extend(_extract_workspace_entries(global_data))

    if include_discovered:
        try:
            discovered = discover_projects(call_cs=call_cs)
            projects = discovered.get("projects") if isinstance(discovered, Mapping) else None
            if isinstance(projects, list):
                for proj in projects:
                    if not isinstance(proj, Mapping):
                        continue
                    workspaces = proj.get("workspaces")
                    if isinstance(workspaces, list):
                        for ws in workspaces:
                            if isinstance(ws, str) and ws.strip():
                                raw_paths.append(ws.strip())
        except Exception as exc:  # noqa: BLE001 — fail-safe discovery must not abort snapshot
            discovery_warnings.append(f"discover_projects failed: {exc}")

    return _deduplicate_paths(raw_paths), discovery_warnings


def _parse_pyproject_data(pyproject_path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        raw_text = pyproject_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ""
    try:
        import tomllib  # type: ignore[import-not-found]

        parsed = tomllib.loads(raw_text)
        if isinstance(parsed, dict):
            return parsed, raw_text
    except (ImportError, ValueError, TypeError):
        return None, raw_text
    return None, raw_text


def _read_pyproject_version(
    pyproject_path: Path,
    *,
    require_fractalpus_name_or_pin: bool = False,
) -> str | None:
    if is_forbidden_path(pyproject_path) or not pyproject_path.is_file():
        return None
    data, raw_text = _parse_pyproject_data(pyproject_path)
    if not raw_text:
        return None

    if data is not None:
        project = data.get("project")
        if isinstance(project, Mapping):
            name = str(project.get("name") or "").strip().lower()
            ver = project.get("version")
            ver_str = ver.strip() if isinstance(ver, str) and ver.strip() else None
            if not require_fractalpus_name_or_pin:
                return ver_str
            if name == "fractalpus":
                return ver_str
            deps: list[Any] = []
            raw_deps = project.get("dependencies")
            if isinstance(raw_deps, list):
                deps.extend(raw_deps)
            opt_deps = project.get("optional-dependencies")
            if isinstance(opt_deps, Mapping):
                for group_deps in opt_deps.values():
                    if isinstance(group_deps, list):
                        deps.extend(group_deps)
            for dep in deps:
                if isinstance(dep, str):
                    match = _FRACTALPUS_PIN_RE.search(dep)
                    if match:
                        return match.group(1).strip()
        return None

    in_project = False
    proj_name = ""
    proj_version: str | None = None
    for line in raw_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project:
            m_name = re.match(r'^name\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
            if m_name:
                proj_name = m_name.group(1).strip().lower()
            m_ver = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
            if m_ver:
                proj_version = m_ver.group(1).strip()

    if not require_fractalpus_name_or_pin:
        return proj_version
    if proj_name == "fractalpus" and proj_version:
        return proj_version
    pin_match = _FRACTALPUS_PIN_RE.search(raw_text)
    if pin_match:
        return pin_match.group(1).strip()
    return None


def _resolve_expected_version(explicit_version: str | None) -> str | None:
    if explicit_version is not None and str(explicit_version).strip():
        return str(explicit_version).strip()
    pkg_version: str | None = None
    try:
        from fractalpus import __version__

        if isinstance(__version__, str) and __version__.strip():
            pkg_version = __version__.strip()
            if pkg_version != "0.0.0":
                return pkg_version
    except (ImportError, AttributeError):
        pkg_version = None
    repo_pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    pyproj_ver = _read_pyproject_version(repo_pyproject, require_fractalpus_name_or_pin=False)
    if pyproj_ver:
        return pyproj_ver
    return pkg_version


def _detect_workspace_version(workspace_dir: Path) -> str | None:
    ops_cfg = workspace_dir / ".ops" / "fractalpus.json"
    cfg_data = _read_json_safe(ops_cfg)
    if isinstance(cfg_data, Mapping):
        for key in _VERSION_KEYS:
            val = cfg_data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return _read_pyproject_version(
        workspace_dir / "pyproject.toml",
        require_fractalpus_name_or_pin=True,
    )


def _run_git(repo_dir: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo_dir), "--no-optional-locks", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=_GIT_TIMEOUT_SECONDS,
        **windows_silent_subprocess_kwargs(),
    )


def _resolve_git_dir(workspace_dir: Path) -> Path | None:
    dot_git = workspace_dir / ".git"
    if is_forbidden_path(dot_git):
        return None
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if content.lower().startswith("gitdir:"):
            target = content.split(":", 1)[1].strip()
            if not target:
                return None
            target_path = Path(target)
            if not target_path.is_absolute():
                target_path = workspace_dir / target_path
            if not is_forbidden_path(target_path):
                return target_path
    return None


def _find_stale_locks(
    workspace_dir: Path,
    *,
    stale_lock_age_seconds: float,
    now: float,
) -> list[dict[str, Any]]:
    candidates: list[Path] = []
    git_dir = _resolve_git_dir(workspace_dir)
    if git_dir is not None:
        candidates.append(git_dir / "index.lock")
        candidates.append(git_dir / "HEAD.lock")

    for lock_dir in (
        workspace_dir / ".ops",
        workspace_dir / ".ops" / "bus",
        workspace_dir / ".ops" / "autopilot",
    ):
        if is_forbidden_path(lock_dir) or not lock_dir.is_dir():
            continue
        try:
            candidates.extend(sorted(lock_dir.glob("*.lock")))
        except OSError:
            continue

    stale: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        if is_forbidden_path(candidate):
            continue
        key = normalize_workspace_path(candidate)
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            st = os.stat(candidate)
        except OSError:
            continue
        age = max(0.0, now - st.st_mtime)
        if age >= stale_lock_age_seconds:
            stale.append({"path": str(candidate), "age_seconds": round(age, 2)})
    return stale


def _parse_worktree_porcelain(output: str) -> tuple[int, int]:
    total = 0
    orphaned = 0
    current_path: str | None = None
    current_prunable = False

    def _flush() -> None:
        nonlocal total, orphaned, current_path, current_prunable
        if current_path is not None:
            total += 1
            if current_prunable or not Path(current_path).exists():
                orphaned += 1
        current_path = None
        current_prunable = False

    for line in output.splitlines():
        if not line.strip():
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            current_path = line[len("worktree ") :].strip()
        elif line.startswith("prunable"):
            current_prunable = True
    _flush()
    return total, orphaned


def _add_issue(
    issues: list[dict[str, str]],
    recommendations: list[str],
    *,
    code: str,
    severity: str,
    message: str,
    recommendation: str,
) -> None:
    issues.append(
        {
            "code": code,
            "severity": severity,
            "message": message,
            "recommendation": recommendation,
        }
    )
    if recommendation and recommendation not in recommendations:
        recommendations.append(recommendation)


def _base_workspace_entry(
    raw_path: str | Path,
    *,
    expected_version: str | None,
) -> dict[str, Any]:
    path_str = str(raw_path)
    return {
        "path": path_str,
        "normalized_path": normalize_workspace_path(path_str),
        "status": "healthy",
        "branch": None,
        "head_sha": None,
        "ahead_of_origin_main": 0,
        "behind_origin_main": 0,
        "dirty_count": 0,
        "worktrees_total": 0,
        "orphaned_worktrees_count": 0,
        "expected_version": expected_version,
        "observed_version": None,
        "version_skew": False,
        "stale_locks": [],
        "issues": [],
        "recommendations": [],
    }


def inspect_workspace_health(
    workspace_path: str | Path,
    *,
    expected_version: str | None = None,
    stale_lock_age_seconds: float = 900.0,
) -> dict[str, Any]:
    """Inspect a single workspace strictly read-only."""
    entry = _base_workspace_entry(workspace_path, expected_version=expected_version)
    issues: list[dict[str, str]] = entry["issues"]
    recommendations: list[str] = entry["recommendations"]

    if is_forbidden_path(workspace_path):
        entry["status"] = "unhealthy"
        _add_issue(
            issues,
            recommendations,
            code="forbidden_path",
            severity="error",
            message="Workspace path matches a forbidden secret pattern; all reads skipped.",
            recommendation="Remove this path from workspace registration and keep secrets outside git.",
        )
        return entry

    workspace_dir = Path(workspace_path)
    if not workspace_dir.exists() or not workspace_dir.is_dir():
        entry["status"] = "missing"
        _add_issue(
            issues,
            recommendations,
            code="workspace_missing",
            severity="error",
            message="Workspace directory does not exist.",
            recommendation="Verify the repository path or remove the stale registration.",
        )
        return entry

    has_unhealthy = False
    has_degraded = False

    now = time.time()
    stale_locks = _find_stale_locks(
        workspace_dir,
        stale_lock_age_seconds=stale_lock_age_seconds,
        now=now,
    )
    entry["stale_locks"] = stale_locks
    if stale_locks:
        has_unhealthy = True
        _add_issue(
            issues,
            recommendations,
            code="stale_lock",
            severity="error",
            message=f"Detected {len(stale_locks)} stale lockfile(s) older than {int(stale_lock_age_seconds)}s.",
            recommendation="Confirm no process holds the lock, then manually inspect and clear stale lockfiles.",
        )

    observed_version = _detect_workspace_version(workspace_dir)
    entry["observed_version"] = observed_version
    if (
        expected_version
        and observed_version
        and normalize_version(expected_version) != normalize_version(observed_version)
    ):
        entry["version_skew"] = True
        has_degraded = True
        _add_issue(
            issues,
            recommendations,
            code="version_skew",
            severity="warning",
            message=f"Version skew: observed {observed_version}, expected {expected_version}.",
            recommendation="Align the workspace fractalpus plugin/wheel version with the expected release.",
        )

    try:
        inside = _run_git(workspace_dir, ("rev-parse", "--is-inside-work-tree"))
    except (OSError, subprocess.SubprocessError) as exc:
        entry["status"] = "unhealthy"
        _add_issue(
            issues,
            recommendations,
            code="git_error",
            severity="error",
            message=f"Git inspection failed: {exc}",
            recommendation="Verify git is installed and accessible for this workspace.",
        )
        return entry

    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        entry["status"] = "unhealthy"
        _add_issue(
            issues,
            recommendations,
            code="not_git_repo",
            severity="error",
            message="Directory is not a valid git working tree.",
            recommendation="Initialize git or update the registered workspace path.",
        )
        return entry

    try:
        branch_proc = _run_git(workspace_dir, ("rev-parse", "--abbrev-ref", "HEAD"))
        if branch_proc.returncode == 0:
            branch = branch_proc.stdout.strip() or None
            entry["branch"] = branch
            if branch == "HEAD":
                has_degraded = True
                _add_issue(
                    issues,
                    recommendations,
                    code="detached_head",
                    severity="warning",
                    message="HEAD is detached.",
                    recommendation="Checkout a named branch when ready to resume commits.",
                )

        sha_proc = _run_git(workspace_dir, ("rev-parse", "--short", "HEAD"))
        if sha_proc.returncode == 0:
            entry["head_sha"] = sha_proc.stdout.strip() or None

        origin_check = _run_git(workspace_dir, ("rev-parse", "--verify", "--quiet", "origin/main"))
        if origin_check.returncode == 0:
            rev_list = _run_git(workspace_dir, ("rev-list", "--left-right", "--count", "HEAD...origin/main"))
            if rev_list.returncode == 0:
                parts = rev_list.stdout.strip().split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    entry["ahead_of_origin_main"] = int(parts[0])
                    entry["behind_origin_main"] = int(parts[1])
                    if entry["behind_origin_main"] > 0:
                        has_degraded = True
                        _add_issue(
                            issues,
                            recommendations,
                            code="behind_origin_main",
                            severity="warning",
                            message=f"Branch is {entry['behind_origin_main']} commit(s) behind origin/main.",
                            recommendation="Run git fetch and rebase/fast-forward onto origin/main.",
                        )

        status_proc = _run_git(workspace_dir, ("status", "--porcelain"))
        if status_proc.returncode == 0:
            dirty_count = sum(1 for line in status_proc.stdout.splitlines() if line.strip())
            entry["dirty_count"] = dirty_count
            if dirty_count > 0:
                has_degraded = True
                _add_issue(
                    issues,
                    recommendations,
                    code="dirty_worktree",
                    severity="warning",
                    message=f"Working tree has {dirty_count} modified or untracked path(s).",
                    recommendation="Review local changes and commit or stash before switching branches.",
                )

        wt_proc = _run_git(workspace_dir, ("worktree", "list", "--porcelain"))
        if wt_proc.returncode == 0:
            wt_total, wt_orphaned = _parse_worktree_porcelain(wt_proc.stdout)
            entry["worktrees_total"] = wt_total
            entry["orphaned_worktrees_count"] = wt_orphaned
            if wt_orphaned > 0:
                has_degraded = True
                _add_issue(
                    issues,
                    recommendations,
                    code="orphaned_worktrees",
                    severity="warning",
                    message=f"Detected {wt_orphaned} orphaned/prunable git worktree(s).",
                    recommendation="Inspect `git worktree list` and run `git worktree prune --dry-run`.",
                )
    except (OSError, subprocess.SubprocessError) as exc:
        has_unhealthy = True
        _add_issue(
            issues,
            recommendations,
            code="git_error",
            severity="error",
            message=f"Git inspection failed: {exc}",
            recommendation="Verify git health and filesystem permissions for this workspace.",
        )

    if has_unhealthy:
        entry["status"] = "unhealthy"
    elif has_degraded:
        entry["status"] = "degraded"
    else:
        entry["status"] = "healthy"
    return entry


def collect_multi_repo_health_snapshot(
    workspace_paths: Sequence[str | Path] | None = None,
    *,
    expected_version: str | None = None,
    stale_lock_age_seconds: float = 900.0,
    include_discovered: bool = False,
    call_cs: Callable[[str, dict[str, Any]], Any] | None = None,
    config_path: str | Path | None = None,
    global_workspaces_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect a read-only multi-repo workspace health snapshot."""
    resolved_expected = _resolve_expected_version(expected_version)
    resolved_paths, discovery_warnings = resolve_registered_workspaces(
        workspace_paths,
        include_discovered=include_discovered,
        call_cs=call_cs,
        config_path=config_path,
        global_workspaces_path=global_workspaces_path,
    )

    workspaces = [
        inspect_workspace_health(
            ws_path,
            expected_version=resolved_expected,
            stale_lock_age_seconds=stale_lock_age_seconds,
        )
        for ws_path in resolved_paths
    ]

    counts = {"healthy": 0, "degraded": 0, "unhealthy": 0, "missing": 0}
    total_issues = 0
    version_skew_count = 0
    for ws in workspaces:
        status = str(ws.get("status") or "unhealthy")
        if status in counts:
            counts[status] += 1
        else:
            counts["unhealthy"] += 1
        total_issues += len(ws.get("issues") or [])
        if ws.get("version_skew"):
            version_skew_count += 1

    if counts["unhealthy"] > 0 or counts["missing"] > 0:
        overall_status = "unhealthy"
    elif counts["degraded"] > 0:
        overall_status = "degraded"
    else:
        overall_status = "healthy"

    return {
        "ok": True,
        "schema_version": MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "expected_version": resolved_expected,
        "stale_lock_age_seconds": float(stale_lock_age_seconds),
        "summary": {
            "total_workspaces": len(workspaces),
            "healthy": counts["healthy"],
            "degraded": counts["degraded"],
            "unhealthy": counts["unhealthy"],
            "missing": counts["missing"],
            "version_skew_count": version_skew_count,
            "overall_status": overall_status,
            "total_issues": total_issues,
        },
        "workspaces": workspaces,
        "discovery_warnings": discovery_warnings,
    }


def format_multi_repo_health_snapshot(snapshot: Mapping[str, Any]) -> str:
    """Format a multi-repo health snapshot as concise human-readable text."""
    summary = snapshot.get("summary") if isinstance(snapshot.get("summary"), Mapping) else {}
    overall = str(summary.get("overall_status") or "unknown").upper()
    total = int(summary.get("total_workspaces") or 0)
    healthy = int(summary.get("healthy") or 0)
    degraded = int(summary.get("degraded") or 0)
    unhealthy = int(summary.get("unhealthy") or 0)
    missing = int(summary.get("missing") or 0)
    total_issues = int(summary.get("total_issues") or 0)
    expected_ver = snapshot.get("expected_version") or "unknown"

    lines = [
        (
            f"Multi-Repo Health: {overall} | {total} workspace(s) "
            f"(healthy={healthy}, degraded={degraded}, unhealthy={unhealthy}, missing={missing}) | "
            f"issues={total_issues} | expected_version={expected_ver}"
        )
    ]

    workspaces = snapshot.get("workspaces") or []
    for ws in workspaces:
        if not isinstance(ws, Mapping):
            continue
        status = str(ws.get("status") or "unknown").upper()
        path = str(ws.get("path") or "")
        branch = ws.get("branch") or "-"
        sha = ws.get("head_sha") or "-"
        ahead = int(ws.get("ahead_of_origin_main") or 0)
        behind = int(ws.get("behind_origin_main") or 0)
        dirty = int(ws.get("dirty_count") or 0)
        wt_total = int(ws.get("worktrees_total") or 0)
        wt_orphaned = int(ws.get("orphaned_worktrees_count") or 0)
        stale_locks = ws.get("stale_locks") or []
        skew_tag = ""
        if ws.get("version_skew"):
            skew_tag = f" | skew={ws.get('observed_version')}!={ws.get('expected_version')}"
        lock_tag = f" | stale_locks={len(stale_locks)}" if stale_locks else ""
        lines.append(
            f"  [{status}] {path} ({branch}@{sha}) "
            f"+{ahead}/-{behind} dirty={dirty} worktrees={wt_total}(orphaned={wt_orphaned})"
            f"{skew_tag}{lock_tag}"
        )
        for rec in ws.get("recommendations") or []:
            lines.append(f"      -> {rec}")

    warnings = snapshot.get("discovery_warnings") or []
    if warnings:
        lines.append("Discovery warnings:")
        for warning in warnings:
            lines.append(f"  ! {warning}")

    return "\n".join(lines)


__all__ = [
    "MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION",
    "collect_multi_repo_health_snapshot",
    "format_multi_repo_health_snapshot",
    "inspect_workspace_health",
    "is_forbidden_path",
    "resolve_registered_workspaces",
]
