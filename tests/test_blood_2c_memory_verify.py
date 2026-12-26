"""Blood 2C Memory verification suite: static 10-hazard-guard audit, live verify proofs, and negative compile guards."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DIR = REPO_ROOT / "fractalpus-native" / "memory"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

_FORBIDDEN_CODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bstd\.Unsafe\b"), "std.Unsafe"),
)

_FORBIDDEN_IMPORT_OR_CODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bstd\.crypto\b"), "std.crypto"),
    (re.compile(r"pkg/tls"), "pkg/tls"),
    (re.compile(r"pkg/jwt"), "pkg/jwt"),
    (re.compile(r"pkg/merkle"), "pkg/merkle"),
    (re.compile(r"pkg/bls"), "pkg/bls"),
    (re.compile(r"pkg/kzg"), "pkg/kzg"),
    (re.compile(r"pkg/secp256k1"), "pkg/secp256k1"),
)

_SECURE_MAP_RE = re.compile(r"\b(?:std\.SecureMap|decode_secure_map)\b")
_EFFECT_READ_RE = re.compile(r"\b(?:service|effect)\s+MemoryRead\b")
_EFFECT_WRITE_RE = re.compile(r"\b(?:service|effect)\s+MemoryWrite\b")
_EFFECT_ALIAS_RE = re.compile(
    r"\b(?:service|effect)\s+(?:MemoryRead\s*=\s*MemoryWrite|MemoryWrite\s*=\s*MemoryRead)\b"
)
_EFFECT_COMBINED_LINE_RE = re.compile(
    r"\b(?:service|effect)\s+[^\n]*\bMemoryRead\b[^\n]*\bMemoryWrite\b"
    r"|\b(?:service|effect)\s+[^\n]*\bMemoryWrite\b[^\n]*\bMemoryRead\b"
)


def _discover_blood_bin() -> Path | None:
    """Locate the Blood compiler binary without assuming a fixed install path."""
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    db_path: Path,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    """Run a Blood CLI command with an isolated `--db` and guaranteed cache prune."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(blood_bin), *args]
    if "--db" not in args:
        cmd.extend(["--db", str(db_path)])
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        try:
            subprocess.run(
                [str(blood_bin), "cache", "prune", "--db", str(db_path)],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except Exception:
            pass


def _strip_line_comments(text: str) -> str:
    """Strip `//` line comments while preserving `//` inside double-quoted string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut_idx: int | None = None
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "/" and i + 1 < n and line[i + 1] == "/":
                    cut_idx = i
                    break
            i += 1
        out_lines.append(line if cut_idx is None else line[:cut_idx])
    return "\n".join(out_lines)


def _strip_string_literals(text: str) -> str:
    """Blank out double-quoted string literal contents while preserving quotes and line breaks."""
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
                out.append('"')
            elif ch == "\n":
                out.append("\n")
        else:
            if ch == '"':
                in_string = True
                out.append('"')
            else:
                out.append(ch)
    return "".join(out)


def audit_memory_blood_sources(memory_dir: Path) -> list[str]:
    """Run static 10-hazard-guard checks across `.blood` files under `memory_dir`.

    Excludes any file whose path relative to `memory_dir` contains `"neg_compile_test"`.
    Returns a list of human-readable violation strings (`[]` when clean).
    """
    blood_files = [
        path
        for path in sorted(memory_dir.rglob("*.blood"))
        if "neg_compile_test" not in path.relative_to(memory_dir).parts
    ]
    if not blood_files:
        return [f"No .blood files found under {memory_dir}"]

    violations: list[str] = []
    saw_secure_map = False
    read_decls: list[str] = []
    write_decls: list[str] = []

    for path in blood_files:
        rel = path.relative_to(memory_dir).as_posix()
        raw = path.read_text(encoding="utf-8")
        code_no_comments = _strip_line_comments(raw)
        code_no_strings = _strip_string_literals(code_no_comments)

        for pattern, label in _FORBIDDEN_CODE_PATTERNS:
            if pattern.search(code_no_strings):
                violations.append(f"{rel}: forbidden token `{label}`")

        for pattern, label in _FORBIDDEN_IMPORT_OR_CODE_PATTERNS:
            if pattern.search(code_no_comments):
                violations.append(f"{rel}: forbidden crypto/TLS reference `{label}`")

        if _SECURE_MAP_RE.search(code_no_strings):
            saw_secure_map = True

        if _EFFECT_ALIAS_RE.search(code_no_strings) or _EFFECT_COMBINED_LINE_RE.search(
            code_no_strings
        ):
            violations.append(
                f"{rel}: MemoryRead and MemoryWrite must be separate effect declarations"
            )

        if _EFFECT_READ_RE.search(code_no_strings):
            read_decls.append(rel)
        if _EFFECT_WRITE_RE.search(code_no_strings):
            write_decls.append(rel)

    if not saw_secure_map:
        violations.append(
            "Expected `std.SecureMap` or `decode_secure_map` for HashDoS-safe JSON parsing"
        )
    if not read_decls:
        violations.append(
            "Missing required `service MemoryRead` / `effect MemoryRead` declaration"
        )
    if not write_decls:
        violations.append(
            "Missing required `service MemoryWrite` / `effect MemoryWrite` declaration"
        )

    return violations


# ---------------------------------------------------------------------------
# 1. Static 10-Hazard-Guard Audit (no Blood binary required)
# ---------------------------------------------------------------------------


def test_static_10_hazard_guard_audit() -> None:
    if not MEMORY_DIR.is_dir():
        pytest.skip("fractalpus-native/memory/ not yet merged")
    violations = audit_memory_blood_sources(MEMORY_DIR)
    assert violations == [], "Hazard-guard violations:\n" + "\n".join(violations)


def _write_clean_memory_tree(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "effects.blood").write_text(
        "effect MemoryRead { fn read_item(key: str) -> str }\n"
        "effect MemoryWrite { fn write_item(key: str, val: str) -> () }\n",
        encoding="utf-8",
    )
    (root / "codec.blood").write_text(
        "fn parse(raw: str) -> std.SecureMap<str, str> {\n"
        "    decode_secure_map(raw)\n"
        "}\n",
        encoding="utf-8",
    )


def test_hazard_guard_auditor_catches_violations(tmp_path: Path) -> None:
    # 1. Clean tree passes (effect syntax)
    clean = tmp_path / "clean"
    _write_clean_memory_tree(clean)
    assert audit_memory_blood_sources(clean) == []

    # 1b. Clean tree passes (Blood `pub service` syntax)
    clean_service = tmp_path / "clean_service"
    clean_service.mkdir(parents=True, exist_ok=True)
    (clean_service / "effects.blood").write_text(
        "pub service MemoryRead { fn read_item(key: str) -> str }\n"
        "pub service MemoryWrite { fn write_item(key: str, val: str) -> () }\n",
        encoding="utf-8",
    )
    (clean_service / "codec.blood").write_text(
        "fn parse(raw: str) -> std.json.Value {\n"
        "    std.json.decode_secure_map<std.json.Value>(raw)\n"
        "}\n",
        encoding="utf-8",
    )
    assert audit_memory_blood_sources(clean_service) == []

    # 2. neg_compile_test/** is excluded from auditing
    with_neg = tmp_path / "with_neg"
    _write_clean_memory_tree(with_neg)
    neg_dir = with_neg / "neg_compile_test" / "neg_unsafe"
    neg_dir.mkdir(parents=True)
    (neg_dir / "bad.blood").write_text(
        'import "pkg/tls"\nfn boom() { std.Unsafe.raw() }\n',
        encoding="utf-8",
    )
    assert audit_memory_blood_sources(with_neg) == []

    # 3. Line comments mentioning forbidden tokens do not false-positive
    with_comments = tmp_path / "with_comments"
    _write_clean_memory_tree(with_comments)
    (with_comments / "notes.blood").write_text(
        "// Never use std.Unsafe or pkg/tls here\n"
        'fn ok() -> str { "std.Unsafe is banned" }\n',
        encoding="utf-8",
    )
    assert audit_memory_blood_sources(with_comments) == []

    # 4. std.Unsafe in code is caught
    bad_unsafe = tmp_path / "bad_unsafe"
    _write_clean_memory_tree(bad_unsafe)
    (bad_unsafe / "unsafe_use.blood").write_text(
        "fn boom() { std.Unsafe.transmute(1) }\n",
        encoding="utf-8",
    )
    assert any("std.Unsafe" in v for v in audit_memory_blood_sources(bad_unsafe))

    # 5. pkg/tls import inside quotes is caught
    bad_tls = tmp_path / "bad_tls"
    _write_clean_memory_tree(bad_tls)
    (bad_tls / "tls.blood").write_text('import "pkg/tls"\n', encoding="utf-8")
    assert any("pkg/tls" in v for v in audit_memory_blood_sources(bad_tls))

    # 6. std.crypto in code is caught
    bad_crypto = tmp_path / "bad_crypto"
    _write_clean_memory_tree(bad_crypto)
    (bad_crypto / "crypto.blood").write_text(
        "fn hash(x: str) -> str { std.crypto.sha256(x) }\n",
        encoding="utf-8",
    )
    assert any("std.crypto" in v for v in audit_memory_blood_sources(bad_crypto))

    # 7. pkg/jwt import inside quotes is caught
    bad_jwt = tmp_path / "bad_jwt"
    _write_clean_memory_tree(bad_jwt)
    (bad_jwt / "jwt.blood").write_text('import "pkg/jwt"\n', encoding="utf-8")
    assert any("pkg/jwt" in v for v in audit_memory_blood_sources(bad_jwt))

    # 8. Missing SecureMap / decode_secure_map is caught
    no_secure_map = tmp_path / "no_secure_map"
    _write_clean_memory_tree(no_secure_map)
    (no_secure_map / "codec.blood").write_text(
        "fn parse(raw: str) -> str { raw }\n",
        encoding="utf-8",
    )
    assert any("SecureMap" in v for v in audit_memory_blood_sources(no_secure_map))

    # 9. Missing effect MemoryWrite is caught
    no_write = tmp_path / "no_write"
    _write_clean_memory_tree(no_write)
    (no_write / "effects.blood").write_text(
        "effect MemoryRead { fn read_item(key: str) -> str }\n",
        encoding="utf-8",
    )
    assert any("MemoryWrite" in v for v in audit_memory_blood_sources(no_write))

    # 10. Combining/aliasing MemoryRead and MemoryWrite is caught (both effect and service)
    aliased = tmp_path / "aliased"
    _write_clean_memory_tree(aliased)
    (aliased / "effects.blood").write_text(
        "effect MemoryRead = MemoryWrite\n"
        "effect MemoryWrite { fn write_item(key: str, val: str) -> () }\n",
        encoding="utf-8",
    )
    violations = audit_memory_blood_sources(aliased)
    assert any("separate" in v.lower() or "MemoryRead" in v for v in violations)

    aliased_service = tmp_path / "aliased_service"
    aliased_service.mkdir(parents=True, exist_ok=True)
    (aliased_service / "effects.blood").write_text(
        "pub service MemoryRead = MemoryWrite\n"
        "pub service MemoryWrite { fn write_item(key: str, val: str) -> () }\n",
        encoding="utf-8",
    )
    (aliased_service / "codec.blood").write_text(
        "fn parse(raw: str) -> std.SecureMap<str, str> {\n"
        "    decode_secure_map(raw)\n"
        "}\n",
        encoding="utf-8",
    )
    svc_violations = audit_memory_blood_sources(aliased_service)
    assert any("separate" in v.lower() or "MemoryRead" in v for v in svc_violations)


# ---------------------------------------------------------------------------
# 2. Live pkg/verify Formal Proofs + SCAR_CONTRACT Mutant Gate
# ---------------------------------------------------------------------------


def test_blood_bin_verify_formal_proofs_and_mutants(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    verify_dir = MEMORY_DIR / "verify"
    if not verify_dir.is_dir():
        pytest.skip("fractalpus-native/memory/verify/ not yet merged")

    db_path = tmp_path / "blood_db"

    check_res = _run_blood(blood_bin, ["check"], cwd=verify_dir, db_path=db_path)
    assert check_res.returncode == 0, (
        f"blood check failed (rc={check_res.returncode}):\n"
        f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
    )

    lint_res = _run_blood(blood_bin, ["lint"], cwd=verify_dir, db_path=db_path)
    lint_combined = (lint_res.stdout or "") + "\n" + (lint_res.stderr or "")
    assert lint_res.returncode == 0, (
        f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
    )
    assert (
        "0 lint findings" in lint_combined
        or ("warning[" not in lint_combined.lower() and "error[" not in lint_combined.lower())
    ), f"blood lint reported findings:\n{lint_combined}"

    test_res = _run_blood(
        blood_bin, ["test", "--show-output"], cwd=verify_dir, db_path=db_path
    )
    test_combined = (test_res.stdout or "") + "\n" + (test_res.stderr or "")
    assert test_res.returncode == 0, (
        f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
    )
    assert "failed=0" in test_combined, (
        f"Expected 'failed=0' in blood test output:\n{test_combined}"
    )


# ---------------------------------------------------------------------------
# 3. Negative Compile-Time Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ("neg_read_calls_write", "neg_unsafe"))
def test_blood_bin_negative_compile_guards(case: str, tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    case_dir = MEMORY_DIR / "neg_compile_test" / case
    if not case_dir.is_dir():
        pytest.skip(f"fractalpus-native/memory/neg_compile_test/{case} not yet merged")

    db_path = tmp_path / "blood_db"
    res = _run_blood(blood_bin, ["check"], cwd=case_dir, db_path=db_path)
    assert res.returncode != 0, (
        f"Expected negative compile test {case!r} to fail blood check, but it exited 0:\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
