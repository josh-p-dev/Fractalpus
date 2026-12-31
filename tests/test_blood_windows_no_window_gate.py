"""Static regression gate for Windows no-window subprocess invariants in Blood native crates.

Enforces three invariants across ``fractalpus-native/``:
1. No unguarded ``std.sys.command(``, ``std.sys.Command {``, ``std.sys.Process.run``,
   ``std.sys.spawn_stdin``, ``std.sys.spawn_io``, or ``std.sys.run_bytes`` in
   Windows-reachable non-test ``.blood`` runtime code (outside ``sys_ffi/lib.blood``,
   POSIX-only branches, or explicit ``// blood-no-window: allow(...)`` annotations).
2. No ``DETACHED_PROCESS`` (``0x00000008`` or ``0x09000008``) combined with
   ``CREATE_NO_WINDOW`` in any ``.blood`` or ``.c`` file under ``fractalpus-native/``
   (excluding explicit bit-strip expressions such as
   ``flags &= ~(DWORD)(DETACHED_PROCESS | CREATE_NEW_CONSOLE);``).
3. ``fractalpus-native/sys_ffi/c/sys_win32.c`` exports ``fp_sys_run_silent`` and
   sets ``CREATE_NO_WINDOW``, ``STARTF_USESHOWWINDOW``, ``SW_HIDE``, and
   ``STARTF_USESTDHANDLES``.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
SYS_WIN32_C = NATIVE_ROOT / "sys_ffi" / "c" / "sys_win32.c"

_ALLOW_MARKER_RE = re.compile(r"//\s*blood-no-window:\s*allow\([^)]+\)")

_FORBIDDEN_STD_PROCESS_RE = re.compile(
    r"\bstd\.sys\.(?:command\s*\(|Command\s*\{|Process\.run(?:_status)?\b|spawn_stdin\b|spawn_io\b|run_bytes\b)"
)

_POSIX_GUARD_RE = re.compile(
    r"std\.os\.target\(\)\s*(?:is\s*\.(?:Linux|MacOs|MacOS|Posix|Unix)|!=\s*\.Windows)"
    r"|!(?:std\.os\.target\(\)\s*is\s*\.Windows)"
)

_DETACHED_FLAG_RE = re.compile(r"\bDETACHED_PROCESS\b|0x0*00000008\b|0x0*09000008\b", re.IGNORECASE)
_DETACHED_STRIP_RE = re.compile(r"&=\s*~\s*\(?[^;\n]*DETACHED_PROCESS")
_CREATE_NO_WINDOW_RE = re.compile(r"\bCREATE_NO_WINDOW\b|0x0*08000000\b", re.IGNORECASE)


def _is_test_blood_file(path: Path) -> bool:
    name = path.name
    if name in {"tests.blood", "test.blood"} or name.endswith(("_tests.blood", "_test.blood")):
        return True
    rel_parts = set(path.relative_to(NATIVE_ROOT).parts)
    return bool(rel_parts & {"tests", "neg_compile_test", "verify_proofs"})


def _strip_line_comment(line: str) -> str:
    idx = line.find("//")
    return line if idx < 0 else line[:idx]


_TEST_BLOCK_RE = re.compile(r'^\s*test\s+"')


def _scan_windows_reachable_std_process(path: Path) -> list[str]:
    """Return violation messages for unguarded std.sys process calls in ``path``."""
    rel = path.relative_to(NATIVE_ROOT).as_posix()
    if rel == "sys_ffi/lib.blood":
        return []

    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    violations: list[str] = []

    brace_depth = 0
    posix_branch_depth: int | None = None
    test_block_depth: int | None = None

    for lineno, raw_line in enumerate(lines, start=1):
        code = _strip_line_comment(raw_line)
        prev_line = lines[lineno - 2] if lineno >= 2 else ""

        if test_block_depth is None and _TEST_BLOCK_RE.match(code):
            test_block_depth = brace_depth + 1

        if posix_branch_depth is None and _POSIX_GUARD_RE.search(code):
            posix_branch_depth = brace_depth + 1

        if _FORBIDDEN_STD_PROCESS_RE.search(code):
            allowed = bool(
                _ALLOW_MARKER_RE.search(raw_line)
                or _ALLOW_MARKER_RE.search(prev_line)
                or (posix_branch_depth is not None and brace_depth >= posix_branch_depth)
                or (test_block_depth is not None and brace_depth >= test_block_depth)
            )
            if not allowed:
                violations.append(f"{rel}:{lineno}: {raw_line.strip()}")

        brace_depth += code.count("{") - code.count("}")
        if posix_branch_depth is not None and brace_depth < posix_branch_depth:
            posix_branch_depth = None
        if test_block_depth is not None and brace_depth < test_block_depth:
            test_block_depth = None

    return violations


def test_no_unguarded_std_sys_process_in_blood_runtime() -> None:
    """All Windows-reachable Blood runtime code must route subprocesses through sys_ffi.run_silent."""
    assert NATIVE_ROOT.is_dir(), f"Missing native root: {NATIVE_ROOT}"
    violations: list[str] = []
    for path in sorted(NATIVE_ROOT.rglob("*.blood")):
        if _is_test_blood_file(path):
            continue
        violations.extend(_scan_windows_reachable_std_process(path))

    assert not violations, (
        "Found unguarded std.sys process calls in Windows-reachable Blood runtime code "
        "(route through sys_ffi.run_silent or add explicit // blood-no-window: allow(...)):\n"
        + "\n".join(violations)
    )


def test_no_detached_process_combined_with_create_no_window() -> None:
    """DETACHED_PROCESS must never be combined with CREATE_NO_WINDOW in .blood or .c files."""
    assert NATIVE_ROOT.is_dir(), f"Missing native root: {NATIVE_ROOT}"
    violations: list[str] = []

    for ext in ("*.blood", "*.c"):
        for path in sorted(NATIVE_ROOT.rglob(ext)):
            rel = path.relative_to(NATIVE_ROOT).as_posix()
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for lineno, raw_line in enumerate(lines, start=1):
                code = _strip_line_comment(raw_line)
                if not _DETACHED_FLAG_RE.search(code):
                    continue
                if _DETACHED_STRIP_RE.search(code):
                    continue
                if _ALLOW_MARKER_RE.search(raw_line):
                    continue
                # 0x09000008 is CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                # or DETACHED_PROCESS | CREATE_NO_WINDOW; also flag any line combining both flags.
                if "0x09000008" in code.lower() or _CREATE_NO_WINDOW_RE.search(code):
                    violations.append(f"{rel}:{lineno}: {raw_line.strip()}")

    assert not violations, (
        "DETACHED_PROCESS combined with CREATE_NO_WINDOW is forbidden on Windows:\n"
        + "\n".join(violations)
    )


def test_sys_win32_c_exports_hidden_silent_runner() -> None:
    """sys_win32.c must implement fp_sys_run_silent with hidden-window + redirected stdio flags."""
    assert SYS_WIN32_C.is_file(), f"Missing {SYS_WIN32_C}"
    text = SYS_WIN32_C.read_text(encoding="utf-8", errors="replace")
    required_tokens = (
        "fp_sys_run_silent",
        "CREATE_NO_WINDOW",
        "STARTF_USESHOWWINDOW",
        "SW_HIDE",
        "STARTF_USESTDHANDLES",
    )
    missing = [tok for tok in required_tokens if tok not in text]
    assert not missing, f"{SYS_WIN32_C} is missing required silent-exec symbols/flags: {missing}"
