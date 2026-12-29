"""SmartScripts Pack (5): Swarm Ops & Release Engineering (``swarm/*``).

Pure Python 3.10+ stdlib implementation ($0 deterministic S0 execution) for:
  1. ``swarm-wave-readiness``
  2. ``swarm-pr-triage-board``
  3. ``swarm-release-preflight``
  4. ``swarm-cost-and-gear-report``
  5. ``swarm-repo-onboard-audit``
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CATEGORY = "swarm"
COST_TIER = "s0_deterministic"

_CHANGELOG_VERSION_RE = re.compile(
    r"^##\s+\[?(?P<version>\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\]?",
    re.MULTILINE,
)
_PYPROJECT_PROJECT_SECTION_RE = re.compile(
    r"(?ms)^\[project\]\s*(?P<body>.*?)(?=^\[|\Z)"
)
_PYPROJECT_VERSION_RE = re.compile(
    r'(?m)^\s*version\s*=\s*["\'](?P<version>[^"\']+)["\']'
)


def _run_cmd(
    args: list[str],
    *,
    cwd: Path,
    timeout: int = 30,
) -> tuple[int, str, str]:
    """Run a subprocess silently (Windows-safe) and return (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"Command timed out after {timeout}s: {exc}"
    except OSError as exc:
        return 1, "", str(exc)


def _make_result(
    *,
    ok: bool,
    pack_id: str,
    repo_root: Path,
    summary: str,
    findings: list[dict[str, Any]],
    metrics: dict[str, Any],
    markdown: str,
    start_time: float,
) -> dict[str, Any]:
    elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
    return {
        "ok": ok,
        "pack_id": pack_id,
        "category": CATEGORY,
        "cost_tier": COST_TIER,
        "repo_root": str(repo_root),
        "summary": summary,
        "findings": findings,
        "metrics": metrics,
        "markdown": markdown,
        "elapsed_ms": elapsed_ms,
    }


def _normalize_glob(pattern: str) -> str:
    norm = pattern.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _globs_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two file paths or glob patterns can match a common file."""
    a = _normalize_glob(pattern_a)
    b = _normalize_glob(pattern_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True

    def _dir_prefix(p: str) -> str | None:
        if p.endswith("/**"):
            return p[:-3].rstrip("/")
        if p.endswith("/*"):
            return p[:-2].rstrip("/")
        if p.endswith("/"):
            return p.rstrip("/")
        return None

    for p_dir, p_other in ((a, b), (b, a)):
        prefix = _dir_prefix(p_dir)
        if prefix is not None and (
            not prefix or p_other == prefix or p_other.startswith(prefix + "/")
        ):
            return True

    # Two wildcard patterns in the same directory may overlap if one's static
    # prefix matches the other's static prefix.
    has_wild_a = any(ch in a for ch in "*?[")
    has_wild_b = any(ch in b for ch in "*?[")
    if has_wild_a and has_wild_b:
        dir_a = a.rsplit("/", 1)[0] if "/" in a else ""
        dir_b = b.rsplit("/", 1)[0] if "/" in b else ""
        if dir_a == dir_b:
            base_a = a.rsplit("/", 1)[-1]
            base_b = b.rsplit("/", 1)[-1]
            if base_a == "*" or base_b == "*":
                return True
            ext_a = base_a.rsplit(".", 1)[-1] if "." in base_a else ""
            ext_b = base_b.rsplit(".", 1)[-1] if "." in base_b else ""
            if ext_a and ext_b and ext_a == ext_b and ("*" in base_a or "*" in base_b):
                return True
    return False


def _extract_manifest_slots(data: Any) -> list[tuple[str, list[str]]]:
    """Extract (slot_name, globs) pairs from a wave manifest JSON structure."""
    raw_items: list[Any] = []
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        for key in ("workers", "children", "slots", "tasks"):
            val = data.get(key)
            if isinstance(val, list):
                raw_items = val
                break

    slots: list[tuple[str, list[str]]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("name")
            or item.get("id")
            or item.get("role")
            or item.get("slot")
            or f"slot-{idx + 1}"
        )
        globs: list[str] = []
        for field in ("owned_globs", "files", "globs", "paths"):
            val = item.get(field)
            if isinstance(val, list):
                globs.extend(str(g) for g in val if isinstance(g, str) and g.strip())
        slots.append((name, globs))
    return slots


def _drive_key(path: Path) -> str:
    resolved = path.resolve()
    if resolved.drive:
        return resolved.drive.upper()
    return str(resolved.anchor or "/")


def run_swarm_wave_readiness(
    repo_root: str | Path = ".",
    manifest_path: str | Path | None = None,
    min_free_gb: float = 5.0,
) -> dict[str, Any]:
    """Validate git state, disk space, worktrees, manifest globs, and .ops config."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    findings: list[dict[str, Any]] = []
    blockers = 0

    # 1. Git branch & dirty state
    rc_branch, branch, err_branch = _run_cmd(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root
    )
    is_git = rc_branch == 0
    if not is_git:
        branch = ""
        findings.append(
            {
                "severity": "warning",
                "code": "NOT_A_GIT_REPO",
                "message": f"Unable to determine git branch: {err_branch or 'not a git repository'}",
            }
        )

    dirty_files: list[str] = []
    if is_git:
        rc_status, status_out, _ = _run_cmd(["git", "status", "--porcelain"], cwd=root)
        if rc_status == 0 and status_out:
            dirty_files = [line for line in status_out.splitlines() if line.strip()]
            findings.append(
                {
                    "severity": "warning",
                    "code": "DIRTY_WORKING_TREE",
                    "message": f"Working tree has {len(dirty_files)} uncommitted change(s).",
                }
            )

    # 2. Linked worktrees
    worktree_paths: list[Path] = []
    if is_git:
        rc_wt, wt_out, _ = _run_cmd(["git", "worktree", "list", "--porcelain"], cwd=root)
        if rc_wt == 0:
            for line in wt_out.splitlines():
                if line.startswith("worktree "):
                    wt_path = Path(line[len("worktree ") :].strip())
                    worktree_paths.append(wt_path)

    linked_worktree_count = max(0, len(worktree_paths) - 1) if worktree_paths else 0

    # 3. Disk space across repo drive and unique worktree drives
    checked_drives: dict[str, float] = {}
    candidate_paths = [root] + [p for p in worktree_paths if p.exists()]
    for path in candidate_paths:
        key = _drive_key(path)
        if key in checked_drives:
            continue
        try:
            usage = shutil.disk_usage(path)
            free_gb = round(usage.free / (1024**3), 2)
            checked_drives[key] = free_gb
            if free_gb < min_free_gb:
                blockers += 1
                findings.append(
                    {
                        "severity": "error",
                        "code": "LOW_DISK_SPACE",
                        "drive": key,
                        "free_gb": free_gb,
                        "min_free_gb": min_free_gb,
                        "message": f"Drive {key} has {free_gb:.2f} GB free (minimum required: {min_free_gb:.2f} GB).",
                    }
                )
        except OSError as exc:
            findings.append(
                {
                    "severity": "warning",
                    "code": "DISK_USAGE_UNAVAILABLE",
                    "drive": key,
                    "message": f"Could not inspect disk usage for {path}: {exc}",
                }
            )

    # 4. Optional manifest glob overlap validation
    manifest_overlaps: list[dict[str, Any]] = []
    manifest_slot_count = 0
    if manifest_path is not None:
        mpath = Path(manifest_path)
        if not mpath.is_absolute():
            mpath = (root / mpath).resolve()
        if not mpath.exists():
            blockers += 1
            findings.append(
                {
                    "severity": "error",
                    "code": "MANIFEST_NOT_FOUND",
                    "message": f"Wave manifest not found: {mpath}",
                }
            )
        else:
            try:
                manifest_data = json.loads(mpath.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                blockers += 1
                findings.append(
                    {
                        "severity": "error",
                        "code": "MANIFEST_INVALID_JSON",
                        "message": f"Failed to parse wave manifest {mpath}: {exc}",
                    }
                )
            else:
                slots = _extract_manifest_slots(manifest_data)
                manifest_slot_count = len(slots)
                for i in range(len(slots)):
                    name_a, globs_a = slots[i]
                    for j in range(i + 1, len(slots)):
                        name_b, globs_b = slots[j]
                        for ga in globs_a:
                            for gb in globs_b:
                                if _globs_overlap(ga, gb):
                                    overlap = {
                                        "slot_a": name_a,
                                        "glob_a": ga,
                                        "slot_b": name_b,
                                        "glob_b": gb,
                                    }
                                    manifest_overlaps.append(overlap)
                                    blockers += 1
                                    findings.append(
                                        {
                                            "severity": "error",
                                            "code": "MANIFEST_GLOB_OVERLAP",
                                            **overlap,
                                            "message": (
                                                f"Glob overlap between {name_a} ({ga}) "
                                                f"and {name_b} ({gb})."
                                            ),
                                        }
                                    )

    # 5. .ops/fractalpus.json presence & JSON validity
    ops_cfg = root / ".ops" / "fractalpus.json"
    ops_config_valid = False
    if not ops_cfg.exists():
        findings.append(
            {
                "severity": "warning",
                "code": "MISSING_OPS_CONFIG",
                "message": "No .ops/fractalpus.json found in repository.",
            }
        )
    else:
        try:
            json.loads(ops_cfg.read_text(encoding="utf-8"))
            ops_config_valid = True
        except (OSError, json.JSONDecodeError) as exc:
            blockers += 1
            findings.append(
                {
                    "severity": "error",
                    "code": "INVALID_OPS_CONFIG",
                    "message": f".ops/fractalpus.json is not valid JSON: {exc}",
                }
            )

    ok = blockers == 0
    summary = (
        f"Wave readiness {'PASS' if ok else 'BLOCKED'}: "
        f"branch={branch or 'n/a'}, dirty={len(dirty_files)}, "
        f"linked_worktrees={linked_worktree_count}, "
        f"overlaps={len(manifest_overlaps)}, blockers={blockers}."
    )
    metrics: dict[str, Any] = {
        "branch": branch,
        "is_git_repo": is_git,
        "dirty_file_count": len(dirty_files),
        "linked_worktree_count": linked_worktree_count,
        "total_worktree_count": len(worktree_paths),
        "disk_free_gb": checked_drives,
        "min_free_gb": min_free_gb,
        "manifest_slot_count": manifest_slot_count,
        "manifest_overlap_count": len(manifest_overlaps),
        "ops_config_valid": ops_config_valid,
        "blocker_count": blockers,
    }
    md_lines = [
        "# Swarm Wave Readiness",
        "",
        f"- **Status:** {'READY' if ok else 'BLOCKED'}",
        f"- **Branch:** `{branch or 'n/a'}` (dirty files: {len(dirty_files)})",
        f"- **Linked Worktrees:** {linked_worktree_count}",
        f"- **Disk Free (GB):** {checked_drives}",
        f"- **Manifest Overlaps:** {len(manifest_overlaps)}",
        f"- **`.ops/fractalpus.json` Valid:** {ops_config_valid}",
    ]
    if findings:
        md_lines.extend(["", "## Findings"])
        for f in findings:
            md_lines.append(f"- **[{f['severity'].upper()}] {f['code']}**: {f['message']}")

    return _make_result(
        ok=ok,
        pack_id="swarm-wave-readiness",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        start_time=start,
    )


def _summarize_pr_checks(rollup: Any) -> dict[str, int]:
    counts = {"passing": 0, "failing": 0, "pending": 0}
    if not isinstance(rollup, list):
        return counts
    for item in rollup:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "").upper()
        state = str(item.get("state") or item.get("status") or "").upper()
        if conclusion in {"SUCCESS", "SKIPPED", "NEUTRAL"} or state == "SUCCESS":
            counts["passing"] += 1
        elif conclusion in {
            "FAILURE",
            "TIMED_OUT",
            "CANCELLED",
            "ACTION_REQUIRED",
            "STARTUP_FAILURE",
            "STALE",
        } or state in {"FAILURE", "ERROR"}:
            counts["failing"] += 1
        else:
            counts["pending"] += 1
    return counts


def _pr_triage_rank(entry: dict[str, Any]) -> tuple[int, int]:
    """Deterministic merge priority: green+mergeable+non-draft first, then pending, then failing/draft."""
    is_draft = bool(entry.get("is_draft"))
    mergeable = str(entry.get("mergeable") or "").upper()
    failing = int(entry.get("checks_failing", 0))
    pending = int(entry.get("checks_pending", 0))
    number = int(entry.get("number", 0))

    if is_draft or mergeable == "CONFLICTING" or failing > 0:
        tier = 2
    elif pending > 0:
        tier = 1
    elif mergeable in {"MERGEABLE", "UNKNOWN", ""}:
        tier = 0
    else:
        tier = 2
    return (tier, number)


def run_swarm_pr_triage_board(
    repo_root: str | Path = ".",
    repo: str | None = None,
    limit: int = 30,
    state: str = "open",
) -> dict[str, Any]:
    """Fetch PRs via read-only ``gh pr list`` and compute deterministic merge order."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    findings: list[dict[str, Any]] = []

    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        state,
        "--limit",
        str(limit),
        "--json",
        "number,title,headRefName,mergeable,mergeStateStatus,statusCheckRollup,isDraft,closingIssuesReferences,url,updatedAt",
    ]
    if repo:
        cmd.extend(["--repo", repo])

    rc, stdout, stderr = _run_cmd(cmd, cwd=root, timeout=30)
    if rc != 0:
        findings.append(
            {
                "severity": "warning",
                "code": "GH_CLI_UNAVAILABLE",
                "message": (
                    f"gh pr list degraded (exit {rc}): "
                    f"{stderr or 'gh CLI missing or unauthenticated'}."
                ),
            }
        )
        summary = "PR triage board degraded: gh CLI unavailable or unauthenticated."
        metrics = {
            "degraded": True,
            "pr_count": 0,
            "green_ready_count": 0,
            "pending_count": 0,
            "blocked_count": 0,
            "prs": [],
            "recommended_merge_order": [],
        }
        markdown = "\n".join(
            [
                "# Swarm PR Triage Board",
                "",
                "- **Status:** Degraded (`gh` CLI unavailable or unauthenticated)",
                f"- **Detail:** {stderr or 'exit code ' + str(rc)}",
            ]
        )
        return _make_result(
            ok=True,
            pack_id="swarm-pr-triage-board",
            repo_root=root,
            summary=summary,
            findings=findings,
            metrics=metrics,
            markdown=markdown,
            start_time=start,
        )

    try:
        raw_prs = json.loads(stdout or "[]")
        if not isinstance(raw_prs, list):
            raw_prs = []
    except json.JSONDecodeError as exc:
        findings.append(
            {
                "severity": "warning",
                "code": "GH_JSON_PARSE_ERROR",
                "message": f"Failed to parse gh pr list JSON: {exc}",
            }
        )
        return _make_result(
            ok=True,
            pack_id="swarm-pr-triage-board",
            repo_root=root,
            summary="PR triage board degraded: invalid JSON from gh CLI.",
            findings=findings,
            metrics={
                "degraded": True,
                "pr_count": 0,
                "green_ready_count": 0,
                "pending_count": 0,
                "blocked_count": 0,
                "prs": [],
                "recommended_merge_order": [],
            },
            markdown="# Swarm PR Triage Board\n\n- **Status:** Degraded (JSON parse error)",
            start_time=start,
        )

    prs: list[dict[str, Any]] = []
    for pr in raw_prs:
        if not isinstance(pr, dict):
            continue
        checks = _summarize_pr_checks(pr.get("statusCheckRollup"))
        issues = [
            ref.get("number")
            for ref in (pr.get("closingIssuesReferences") or [])
            if isinstance(ref, dict) and ref.get("number") is not None
        ]
        entry = {
            "number": int(pr.get("number", 0)),
            "title": str(pr.get("title", "")),
            "branch": str(pr.get("headRefName", "")),
            "mergeable": str(pr.get("mergeable", "UNKNOWN")),
            "merge_state": str(pr.get("mergeStateStatus", "UNKNOWN")),
            "is_draft": bool(pr.get("isDraft", False)),
            "checks_passing": checks["passing"],
            "checks_pending": checks["pending"],
            "checks_failing": checks["failing"],
            "linked_issues": issues,
            "url": str(pr.get("url", "")),
            "updated_at": str(pr.get("updatedAt", "")),
        }
        prs.append(entry)

    ordered = sorted(prs, key=_pr_triage_rank)
    recommended_merge_order = [p["number"] for p in ordered]
    green_ready = [p for p in ordered if _pr_triage_rank(p)[0] == 0]
    pending_prs = [p for p in ordered if _pr_triage_rank(p)[0] == 1]
    blocked_prs = [p for p in ordered if _pr_triage_rank(p)[0] == 2]

    for p in blocked_prs:
        findings.append(
            {
                "severity": "warning",
                "code": "PR_BLOCKED",
                "pr_number": p["number"],
                "message": (
                    f"PR #{p['number']} ({p['branch']}) is not merge-ready: "
                    f"draft={p['is_draft']}, mergeable={p['mergeable']}, "
                    f"failing_checks={p['checks_failing']}."
                ),
            }
        )

    summary = (
        f"Triaged {len(prs)} {state} PR(s): {len(green_ready)} green/ready, "
        f"{len(pending_prs)} pending, {len(blocked_prs)} blocked/draft."
    )
    metrics = {
        "degraded": False,
        "pr_count": len(prs),
        "green_ready_count": len(green_ready),
        "pending_count": len(pending_prs),
        "blocked_count": len(blocked_prs),
        "prs": ordered,
        "recommended_merge_order": recommended_merge_order,
    }
    md_lines = [
        "# Swarm PR Triage Board",
        "",
        f"- **Total PRs ({state}):** {len(prs)}",
        f"- **Green & Mergeable:** {len(green_ready)}",
        f"- **Pending Checks:** {len(pending_prs)}",
        f"- **Blocked / Draft:** {len(blocked_prs)}",
        f"- **Recommended Merge Order:** {recommended_merge_order}",
    ]
    if ordered:
        md_lines.extend(
            [
                "",
                "| PR | Branch | Mergeable | Checks (P/W/F) | Draft | Issues |",
                "|---:|---|---|---|---|---|",
            ]
        )
        for p in ordered:
            checks_str = f"{p['checks_passing']}/{p['checks_pending']}/{p['checks_failing']}"
            issues_str = ", ".join(f"#{i}" for i in p["linked_issues"]) or "-"
            md_lines.append(
                f"| #{p['number']} | `{p['branch']}` | {p['mergeable']} | "
                f"{checks_str} | {p['is_draft']} | {issues_str} |"
            )

    return _make_result(
        ok=True,
        pack_id="swarm-pr-triage-board",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        start_time=start,
    )


def _read_pyproject_version(path: Path) -> str | None:
    if not path.exists():
        return None
    raw = path.read_text(encoding="utf-8")
    if tomllib is not None:
        with contextlib.suppress(ValueError):
            data = tomllib.loads(raw)
            project = data.get("project")
            if isinstance(project, dict) and isinstance(project.get("version"), str):
                return project["version"].strip()
    sec = _PYPROJECT_PROJECT_SECTION_RE.search(raw)
    if sec:
        m = _PYPROJECT_VERSION_RE.search(sec.group("body"))
        if m:
            return m.group("version").strip()
    return None


def _read_plugin_json_version(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        val = data.get("version")
        return val.strip() if isinstance(val, str) and val.strip() else None
    except (OSError, json.JSONDecodeError):
        return None


def _read_changelog_version(path: Path) -> str | None:
    if not path.exists():
        return None
    raw = path.read_text(encoding="utf-8")
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("##"):
            continue
        if "unreleased" in stripped.lower():
            continue
        m = _CHANGELOG_VERSION_RE.match(stripped)
        if m:
            return m.group("version").strip()
    return None


def run_swarm_release_preflight(
    repo_root: str | Path = ".",
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Verify pyproject.toml, plugin.json, CHANGELOG.md versions, clean git tree, and tag availability."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    findings: list[dict[str, Any]] = []
    blockers = 0

    pyproject_ver = _read_pyproject_version(root / "pyproject.toml")
    plugin_ver = _read_plugin_json_version(root / "plugin.json")
    changelog_ver = _read_changelog_version(root / "CHANGELOG.md")

    versions = {
        "pyproject.toml": pyproject_ver,
        "plugin.json": plugin_ver,
        "CHANGELOG.md": changelog_ver,
    }
    for fname, ver in versions.items():
        if ver is None:
            blockers += 1
            findings.append(
                {
                    "severity": "error",
                    "code": "MISSING_VERSION",
                    "file": fname,
                    "message": f"Could not read release version from {fname}.",
                }
            )

    present_versions = {v for v in versions.values() if v is not None}
    if len(present_versions) > 1:
        blockers += 1
        findings.append(
            {
                "severity": "error",
                "code": "VERSION_MISMATCH",
                "versions": versions,
                "message": f"Version mismatch across release files: {versions}.",
            }
        )

    resolved_version = pyproject_ver or plugin_ver or changelog_ver
    if expected_version is not None:
        exp = expected_version.lstrip("v").strip()
        if resolved_version != exp or any(
            v is not None and v != exp for v in versions.values()
        ):
            blockers += 1
            findings.append(
                {
                    "severity": "error",
                    "code": "EXPECTED_VERSION_MISMATCH",
                    "expected": exp,
                    "actual": versions,
                    "message": f"Expected version {exp} does not match detected versions {versions}.",
                }
            )

    # Clean git working tree
    rc_status, status_out, err_status = _run_cmd(["git", "status", "--porcelain"], cwd=root)
    dirty_count = 0
    if rc_status != 0:
        blockers += 1
        findings.append(
            {
                "severity": "error",
                "code": "GIT_STATUS_FAILED",
                "message": f"git status failed: {err_status or 'not a git repository'}",
            }
        )
    elif status_out:
        dirty_lines = [line for line in status_out.splitlines() if line.strip()]
        dirty_count = len(dirty_lines)
        blockers += 1
        findings.append(
            {
                "severity": "error",
                "code": "DIRTY_WORKING_TREE",
                "message": f"Working tree is dirty ({dirty_count} uncommitted change(s)).",
            }
        )

    # Git tag collision check
    tag_name = f"v{resolved_version}" if resolved_version else None
    tag_exists = False
    if tag_name and rc_status == 0:
        rc_tag, tag_out, _ = _run_cmd(["git", "tag", "-l", tag_name], cwd=root)
        if rc_tag == 0 and tag_name in tag_out.splitlines():
            tag_exists = True
            blockers += 1
            findings.append(
                {
                    "severity": "error",
                    "code": "TAG_ALREADY_EXISTS",
                    "tag": tag_name,
                    "message": f"Git tag {tag_name} already exists.",
                }
            )

    ok = blockers == 0
    summary = (
        f"Release preflight {'READY TO TAG ' + (tag_name or '') if ok else 'BLOCKED'}: "
        f"version={resolved_version or 'unknown'}, dirty={dirty_count}, "
        f"tag_exists={tag_exists}, blockers={blockers}."
    )
    metrics = {
        "versions": versions,
        "resolved_version": resolved_version,
        "expected_version": expected_version,
        "tag_name": tag_name,
        "tag_exists": tag_exists,
        "dirty_file_count": dirty_count,
        "blocker_count": blockers,
    }
    md_lines = [
        "# Swarm Release Preflight",
        "",
        f"- **Status:** {'READY TO TAG' if ok else 'BLOCKED'}",
        f"- **Resolved Version:** `{resolved_version or 'unknown'}` (`{tag_name or 'n/a'}`)",
        f"- **pyproject.toml:** `{pyproject_ver}`",
        f"- **plugin.json:** `{plugin_ver}`",
        f"- **CHANGELOG.md:** `{changelog_ver}`",
        f"- **Clean Working Tree:** {dirty_count == 0 and rc_status == 0}",
        f"- **Tag Available:** {not tag_exists}",
    ]
    if findings:
        md_lines.extend(["", "## Blockers & Findings"])
        for f in findings:
            md_lines.append(f"- **[{f['severity'].upper()}] {f['code']}**: {f['message']}")

    return _make_result(
        ok=ok,
        pack_id="swarm-release-preflight",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        start_time=start,
    )


def _read_jsonl_safe(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read a JSONL file, returning (valid_records, malformed_line_count)."""
    if not path.exists():
        return [], 0
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    records.append(obj)
                else:
                    malformed += 1
            except json.JSONDecodeError:
                malformed += 1
    except OSError:
        return [], 0
    return records, malformed


def _classify_gear(record: dict[str, Any]) -> str:
    raw = str(
        record.get("gear")
        or record.get("tier")
        or record.get("cost_tier")
        or record.get("system")
        or ""
    ).lower()
    if "s0" in raw or "deterministic" in raw or raw == "0":
        return "s0"
    if "s1" in raw or "jev" in raw or raw == "1":
        return "s1"
    if "s2" in raw or "llm" in raw or "agent" in raw or raw == "2":
        return "s2"
    return "unknown"


def run_swarm_cost_and_gear_report(
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Aggregate .ops/routing_ledger.jsonl, .ops/jev_receipts.jsonl, and .ops/shifts/**/*.json."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    ops = Path(ops_dir).resolve() if ops_dir is not None else (root / ".ops")
    findings: list[dict[str, Any]] = []

    routing_records, routing_malformed = _read_jsonl_safe(ops / "routing_ledger.jsonl")
    jev_records, jev_malformed = _read_jsonl_safe(ops / "jev_receipts.jsonl")
    malformed_total = routing_malformed + jev_malformed

    if not ops.exists():
        findings.append(
            {
                "severity": "info",
                "code": "OPS_DIR_MISSING",
                "message": f"Telemetry directory does not exist yet: {ops}",
            }
        )
    if malformed_total > 0:
        findings.append(
            {
                "severity": "warning",
                "code": "MALFORMED_JSONL_LINES",
                "count": malformed_total,
                "message": f"Skipped {malformed_total} malformed JSONL line(s) in telemetry logs.",
            }
        )

    gear_counts = {"s0": 0, "s1": 0, "s2": 0, "unknown": 0}
    for rec in routing_records:
        gear_counts[_classify_gear(rec)] += 1

    # Jev receipts count as S1 invocations (if not already double-counted, track separately too)
    s1_jev_receipts = len(jev_records)
    s0_count = gear_counts["s0"]
    s1_count = gear_counts["s1"] + s1_jev_receipts
    s2_count = gear_counts["s2"]

    # Shifts
    active_shifts = 0
    retired_shifts = 0
    other_shifts = 0
    shifts_dir = ops / "shifts"
    if shifts_dir.exists():
        for shift_file in sorted(shifts_dir.rglob("*.json")):
            try:
                data = json.loads(shift_file.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                malformed_total += 1
                continue
            if not isinstance(data, dict):
                continue
            status = str(data.get("status") or data.get("state") or "").lower()
            if status in {"active", "running", "in_progress", "open"}:
                active_shifts += 1
            elif status in {"retired", "completed", "done", "archived", "closed"}:
                retired_shifts += 1
            else:
                other_shifts += 1

    total_invocations = s0_count + s1_count + s2_count + gear_counts["unknown"]
    summary = (
        f"Cost & gear report: {total_invocations} invocation(s) "
        f"(S0={s0_count}, S1={s1_count}, S2={s2_count}); "
        f"shifts: {active_shifts} active, {retired_shifts} retired."
    )
    metrics = {
        "ops_dir": str(ops),
        "routing_ledger_records": len(routing_records),
        "jev_receipt_records": s1_jev_receipts,
        "malformed_lines": malformed_total,
        "gear_distribution": gear_counts,
        "s0_invocations": s0_count,
        "s1_invocations": s1_count,
        "s2_invocations": s2_count,
        "total_invocations": total_invocations,
        "active_shifts": active_shifts,
        "retired_shifts": retired_shifts,
        "other_shifts": other_shifts,
    }
    md_lines = [
        "# Swarm Cost & Gear Report",
        "",
        f"- **Telemetry Dir:** `{ops}`",
        f"- **S0 ($0 Deterministic):** {s0_count}",
        f"- **S1 (Jev System-1):** {s1_count} (routing={gear_counts['s1']}, jev_receipts={s1_jev_receipts})",
        f"- **S2 (LLM / Agent):** {s2_count}",
        f"- **Active Shifts:** {active_shifts}",
        f"- **Retired Shifts:** {retired_shifts}",
        f"- **Malformed Lines Skipped:** {malformed_total}",
    ]
    if findings:
        md_lines.extend(["", "## Notes"])
        for f in findings:
            md_lines.append(f"- **[{f['severity'].upper()}] {f['code']}**: {f['message']}")

    return _make_result(
        ok=True,
        pack_id="swarm-cost-and-gear-report",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        start_time=start,
    )


_MANIFEST_TO_LANG: dict[str, str] = {
    "pyproject.toml": "Python",
    "setup.py": "Python",
    "requirements.txt": "Python",
    "package.json": "JavaScript/TypeScript",
    "tsconfig.json": "TypeScript",
    "Cargo.toml": "Rust",
    "go.mod": "Go",
    "project.godot": "GDScript/Godot",
    "package.blood": "Blood",
    "pom.xml": "Java",
    "build.gradle": "Java/Kotlin",
}

_LEGACY_AI_RULE_FILES = [
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    "AGENTS.md",
    "GEMINI.md",
    ".github/copilot-instructions.md",
]


def run_swarm_repo_onboard_audit(
    repo_root: str | Path = ".",
) -> dict[str, Any]:
    """Audit a repository for languages, manifests, test runners, legacy AI rules, CI, and git depth."""
    start = time.perf_counter()
    root = Path(repo_root).resolve()
    findings: list[dict[str, Any]] = []

    manifests: list[str] = []
    languages: set[str] = set()
    test_runners: set[str] = set()

    for fname, lang in _MANIFEST_TO_LANG.items():
        if (root / fname).exists():
            manifests.append(fname)
            languages.add(lang)

    # Detect test runners from manifests & files
    pyproject_path = root / "pyproject.toml"
    if pyproject_path.exists():
        text = pyproject_path.read_text(encoding="utf-8", errors="replace").lower()
        if "pytest" in text:
            test_runners.add("pytest")
        if "unittest" in text:
            test_runners.add("unittest")
    if (root / "pytest.ini").exists() or (root / "conftest.py").exists():
        test_runners.add("pytest")
    if (root / "tests").is_dir() and "Python" in languages and not test_runners:
        test_runners.add("pytest")

    pkg_json_path = root / "package.json"
    if pkg_json_path.exists():
        try:
            pkg = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="replace"))
            blob = json.dumps(pkg).lower()
            if "vitest" in blob:
                test_runners.add("vitest")
            if "jest" in blob:
                test_runners.add("jest")
            if "mocha" in blob:
                test_runners.add("mocha")
        except (OSError, json.JSONDecodeError):
            pass

    if (root / "Cargo.toml").exists():
        test_runners.add("cargo test")
    if (root / "go.mod").exists():
        test_runners.add("go test")

    # Legacy AI rules
    legacy_rules = [rel for rel in _LEGACY_AI_RULE_FILES if (root / rel).exists()]
    if legacy_rules:
        findings.append(
            {
                "severity": "info",
                "code": "LEGACY_AI_RULES_FOUND",
                "files": legacy_rules,
                "message": f"Discovered existing AI rule file(s): {', '.join(legacy_rules)}.",
            }
        )

    # CI workflows
    ci_workflows: list[str] = []
    gh_wf_dir = root / ".github" / "workflows"
    if gh_wf_dir.is_dir():
        for wf in sorted(gh_wf_dir.iterdir()):
            if wf.is_file() and wf.suffix.lower() in {".yml", ".yaml"}:
                ci_workflows.append(f".github/workflows/{wf.name}")
    if (root / ".gitlab-ci.yml").exists():
        ci_workflows.append(".gitlab-ci.yml")
    if (root / "azure-pipelines.yml").exists():
        ci_workflows.append("azure-pipelines.yml")

    # Git history depth
    rc_depth, depth_out, _ = _run_cmd(["git", "rev-list", "--count", "HEAD"], cwd=root)
    git_commit_count = int(depth_out) if rc_depth == 0 and depth_out.isdigit() else 0

    # Autonomy profile recommendation
    has_ci = bool(ci_workflows)
    has_tests = bool(test_runners)
    if has_ci and has_tests and git_commit_count >= 50:
        recommended_profile = "high"
    elif has_ci and has_tests:
        recommended_profile = "balanced"
    else:
        recommended_profile = "careful"

    recommended_commands = [f"fractalpus init --autonomy {recommended_profile}", "/init-org"]
    if legacy_rules:
        recommended_commands.append("/exorcise")
    recommended_commands.extend(["/status", "/fractalpus"])

    sorted_langs = sorted(languages)
    sorted_runners = sorted(test_runners)

    summary = (
        f"Onboard audit: languages={sorted_langs or ['unknown']}, "
        f"runners={sorted_runners or ['none']}, ci={len(ci_workflows)}, "
        f"legacy_rules={len(legacy_rules)}, commits={git_commit_count}, "
        f"recommended_profile={recommended_profile}."
    )
    metrics = {
        "languages": sorted_langs,
        "manifests": manifests,
        "test_runners": sorted_runners,
        "legacy_ai_rules": legacy_rules,
        "ci_workflows": ci_workflows,
        "git_commit_count": git_commit_count,
        "recommended_autonomy_profile": recommended_profile,
        "recommended_commands": recommended_commands,
    }
    md_lines = [
        "# Swarm Repo Onboard Audit",
        "",
        f"- **Languages:** {', '.join(sorted_langs) or 'None detected'}",
        f"- **Manifests:** {', '.join(manifests) or 'None detected'}",
        f"- **Test Runners:** {', '.join(sorted_runners) or 'None detected'}",
        f"- **CI Workflows:** {', '.join(ci_workflows) or 'None detected'}",
        f"- **Legacy AI Rules:** {', '.join(legacy_rules) or 'None'}",
        f"- **Git Commit Depth:** {git_commit_count}",
        f"- **Recommended Profile:** `fractalpus init --autonomy {recommended_profile}`",
        f"- **Next Commands:** {', '.join(f'`{c}`' for c in recommended_commands)}",
    ]

    return _make_result(
        ok=True,
        pack_id="swarm-repo-onboard-audit",
        repo_root=root,
        summary=summary,
        findings=findings,
        metrics=metrics,
        markdown="\n".join(md_lines),
        start_time=start,
    )


PACK_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "swarm-wave-readiness": run_swarm_wave_readiness,
    "swarm-pr-triage-board": run_swarm_pr_triage_board,
    "swarm-release-preflight": run_swarm_release_preflight,
    "swarm-cost-and-gear-report": run_swarm_cost_and_gear_report,
    "swarm-repo-onboard-audit": run_swarm_repo_onboard_audit,
}


def list_packs() -> list[str]:
    """Return the list of available swarm pack IDs."""
    return list(PACK_HANDLERS.keys())


def run_pack(pack_id: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch a swarm pack by ID."""
    handler = PACK_HANDLERS.get(pack_id)
    if handler is None:
        available = ", ".join(list_packs())
        raise KeyError(f"Unknown swarm pack {pack_id!r}. Available: {available}")
    return handler(**kwargs)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swarm_packs",
        description="SmartScripts Pack (5): Swarm Ops & Release Engineering (swarm/*)",
    )
    parser.add_argument("--list", action="store_true", help="List available swarm packs.")
    parser.add_argument("--pack", type=str, help="Run a single pack by ID.")
    parser.add_argument("--all", action="store_true", help="Run all 5 swarm packs.")
    parser.add_argument("--repo-root", type=str, default=".", help="Target repository root.")
    parser.add_argument("--manifest-path", type=str, default=None, help="Wave manifest JSON path.")
    parser.add_argument("--expected-version", type=str, default=None, help="Expected release version.")
    parser.add_argument("--ops-dir", type=str, default=None, help="Telemetry .ops directory.")
    parser.add_argument("--repo", type=str, default=None, help="GitHub owner/repo for PR triage.")
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (json or markdown).",
    )
    return parser


def _kwargs_for_pack(pack_id: str, ns: argparse.Namespace) -> dict[str, Any]:
    if pack_id == "swarm-wave-readiness":
        return {"repo_root": ns.repo_root, "manifest_path": ns.manifest_path}
    if pack_id == "swarm-pr-triage-board":
        return {"repo_root": ns.repo_root, "repo": ns.repo}
    if pack_id == "swarm-release-preflight":
        return {"repo_root": ns.repo_root, "expected_version": ns.expected_version}
    if pack_id == "swarm-cost-and-gear-report":
        return {"repo_root": ns.repo_root, "ops_dir": ns.ops_dir}
    if pack_id == "swarm-repo-onboard-audit":
        return {"repo_root": ns.repo_root}
    return {"repo_root": ns.repo_root}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for swarm SmartScripts packs."""
    parser = _build_parser()
    ns = parser.parse_args(argv)

    if ns.list:
        packs = list_packs()
        if ns.format == "markdown":
            print("\n".join(f"- `{p}`" for p in packs))
        else:
            print(json.dumps({"packs": packs}, indent=2))
        return 0

    if ns.all:
        results = [run_pack(pid, **_kwargs_for_pack(pid, ns)) for pid in list_packs()]
        all_ok = all(r["ok"] for r in results)
        if ns.format == "markdown":
            print("\n\n---\n\n".join(r["markdown"] for r in results))
        else:
            print(json.dumps({"ok": all_ok, "results": results}, indent=2))
        return 0 if all_ok else 1

    if ns.pack:
        try:
            result = run_pack(ns.pack, **_kwargs_for_pack(ns.pack, ns))
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if ns.format == "markdown":
            print(result["markdown"])
        else:
            print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1

    parser.print_help()
    return 1


__all__ = [
    "PACK_HANDLERS",
    "list_packs",
    "main",
    "run_pack",
    "run_swarm_cost_and_gear_report",
    "run_swarm_pr_triage_board",
    "run_swarm_release_preflight",
    "run_swarm_repo_onboard_audit",
    "run_swarm_wave_readiness",
]

if __name__ == "__main__":
    raise SystemExit(main())
