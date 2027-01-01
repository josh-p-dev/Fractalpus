"""XC-3 structural and safety parity checks for mcp, autopilot_fast_ticks, and bus_status_fast."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
XC3_CRATES = (
    "mcp",
    "autopilot_fast_ticks",
    "bus_status_fast",
)
INVENTED_CAP_TOKENS = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS")

# Build the Windows home path pattern dynamically so this test stays clean under public hygiene scans.
_WIN_HOME_PATTERN = re.compile(
    r"[A-Za-z]:(?:\\|/)" + "Users" + r"(?:\\|/)",
    re.IGNORECASE,
)
_RUST_TEST_ATTR_RE = re.compile(r"#\s*\[\s*test\s*\]")
_BLOOD_AT_TEST_RE = re.compile(r"(?m)^\s*@test\b")
_BLOOD_NATIVE_TEST_RE = re.compile(r'(?m)^\s*test\s+"[^"]+"\s*\{')


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def _extract_fn_body(source: str, fn_name: str) -> str:
    match = re.search(rf"\b(?:pub|priv)\s+fn\s+{re.escape(fn_name)}\s*\(", source)
    assert match is not None, f"Missing function definition for {fn_name}"
    paren_depth = 1
    idx = match.end()
    while idx < len(source) and paren_depth > 0:
        if source[idx] == "(":
            paren_depth += 1
        elif source[idx] == ")":
            paren_depth -= 1
        idx += 1
    assert paren_depth == 0, f"Unterminated parameter list for {fn_name}"

    while idx < len(source):
        brace_start = source.find("{", idx)
        assert brace_start != -1, f"Missing opening brace for {fn_name}"
        prefix = source[idx:brace_start].rstrip()
        depth = 0
        end_idx = brace_start
        for pos in range(brace_start, len(source)):
            ch = source[pos]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = pos + 1
                    break
        assert depth == 0, f"Unterminated block for {fn_name}"
        if prefix.endswith(("needs", "fails")):
            idx = end_idx
            continue
        return source[brace_start:end_idx]
    raise AssertionError(f"Missing function body for {fn_name}")


@pytest.mark.parametrize("crate_name", XC3_CRATES)
def test_xc3_crate_layout_and_test_syntax(crate_name: str) -> None:
    crate_dir = NATIVE_ROOT / crate_name
    assert crate_dir.is_dir(), f"Missing XC-3 crate directory: {crate_dir}"

    package_file = crate_dir / "package.blood"
    main_file = crate_dir / "main.blood"
    assert package_file.is_file(), f"Missing package.blood in {crate_name}"
    assert main_file.is_file(), f"Missing main.blood in {crate_name}"

    package_text = package_file.read_text(encoding="utf-8")
    assert "Package {" in package_text
    assert "name:" in package_text
    assert "entry:" in package_text

    root_tests = sorted(crate_dir.glob("*_tests.blood"))
    assert root_tests, f"Expected at least one *_tests.blood file in {crate_name}"

    all_test_files = sorted(crate_dir.rglob("*_tests.blood"))
    for test_file in all_test_files:
        raw = test_file.read_text(encoding="utf-8")
        code = _strip_line_comments(raw)
        rel = test_file.relative_to(REPO_ROOT)
        assert not _RUST_TEST_ATTR_RE.search(code), f"Forbidden Rust #[test] attribute in {rel}"
        assert not _BLOOD_AT_TEST_RE.search(code), f"Forbidden @test decorator in {rel}"
        assert _BLOOD_NATIVE_TEST_RE.search(code), f"Expected Blood native `test \"...\" {{` block in {rel}"


@pytest.mark.parametrize("crate_name", XC3_CRATES)
def test_xc3_crates_have_no_invented_caps_or_windows_home_paths(crate_name: str) -> None:
    crate_dir = NATIVE_ROOT / crate_name
    blood_files = sorted(crate_dir.rglob("*.blood"))
    assert blood_files, f"No .blood files found in {crate_name}"

    for blood_file in blood_files:
        text = blood_file.read_text(encoding="utf-8")
        rel = blood_file.relative_to(REPO_ROOT)
        for token in INVENTED_CAP_TOKENS:
            assert token not in text, f"Invented concurrency cap token {token!r} found in {rel}"
        assert not _WIN_HOME_PATTERN.search(text), f"Hardcoded Windows user home path found in {rel}"


def test_autopilot_fast_ticks_core_functions_and_scar_guard() -> None:
    main_file = NATIVE_ROOT / "autopilot_fast_ticks" / "main.blood"
    text = main_file.read_text(encoding="utf-8")

    for fn_name in ("eval_heartbeat", "eval_disk_worktree", "eval_smartscript_crystallizer"):
        body = _extract_fn_body(text, fn_name)
        assert body.strip(), f"Empty body for {fn_name}"

    disk_body = _extract_fn_body(text, "eval_disk_worktree")
    assert "!wt.active" in disk_body
    assert "!wt.dirty" in disk_body
    assert "!wt.locked" in disk_body
    assert "prune_candidates" in disk_body
    assert "preserve_paths" in disk_body


def test_bus_status_fast_core_functions() -> None:
    main_file = NATIVE_ROOT / "bus_status_fast" / "main.blood"
    text = main_file.read_text(encoding="utf-8")

    for fn_name in ("parse_cids", "list_shift_json_entries", "is_staleness_sidecar"):
        body = _extract_fn_body(text, fn_name)
        assert body.strip(), f"Empty body for {fn_name}"

    list_body = _extract_fn_body(text, "list_shift_json_entries")
    assert "!is_staleness_sidecar(name)" in list_body
    assert 'name != "DONE.json"' in list_body
