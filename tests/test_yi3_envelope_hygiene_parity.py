"""Python-vs-Blood S0 parity tests for YI-3 (#7592) envelope_hygiene."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "bus_envelope_lint_s0"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"

_HEADER_FIELDS = ("id", "sender", "recipient", "kind", "priority", "timestamp")
_ID_HEADER_FIELDS = frozenset(("id", "sender", "recipient"))

_SECRET_PATTERNS: tuple[tuple[bytes, str], ...] = (
    (("sk" + "-").encode("ascii"), "sk_token"),
    (("ghp" + "_").encode("ascii"), "ghp_token"),
    (("AK" + "IA").encode("ascii"), "aws_key"),
    (("-----BE" + "GIN ").encode("ascii"), "pem_block"),
    (("Bear" + "er ").encode("ascii"), "bearer_token"),
)

_WINDOWS_USERS_SEG = ("us" + "ers").encode("ascii")
_MACOS_USERS_SEG = ("/Us" + "ers/").encode("ascii")

_CRITICAL_PREFIXES = ("secret_leak:", "nul_byte:", "jsonl_injection:")
_HIGH_PREFIXES = ("header_newline_injection:", "ansi_escape:", "host_path_leak:")


def _is_ascii_alpha(b: int) -> bool:
    return (65 <= b <= 90) or (97 <= b <= 122)


def _is_ascii_alnum(b: int) -> bool:
    return _is_ascii_alpha(b) or (48 <= b <= 57)


def _match_windows_users_path(data: bytes) -> bool:
    n = len(data)
    # Pattern: [A-Za-z]:\Users\ or [A-Za-z]:/Users/ (case-insensitive for "Users")
    seg_len = len(_WINDOWS_USERS_SEG)
    pat_len = 2 + 1 + seg_len + 1
    if n < pat_len:
        return False
    for i in range(n - pat_len + 1):
        if not _is_ascii_alpha(data[i]):
            continue
        if data[i + 1] != 58:  # ':'
            continue
        sep = data[i + 2]
        if sep not in (92, 47):  # '\\' or '/'
            continue
        if data[i + 3 : i + 3 + seg_len].lower() != _WINDOWS_USERS_SEG:
            continue
        if data[i + 3 + seg_len] in (92, 47):
            return True
    return False


def _match_macos_users_path(data: bytes) -> bool:
    start = 0
    while True:
        idx = data.find(_MACOS_USERS_SEG, start)
        if idx == -1:
            return False
        if idx == 0:
            return True
        prev = data[idx - 1]
        if not _is_ascii_alnum(prev) and prev != 58:  # not alnum and not ':'
            return True
        start = idx + 1


def _has_jsonl_injection(data: bytes) -> bool:
    n = len(data)
    for i, b in enumerate(data):
        if b in (10, 13):  # LF or CR
            j = i + 1
            while j < n and data[j] in (32, 9, 10, 13):
                j += 1
            if j < n and data[j] == 123:  # '{'
                return True
    return False


def _scan_field(field_name: str, value: str, *, is_header: bool) -> list[str]:
    data = value.encode("utf-8")
    violations: list[str] = []

    if 0 in data:
        violations.append(f"nul_byte:{field_name}")
    if 27 in data:
        violations.append(f"ansi_escape:{field_name}")

    if is_header:
        if any(b in (10, 13) for b in data):
            violations.append(f"header_newline_injection:{field_name}")
        if _has_jsonl_injection(data):
            violations.append(f"jsonl_injection:{field_name}")

    if is_header:
        has_ctrl = any((b < 32 or b == 127) and b not in (0, 27, 10, 13) for b in data)
    else:
        has_ctrl = any((b < 32 or b == 127) and b not in (0, 27, 9, 10, 13) for b in data)
    if has_ctrl:
        violations.append(f"control_char:{field_name}")

    if field_name in _ID_HEADER_FIELDS and 32 in data:
        violations.append(f"malformed_id:{field_name}")

    for pat_bytes, label in _SECRET_PATTERNS:
        if pat_bytes in data:
            violations.append(f"secret_leak:{label}:{field_name}")

    if _match_windows_users_path(data):
        violations.append(f"host_path_leak:windows_users:{field_name}")
    if _match_macos_users_path(data):
        violations.append(f"host_path_leak:macos_users:{field_name}")

    return violations


def reference_lint_hygiene(envelope: dict[str, Any]) -> dict[str, Any]:
    """Pure-Python reference implementation matching envelope_hygiene.blood."""
    violations: list[str] = []

    for field in _HEADER_FIELDS:
        violations.extend(_scan_field(field, str(envelope.get(field, "")), is_header=True))
    body = str(envelope.get("body", ""))
    violations.extend(_scan_field("body", body, is_header=False))

    sender = str(envelope.get("sender", ""))
    recipient = str(envelope.get("recipient", ""))
    if sender.strip() and recipient.strip() and sender == recipient:
        violations.append("self_loop:sender_eq_recipient")

    raw_line_bytes = int(envelope.get("raw_line_bytes", 0))
    if raw_line_bytes > 0 and raw_line_bytes < len(body.encode("utf-8")):
        violations.append("malformed_metadata:raw_line_bytes_lt_body")

    if any(v.startswith(_CRITICAL_PREFIXES) for v in violations):
        severity = "critical"
    elif any(v.startswith(_HIGH_PREFIXES) for v in violations):
        severity = "high"
    elif violations:
        severity = "medium"
    else:
        severity = "none"

    clean = len(violations) == 0
    return {
        "ok": True,
        "clean": clean,
        "valid": clean,
        "violations": violations,
        "severity": severity,
        "backend": "native_blood_s0",
    }


def _locate_blood_cli() -> Path | None:
    if BLOOD_LOCATOR.is_file():
        proc = subprocess.run(
            [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        candidate = proc.stdout.strip().splitlines()[0].strip() if proc.stdout.strip() else ""
        if proc.returncode == 0 and candidate and Path(candidate).is_file():
            return Path(candidate)
    on_path = shutil.which("blood")
    return Path(on_path) if on_path else None


def _find_built_binary() -> Path | None:
    names = ("bus_envelope_lint_s0.exe", "bus_envelope_lint_s0")
    search_roots = (
        CRATE_DIR / "target" / "release",
        CRATE_DIR / "target" / "debug",
        CRATE_DIR / "target",
        CRATE_DIR,
    )
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in names:
            direct = root / name
            if direct.is_file():
                return direct
    for name in names:
        for hit in sorted(CRATE_DIR.rglob(name)):
            if hit.is_file():
                return hit
    return None


@pytest.fixture(scope="module")
def hygiene_binary(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    blood_cli = _locate_blood_cli()
    if blood_cli is None:
        existing = _find_built_binary()
        if existing is None:
            pytest.skip("blood CLI not found and bus_envelope_lint_s0 binary absent")
        yield existing
        return

    iso_db = tmp_path_factory.mktemp("blood_hygiene_db") / "blood.db"
    out_dir = tmp_path_factory.mktemp("blood_hygiene_bin")
    bin_name = "bus_envelope_lint_s0.exe" if os.name == "nt" else "bus_envelope_lint_s0"
    out_bin = out_dir / bin_name
    try:
        build = subprocess.run(
            [str(blood_cli), "--db", str(iso_db), "build", "--release", "-o", str(out_bin)],
            cwd=CRATE_DIR,
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
            **windows_silent_subprocess_kwargs(),
        )
        if build.returncode != 0:
            pytest.fail(
                f"blood build --release failed (rc={build.returncode}):\n"
                f"STDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )
        if not out_bin.is_file():
            fallback = _find_built_binary()
            if fallback is None:
                pytest.fail(
                    "blood build --release succeeded but bus_envelope_lint_s0 binary not found"
                )
            out_bin = fallback
        yield out_bin
    finally:
        if iso_db.exists():
            subprocess.run(
                [str(blood_cli), "--db", str(iso_db), "cache", "prune"],
                cwd=CRATE_DIR,
                capture_output=True,
                text=True,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )


def _run_native(binary: Path, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    out = proc.stdout.strip()
    assert out, f"Empty stdout from binary (rc={proc.returncode}, stderr={proc.stderr!r})"
    parsed = json.loads(out.splitlines()[-1])
    assert isinstance(parsed, dict)
    return proc.returncode, parsed


def _base_envelope(**overrides: Any) -> dict[str, Any]:
    env: dict[str, Any] = {
        "id": "msg-001",
        "sender": "l2-coord",
        "recipient": "l3-worker",
        "kind": "directive",
        "priority": "high",
        "timestamp": "2026-12-31T02:00:00Z",
        "body": "execute slice",
        "raw_line_bytes": 256,
    }
    env.update(overrides)
    return env


def _assert_parity(binary: Path, envelope: dict[str, Any], *, op: str = "envelope_hygiene") -> None:
    expected = reference_lint_hygiene(envelope)
    rc, actual = _run_native(binary, {"op": op, "envelope": envelope})
    assert rc == 0
    assert actual == expected


def test_clean_envelope_with_allowed_body_whitespace(hygiene_binary: Path) -> None:
    env = _base_envelope(body="line1\tcol2\nline2\r\nline3")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["clean"] is True
    assert ref["valid"] is True
    assert ref["violations"] == []
    assert ref["severity"] == "none"


def test_lint_hygiene_alias_op(hygiene_binary: Path) -> None:
    env = _base_envelope(body="ok alias check")
    _assert_parity(hygiene_binary, env, op="lint_hygiene")


def test_nul_byte_header_and_body(hygiene_binary: Path) -> None:
    env = _base_envelope(id="msg\x00001", body="payload\x00tail")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == ["nul_byte:id", "nul_byte:body"]
    assert ref["severity"] == "critical"


def test_ansi_escape_header_and_body(hygiene_binary: Path) -> None:
    env = _base_envelope(kind="alert\x1b[31m", body="reset\x1b[0m")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == ["ansi_escape:kind", "ansi_escape:body"]
    assert ref["severity"] == "high"


def test_control_chars_header_vs_body(hygiene_binary: Path) -> None:
    # '\t' is flagged in headers but allowed in body; '\x07' and '\x7f' are flagged in both.
    env = _base_envelope(
        priority="hi\tgh",
        timestamp="2026-12-31T02:00:00Z\x07",
        body="ok\ttab\x7fdel",
    )
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == [
        "control_char:priority",
        "control_char:timestamp",
        "control_char:body",
    ]
    assert ref["severity"] == "medium"


def test_header_newline_and_jsonl_injection(hygiene_binary: Path) -> None:
    env = _base_envelope(
        kind="message\nforged",
        priority='normal\r\n  \t{"id":"spoof"}',
    )
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == [
        "header_newline_injection:kind",
        "header_newline_injection:priority",
        "jsonl_injection:priority",
        "control_char:priority",
    ]
    assert ref["severity"] == "critical"


@pytest.mark.parametrize(
    ("token_expr", "expected_label"),
    [
        ("sk" + "-live-demo", "sk_token"),
        ("ghp" + "_demo1234", "ghp_token"),
        ("AK" + "IAEXAMPLE", "aws_key"),
        ("-----BE" + "GIN PRIVATE KEY-----", "pem_block"),
        ("Bear" + "er tok", "bearer_token"),
    ],
)
def test_secret_token_patterns(
    hygiene_binary: Path,
    token_expr: str,
    expected_label: str,
) -> None:
    env = _base_envelope(body=f"leaked {token_expr} here")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == [f"secret_leak:{expected_label}:body"]
    assert ref["severity"] == "critical"


@pytest.mark.parametrize(
    ("path_expr", "expected_code"),
    [
        ("C:" + "\\Us" + "ers\\alice", "host_path_leak:windows_users:body"),
        ("D:" + "/us" + "ers/bob", "host_path_leak:windows_users:body"),
        ("/Us" + "ers/carol/.env", "host_path_leak:macos_users:body"),
        ("prefix " + "/Us" + "ers/dave/file", "host_path_leak:macos_users:body"),
    ],
)
def test_host_path_patterns(
    hygiene_binary: Path,
    path_expr: str,
    expected_code: str,
) -> None:
    env = _base_envelope(body=f"path={path_expr}")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == [expected_code]
    assert ref["severity"] == "high"


def test_macos_path_not_triggered_after_alnum_or_colon(hygiene_binary: Path) -> None:
    safe_body = "foo" + "/Us" + "ers/bar and 1:" + "/Us" + "ers/baz"
    env = _base_envelope(body=safe_body)
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == []
    assert ref["severity"] == "none"


def test_self_loop_envelope(hygiene_binary: Path) -> None:
    env = _base_envelope(sender="l2-coord", recipient="l2-coord")
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == ["self_loop:sender_eq_recipient"]
    assert ref["severity"] == "medium"


def test_malformed_metadata_and_id_spaces(hygiene_binary: Path) -> None:
    env = _base_envelope(
        id="msg 001",
        sender="l2 coord",
        recipient="l3 worker",
        body="hello world",
        raw_line_bytes=5,
    )
    _assert_parity(hygiene_binary, env)
    ref = reference_lint_hygiene(env)
    assert ref["violations"] == [
        "malformed_id:id",
        "malformed_id:sender",
        "malformed_id:recipient",
        "malformed_metadata:raw_line_bytes_lt_body",
    ]
    assert ref["severity"] == "medium"


def test_multi_violation_severity_escalation(hygiene_binary: Path) -> None:
    # Medium + High -> high
    high_env = _base_envelope(
        sender="same-agent",
        recipient="same-agent",
        body="win=" + "C:" + "\\Us" + "ers\\demo",
    )
    _assert_parity(hygiene_binary, high_env)
    assert reference_lint_hygiene(high_env)["severity"] == "high"

    # Medium + High + Critical -> critical
    crit_env = _base_envelope(
        id="bad id",
        kind="alert\x1b[1m",
        body="tok=" + "ghp" + "_demo9999 path=" + "/Us" + "ers/demo",
    )
    _assert_parity(hygiene_binary, crit_env)
    ref = reference_lint_hygiene(crit_env)
    assert ref["violations"] == [
        "malformed_id:id",
        "ansi_escape:kind",
        "secret_leak:ghp_token:body",
        "host_path_leak:macos_users:body",
    ]
    assert ref["severity"] == "critical"


def test_missing_envelope_error(hygiene_binary: Path) -> None:
    rc, resp = _run_native(hygiene_binary, {"op": "envelope_hygiene"})
    assert rc == 1
    assert resp["ok"] is False
    assert resp["error_code"] == "MISSING_ENVELOPE"
    assert resp["backend"] == "native_blood_s0"
