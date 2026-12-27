"""MG09 native Blood subcrates workspace, safety, and live parity tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
WORKSPACE_BLOOD = NATIVE_ROOT / "workspace.blood"

MG09_SUBCRATES: tuple[str, ...] = (
    "mcp/federation",
    "memory/verify",
    "smartscripts/miner",
    "smartscripts/packs",
    "smartscripts/verify_proofs",
)

SECURE_MAP_REQUIRED_SUBCRATES: tuple[str, ...] = (
    "mcp/federation",
    "smartscripts/miner",
    "smartscripts/packs",
)

PLANTED_MUTANT_VERIFY_SUBCRATES: tuple[str, ...] = (
    "mcp/federation",
    "memory/verify",
    "smartscripts/verify_proofs",
)

UNAUDITED_CRYPTO_PATTERNS: tuple[str, ...] = (
    "pkg/tls",
    "pkg/jwt",
    "pkg/bls",
    "pkg/kzg",
    "pkg/merkle",
    "pkg/secp256k1",
)

BLOOD_CMD_TIMEOUT_S = 300
BLOOD_PRUNE_TIMEOUT_S = 60


def _strip_blood_comments(text: str) -> str:
    """Strip Blood `//` line comments while preserving string and char literals."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        # Raw string literal: r"..." or r#"..."# (only when not part of an identifier)
        if ch == "r" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
            j = i + 1
            while j < n and text[j] == "#":
                j += 1
            if j < n and text[j] == '"':
                hashes = j - (i + 1)
                closing = '"' + ("#" * hashes)
                out.append(text[i : j + 1])
                i = j + 1
                end = text.find(closing, i)
                if end == -1:
                    out.append(text[i:])
                    return "".join(out)
                out.append(text[i : end + len(closing)])
                i = end + len(closing)
                continue

        # Normal string literal: "..." with backslash escapes
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                sc = text[i]
                out.append(sc)
                i += 1
                if sc == "\\" and i < n:
                    out.append(text[i])
                    i += 1
                elif sc == '"':
                    break
            continue

        # Character literal: 'x' or '\x'
        if ch == "'" and i + 2 < n:
            if nxt == "\\" and i + 3 < n and text[i + 3] == "'":
                out.append(text[i : i + 4])
                i += 4
                continue
            if nxt != "'" and text[i + 2] == "'":
                out.append(text[i : i + 3])
                i += 3
                continue

        # Line comment: // ... (covers /// doc comments too); preserve newline
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _subcrate_blood_files(subcrate: str) -> list[Path]:
    subcrate_dir = NATIVE_ROOT / subcrate
    return sorted(p for p in subcrate_dir.rglob("*.blood") if p.is_file())


def _discover_subcrate_test_files(subcrate: str) -> list[str]:
    return [
        p.relative_to(NATIVE_ROOT).as_posix()
        for p in _subcrate_blood_files(subcrate)
        if p.name == "tests.blood" or p.name.endswith("_tests.blood")
    ]


def _extract_brace_block(text: str, header_pattern: str) -> str | None:
    match = re.search(header_pattern, text)
    if match is None:
        return None
    open_idx = text.find("{", match.start())
    if open_idx == -1:
        return None
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : idx]
    return None


def _read_stripped(path: Path) -> str:
    return _strip_blood_comments(path.read_text(encoding="utf-8"))


def _resolve_blood_binary() -> Path:
    explicit = os.environ.get("BLOOD_BIN", "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            pytest.fail(f"BLOOD_BIN is set to a non-existent or non-file path: {candidate}")
        return candidate

    found = shutil.which("blood")
    if found is None:
        pytest.skip("blood binary not found on PATH and BLOOD_BIN is unset")
    return Path(found)


def _run_blood_command(
    blood_bin: Path,
    db_path: Path,
    args: list[str],
    *,
    timeout: int = BLOOD_CMD_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(blood_bin), "--db", str(db_path), *args],
        cwd=NATIVE_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _format_proc_failure(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    parts = [f"{label} exited with code {proc.returncode}"]
    if stdout:
        parts.append(f"stdout:\n{stdout}")
    if stderr:
        parts.append(f"stderr:\n{stderr}")
    return "\n".join(parts)


def test_strip_blood_comments_preserves_strings_and_strips_line_comments() -> None:
    sample = "\n".join(
        [
            "// Zero std.Unsafe in line comment",
            "/// Zero std.Unsafe in doc comment",
            'let url = "https://example.com//not-a-comment"',
            'let esc = "quote \\" // still string"',
            'let raw = r"raw \\// still string"',
            'let raw_hash = r#"raw "quoted" // still string"#',
            "let ok = 1 // trailing comment std.Unsafe",
        ]
    )
    stripped = _strip_blood_comments(sample)
    assert "std.Unsafe" not in stripped
    assert 'let url = "https://example.com//not-a-comment"' in stripped
    assert 'let esc = "quote \\" // still string"' in stripped
    assert 'let raw = r"raw \\// still string"' in stripped
    assert 'let raw_hash = r#"raw "quoted" // still string"#' in stripped
    assert "let ok = 1 " in stripped


def test_mg09_subcrates_registered_in_workspace_with_valid_manifests() -> None:
    assert WORKSPACE_BLOOD.is_file(), f"Missing workspace manifest: {WORKSPACE_BLOOD}"
    ws_text = _read_stripped(WORKSPACE_BLOOD)
    members_match = re.search(r"\bmembers\s*:\s*\[(.*?)\]", ws_text, flags=re.DOTALL)
    assert members_match is not None, "workspace.blood missing members: [...] list"
    members = set(re.findall(r'"([^"]+)"', members_match.group(1)))

    missing_members = [s for s in MG09_SUBCRATES if s not in members]
    assert not missing_members, f"MG09 subcrates missing from workspace.blood: {missing_members}"

    for subcrate in MG09_SUBCRATES:
        pkg_path = NATIVE_ROOT / subcrate / "package.blood"
        assert pkg_path.is_file(), f"Missing package.blood for {subcrate}: {pkg_path}"
        pkg_text = _read_stripped(pkg_path)
        assert re.search(r"\bPackage\s*\{", pkg_text), f"{subcrate}/package.blood missing `Package {{`"
        assert re.search(r'\bname\s*:\s*"[^"]+"', pkg_text), (
            f"{subcrate}/package.blood missing non-empty `name: \"...\"` field"
        )


def test_mg09_subcrates_zero_unsafe_and_zero_unaudited_crypto() -> None:
    unsafe_hits: list[str] = []
    crypto_hits: list[str] = []

    for subcrate in MG09_SUBCRATES:
        files = _subcrate_blood_files(subcrate)
        assert files, f"No .blood files found under {subcrate}"
        for path in files:
            rel = path.relative_to(NATIVE_ROOT).as_posix()
            stripped = _read_stripped(path)
            if "std.Unsafe" in stripped:
                unsafe_hits.append(rel)
            for pattern in UNAUDITED_CRYPTO_PATTERNS:
                if pattern in stripped:
                    crypto_hits.append(f"{rel}: {pattern}")

    assert not unsafe_hits, f"Forbidden std.Unsafe usage in comment-stripped code: {unsafe_hits}"
    assert not crypto_hits, f"Unaudited crypto/TLS reference in comment-stripped code: {crypto_hits}"


def test_mg09_subcrates_use_secure_map() -> None:
    missing: list[str] = []
    for subcrate in SECURE_MAP_REQUIRED_SUBCRATES:
        combined = "\n".join(_read_stripped(p) for p in _subcrate_blood_files(subcrate))
        if "std.SecureMap" not in combined:
            missing.append(subcrate)
    assert not missing, f"Expected std.SecureMap usage in comment-stripped code for: {missing}"


def test_mcp_federation_unasked_fail_closed_and_capsule_guards() -> None:
    fed_files = _subcrate_blood_files("mcp/federation")
    combined = "\n".join(_read_stripped(p) for p in fed_files)

    consent_state_body = _extract_brace_block(combined, r"\benum\s+ConsentState\b")
    assert consent_state_body is not None, "mcp/federation missing enum ConsentState"
    assert re.search(r"\bUnasked\b", consent_state_body), "ConsentState must declare Unasked"

    consent_error_body = _extract_brace_block(combined, r"\benum\s+ConsentError\b")
    assert consent_error_body is not None, "mcp/federation missing enum ConsentError"
    assert re.search(r"\bUnasked\b", consent_error_body), "ConsentError must declare Unasked"

    assert re.search(r"\bfail\s+ConsentError\.Unasked\b", combined), (
        "mcp/federation must fail closed with `fail ConsentError.Unasked`"
    )
    assert re.search(r"\blayer\s+unasked_layer\b", combined), (
        "mcp/federation must declare `unasked_layer`"
    )
    assert re.search(r"\bstruct\s+ProofCarryingCapsule\b", combined), (
        "mcp/federation must declare `struct ProofCarryingCapsule`"
    )
    assert re.search(r"\bfn\s+is_forbidden_path\b", combined), (
        "mcp/federation must declare `is_forbidden_path`"
    )
    assert re.search(r"\bfn\s+redact_capsule_fields\b", combined), (
        "mcp/federation must declare `redact_capsule_fields`"
    )


def test_mg09_verify_subcrates_declare_planted_mutant_gates() -> None:
    missing: list[str] = []
    for subcrate in PLANTED_MUTANT_VERIFY_SUBCRATES:
        combined = "\n".join(_read_stripped(p) for p in _subcrate_blood_files(subcrate))
        if "verify.assert_all_break" not in combined:
            missing.append(subcrate)
    assert not missing, f"Missing verify.assert_all_break planted-mutant gate in: {missing}"


def test_mg09_subcrates_have_discovered_test_files() -> None:
    missing = [s for s in MG09_SUBCRATES if not _discover_subcrate_test_files(s)]
    assert not missing, f"Subcrates missing *_tests.blood or tests.blood files: {missing}"


def test_mg09_subcrates_live_blood_parity(tmp_path: Path) -> None:
    blood_bin = _resolve_blood_binary()
    iso_db = tmp_path / "mg09_native_subcrates.db"
    failures: list[str] = []
    prune_error: str | None = None

    try:
        for subcrate in MG09_SUBCRATES:
            test_files = _discover_subcrate_test_files(subcrate)
            if not test_files:
                failures.append(f"{subcrate}: no test files discovered")
                continue

            # 1. check
            try:
                check_proc = _run_blood_command(blood_bin, iso_db, ["check", subcrate])
            except subprocess.TimeoutExpired:
                failures.append(f"{subcrate} check: timed out after {BLOOD_CMD_TIMEOUT_S}s")
            else:
                if check_proc.returncode != 0:
                    failures.append(_format_proc_failure(f"{subcrate} check", check_proc))

            # 2. test
            try:
                test_proc = _run_blood_command(blood_bin, iso_db, ["test", *test_files])
            except subprocess.TimeoutExpired:
                failures.append(f"{subcrate} test: timed out after {BLOOD_CMD_TIMEOUT_S}s")
            else:
                if test_proc.returncode != 0:
                    failures.append(_format_proc_failure(f"{subcrate} test", test_proc))

            # 3. lint --format=json
            try:
                lint_proc = _run_blood_command(
                    blood_bin, iso_db, ["lint", "--format=json", subcrate]
                )
            except subprocess.TimeoutExpired:
                failures.append(f"{subcrate} lint: timed out after {BLOOD_CMD_TIMEOUT_S}s")
            else:
                if lint_proc.returncode != 0:
                    failures.append(_format_proc_failure(f"{subcrate} lint", lint_proc))
                else:
                    try:
                        payload = json.loads(lint_proc.stdout)
                    except json.JSONDecodeError as exc:
                        failures.append(
                            f"{subcrate} lint: invalid JSON output ({exc}):\n{lint_proc.stdout}"
                        )
                    else:
                        expected = {
                            "count": 0,
                            "warnings": 0,
                            "advice": 0,
                            "findings": [],
                            "diagnostics": [],
                        }
                        if not isinstance(payload, dict) or any(
                            k not in payload or payload[k] != v for k, v in expected.items()
                        ):
                            failures.append(
                                f"{subcrate} lint: expected zero findings schema {expected}, "
                                f"got {payload!r}"
                            )
    finally:
        try:
            prune_proc = _run_blood_command(
                blood_bin,
                iso_db,
                ["cache", "prune"],
                timeout=BLOOD_PRUNE_TIMEOUT_S,
            )
            if prune_proc.returncode != 0:
                prune_error = _format_proc_failure("cache prune", prune_proc)
        except (OSError, subprocess.TimeoutExpired) as exc:
            prune_error = f"cache prune failed: {exc}"

    if failures:
        if prune_error:
            failures.append(f"(teardown) {prune_error}")
        raise AssertionError("MG09 live Blood parity failures:\n\n" + "\n\n".join(failures))
    if prune_error:
        raise AssertionError(prune_error)
