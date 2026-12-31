"""Pure-stdlib Python bridge for the Pure-Blood S0 `pr_queue_rank_s0` binary.

Provides strict behavioral parity fallback when the compiled native binary is
unavailable, with zero third-party dependencies and zero console popups on Windows.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_BINARY_NAME = "pr_queue_rank_s0.exe" if sys.platform == "win32" else "pr_queue_rank_s0"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _normalize_glob(pattern: str) -> str:
    return pattern.replace("\\", "/")


def globs_overlap(a: str, b: str) -> bool:
    """Return True iff there exists a string matched by both glob patterns `a` and `b`.

    Supports exact paths as well as `*`, `**`, and `?` wildcards, normalizing
    backslashes to forward slashes to match `pr_queue_rank_s0`.
    """
    if a == b:
        return True
    ab = _normalize_glob(a)
    bb = _normalize_glob(b)
    m, n = len(ab), len(bb)
    cols = n + 1
    dp = [False] * ((m + 1) * cols)
    dp[m * cols + n] = True

    for i in range(m, -1, -1):
        for j in range(n, -1, -1):
            if i == m and j == n:
                continue
            matched = False
            if i < m and ab[i] == "*" and (dp[(i + 1) * cols + j] or (j < n and dp[i * cols + (j + 1)])):
                matched = True
            if not matched and j < n and bb[j] == "*" and (dp[i * cols + (j + 1)] or (i < m and dp[(i + 1) * cols + j])):
                matched = True
            if not matched and i < m and j < n and (ab[i] == "?" or bb[j] == "?" or ab[i] == bb[j]):
                matched = dp[(i + 1) * cols + (j + 1)]
            dp[i * cols + j] = matched
    return dp[0]


def _normalize_pr_input(item: Mapping[str, Any]) -> dict[str, Any]:
    raw_files = item.get("files") or ()
    return {
        "pr_number": int(item.get("pr_number", 0)),
        "priority": int(item.get("priority", 0)),
        "age_seconds": int(item.get("age_seconds", 0)),
        "ci_green": bool(item.get("ci_green", True)),
        "risk_score": int(item.get("risk_score", 0)),
        "files": [str(f) for f in raw_files],
    }


def _files_conflict(a_files: Sequence[str], b_files: Sequence[str]) -> bool:
    return any(globs_overlap(af, bf) for af in a_files for bf in b_files)


def _rank_pr_queue_python(prs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    sorted_prs = sorted(
        prs,
        key=lambda pr: (
            0 if pr["ci_green"] else 1,
            -pr["priority"],
            pr["risk_score"],
            -pr["age_seconds"],
            pr["pr_number"],
        ),
    )

    ranked_order: list[int] = []
    waves: list[list[int]] = []
    wave_files: list[list[str]] = []
    deferred_prs: list[dict[str, Any]] = []

    for pr in sorted_prs:
        ranked_order.append(pr["pr_number"])
        placed_wave = -1
        for w_idx, w_files in enumerate(wave_files):
            if not _files_conflict(pr["files"], w_files):
                placed_wave = w_idx
                break
        if placed_wave >= 0:
            waves[placed_wave].append(pr["pr_number"])
            wave_files[placed_wave].extend(pr["files"])
            if placed_wave > 0:
                deferred_prs.append(pr)
        else:
            waves.append([pr["pr_number"]])
            wave_files.append(list(pr["files"]))
            if len(waves) > 1:
                deferred_prs.append(pr)

    selected = list(waves[0]) if waves else []
    deferred: list[dict[str, Any]] = []
    if wave_files:
        wave0_files = wave_files[0]
        for pr in deferred_prs:
            overlaps = sorted({f for f in pr["files"] if any(globs_overlap(f, wf) for wf in wave0_files)})
            deferred.append({"pr_number": pr["pr_number"], "overlap": overlaps})

    return {
        "ok": True,
        "backend": "python_fallback",
        "ranked_order": ranked_order,
        "selected": selected,
        "deferred": deferred,
        "waves": waves,
        "error": "",
        "error_code": "",
    }


def find_pr_queue_rank_binary() -> Path | None:
    """Locate the compiled `pr_queue_rank_s0` binary if installed or built locally."""
    env_override = os.environ.get("PR_QUEUE_RANK_S0_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate

    on_path = shutil.which(_BINARY_NAME)
    if on_path:
        return Path(on_path)

    repo_root = Path(__file__).resolve().parents[2]
    local_candidates = (
        repo_root / "fractalpus-native" / "pr_queue_rank_s0" / "build" / _BINARY_NAME,
        repo_root / "fractalpus-native" / "target" / "release" / _BINARY_NAME,
    )
    for path in local_candidates:
        if path.is_file():
            return path
    return None


def rank_pr_queue(
    prs: Sequence[Mapping[str, Any]],
    *,
    prefer_native: bool = True,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Rank PR candidates and partition them into file/glob-disjoint merge-train waves."""
    normalized = [_normalize_pr_input(item) for item in prs]
    if prefer_native:
        binary = find_pr_queue_rank_binary()
        if binary is not None:
            payload = json.dumps({"prs": normalized})
            try:
                proc = subprocess.run(
                    [str(binary), "rank"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError):
                proc = None
            if proc is not None and proc.returncode == 0 and proc.stdout.strip():
                try:
                    data = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    data = None
                if isinstance(data, dict) and data.get("ok") is True:
                    return data

    return _rank_pr_queue_python(normalized)
