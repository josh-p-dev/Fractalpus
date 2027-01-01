"""Pure, stateless helper cells extracted from release_train/compat_shim & smartscripts/auto_composer.

FA-3 #8886 (Epic #8880) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.release_train.compat_shim`` or
  ``fractalpus.smartscripts.auto_composer`` at module load time.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Python stdlib only. Zero ``INVENTED_CAP``.
"""

from __future__ import annotations

import graphlib
import math
import os
import platform
import re
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Shared / release_train.compat_shim pure helpers
# ---------------------------------------------------------------------------

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
USER_FACING_RE = re.compile(r"^(feat|fix|perf)(\([^)]*\))?!?:")
FIX_COMMIT_RE = re.compile(r"^fix(\([^)]*\))?!?:")
_COMMIT_TYPE_RE = re.compile(r"^([a-zA-Z]+)(?:\([^)]*\))?!?:")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def normalize_tag_version(tag: str) -> str:
    """Strip a leading ``v`` from a release tag."""
    return tag.removeprefix("v")


def resolve_native_blood_asset_name(
    system: str | None = None,
    machine: str | None = None,
) -> str | None:
    """Resolve the platform-specific native Blood binary asset name, or ``None``."""
    sys_norm = (system if system is not None else platform.system()).strip().lower()
    mach_norm = (machine if machine is not None else platform.machine()).strip().lower()
    if sys_norm in {"windows", "win32", "cygwin", "msys"}:
        if mach_norm in {"amd64", "x86_64", "x64"}:
            return "fractalpus-native-windows-x86_64.exe"
        return None
    if sys_norm in {"darwin", "macos", "osx"}:
        if mach_norm in {"arm64", "aarch64"}:
            return "fractalpus-native-macos-arm64"
        return None
    if sys_norm == "linux":
        if mach_norm in {"x86_64", "amd64", "x64"}:
            return "fractalpus-native-linux-x86_64"
        if mach_norm in {"arm64", "aarch64"}:
            return "fractalpus-native-linux-arm64"
        return None
    return None


def check_markdown_fences(path: Path) -> dict[str, Any]:
    """Verify triple-backtick code fences are balanced in a Markdown file."""
    if not path.exists():
        return {"path": str(path), "exists": False, "balanced": True, "fence_count": 0}
    text = path.read_text(encoding="utf-8")
    fence_count = sum(
        1 for line in text.splitlines() if line.lstrip().startswith("```")
    )
    return {
        "path": str(path),
        "exists": True,
        "balanced": (fence_count % 2) == 0,
        "fence_count": fence_count,
    }


def parse_commits(log_output: str) -> list[dict[str, Any]]:
    """Parse git log lines formatted as ``%H\\x1f%ct\\x1f%cI\\x1f%s``."""
    commits: list[dict[str, Any]] = []
    for raw_line in log_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        sha, epoch_str, date_str, subject = parts
        try:
            epoch = int(epoch_str)
        except ValueError:
            continue
        type_match = _COMMIT_TYPE_RE.match(subject)
        commit_type = type_match.group(1).lower() if type_match else "other"
        commits.append(
            {
                "sha": sha,
                "epoch": epoch,
                "date": date_str,
                "subject": subject,
                "commit_type": commit_type,
            }
        )
    return commits


def compute_oldest_verified_fix_missing(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any] | None:
    """Return metadata for the oldest unreleased ``fix:`` commit, or ``None``."""
    fix_commits = [c for c in commits if FIX_COMMIT_RE.match(str(c.get("subject", "")))]
    if not fix_commits:
        return None
    oldest = min(fix_commits, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    age_hours = round(age_seconds / 3600.0, 2)
    age_days = round(age_seconds / 86400.0, 2)
    return {
        "sha": oldest["sha"],
        "date": oldest["date"],
        "subject": oldest["subject"],
        "age_hours": age_hours,
        "age_days": age_days,
        "provenance": "conventional_commit_heuristic",
    }


def compute_unreleased_user_facing_age(
    commits: list[dict[str, Any]],
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Summarize count and age of unreleased ``feat:``, ``fix:``, and ``perf:`` commits."""
    user_facing = [
        c for c in commits if USER_FACING_RE.match(str(c.get("subject", "")))
    ]
    if not user_facing:
        return {
            "count": 0,
            "oldest_sha": None,
            "oldest_date": None,
            "oldest_subject": None,
            "age_hours": 0.0,
            "age_days": 0.0,
        }
    oldest = min(user_facing, key=lambda c: c["epoch"])
    ref_epoch = time.time() if now_epoch is None else now_epoch
    age_seconds = max(0.0, ref_epoch - float(oldest["epoch"]))
    return {
        "count": len(user_facing),
        "oldest_sha": oldest["sha"],
        "oldest_date": oldest["date"],
        "oldest_subject": oldest["subject"],
        "age_hours": round(age_seconds / 3600.0, 2),
        "age_days": round(age_seconds / 86400.0, 2),
    }


def compute_readiness_and_blockers(
    *,
    is_dirty: bool,
    pyproject_version: str | None,
    latest_tag: str | None,
    ahead_by: int | None,
    oldest_fix_missing: dict[str, Any] | None,
    tag_error: str | None = None,
    behind_by: int | None = None,
    version_error: str | None = None,
    extra_blockers: list[str] | None = None,
    target_version: str | None = None,
) -> dict[str, Any]:
    """Evaluate release readiness and return concrete blocker messages."""
    blockers: list[str] = list(extra_blockers) if extra_blockers else []
    if is_dirty:
        blockers.append("Working tree has uncommitted changes.")
    if version_error:
        blockers.append(f"Invalid version in pyproject.toml: {version_error}")
    elif not pyproject_version:
        blockers.append("Missing version in pyproject.toml.")
    if tag_error:
        blockers.append(f"Release tag error: {tag_error}")
    elif not latest_tag:
        blockers.append("No release tag found.")
    if pyproject_version and latest_tag:
        normalized_tag = normalize_tag_version(latest_tag)
        if pyproject_version != normalized_tag:
            blockers.append(
                f"Version mismatch: pyproject.toml is {pyproject_version} "
                f"but latest tag is {latest_tag}."
            )
    if ahead_by and ahead_by > 0:
        blockers.append(
            f"Current ref is ahead of latest tag by {ahead_by} commit(s)."
        )
    if behind_by and behind_by > 0:
        blockers.append(
            f"Current ref is behind latest tag by {behind_by} commit(s)."
        )
    if oldest_fix_missing is not None:
        blockers.append(
            f"Unreleased fix commit present: {oldest_fix_missing['sha']} "
            f"({oldest_fix_missing['subject']})."
        )
    result: dict[str, Any] = {
        "ready": len(blockers) == 0,
        "verdict": "ready" if len(blockers) == 0 else "blocked",
        "blockers": blockers,
    }
    if target_version is not None:
        result["target_version"] = target_version
    return result


def format_release_status_summary(report: dict[str, Any]) -> str:
    """Format a human-readable summary of a release train status report."""
    readiness = report["readiness_and_blockers"]
    identity = report["artifact_identity"]
    uf = report["unreleased_user_facing_age"]
    wheel = identity.get("wheel") or {}
    lines = [
        f"repo_root: {report['repo_root']}",
        f"base_ref: {report['base_ref']} | latest_tag: {report['latest_tag']}",
        f"aligned: {identity['aligned']} | ahead_by: {identity['ahead_by']} | commits_since_tag: {report['commits_since_tag_count']}",
        f"unreleased_user_facing: {uf['count']} (oldest age_days={uf['age_days']})",
        f"ready: {readiness['ready']} | verdict: {readiness['verdict']}",
    ]
    if "target_version" in report:
        lines.append(f"target_version: {report['target_version']}")
    if wheel.get("matches_public") is not None:
        lines.append(f"wheel_matches_public: {wheel['matches_public']}")
    for blocker in readiness["blockers"]:
        lines.append(f"  - blocker: {blocker}")
    return "\n".join(lines)


def is_safe_artifact_filename(filename: str) -> bool:
    """Return True if ``filename`` is a safe bare basename with no traversal."""
    if not filename or filename in {".", ".."}:
        return False
    if "/" in filename or "\\" in filename:
        return False
    return not Path(filename).is_absolute()


def parse_sha256sums(sha_file: Path) -> tuple[dict[str, str], str | None]:
    """Parse a ``SHA256SUMS.txt`` file into ``(mapping, error_code)``."""
    if not sha_file.is_file():
        return {}, "sha256sums_missing"
    try:
        text = sha_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"sha256sums_unreadable:{exc}"
    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            return {}, f"malformed_line:{line!r}"
        digest = parts[0].strip().lower()
        filename = parts[1].strip()
        filename = filename.removeprefix("*")
        if not _SHA256_HEX_RE.fullmatch(digest):
            return {}, f"invalid_sha256:{filename}"
        if not is_safe_artifact_filename(filename):
            return {}, f"unsafe_filename:{filename}"
        if filename in entries and entries[filename] != digest:
            return {}, f"conflicting_entry:{filename}"
        entries[filename] = digest
    if not entries:
        return {}, "sha256sums_empty"
    return entries, None


# ---------------------------------------------------------------------------
# smartscripts.auto_composer pure helpers
# ---------------------------------------------------------------------------


def tokenize_goal_text(
    text: str,
    *,
    token_re: re.Pattern[str],
    stopwords: frozenset[str],
) -> list[str]:
    """Return lowercase tokens preserving hyphenated compounds and split pieces."""
    raw = token_re.findall(text.lower())
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw:
        if tok not in stopwords and tok not in seen:
            seen.add(tok)
            out.append(tok)
        if "-" in tok:
            for part in tok.split("-"):
                if part and part not in stopwords and part not in seen:
                    seen.add(part)
                    out.append(part)
    return out


def require_finite_float(
    value: Any,
    field_name: str,
    *,
    default: float = 0.0,
    allow_negative: bool = True,
) -> float:
    """Coerce *value* to a finite float, rejecting bool, non-numeric, NaN, and Inf."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")  # noqa: TRY004
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if not allow_negative and num < 0.0:
        raise ValueError(f"{field_name} must be non-negative, got {value!r}")
    return num


def validate_save_slug(save_as: str, *, slug_re: re.Pattern[str]) -> str:
    """Validate a composition save slug, rejecting empty, path traversal, and invalid chars."""
    if not isinstance(save_as, str):
        raise ValueError("save_as must be a string")  # noqa: TRY004
    raw = save_as.strip()
    if not raw:
        raise ValueError("save_as must not be empty")
    if ".." in raw or "/" in raw or "\\" in raw or os.sep in raw:
        raise ValueError(f"save_as must not contain path separators or traversal: {save_as!r}")
    if os.altsep and os.altsep in raw:
        raise ValueError(f"save_as must not contain path separators: {save_as!r}")
    if not slug_re.match(raw):
        raise ValueError(
            f"Invalid save_as slug {save_as!r}; must match {slug_re.pattern}"
        )
    return raw


def lower_step_to_depot_expr(node: Mapping[str, Any]) -> dict[str, Any]:
    """Lower a single step/node mapping into a canonical ``smartscript_depot`` expr."""
    kind = str(node.get("kind") or "").strip().lower()
    spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
    nid = str(node.get("id") or node.get("node_id") or node.get("pack_id") or "step").strip()
    pack_id = str(node.get("pack_id") or nid).strip()

    if kind == "jev_s1":
        expr: dict[str, Any] = {
            "op": "judge",
            "wire_type": str(spec.get("wire_type") or "choice"),
            "prompt": str(spec.get("prompt") or f"Verify {nid}"),
        }
        if spec.get("sanitizes_taint"):
            return {
                "op": "pipe",
                "steps": [
                    {"op": "fence", "variant": "airlock", "label": "untrusted_external"},
                    expr,
                ],
            }
        return expr

    base_expr: dict[str, Any] = {
        "op": "compose",
        "variant": "call",
        "ref": pack_id,
    }
    if str(spec.get("taint") or node.get("taint") or "") == "untrusted_external":
        return {
            "op": "pipe",
            "steps": [
                base_expr,
                {"op": "fence", "variant": "airlock", "label": "untrusted_external"},
            ],
        }
    return base_expr


def topo_layers_from_nodes(nodes: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """Compute topological layers from a sequence of node/step mappings."""
    by_id: dict[str, Mapping[str, Any]] = {}
    deps_by_id: dict[str, list[str]] = {}
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping):
            raise ValueError(f"nodes[{idx}] must be a mapping")  # noqa: TRY004
        nid = str(node.get("id") or node.get("node_id") or node.get("pack_id") or "").strip()
        if not nid:
            raise ValueError(f"nodes[{idx}] is missing a non-empty id")
        if nid in by_id:
            raise ValueError(f"Duplicate node id: {nid!r}")
        by_id[nid] = node
        deps_raw = node.get("depends_on")
        if deps_raw is None:
            deps_by_id[nid] = []
        elif isinstance(deps_raw, (list, tuple)):
            deps_by_id[nid] = [str(d).strip() for d in deps_raw if str(d).strip()]
        else:
            raise ValueError(f"node {nid!r} 'depends_on' must be a list or tuple")

    if not by_id:
        return []

    in_degree: dict[str, int] = {nid: 0 for nid in by_id}
    children: dict[str, list[str]] = {nid: [] for nid in by_id}
    for nid, deps in deps_by_id.items():
        for dep in deps:
            if dep not in by_id:
                raise ValueError(f"node {nid!r} depends on unknown node id: {dep!r}")
            in_degree[nid] += 1
            children[dep].append(nid)

    frontier = sorted(nid for nid, deg in in_degree.items() if deg == 0)
    layers: list[list[Mapping[str, Any]]] = []
    visited: set[str] = set()
    while frontier:
        layers.append([by_id[nid] for nid in frontier])
        next_frontier: list[str] = []
        for nid in frontier:
            visited.add(nid)
            for child in children[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_frontier.append(child)
        frontier = sorted(next_frontier)

    # Fail closed if any nodes were not reached (dependency cycle).
    remaining = [nid for nid in by_id if nid not in visited]
    if remaining:
        raise graphlib.CycleError(
            f"Dependency cycle detected among nodes: {sorted(remaining)}",
            sorted(remaining),
        )
    return layers


def format_use_smartscript_redirect(redirect: Mapping[str, Any]) -> str:
    """Render an inline ``[USE-SMARTSCRIPT]`` redirect line from a redirect dict."""
    msg = redirect.get("message")
    if isinstance(msg, str) and msg.startswith("[USE-SMARTSCRIPT]"):
        return msg
    sid = str(redirect.get("smartscript_id") or "unknown")
    gear_mix = str(redirect.get("gear_mix") or "S0+S1+S2")
    invocation = str(redirect.get("suggested_invocation") or f"fractalpus smartscript run {sid}")
    occurrences = int(redirect.get("occurrences") or 1)
    depot_ref = str(redirect.get("depot_ref") or f"depot://fractalpus/{sid}@v1")
    return (
        f"[USE-SMARTSCRIPT] Repeated raw command ({occurrences}x) matches "
        f"3-Gear SmartScript '{sid}' [{gear_mix}]. Invoke: {invocation} ({depot_ref})"
    )


__all__ = [
    "check_markdown_fences",
    "compute_oldest_verified_fix_missing",
    "compute_readiness_and_blockers",
    "compute_unreleased_user_facing_age",
    "format_release_status_summary",
    "format_use_smartscript_redirect",
    "is_safe_artifact_filename",
    "lower_step_to_depot_expr",
    "normalize_tag_version",
    "parse_commits",
    "parse_sha256sums",
    "require_finite_float",
    "resolve_native_blood_asset_name",
    "tokenize_goal_text",
    "topo_layers_from_nodes",
    "utc_now_iso",
    "validate_save_slug",
]
