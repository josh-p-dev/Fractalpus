"""Blood 2C Memory verification suite: static 10-hazard-guard audit, live verify proofs, and negative compile guards."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from blood_2c_support import MEMORY_DIR, blood_workspace

_FORBIDDEN_CODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bstd\.Unsafe\b"), "std.Unsafe"),
    (re.compile(r"\bstd\s*\.\s*Map\b"), "std.Map"),
)
_FIXED_RNG_RE = re.compile(r"\bRandom\s*\.\s*Fixed\b")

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

        if not path.name.endswith("_tests.blood") and _FIXED_RNG_RE.search(code_no_strings):
            violations.append(f"{rel}: forbidden token `Random.Fixed`")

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


def test_map_and_fixed_rng_guards(tmp_path: Path) -> None:
    _write_clean_memory_tree(tmp_path)
    fixed = "provide { std.sys.Random.Fixed } {}"
    (tmp_path / "core_tests.blood").write_text(fixed, encoding="utf-8")
    assert audit_memory_blood_sources(tmp_path) == []
    (tmp_path / "loader.blood").write_text(
        f"{fixed}\nlet unsafe_map = std.Map.new()", encoding="utf-8"
    )
    violations = audit_memory_blood_sources(tmp_path)
    for token in ("std.Map", "Random.Fixed"):
        assert any("loader.blood" in v and token in v for v in violations), violations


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


def _check_package(package: Path, tmp_path: Path, minimum_passed: int) -> None:
    with blood_workspace(package, tmp_path) as run:
        run("check")
        lint = run("lint")
        assert re.search(r"\b0 lint findings\b", lint.stdout + lint.stderr), lint
        tests = run("test", "--show-output")
        output = tests.stdout + "\n" + tests.stderr
        summary = re.search(
            r"\bexecuted=(\d+) passed=(\d+) failed=0 skipped=0 refused=0\b", output
        )
        assert summary, output
        executed, passed = map(int, summary.groups())
        assert executed == passed and passed >= minimum_passed, output


def test_blood_bin_memory_package(tmp_path: Path) -> None:
    _check_package(MEMORY_DIR, tmp_path, minimum_passed=1)


def test_blood_bin_verify_formal_proofs_and_mutants(tmp_path: Path) -> None:
    _check_package(MEMORY_DIR / "verify", tmp_path, minimum_passed=4)


@pytest.mark.parametrize(
    ("case", "effect", "caller", "location", "forbidden", "legal"),
    [
        (
            "neg_read_calls_write", "neg_read_calls_write.MemoryWrite",
            "read_only_calls_write", "18:5",
            'MemoryWrite.write_atomic("k", "v")', 'MemoryRead.read("k") == "v"',
        ),
        ("neg_unsafe", "std.Unsafe", "main", "8:12", " needs { std.Unsafe }", ""),
    ],
)
def test_blood_bin_negative_compile_guards(
    case: str, effect: str, caller: str, location: str, forbidden: str, legal: str,
    tmp_path: Path,
) -> None:
    fixture = MEMORY_DIR / "neg_compile_test" / case
    control = tmp_path / case
    control.mkdir()
    shutil.copyfile(fixture / "package.blood", control / "package.blood")
    source = (fixture / "main.blood").read_text(encoding="utf-8")
    assert forbidden in source
    (control / "main.blood").write_text(source.replace(forbidden, legal), encoding="utf-8")
    with blood_workspace(control, tmp_path) as run:
        run("check")

    with blood_workspace(fixture, tmp_path) as run:
        result = run("check", expected_rc=1)
    output = result.stdout + "\n" + result.stderr
    # Match the effect and location on the same diagnostic. Unsafe also triggers
    # a package-level FFI restriction, which alone does not prove the call fence.
    diagnostic = (
        f"[check] rejected service_wiring: this call needs `{effect}`, "
        "which the enclosing definition does not hold"
    )
    site = f"({case}.{caller}) at main.blood:{location} "
    assert any(
        line.startswith(diagnostic) and site in line for line in output.splitlines()
    ), output
