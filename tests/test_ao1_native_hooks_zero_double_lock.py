"""Regression tests proving native Blood hooks never pass ``*.lock`` to ``try_lock_path``.

``std.sys.Fs.try_lock_path(target_path, .Exclusive)`` automatically derives
the sibling sentinel ``<dir>/.<leaf>.lock``. Passing a pre-suffixed ``*.lock``
path produces ``*.lock.lock`` files (AO-1 #8033).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "fractalpus-native" / "hooks"

_LOCK_CALL_RE = re.compile(
    r"\b(?:std\.sys\.Fs\.)?try_lock_path\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,",
)
_SG_RETRY_CALL_RE = re.compile(
    r"\bsg_try_lock_with_retry\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)",
)
_DOT_LOCK_ASSIGN_RE = re.compile(
    r"\blet\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[^\n]*\.lock\b",
)


def _strip_line_comment(line: str) -> str:
    idx = line.find("//")
    return line if idx == -1 else line[:idx]


def _find_double_lock_violations(blood_path: Path) -> list[str]:
    """Return descriptions of any call passing a ``*.lock``-suffixed binding to lock APIs."""
    text = blood_path.read_text(encoding="utf-8")
    lines = [_strip_line_comment(line) for line in text.splitlines()]
    lock_suffixed_vars: set[str] = set()
    for line in lines:
        m = _DOT_LOCK_ASSIGN_RE.search(line)
        if m and '".lock"' not in line and ".ends_with(" not in line:
            var = m.group(1)
            # Only flag bindings whose RHS ends with a .lock path string/template.
            if re.search(r'\.lock["\)]', line):
                lock_suffixed_vars.add(var)

    violations: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        for pattern, fn_name in (
            (_LOCK_CALL_RE, "try_lock_path"),
            (_SG_RETRY_CALL_RE, "sg_try_lock_with_retry"),
        ):
            for match in pattern.finditer(line):
                arg = match.group(1)
                if arg in lock_suffixed_vars:
                    violations.append(
                        f"{blood_path.name}:{lineno}: passes pre-suffixed .lock var "
                        f"{arg!r} to {fn_name}()"
                    )
    return violations


def test_no_native_hook_passes_presuffixed_lock_path_to_try_lock_path() -> None:
    blood_files = sorted(HOOKS_DIR.glob("*.blood"))
    assert blood_files, f"Expected .blood sources under {HOOKS_DIR}"

    all_violations: list[str] = []
    for path in blood_files:
        all_violations.extend(_find_double_lock_violations(path))

    assert all_violations == [], (
        "Found native hook lock calls that produce *.lock.lock files:\n"
        + "\n".join(all_violations)
    )


def test_jit_wal_post_locks_target_wal_path_directly() -> None:
    source = (HOOKS_DIR / "jit_wal_post.blood").read_text(encoding="utf-8")
    assert '"$wal_path.lock"' not in source
    assert "std.sys.Fs.try_lock_path(wal_path, .Exclusive)" in source


def test_staleness_guard_and_tests_lock_target_paths_directly() -> None:
    guard_src = (HOOKS_DIR / "staleness_guard.blood").read_text(encoding="utf-8")
    assert '"$fallback_stem.lock"' not in guard_src
    assert '"$state_path.lock"' not in guard_src
    assert '"$stem.lock"' not in guard_src
    assert "sg_try_lock_with_retry(target_path: str)" in guard_src
    assert "std.sys.Fs.try_lock_path(target_path, .Exclusive)" in guard_src

    tests_src = (HOOKS_DIR / "staleness_guard_tests.blood").read_text(encoding="utf-8")
    assert "fs_exists(sentinel_path)" in tests_src
    assert "!fs_exists(double_lock_path)" in tests_src
