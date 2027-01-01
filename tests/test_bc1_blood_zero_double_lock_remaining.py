"""Regression guard for BC-1 (#8135): zero Blood `.lock.lock` double-suffix calls."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "fractalpus-native" / "hooks"


def test_no_try_inbox_lock_double_suffix_calls() -> None:
    """No Blood hook calls try_inbox_lock(...) with a `.lock`-suffixed argument."""
    blood_files = sorted(
        p for p in HOOKS_DIR.glob("*.blood") if not p.name.endswith("_tests.blood")
    )
    assert blood_files, f"Expected .blood files under {HOOKS_DIR}"

    direct_re = re.compile(r'try_inbox_lock\(\s*"[^"]*\.lock"\s*\)')
    var_assign_re = re.compile(r'let\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"[^"]*\.lock"')
    var_call_re = re.compile(r"try_inbox_lock\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)")

    offenders: list[str] = []
    for path in blood_files:
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for idx, line in enumerate(lines, start=1):
            if direct_re.search(line):
                offenders.append(f"{path.name}:{idx}: direct .lock literal passed to try_inbox_lock")
        lock_vars = {m.group(1) for m in var_assign_re.finditer(text)}
        for idx, line in enumerate(lines, start=1):
            for match in var_call_re.finditer(line):
                if match.group(1) in lock_vars:
                    offenders.append(
                        f"{path.name}:{idx}: .lock-suffixed var {match.group(1)!r} passed to try_inbox_lock"
                    )

    assert not offenders, "Found .lock double-suffix try_inbox_lock call sites:\n" + "\n".join(offenders)


def test_lock_helpers_strip_trailing_lock_suffix_idempotently() -> None:
    """path_lock_sentinel and try_inbox_lock both normalize trailing `.lock` suffixes."""
    dispatchers = (HOOKS_DIR / "dispatchers.blood").read_text(encoding="utf-8")

    assert "priv fn strip_trailing_lock_suffix(" in dispatchers
    assert 'cur.ends_with(".lock")' in dispatchers

    sentinel_match = re.search(
        r"priv fn path_lock_sentinel\(path: str\)[^{]*\{(?P<body>.*?)\n\}",
        dispatchers,
        re.DOTALL,
    )
    assert sentinel_match is not None, "path_lock_sentinel definition missing"
    assert "strip_trailing_lock_suffix(path)" in sentinel_match.group("body")

    lock_match = re.search(
        r"priv fn try_inbox_lock\(path: str\)[^{]*needs\s*\{\s*std\.sys\.Fs\s*\}\s*\{(?P<body>.*?)\n\}",
        dispatchers,
        re.DOTALL,
    )
    assert lock_match is not None, "try_inbox_lock definition missing"
    assert "strip_trailing_lock_suffix(path)" in lock_match.group("body")
    assert "try_lock_path(lock_target" in lock_match.group("body")
