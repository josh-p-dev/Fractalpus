#!/usr/bin/env python3
"""Shift-Left Blood Adversarial Pre-PR Gate (`scripts/blood_pre_pr_gate.py`).

Fast (<3s) deterministic stdlib Python + optional `blood lint` / `blood check`
gate that inspects changed `.blood`, `.c`, and `.h` files against `origin/main`
and fails closed with exact `file:line` remediation hints BEFORE `gh pr create`.

Catches the 6 recurring Pass-1 Astra defect classes:
1. `unsafe_outside_ffi` — `std.Unsafe` / `unsafe` blocks outside quarantined FFI crates.
2. `silent_unknown_verb_fallthrough` — silent `_ => 0` / `default: return 0` fallthrough
   in CLI or hook dispatchers.
3. `machine_local_path_or_secret` — hardcoded machine-local user/drive paths or
   secret tokens in `.blood`/`.c`/`.h` files.
4. `tdd_theater` — tautological assertions (`assert(true)`, `assert_eq(0, 0)`) or
   empty test functions without real assertions.
5. `windows_path_traversal_gap` — path normalization/guard helpers checking `/` or `../`
   without also handling Windows `\\` / `..\\` separators.
6. `blood_lint_warning` — optional `blood lint` / `blood check` diagnostics when
   the `blood` binary is available on PATH.
7. `non_canonical_blood_test_syntax` — accidental Rust `#[test]` attributes or
   non-canonical `pub fn test_*() -> u8` declarations in `.blood` files instead
   of canonical `@test` or `test "..." { ... }` syntax.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

TARGET_EXTENSIONS: frozenset[str] = frozenset({".blood", ".c", ".h"})

# Directories / crate names quarantined for FFI / unsafe code.
QUARANTINED_FFI_SEGMENTS: frozenset[str] = frozenset(
    {"sys_ffi", "ffi", "c_ffi", "native_ffi", "vendor"}
)

# 1. Unsafe outside quarantined FFI
_UNSAFE_USAGE_RE = re.compile(
    r'(?:(?<!\w)@unsafe\b|\b(?:std\.Unsafe|unsafe\s*\{|extern\s+"C"))'
)

# 2. Silent unknown-verb fallthrough in CLI / hooks dispatchers
_DISPATCH_FILE_HINTS: tuple[str, ...] = (
    "cli",
    "hook",
    "dispatch",
    "main",
    "router",
    "command",
    "cmd",
    "subcommand",
)
_SILENT_FALLTHROUGH_RE = re.compile(
    r"(?:_\s*=>\s*(?:\{\s*)?(?:return\s+)?(?:0|Ok\s*\(\s*(?:0|\(\s*\))\s*\)|\(\s*\))(?:\s*;?\s*\})?"
    r"|default\s*:\s*(?:\{\s*)?return\s+0\s*;)",
    re.DOTALL,
)

# 3. Machine-local paths or hardcoded secrets
_WIN_DRIVE_LOCAL_RE = re.compile(
    r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\{1,2}|/)(?:Users|Fractalpus|Projects|Work|home)(?:\\{1,2}|/)[^\s"'`]+"""
)
_POSIX_HOME_LOCAL_RE = re.compile(
    r"""(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9_.-]+/[^\s"'`]+"""
)
_SECRET_LITERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("openai_or_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

# 4. TDD_THEATER patterns
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:tests?/|.*_tests?\.blood$|test_.*\.blood$|.*_tests?\.c$)")
_TAUTOLOGY_RE = re.compile(
    r"\b(?:assert\s*\(\s*true\s*\)"
    r"|assert\s*\(\s*1\s*==\s*1\s*\)"
    r"|assert\s*\(\s*0\s*==\s*0\s*\)"
    r"|assert_eq!?\s*\(\s*0\s*,\s*0\s*\)"
    r"|assert_eq!?\s*\(\s*true\s*,\s*true\s*\)"
    r"|assert_eq!?\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*\1\s*\))"
)
_TEST_FN_DECL_RE = re.compile(
    r'(?:^|(?<=\}))[ \t]*(?:(?P<native>test\s+"(?:\\.|[^"\\])*"\s*(?=\{))'
    r'|@test\b|#\[test\]|(?:pub\s+)?fn\s+test_\w*\s*\()',
    re.MULTILINE,
)
_ASSERT_CALL_RE = re.compile(
    r"\b(?:assert(?:_\w+)?|expect(?:_\w+)?|check_\w+|fail|panic)\s*!?\s*\("
    r"|\bassert\s+(?=[^\s;}])"
)
_TRIVIAL_ASSERTS_RE = re.compile(r"\s*(?:assert(?:\s+true|\s*\(\s*true\s*\))\s*(?:;\s*)?)+")
_COMMENT_OR_STRING_RE = re.compile(
    r'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'', re.DOTALL
)

# 5. Windows backslash / relative traversal gap in path helpers
_PATH_HELPER_FN_RE = re.compile(
    r"\b(?:fn\s+[A-Za-z0-9_]*(?:path|sanitize|normalize|traversal|safe_join|resolve_path|clean_path)[A-Za-z0-9_]*"
    r"|(?:int|bool|char\s*\*|void)\s+[A-Za-z0-9_]*(?:path|sanitize|normalize|traversal|safe_join)[A-Za-z0-9_]*\s*\()"
)
_POSIX_TRAVERSAL_CHECK_RE = re.compile(r"""(?:"\.\./"|'\.\./'|"/"|'/'|contains\s*\(\s*"\.\./")""")
_WIN_SEP_HANDLING_RE = re.compile(r"""(?:\\\\|'\s*\\\\\s*'|"\.\.\\\\"|is_sep|path_sep|replace\s*\(\s*"\\\\")""")

# 7. Non-canonical Blood test syntax (`#[test]` or `pub fn test_*() -> u8`)
_RUST_TEST_ATTR_RE = re.compile(r"(?<!\w)#\[\s*test\s*\]")
_NON_CANONICAL_PUB_TEST_U8_RE = re.compile(
    r"\bpub\s+fn\s+test_\w*\s*\([^)]*\)\s*->\s*u8\b"
)


@dataclass(frozen=True)
class GateFinding:
    rule_id: str
    severity: str
    file: str
    line: int
    message: str
    remediation: str

    def format_line(self) -> str:
        return (
            f"[{self.severity.upper()}][{self.rule_id}] {self.file}:{self.line}: "
            f"{self.message} | Fix: {self.remediation}"
        )


def _is_quarantined_ffi(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    parts = [p for p in norm.split("/") if p]
    for seg in parts[:-1]:
        if seg in QUARANTINED_FFI_SEGMENTS or seg.endswith("_ffi"):
            return True
    stem = Path(norm).stem
    return stem in QUARANTINED_FFI_SEGMENTS or stem.endswith("_ffi")


def _is_dispatch_file(rel_path: str) -> bool:
    lower = rel_path.replace("\\", "/").lower()
    return any(hint in lower for hint in _DISPATCH_FILE_HINTS)


def _is_test_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    return bool(_TEST_FILE_RE.search(norm))


def _is_comment_line(line: str) -> bool:
    s = line.strip()
    return s.startswith(("//", "/*", "*"))


def _strip_comments_preserve_lines(text: str, *, mask_strings: bool = False) -> str:
    """Lex strings and comments together so URLs cannot hide subsequent assertions."""
    def replace(match: re.Match[str]) -> str:
        token = match.group()
        if token.startswith("/"):
            return re.sub(r"[^\n]", " ", token)
        if mask_strings:
            return token[0] + "\n" * token.count("\n") + token[-1]
        return token

    return _COMMENT_OR_STRING_RE.sub(replace, text)


def _scan_file_content(rel_path: str, content: str) -> list[GateFinding]:
    """Scan a single `.blood`/`.c`/`.h` file for the 5 deterministic defect classes."""
    findings: list[GateFinding] = []
    seen_keys: set[tuple[str, str, int]] = set()
    lines = content.splitlines()
    code_no_comments = _strip_comments_preserve_lines(content)
    code_lines = code_no_comments.splitlines()
    ext = Path(rel_path).suffix.lower()
    is_ffi = _is_quarantined_ffi(rel_path)
    is_dispatch = _is_dispatch_file(rel_path)
    is_test = _is_test_file(rel_path)
    test_code = (
        _strip_comments_preserve_lines(content, mask_strings=True)
        if is_test or ext == ".blood"
        else ""
    )
    test_lines = test_code.splitlines()

    def _add(finding: GateFinding) -> None:
        key = (finding.rule_id, finding.file, finding.line)
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(finding)

    # Check 1, 3, 4a (line-level scans)
    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or _is_comment_line(raw_line):
            continue
        code_line = code_lines[idx - 1] if idx - 1 < len(code_lines) else raw_line

        # 1. std.Unsafe / @unsafe / unsafe outside quarantined FFI crates
        if ext == ".blood" and not is_ffi and _UNSAFE_USAGE_RE.search(code_line):
            _add(
                GateFinding(
                    rule_id="unsafe_outside_ffi",
                    severity="error",
                    file=rel_path,
                    line=idx,
                    message="Unsafe/FFI usage detected outside quarantined FFI crate",
                    remediation=(
                        "Move raw FFI/unsafe code into a quarantined `sys_ffi` or `*_ffi` "
                        "crate and expose a safe typed wrapper."
                    ),
                )
            )

        # 3. Machine-local paths or hardcoded secrets
        if _WIN_DRIVE_LOCAL_RE.search(raw_line) or _POSIX_HOME_LOCAL_RE.search(raw_line):
            _add(
                GateFinding(
                    rule_id="machine_local_path_or_secret",
                    severity="error",
                    file=rel_path,
                    line=idx,
                    message="Hardcoded machine-local filesystem path detected",
                    remediation=(
                        "Use relative paths, temp directories, or environment variables "
                        "instead of machine-local user/drive paths."
                    ),
                )
            )
        for secret_kind, secret_re in _SECRET_LITERAL_PATTERNS:
            if secret_re.search(raw_line):
                _add(
                    GateFinding(
                        rule_id="machine_local_path_or_secret",
                        severity="error",
                        file=rel_path,
                        line=idx,
                        message=f"Potential hardcoded secret literal ({secret_kind}) detected",
                        remediation="Remove hardcoded credentials and read secrets from env at runtime.",
                    )
                )

        # 4a. Tautological assertions in test files
        if is_test and _TAUTOLOGY_RE.search(test_lines[idx - 1]):
            _add(
                GateFinding(
                    rule_id="tdd_theater",
                    severity="error",
                    file=rel_path,
                    line=idx,
                    message="Tautological assertion (TDD_THEATER) detected in test",
                    remediation=(
                        "Assert real behavioral invariants and include negative/boundary "
                        "cases instead of constant tautologies."
                    ),
                )
            )

        # 7. Non-canonical Blood test syntax (`#[test]` or `pub fn test_*() -> u8`)
        if ext == ".blood":
            masked_line = test_lines[idx - 1] if idx - 1 < len(test_lines) else code_line
            if _RUST_TEST_ATTR_RE.search(masked_line):
                _add(
                    GateFinding(
                        rule_id="non_canonical_blood_test_syntax",
                        severity="error",
                        file=rel_path,
                        line=idx,
                        message="Accidental Rust `#[test]` attribute detected in `.blood` file",
                        remediation=(
                            "Replace `#[test]` with canonical Blood `@test` or "
                            '`test "name" { ... }` syntax.'
                        ),
                    )
                )
            if _NON_CANONICAL_PUB_TEST_U8_RE.search(masked_line):
                _add(
                    GateFinding(
                        rule_id="non_canonical_blood_test_syntax",
                        severity="error",
                        file=rel_path,
                        line=idx,
                        message="Non-canonical `pub fn test_*() -> u8` declaration detected in `.blood` file",
                        remediation=(
                            "Use canonical Blood `@test` or `test \"name\" { ... }` with real "
                            "assertions instead of returning a `u8` status code."
                        ),
                    )
                )

    # 2. Silent unknown-verb fallthrough in CLI / hooks dispatchers (single & multiline)
    if is_dispatch and not is_test:
        for match in _SILENT_FALLTHROUGH_RE.finditer(code_no_comments):
            line_num = code_no_comments.count("\n", 0, match.start()) + 1
            _add(
                GateFinding(
                    rule_id="silent_unknown_verb_fallthrough",
                    severity="error",
                    file=rel_path,
                    line=line_num,
                    message="Silent unknown-verb/wildcard fallthrough returning success (0 / Ok)",
                    remediation=(
                        "Fail closed on unknown verbs/subcommands by returning a non-zero "
                        "exit code or explicit Err(...) diagnostic."
                    ),
                )
            )

    # 4b. Native Blood tests may also be inline in production modules. Match
    # each body separately, ignoring braces in strings and nested blocks.
    end = 0
    for decl in _TEST_FN_DECL_RE.finditer(test_code):
        if decl.start() < end or not (is_test or decl["native"]):
            continue
        opening = test_code.find("{", decl.end())
        if opening == -1:
            break
        depth = 1
        end = opening + 1
        while depth and end < len(test_code):
            if test_code[end] == "{":
                depth += 1
            elif test_code[end] == "}":
                depth -= 1
            end += 1
        body = test_code[opening + 1 : end - 1]
        # A successful match arm can legitimately say "assert true" when
        # another arm fails. It is theater when it constitutes the whole test.
        if not _ASSERT_CALL_RE.search(body) or _TRIVIAL_ASSERTS_RE.fullmatch(body):
            _add(
                GateFinding(
                    rule_id="tdd_theater",
                    severity="error",
                    file=rel_path,
                    line=test_code.count("\n", 0, decl.start()) + 1,
                    message="Test contains no meaningful assertions (TDD_THEATER)",
                    remediation="Add meaningful behavioral assertions and boundary/error checks.",
                )
            )

    # 5. Windows backslash / relative traversal gap in path helper functions
    if not is_test:
        for idx, raw_line in enumerate(lines, start=1):
            if _is_comment_line(raw_line):
                continue
            if _PATH_HELPER_FN_RE.search(raw_line):
                # Inspect the function body (up to 80 lines or matching closing brace)
                brace_depth = 0
                saw_open = False
                end_idx = min(len(lines), idx - 1 + 80)
                fn_lines: list[str] = []
                for j in range(idx - 1, end_idx):
                    cur = lines[j]
                    fn_lines.append(cur)
                    brace_depth += cur.count("{") - cur.count("}")
                    if "{" in cur:
                        saw_open = True
                    if saw_open and brace_depth <= 0:
                        break
                fn_text = "\n".join(fn_lines)
                if _POSIX_TRAVERSAL_CHECK_RE.search(fn_text) and not _WIN_SEP_HANDLING_RE.search(fn_text):
                    _add(
                        GateFinding(
                            rule_id="windows_path_traversal_gap",
                            severity="error",
                            file=rel_path,
                            line=idx,
                            message="Path helper checks POSIX '/' or '../' without handling Windows '\\\\' separators",
                            remediation=(
                                "Normalize '\\\\' to '/' (or reject both '/' and '\\\\' traversal "
                                "segments) so Windows paths cannot bypass traversal guards."
                            ),
                        )
                    )

    return findings


def _discover_changed_files(repo_root: Path, base_ref: str) -> tuple[list[str], list[GateFinding]]:
    """Return `(changed_files, discovery_errors)` using fail-closed NUL-delimited Git commands."""
    errors: list[GateFinding] = []
    # Verify base_ref resolves to a commit before diffing (fail closed on bad base refs).
    try:
        verify_proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(
            GateFinding(
                rule_id="git_discovery_error",
                severity="error",
                file=str(repo_root),
                line=1,
                message=f"Failed to verify git base ref '{base_ref}': {exc}",
                remediation="Run inside a valid git repository with a resolvable --base ref.",
            )
        )
        return [], errors

    if verify_proc.returncode != 0:
        detail = (verify_proc.stderr or verify_proc.stdout or f"exit {verify_proc.returncode}").strip()
        errors.append(
            GateFinding(
                rule_id="git_discovery_error",
                severity="error",
                file=str(repo_root),
                line=1,
                message=f"Git base ref '{base_ref}' could not be resolved: {detail}",
                remediation="Fetch or pass a valid git ref via `--base <ref>`.",
            )
        )
        return [], errors

    changed: set[str] = set()
    git_cmds = (
        ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=d", "-z", f"{base_ref}...HEAD"],
        ["git", "-C", str(repo_root), "diff", "--cached", "--name-only", "--diff-filter=d", "-z"],
        ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=d", "-z"],
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard", "-z"],
    )
    for cmd in git_cmds:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=_WIN32_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(
                GateFinding(
                    rule_id="git_discovery_error",
                    severity="error",
                    file=str(repo_root),
                    line=1,
                    message=f"Git discovery command failed ({' '.join(cmd[:5])}): {exc}",
                    remediation="Ensure git is available and the repository is healthy.",
                )
            )
            return [], errors

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            errors.append(
                GateFinding(
                    rule_id="git_discovery_error",
                    severity="error",
                    file=str(repo_root),
                    line=1,
                    message=f"Git discovery command returned {proc.returncode}: {detail}",
                    remediation="Fix git repository state or base ref before opening a PR.",
                )
            )
            return [], errors

        if proc.stdout:
            for raw_entry in proc.stdout.split("\0"):
                rel = raw_entry.strip().replace("\\", "/")
                if rel and Path(rel).suffix.lower() in TARGET_EXTENSIONS:
                    changed.add(rel)

    return sorted(changed), errors


def _run_optional_blood_lint(
    repo_root: Path,
    blood_files: Sequence[str],
    *,
    require_blood_lint: bool = False,
    blood_db: Path | str | None = None,
) -> tuple[dict[str, Any], list[GateFinding]]:
    """Run `blood lint --db <iso>` when `blood` CLI is available on PATH."""
    if not blood_files:
        return {"status": "skipped", "reason": "no_blood_files"}, []

    blood_bin = shutil.which("blood")
    if not blood_bin:
        if require_blood_lint:
            return (
                {"status": "missing", "reason": "blood_binary_not_found"},
                [
                    GateFinding(
                        rule_id="blood_lint_warning",
                        severity="error",
                        file=blood_files[0],
                        line=1,
                        message="`blood` CLI binary not found on PATH (--require-blood-lint set)",
                        remediation="Install the Blood toolchain or run inside a Blood-enabled environment.",
                    )
                ],
            )
        return {"status": "skipped", "reason": "blood_binary_not_found"}, []

    findings: list[GateFinding] = []
    # Find unique crate roots (directories containing package.blood) or lint files directly
    targets: list[str] = []
    seen_roots: set[Path] = set()
    for rel in blood_files:
        p = (repo_root / rel).resolve()
        crate_root: Path | None = None
        for anc in (p.parent, *p.parents):
            if (anc / "package.blood").is_file():
                crate_root = anc
                break
            if anc == repo_root.resolve():
                break
        if crate_root is not None:
            if crate_root not in seen_roots:
                seen_roots.add(crate_root)
                targets.append(str(crate_root))
        else:
            targets.append(str(p))

    ran_cmds: list[list[str]] = []
    temp_db_ctx: tempfile.TemporaryDirectory[str] | None = None
    if blood_db is not None and str(blood_db).strip():
        db_path = Path(str(blood_db)).expanduser().resolve()
        db_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        temp_db_ctx = tempfile.TemporaryDirectory(prefix="blood_pre_pr_db_")
        db_path = Path(temp_db_ctx.name) / "isolated.db"

    try:
        for target in targets:
            cmd = [blood_bin, "lint", "--db", str(db_path), target]
            ran_cmds.append(cmd)
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    creationflags=_WIN32_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                findings.append(
                    GateFinding(
                        rule_id="blood_lint_warning",
                        severity="error",
                        file=target,
                        line=1,
                        message=f"`blood lint` failed to execute: {exc}",
                        remediation="Run `blood lint --db <iso>` locally and resolve diagnostics before opening a PR.",
                    )
                )
                continue
            combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
            if proc.returncode != 0 or re.search(r"\b(?:warning|error)\b", combined, re.IGNORECASE):
                first_line = combined.splitlines()[0][:200] if combined else f"exit code {proc.returncode}"
                findings.append(
                    GateFinding(
                        rule_id="blood_lint_warning",
                        severity="error",
                        file=target,
                        line=1,
                        message=f"`blood lint` reported diagnostic: {first_line}",
                        remediation="Run `blood lint --db <iso>` and fix all warnings/errors before `gh pr create`.",
                    )
                )
    finally:
        if temp_db_ctx is not None:
            temp_db_ctx.cleanup()

    return {
        "status": "failed" if findings else "passed",
        "binary": blood_bin,
        "blood_db": str(db_path),
        "commands": ran_cmds,
    }, findings


def run_blood_pre_pr_gate(
    repo_root: Path,
    *,
    base_ref: str = "origin/main",
    files: Sequence[str] | None = None,
    run_blood_lint: bool = True,
    require_blood_lint: bool = False,
    blood_db: Path | str | None = None,
) -> dict[str, Any]:
    """Run the Shift-Left Blood Adversarial Pre-PR Gate and return a structured report."""
    root = Path(repo_root).resolve()
    all_findings: list[GateFinding] = []
    if files is not None:
        target_files = sorted(
            {
                str(f).strip().replace("\\", "/")
                for f in files
                if str(f).strip() and Path(str(f)).suffix.lower() in TARGET_EXTENSIONS
            }
        )
    else:
        target_files, discovery_errors = _discover_changed_files(root, base_ref)
        all_findings.extend(discovery_errors)

    for rel in target_files:
        fpath = Path(rel)
        if not fpath.is_absolute():
            fpath = root / rel
        if not fpath.is_file():
            all_findings.append(
                GateFinding(
                    rule_id="unreadable_input",
                    severity="error",
                    file=rel,
                    line=1,
                    message=f"Target file does not exist or is not a regular file: {fpath}",
                    remediation="Ensure all target files exist and are readable before opening a PR.",
                )
            )
            continue
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            all_findings.append(
                GateFinding(
                    rule_id="unreadable_input",
                    severity="error",
                    file=rel,
                    line=1,
                    message=f"Failed to read target file: {exc}",
                    remediation="Fix file permissions/encoding so the gate can inspect the file.",
                )
            )
            continue
        all_findings.extend(_scan_file_content(rel, text))

    blood_files = [f for f in target_files if Path(f).suffix.lower() == ".blood"]
    if run_blood_lint:
        lint_info, lint_findings = _run_optional_blood_lint(
            root,
            blood_files,
            require_blood_lint=require_blood_lint,
            blood_db=blood_db,
        )
        all_findings.extend(lint_findings)
    else:
        lint_info = {"status": "disabled"}

    passed = len(all_findings) == 0
    return {
        "ok": passed,
        "decision": "allow" if passed else "block",
        "repo_root": str(root),
        "base_ref": base_ref,
        "scanned_files": target_files,
        "finding_count": len(all_findings),
        "findings": [asdict(f) for f in all_findings],
        "blood_lint": lint_info,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="blood_pre_pr_gate",
        description="Shift-Left Blood Adversarial Pre-PR Gate for changed .blood/.c/.h files.",
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Git base ref to diff against (default: origin/main)",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository or worktree root directory (default: current directory)",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Explicit file paths to scan instead of git diff discovery",
    )
    parser.add_argument(
        "--blood-db",
        default=None,
        help="Isolated Blood database path for `blood lint --db <path>` (defaults to temp isolated DB)",
    )
    lint_flags = parser.add_mutually_exclusive_group()
    lint_flags.add_argument(
        "--no-blood-lint",
        action="store_true",
        help="Skip optional `blood lint` subprocess check",
    )
    lint_flags.add_argument(
        "--require-blood-lint",
        action="store_true",
        help="Fail closed if the `blood` binary is not on PATH",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout",
    )
    args = parser.parse_args(argv)

    report = run_blood_pre_pr_gate(
        Path(args.repo_root),
        base_ref=args.base,
        files=args.files,
        run_blood_lint=not args.no_blood_lint,
        require_blood_lint=args.require_blood_lint,
        blood_db=args.blood_db,
    )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if report["ok"]:
            print(
                f"[BLOOD-PRE-PR-GATE] PASS: {len(report['scanned_files'])} file(s) scanned, "
                f"0 findings (blood_lint={report['blood_lint'].get('status')})."
            )
        else:
            print(
                f"[BLOOD-PRE-PR-GATE] BLOCK: {report['finding_count']} finding(s) across "
                f"{len(report['scanned_files'])} file(s):"
            )
            for item in report["findings"]:
                f = GateFinding(**item)
                print(f"  - {f.format_line()}")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
