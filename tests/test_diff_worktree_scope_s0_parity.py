"""Behavioral parity and latency tests for diff_scope_s0 and worktree_diff_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

_DIFF_SCOPE_CANDIDATES = (
    _REPO_ROOT / "fractalpus-native" / "diff_scope_s0" / "build" / "debug" / "diff_scope_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "diff_scope_s0" / "build" / "release" / "diff_scope_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "diff_scope_s0" / "build" / "debug" / "diff_scope_s0",
    _REPO_ROOT / "fractalpus-native" / "diff_scope_s0" / "build" / "release" / "diff_scope_s0",
)

_WORKTREE_DIFF_CANDIDATES = (
    _REPO_ROOT / "fractalpus-native" / "worktree_diff_s0" / "build" / "debug" / "worktree_diff_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "worktree_diff_s0" / "build" / "release" / "worktree_diff_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "worktree_diff_s0" / "build" / "debug" / "worktree_diff_s0",
    _REPO_ROOT / "fractalpus-native" / "worktree_diff_s0" / "build" / "release" / "worktree_diff_s0",
)

_CONFLICT_PAIRS = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})


def _find_binary(candidates: tuple[Path, ...]) -> Path | None:
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _normalize_path(raw: str) -> tuple[str, bool]:
    cleaned = raw.strip().replace("\\", "/")
    while "//" in cleaned:
        cleaned = cleaned.replace("//", "/")
    while cleaned.startswith(("./", "/")):
        cleaned = cleaned[2:] if cleaned.startswith("./") else cleaned[1:]
    is_dir_hint = cleaned.endswith("/") and len(cleaned) > 0
    cleaned = cleaned.rstrip("/")
    return cleaned, is_dir_hint


def _segment_matches(pat: str, text: str) -> bool:
    m, n = len(pat), len(text)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if pat[i - 1] == "*":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, m + 1):
        pc = pat[i - 1]
        for j in range(1, n + 1):
            if pc == "*":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif pc == "?" or pc == text[j - 1]:
                dp[i][j] = dp[i - 1][j - 1]
    return dp[m][n]


def _glob_matches_segments(pat_segs: list[str], path_segs: list[str]) -> bool:
    m, n = len(pat_segs), len(path_segs)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if pat_segs[i - 1] == "**":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, m + 1):
        ps = pat_segs[i - 1]
        for j in range(1, n + 1):
            if ps == "**":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif _segment_matches(ps, path_segs[j - 1]):
                dp[i][j] = dp[i - 1][j - 1]
    return dp[m][n]


def _py_check_scope(
    changed_paths: list[str],
    owned_globs: list[str],
    forbidden_globs: list[str] | None = None,
) -> dict[str, Any]:
    def _compile(globs: list[str]) -> list[list[str]]:
        compiled: list[list[str]] = []
        for g in globs:
            ng, is_dir = _normalize_path(g)
            if not ng:
                continue
            segs = [s for s in ng.split("/") if s]
            if is_dir:
                segs.append("**")
            compiled.append(segs)
        return compiled

    owned = _compile(owned_globs)
    forbidden = _compile(forbidden_globs or [])
    in_scope: list[str] = []
    out_of_scope: list[str] = []
    conflicts: list[str] = []

    for raw_p in changed_paths:
        np, _ = _normalize_path(raw_p)
        if not np:
            continue
        p_segs = [s for s in np.split("/") if s]
        if any(_glob_matches_segments(f, p_segs) for f in forbidden):
            conflicts.append(np)
        elif any(_glob_matches_segments(o, p_segs) for o in owned):
            in_scope.append(np)
        else:
            out_of_scope.append(np)

    return {
        "ok": not out_of_scope and not conflicts,
        "backend": "blood_s0",
        "in_scope": in_scope,
        "out_of_scope": out_of_scope,
        "conflicts": conflicts,
    }


def _py_parse_porcelain(raw: str) -> dict[str, Any]:
    staged = modified = untracked = conflicts = total = 0
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line or line.startswith("!!"):
            continue
        total += 1
        if line.startswith("??"):
            untracked += 1
            continue
        if len(line) >= 2:
            x, y = line[0], line[1]
            if x + y in _CONFLICT_PAIRS:
                conflicts += 1
                continue
            if x not in (" ", "?"):
                staged += 1
            if y not in (" ", "?"):
                modified += 1
    return {
        "ok": True,
        "dirty": total > 0,
        "staged_count": staged,
        "modified_count": modified,
        "untracked_count": untracked,
        "conflict_count": conflicts,
        "total_entries": total,
    }


def _py_select_gates(raw: str) -> dict[str, Any]:
    flags = {k: False for k in ("python", "blood", "rust", "ts", "docs", "workflow")}
    file_count = 0
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        p = line.strip().replace("\\", "/")
        if not p:
            continue
        file_count += 1
        base = p.rsplit("/", 1)[-1]
        if p.endswith((".py", ".pyi")) or base == "pyproject.toml":
            flags["python"] = True
        if p.endswith(".blood") or base in ("package.blood", "workspace.blood", "blood-lint.json"):
            flags["blood"] = True
        if p.endswith(".rs") or base in ("Cargo.toml", "Cargo.lock"):
            flags["rust"] = True
        if (
            p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))
            or base in ("package.json", "tsconfig.json")
        ):
            flags["ts"] = True
        if p.endswith((".md", ".rst", ".txt")):
            flags["docs"] = True
        if ".github/workflows/" in p or p.endswith((".yml", ".yaml")):
            flags["workflow"] = True
    gates = [k for k in ("python", "blood", "rust", "ts", "docs", "workflow") if flags[k]]
    return {"ok": True, "gates": gates, "file_count": file_count}


def test_python_reference_diff_scope_edge_cases() -> None:
    clean = _py_check_scope([], ["src/**"], ["secrets/**"])
    assert clean["ok"] is True
    assert clean["in_scope"] == []
    assert clean["out_of_scope"] == []
    assert clean["conflicts"] == []

    mixed = _py_check_scope(
        ["src\\owned\\old.py", "src\\owned\\new.py", "docs\\x.md", "src\\owned\\secret.py", "./", ""],
        ["src/owned/"],
        ["src/owned/secret.py"],
    )
    assert mixed["ok"] is False
    assert mixed["in_scope"] == ["src/owned/old.py", "src/owned/new.py"]
    assert mixed["out_of_scope"] == ["docs/x.md"]
    assert mixed["conflicts"] == ["src/owned/secret.py"]


def test_python_reference_worktree_diff_edge_cases() -> None:
    assert _py_parse_porcelain("")["dirty"] is False
    assert _py_parse_porcelain("!! dist/\r\n\r\n")["dirty"] is False

    renamed_deleted = _py_parse_porcelain(
        "R  old.py -> new.py\r\nD  del.py\r\n D unstaged.py\r\nRM a -> b\r\nUU c.py\r\n?? u.py\r\n"
    )
    assert renamed_deleted == {
        "ok": True,
        "dirty": True,
        "staged_count": 3,
        "modified_count": 2,
        "untracked_count": 1,
        "conflict_count": 1,
        "total_entries": 6,
    }

    gates = _py_select_gates("pkg\\package.blood\r\nweb\\tsconfig.json\r\n.github/workflows/ci.yml\r\n")
    assert gates == {"ok": True, "gates": ["blood", "ts", "workflow"], "file_count": 3}


def test_native_diff_scope_s0_parity_and_latency() -> None:
    binary = _find_binary(_DIFF_SCOPE_CANDIDATES)
    if binary is None:
        pytest.skip("diff_scope_s0 native binary not built in this environment")

    cases = [
        {"op": "check_scope", "changed_paths": [], "owned_globs": ["src/**"], "forbidden_globs": None},
        {
            "op": "check_scope",
            "changed_paths": ["src\\owned\\a.py", "docs/readme.md", "src/owned/secret.py"],
            "owned_globs": ["src/owned/"],
            "forbidden_globs": ["src/owned/secret.py"],
        },
        {
            "op": "check_scope",
            "changed_paths": ["a.py", "b/c.py"],
            "owned_globs": [],
            "forbidden_globs": None,
        },
    ]

    for payload in cases:
        expected = _py_check_scope(
            payload["changed_paths"],
            payload["owned_globs"],
            payload["forbidden_globs"],
        )
        t0 = time.perf_counter()
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode in (0, 1), f"stderr={proc.stderr!r}"
        actual = json.loads(proc.stdout)
        assert actual == expected
        assert elapsed_ms < 5000.0


def test_native_worktree_diff_s0_parity_and_latency() -> None:
    binary = _find_binary(_WORKTREE_DIFF_CANDIDATES)
    if binary is None:
        pytest.skip("worktree_diff_s0 native binary not built in this environment")

    porcelain_samples = [
        "",
        "!! ignored.log\r\n",
        "R  old.py -> new.py\r\nD  del.py\r\n D u.py\r\nRM a -> b\r\nUU c.py\r\n?? n.py\r\n",
    ]
    for sample in porcelain_samples:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [str(binary), "parse-porcelain"],
            input=sample,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        assert json.loads(proc.stdout) == _py_parse_porcelain(sample)
        assert elapsed_ms < 5000.0

    gate_sample = "pkg\\package.blood\r\nrust\\Cargo.toml\r\nweb\\tsconfig.json\r\ntools\\run.py\r\n"
    proc = subprocess.run(
        [str(binary), "select-gates"],
        input=gate_sample,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert json.loads(proc.stdout) == _py_select_gates(gate_sample)
