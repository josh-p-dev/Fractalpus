"""Blood 1C-C: End-to-end verification suite for native Blood bus_comms & status.

Covers:
1. Dynamic Blood toolchain discovery and isolated release build fixture.
2. Static hazard guard verification (zero bsqlite, zero Unsafe, zero tls/crypto,
   mandatory SecureMap, zero unseeded Map) and public hygiene scan.
3. Native Blood check / lint / test gate.
4. Bidirectional Python <-> Blood wire parity for envelope, directory, inbox
   spool/dedup/drain, priority routing, and digest coalescer.
5. Live loopback TCP LedgerClient RPC server & integration tests (zero bsqlite).
6. Native status --json schema parity, formatters, and live 10-run latency &
   peak RSS benchmark receipt against Python status_reader.
"""
from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator

import pytest

from fractalpus.comms.coalescer import (
    DigestCoalescer,
    flush_digest,
    list_pending_digests,
)
from fractalpus.comms.directory import (
    drain_inbox,
    drain_inbox_for_session_start,
    list_inbox,
    load_directory,
    register_entry,
    resolve_address,
    spool_to_inbox,
    subscribe_topic,
    unregister_entry,
)
from fractalpus.comms.envelope import (
    DEFAULT_PRIORITY_BY_KIND,
    CommsEnvelopeV1,
    EnvelopeKind,
    EnvelopePriority,
    make_envelope,
)
from fractalpus.comms.router import route_envelope
from fractalpus.status_reader import (
    JSONL_STREAMS,
    MAX_SUMMARY_BYTES,
    SCHEMA_VERSION as STATUS_SCHEMA_VERSION,
    read_status,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BUS_COMMS_DIR = REPO_ROOT / "fractalpus-native" / "bus_comms"
HYGIENE_SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

# Precompiled regexes for the static hazard auditor.
_DB_CAP_RE = re.compile(r"\.\bDb\b")
_BSQLITE_RE = re.compile(r"\bbsqlite\b")
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")
_TLS_OR_CRYPTO_RE = re.compile(r"(?:pkg/tls|\bstd\.crypto\b)")
_SECURE_MAP_RE = re.compile(r"\b(?:std\.)?SecureMap\b")
_UNSEEDED_MAP_RE = re.compile(r"\b(?:std\.Map|std\.OrderedMap|Map\.new)\b")
_PACKAGE_TLS_RE = re.compile(r"\btls\b")
_PACKAGE_BSQLITE_RE = re.compile(r"\bbsqlite\b")


# ---------------------------------------------------------------------------
# Helpers: Dynamic Hygiene Loader & Blood Toolchain Discovery
# ---------------------------------------------------------------------------

def _load_hygiene_scan_file_text() -> Any:
    """Dynamically load `scan_file_text` from `scripts/check_public_hygiene.py`."""
    spec = importlib.util.spec_from_file_location(
        "_blood_1c_check_public_hygiene",
        str(HYGIENE_SCRIPT_PATH),
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load hygiene scanner from {HYGIENE_SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_blood_1c_check_public_hygiene"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_blood_1c_check_public_hygiene", None)
        raise
    return mod.scan_file_text


def _candidate_blood_paths(base_dir: Path) -> list[Path]:
    """Return executable candidates inside `base_dir`."""
    candidates = [base_dir / _BLOOD_EXE_NAME]
    if _EXE_SUFFIX:
        candidates.append(base_dir / "blood")
    return candidates


def _first_existing_file(candidates: list[Path]) -> Path | None:
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _ops_config_candidates(repo_root: Path) -> list[Path]:
    """Return `<repo_root>/.ops/fractalpus.json` and worktree common-dir fallback."""
    configs: list[Path] = [repo_root / ".ops" / "fractalpus.json"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_raw = Path(proc.stdout.strip())
            common_dir = (
                common_raw if common_raw.is_absolute() else (repo_root / common_raw)
            ).resolve()
            common_cfg = common_dir.parent / ".ops" / "fractalpus.json"
            if common_cfg not in configs:
                configs.append(common_cfg)
    except (OSError, subprocess.SubprocessError):
        pass
    return configs


def discover_blood_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary using documented priority order."""
    # 1. Explicit env overrides
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    # 2. PATH lookup
    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand

    # 3. Standard user-home install directories
    home = Path.home()
    home_dirs: list[Path] = [
        home / ".blood" / "bin",
        home / ".local" / "blood",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        home_dirs.append(Path(local_app_data) / "Programs" / "Blood" / "bin")
    for directory in home_dirs:
        found = _first_existing_file(_candidate_blood_paths(directory))
        if found is not None:
            return found

    # 4. Dynamic lookup from .ops/fractalpus.json -> paths.ops_runtime_dir
    root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    for cfg_path in _ops_config_candidates(root):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        paths_cfg = data.get("paths")
        if not isinstance(paths_cfg, dict):
            continue
        runtime_raw = paths_cfg.get("ops_runtime_dir")
        if not isinstance(runtime_raw, str) or not runtime_raw.strip():
            continue
        bin_dir = (
            Path(runtime_raw.strip()).expanduser()
            / "research"
            / "blood"
            / "l2_b"
            / "bin"
            / "bin"
        )
        found = _first_existing_file(_candidate_blood_paths(bin_dir))
        if found is not None:
            return found

    return None


def _prune_blood_cache(blood_exe: Path, tmp_db: Path) -> None:
    """Best-effort cache prune after Blood CLI operations."""
    try:
        res = subprocess.run(
            [str(blood_exe), "cache", "prune", "--db", str(tmp_db)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                [str(blood_exe), "cache", "prune"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
    except (OSError, subprocess.SubprocessError):
        pass


def _strip_line_comments(source: str) -> str:
    """Strip `//...` comments while preserving string literals and newlines."""
    out_lines: list[str] = []
    for line in source.splitlines():
        in_str = False
        escaped = False
        buf: list[str] = []
        i = 0
        length = len(line)
        while i < length:
            ch = line[i]
            if escaped:
                buf.append(ch)
                escaped = False
                i += 1
                continue
            if ch == "\\" and in_str:
                buf.append(ch)
                escaped = True
                i += 1
                continue
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
                i += 1
                continue
            if not in_str and ch == "/" and i + 1 < length and line[i + 1] == "/":
                break
            buf.append(ch)
            i += 1
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def _is_test_blood_file(rel_posix: str, path: Path) -> bool:
    name = path.name.lower()
    parts = [p.lower() for p in rel_posix.split("/")]
    return (
        "tests" in parts
        or "test" in parts
        or name.startswith("test_")
        or name.endswith("_test.blood")
        or name.endswith("_tests.blood")
    )


def audit_bus_comms_hazards(bus_comms_dir: Path) -> list[str]:
    """Audit a Blood `bus_comms` package directory for forbidden hazard patterns."""
    violations: list[str] = []
    pkg_file = bus_comms_dir / "package.blood"
    if not pkg_file.is_file():
        return [f"Missing package.blood in {bus_comms_dir}"]

    pkg_code = _strip_line_comments(pkg_file.read_text(encoding="utf-8", errors="replace"))
    if _PACKAGE_BSQLITE_RE.search(pkg_code):
        violations.append("package.blood: forbidden 'bsqlite' dependency/reference")
    if _PACKAGE_TLS_RE.search(pkg_code):
        violations.append("package.blood: forbidden 'tls' dependency/reference")
    if _DB_CAP_RE.search(pkg_code):
        violations.append("package.blood: forbidden '.Db' capability declaration")

    blood_files = sorted(bus_comms_dir.rglob("*.blood"))
    if not blood_files:
        violations.append(f"No .blood files found under {bus_comms_dir}")
        return violations

    found_secure_map = False
    for bfile in blood_files:
        rel = bfile.relative_to(bus_comms_dir).as_posix()
        code = _strip_line_comments(bfile.read_text(encoding="utf-8", errors="replace"))
        is_test = _is_test_blood_file(rel, bfile)

        if _BSQLITE_RE.search(code):
            violations.append(f"{rel}: forbidden 'bsqlite' reference in code")
        if _UNSAFE_RE.search(code):
            violations.append(f"{rel}: forbidden 'std.Unsafe' reference in code")
        if _TLS_OR_CRYPTO_RE.search(code):
            violations.append(f"{rel}: forbidden 'pkg/tls' or 'std.crypto' reference in code")

        if not is_test:
            if _SECURE_MAP_RE.search(code):
                found_secure_map = True
            if _UNSEEDED_MAP_RE.search(code):
                violations.append(
                    f"{rel}: forbidden unseeded Map/OrderedMap/Map.new in non-test code"
                )

    if not found_secure_map:
        violations.append("Missing required SecureMap/std.SecureMap usage in non-test .blood files")

    return violations


# ---------------------------------------------------------------------------
# Pytest Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def blood_bin() -> Path | None:
    """Return discovered Blood binary path or None if absent on this host."""
    return discover_blood_binary(REPO_ROOT)


@pytest.fixture
def bus_comms_dir() -> Path:
    """Return path to the native Blood `bus_comms` package directory."""
    return BUS_COMMS_DIR


@pytest.fixture(scope="module")
def compiled_bus_comms_exe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Compile the real Blood `bus_comms` release binary into an isolated temp dir."""
    if not (BUS_COMMS_DIR / "package.blood").is_file() or not (
        BUS_COMMS_DIR / "main.blood"
    ).is_file():
        pytest.skip("fractalpus-native/bus_comms package.blood/main.blood not present")

    discovered = discover_blood_binary(REPO_ROOT)
    if discovered is None:
        pytest.skip("Blood compiler binary not available on this host")

    build_dir = tmp_path_factory.mktemp("blood_1c_build")
    tmp_db = build_dir / "blood_store.db"
    exe_name = "fractalpus-bus-comms.exe" if os.name == "nt" else "fractalpus-bus-comms"
    exe_path = build_dir / exe_name

    try:
        proc = subprocess.run(
            [
                str(discovered),
                "build",
                "--release",
                "--db",
                str(tmp_db),
                "-o",
                str(exe_path),
            ],
            cwd=str(BUS_COMMS_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Blood release build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected built executable at {exe_path}"
        yield exe_path
    finally:
        _prune_blood_cache(discovered, tmp_db)


def _run_blood_cli(
    exe: Path,
    args: list[str],
    *,
    stdin_data: str | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Invoke the compiled Blood CLI executable with UTF-8 stdio."""
    return subprocess.run(
        [str(exe), *args],
        input=stdin_data,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], context: str) -> Any:
    assert proc.returncode == 0, (
        f"{context} failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    raw = proc.stdout.strip()
    assert raw, f"{context} produced empty stdout (stderr={proc.stderr!r})"
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Section 2: Static Hazard Guard & Public Hygiene Suite (ALWAYS RUNS)
# ---------------------------------------------------------------------------

def test_blood_toolchain_discovery_env_override_and_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / _BLOOD_EXE_NAME
    fake_exe.write_bytes(b"placeholder")
    monkeypatch.setenv("BLOOD_BIN", str(fake_exe))
    monkeypatch.delenv("FRACTALPUS_BLOOD_BIN", raising=False)
    assert discover_blood_binary(tmp_path) == fake_exe

    monkeypatch.delenv("BLOOD_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(fake_exe))
    assert discover_blood_binary(tmp_path) == fake_exe

    # Verify FRACTALPUS_BLOOD_BIN is ignored when pointing to a missing file and
    # .ops/fractalpus.json fallback works cleanly.
    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(tmp_path / "does_not_exist"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty_home")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    runtime_dir = tmp_path / "runtime_root"
    target_bin = runtime_dir / "research" / "blood" / "l2_b" / "bin" / "bin" / _BLOOD_EXE_NAME
    target_bin.parent.mkdir(parents=True)
    target_bin.write_bytes(b"placeholder")
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(runtime_dir)}}),
        encoding="utf-8",
    )
    assert discover_blood_binary(tmp_path) == target_bin

    # Hygiene self-check on this test file itself.
    scan_file_text = _load_hygiene_scan_file_text()
    this_file = Path(__file__).resolve()
    rel = this_file.relative_to(REPO_ROOT).as_posix()
    findings = scan_file_text(rel, this_file.read_text(encoding="utf-8"))
    assert findings == [], f"Hygiene findings in {rel}: {findings}"


def test_static_hazard_auditor_catches_all_forbidden_patterns(tmp_path: Path) -> None:
    # Clean synthetic package must pass.
    clean_dir = tmp_path / "clean_pkg"
    clean_dir.mkdir()
    (clean_dir / "package.blood").write_text(
        'package bus_comms\n// bsqlite and tls are intentionally forbidden\nversion "0.1.0"\n',
        encoding="utf-8",
    )
    (clean_dir / "main.blood").write_text(
        "// std.Unsafe and Map.new must not be used here\n"
        "use std.SecureMap;\n"
        "fn main() -> i32 { 0 }\n",
        encoding="utf-8",
    )
    assert audit_bus_comms_hazards(clean_dir) == []

    # Dirty synthetic package must flag every forbidden pattern.
    dirty_dir = tmp_path / "dirty_pkg"
    dirty_dir.mkdir()
    (dirty_dir / "package.blood").write_text(
        "package bad_pkg\ndep bsqlite\ndep tls\ncap effects.Db\n",
        encoding="utf-8",
    )
    (dirty_dir / "main.blood").write_text(
        "use bsqlite;\n"
        "use std.Unsafe;\n"
        "use pkg/tls;\n"
        "let m = std.Map.new();\n"
        "let o = std.OrderedMap.new();\n",
        encoding="utf-8",
    )
    violations = audit_bus_comms_hazards(dirty_dir)
    joined = "\n".join(violations)
    assert "bsqlite" in joined
    assert "tls" in joined
    assert ".Db" in joined
    assert "std.Unsafe" in joined
    assert "pkg/tls" in joined or "std.crypto" in joined
    assert "unseeded" in joined
    assert "SecureMap" in joined


def test_static_hazard_guards_on_real_bus_comms_package() -> None:
    scan_file_text = _load_hygiene_scan_file_text()
    if BUS_COMMS_DIR.is_dir():
        violations = audit_bus_comms_hazards(BUS_COMMS_DIR)
        assert violations == [], f"Static hazard violations:\n" + "\n".join(violations)

        hygiene_findings: list[dict[str, Any]] = []
        for bfile in sorted(BUS_COMMS_DIR.rglob("*.blood")):
            rel = bfile.relative_to(REPO_ROOT).as_posix()
            text = bfile.read_text(encoding="utf-8", errors="replace")
            hygiene_findings.extend(scan_file_text(rel, text))
        assert hygiene_findings == [], f"Public hygiene violations in bus_comms: {hygiene_findings}"
    else:
        this_file = Path(__file__).resolve()
        rel = this_file.relative_to(REPO_ROOT).as_posix()
        findings = scan_file_text(rel, this_file.read_text(encoding="utf-8"))
        assert findings == [], f"Public hygiene violations in {rel}: {findings}"


# ---------------------------------------------------------------------------
# Section 3: Blood Native Check / Lint / Test Gate
# ---------------------------------------------------------------------------

def test_blood_native_check_lint_and_test_gate(
    blood_bin: Path | None, tmp_path: Path
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")
    if not (BUS_COMMS_DIR / "package.blood").is_file():
        pytest.skip("fractalpus-native/bus_comms/package.blood not present")

    gate_db = tmp_path / "gate.db"
    try:
        ver = subprocess.run(
            [str(blood_bin), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert ver.returncode == 0, f"blood --version failed: {ver.stderr}"

        for subcmd in ("check", "lint", "test"):
            proc = subprocess.run(
                [str(blood_bin), subcmd, "--db", str(gate_db)],
                cwd=str(BUS_COMMS_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
            assert proc.returncode == 0, (
                f"blood {subcmd} failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
    finally:
        _prune_blood_cache(blood_bin, gate_db)


# ---------------------------------------------------------------------------
# Section 4: Bidirectional Python <-> Blood Wire Parity Tests
# ---------------------------------------------------------------------------

def test_envelope_wire_parity_python_to_blood_and_redaction(
    compiled_bus_comms_exe: Path,
) -> None:
    fake_gh = "ghp_" + "1234567890abcdef1234567890abcdef1234"
    fake_proj = "sk-proj-" + "SecretKeyValue9876543210abcdef"
    fake_sk = "sk-" + "1234567890abcdefghij1234"
    fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.syntheticTokenValue"
    fake_api_val = "ak_" + "9876543210zyxwvutsrq"
    fake_pw = "pw_" + "superSecretPass123"
    fake_cs = "cs_" + "clientSecretVal456"
    fake_at = "at_" + "accessTokenVal789"
    fake_pem = (
        "-----BEGIN "
        + "PRIVATE KEY-----\nMIIFAKE\n-----END "
        + "PRIVATE KEY-----"
    )

    raw_message = (
        f"PR ready {fake_gh} {fake_proj} {fake_sk} {fake_bearer} "
        f"api_key={fake_api_val} {fake_pem}"
    )
    raw_payload: dict[str, Any] = {
        "pr": 42,
        "api_key": fake_api_val,
        "nested": {
            "note": f"token={fake_gh}",
            "password": fake_pw,
            "client_secret": fake_cs,
            "access_token": fake_at,
        },
    }

    py_env = make_envelope(
        to="@cos",
        kind=EnvelopeKind.PR_READY,
        message=raw_message,
        payload=raw_payload,
        sender_cid="11111111-1111-1111-1111-111111111111",
        sender_role="l2",
        sender_slot="slot-a",
        correlation_id="corr-42",
    )
    py_dict = py_env.to_dict()
    forbidden_secrets = (
        fake_gh,
        fake_proj,
        fake_sk,
        "syntheticTokenValue",
        fake_api_val,
        fake_pw,
        fake_cs,
        fake_at,
        "MIIFAKE",
    )
    py_serialized = json.dumps(py_dict)
    for secret in forbidden_secrets:
        assert secret not in py_serialized

    # 1. Python make_envelope().to_dict() -> Blood envelope parse & render
    blood_from_py = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["envelope", "parse"],
            stdin_data=json.dumps(py_dict),
        ),
        "envelope parse (from python dict)",
    )
    assert blood_from_py["idempotency_key"] == py_dict["idempotency_key"]
    assert blood_from_py["kind"] == py_dict["kind"]
    assert blood_from_py["priority"] == py_dict["priority"]
    assert blood_from_py["to"] == py_dict["to"]
    assert blood_from_py["schema_version"] == "1.0"
    for secret in forbidden_secrets:
        assert secret not in json.dumps(blood_from_py)

    blood_render_py = _run_blood_cli(
        compiled_bus_comms_exe,
        ["envelope", "render"],
        stdin_data=json.dumps(py_dict),
    )
    assert blood_render_py.returncode == 0, f"envelope render failed: {blood_render_py.stderr}"
    assert blood_render_py.stdout.strip() == py_env.render_push_text().strip()

    # 2. Raw unredacted JSON dict -> Blood envelope parse & render
    raw_input = {
        "to": "@cos",
        "kind": "PR_READY",
        "message": raw_message,
        "payload": raw_payload,
        "sender_cid": "11111111-1111-1111-1111-111111111111",
        "sender_role": "l2",
        "sender_slot": "slot-a",
        "correlation_id": "corr-42",
        "envelope_id": py_env.envelope_id,
    }
    blood_out = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["envelope", "parse"],
            stdin_data=json.dumps(raw_input),
        ),
        "envelope parse (raw unredacted)",
    )
    blood_serialized = json.dumps(blood_out)
    for secret in forbidden_secrets:
        assert secret not in blood_serialized
    assert blood_out["to"] == py_dict["to"]
    assert blood_out["kind"] == py_dict["kind"]
    assert blood_out["priority"] == EnvelopePriority.NORMAL.value
    assert blood_out["schema_version"] == "1.0"
    assert blood_out["idempotency_key"] == py_dict["idempotency_key"]

    blood_render_raw = _run_blood_cli(
        compiled_bus_comms_exe,
        ["envelope", "render"],
        stdin_data=json.dumps(raw_input),
    )
    assert blood_render_raw.returncode == 0, f"envelope render (raw) failed: {blood_render_raw.stderr}"
    assert blood_render_raw.stdout.strip() == py_env.render_push_text().strip()
    for secret in forbidden_secrets:
        assert secret not in blood_render_raw.stdout

    # Round-trip Blood output back into Python CommsEnvelopeV1.from_dict
    round_tripped = CommsEnvelopeV1.from_dict(blood_out)
    assert round_tripped.kind == EnvelopeKind.PR_READY
    assert round_tripped.priority == EnvelopePriority.NORMAL
    assert round_tripped.idempotency_key == py_dict["idempotency_key"]

    # 3. Verify all 10 EnvelopeKind default priorities match between Python and Blood
    assert all(kind in DEFAULT_PRIORITY_BY_KIND for kind in EnvelopeKind)
    for kind_member, expected_prio in DEFAULT_PRIORITY_BY_KIND.items():
        probe = {
            "to": "@l0",
            "kind": kind_member.value,
            "message": f"priority probe {kind_member.value}",
        }
        parsed = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["envelope", "parse"],
                stdin_data=json.dumps(probe),
            ),
            f"envelope parse default priority for {kind_member.value}",
        )
        assert parsed["kind"] == kind_member.value
        assert parsed["priority"] == expected_prio.value, (
            f"Default priority mismatch for {kind_member.value}: "
            f"blood={parsed['priority']} python={expected_prio.value}"
        )


def test_directory_resolution_and_shift_rebind_bidirectional(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    l0_cid = "00000000-0000-0000-0000-000000000001"
    new_l0_cid = "00000000-0000-0000-0000-000000000099"
    cos_cid = "00000000-0000-0000-0000-000000000002"
    l1_comms_cid = "00000000-0000-0000-0000-000000000003"
    worker1_cid = "00000000-0000-0000-0000-000000000004"
    verifier_cid = "00000000-0000-0000-0000-000000000005"
    raw_uuid = "00000000-0000-0000-0000-000000000077"

    register_entry(
        "@l0",
        l0_cid,
        role="l0",
        level="L0",
        slot="l0",
        topics=["#pr-ready"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        slot="cos",
        parent_cid=l0_cid,
        owned_globs=["fractalpus/comms/**"],
        topics=["#pr-ready"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:l1-comms",
        l1_comms_cid,
        role="l1",
        level="L1",
        slot="l1-comms",
        parent_cid=l0_cid,
        topics=["#custom"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:worker-1",
        worker1_cid,
        role="worker",
        slot="worker-1",
        parent_cid=l1_comms_cid,
        topics=["#custom"],
        ops_dir=ops_dir,
    )
    subscribe_topic("#pr-ready", "@cos", ops_dir=ops_dir)
    subscribe_topic("#custom", "@lane:worker-1", ops_dir=ops_dir)

    # Shift card for verifier role/slot/owner glob/parent
    (shifts_dir / "card-verifier.json").write_text(
        json.dumps(
            {
                "conversation_id": verifier_cid,
                "role": "verifier",
                "slot": "v-slot",
                "parent_conversation_id": l1_comms_cid,
                "owned_globs": ["hooks/_stop_push_hook.py"],
                "status": "working",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Resolve every address type and compare CID sets against Python resolve_address
    cases: list[tuple[str, str | None]] = [
        ("@l0", None),
        ("@cos", None),
        ("@parent", worker1_cid),   # directory sender -> l1_comms_cid
        ("@parent", verifier_cid),  # shift-card sender -> l1_comms_cid
        ("@lane:worker-1", None),
        ("@lane:v-slot", None),
        ("@role:verifier", None),
        ("@owner:fractalpus/comms/router.py", None),
        ("@owner:hooks/_stop_push_hook.py", None),
        ("#pr-ready", None),
        ("#custom", None),
        (raw_uuid, None),
    ]
    for addr, sender_cid in cases:
        py_res = resolve_address(
            addr,
            ops_dir=ops_dir,
            shifts_dirs=[shifts_dir],
            sender_cid=sender_cid or "",
        )
        py_cids = {str(r.get("conversation_id") or "") for r in py_res if r.get("conversation_id")}

        cli_args = [
            "directory",
            "resolve",
            "--ops-dir",
            str(ops_dir),
            "--shifts-dir",
            str(shifts_dir),
        ]
        if sender_cid:
            cli_args.extend(["--sender-cid", sender_cid])
        cli_args.append(addr)

        blood_res = _parse_json_stdout(
            _run_blood_cli(compiled_bus_comms_exe, cli_args),
            f"directory resolve {addr} (sender={sender_cid})",
        )
        assert isinstance(blood_res, list)
        blood_cids = {str(r.get("conversation_id") or "") for r in blood_res if r.get("conversation_id")}
        assert blood_cids == py_cids, (
            f"CID set mismatch for {addr} (sender={sender_cid}): "
            f"blood={sorted(blood_cids)} python={sorted(py_cids)}"
        )

    # Rebind @l0 via Blood CLI and verify from Python load_directory & resolve_address
    rebind_out = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            [
                "directory",
                "rebind",
                "--ops-dir",
                str(ops_dir),
                "--role-key",
                "@l0",
                "--new-cid",
                new_l0_cid,
                "--old-cid",
                l0_cid,
            ],
        ),
        "directory rebind @l0",
    )
    assert rebind_out is not None

    loaded = load_directory(ops_dir=ops_dir)
    l0_entry = loaded["entries"].get("@l0", {})
    assert l0_entry.get("conversation_id") == new_l0_cid
    assert l0_cid in (l0_entry.get("previous_cids") or [])
    assert l0_entry.get("rebound_at_utc")
    assert "#pr-ready" in (l0_entry.get("topics") or [])

    resolved_after = resolve_address("@l0", ops_dir=ops_dir, shifts_dirs=[shifts_dir])
    assert {r["conversation_id"] for r in resolved_after} == {new_l0_cid}


def test_inbox_spool_dedup_drain_bidirectional(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    cos_cid = "22222222-2222-2222-2222-222222222201"
    l0_cid = "22222222-2222-2222-2222-222222222202"

    # Part A: Python spool_to_inbox -> Blood inbox list, drain, and session-start
    env_cos = make_envelope(
        to="@cos",
        kind=EnvelopeKind.BLOCKED,
        message="Need review on shard 1C",
        payload={"lane": "1c-c"},
        sender_cid="22222222-2222-2222-2222-222222222222",
    )
    first = spool_to_inbox("@cos", env_cos, ops_dir=ops_dir, reason="offline")
    dup = spool_to_inbox("@cos", env_cos, ops_dir=ops_dir, reason="offline_retry")
    assert first["spooled"] is True
    assert dup["duplicate"] is True
    assert len(list_inbox("@cos", ops_dir=ops_dir)) == 1

    blood_list = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["inbox", "list", "--ops-dir", str(ops_dir), "@cos"],
        ),
        "inbox list",
    )
    assert len(blood_list) == 1
    assert blood_list[0]["idempotency_key"] == env_cos.idempotency_key

    blood_drained = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["inbox", "drain", "--ops-dir", str(ops_dir), "@cos"],
        ),
        "inbox drain",
    )
    assert len(blood_drained) == 1
    drained_env = (
        blood_drained[0]["envelope"]
        if isinstance(blood_drained[0].get("envelope"), dict)
        else blood_drained[0]
    )
    assert drained_env["idempotency_key"] == env_cos.idempotency_key
    assert drained_env["kind"] == env_cos.kind.value
    assert drain_inbox("@cos", ops_dir=ops_dir) == []

    # Python spool -> Blood inbox session-start drain
    env_slot = make_envelope(
        to="@lane:cos-slot",
        kind=EnvelopeKind.HANDOFF,
        message="Session start handoff",
        sender_cid="22222222-2222-2222-2222-222222222223",
    )
    spool_to_inbox("@cos", env_slot, ops_dir=ops_dir, reason="session_pending")
    session_start_out = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            [
                "inbox",
                "session-start",
                "--ops-dir",
                str(ops_dir),
                "--cid",
                cos_cid,
                "--role",
                "chief_of_staff",
                "--slot",
                "cos-slot",
                "--level",
                "L1",
            ],
        ),
        "inbox session-start",
    )
    assert session_start_out["drained_count"] == 1
    assert session_start_out["envelopes"][0]["idempotency_key"] == env_slot.idempotency_key
    assert drain_inbox("@cos", ops_dir=ops_dir) == []

    # Part B: Blood inbox spool TWICE -> Python drain_inbox_for_session_start
    env_l0 = make_envelope(
        to="@l0",
        kind=EnvelopeKind.CONTRACT_CHANGE,
        message="Schema bumped from Blood",
        payload={"version": "1.0"},
        sender_cid="22222222-2222-2222-2222-222222222224",
    )
    spool_1 = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["inbox", "spool", "--ops-dir", str(ops_dir), "--recipient", "@l0"],
            stdin_data=json.dumps(env_l0.to_dict()),
        ),
        "inbox spool #1",
    )
    assert spool_1["spooled"] is True
    assert spool_1["duplicate"] is False

    spool_2 = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["inbox", "spool", "--ops-dir", str(ops_dir), "--recipient", "@l0"],
            stdin_data=json.dumps(env_l0.to_dict()),
        ),
        "inbox spool #2 (duplicate)",
    )
    assert spool_2["duplicate"] is True

    py_ss = drain_inbox_for_session_start(
        l0_cid,
        role="l0",
        level="L0",
        ops_dir=ops_dir,
    )
    assert py_ss["drained_count"] == 1
    assert py_ss["envelopes"][0]["idempotency_key"] == env_l0.idempotency_key
    assert py_ss["envelopes"][0]["message"] == env_l0.message

    py_ss_empty = drain_inbox_for_session_start(
        l0_cid,
        role="l0",
        level="L0",
        ops_dir=ops_dir,
    )
    assert py_ss_empty["drained_count"] == 0
    assert py_ss_empty["envelopes"] == []


def test_priority_routing_and_digest_coalescer_bidirectional(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    l0_cid = "00000000-0000-0000-0000-000000000001"
    cos_cid = "00000000-0000-0000-0000-000000000002"
    worker_cid = "00000000-0000-0000-0000-000000000003"

    register_entry("@l0", l0_cid, role="l0", level="L0", ops_dir=ops_dir)
    register_entry(
        "@cos",
        cos_cid,
        role="chief_of_staff",
        topics=["#pr-ready"],
        ops_dir=ops_dir,
    )
    register_entry(
        "@lane:worker-fail",
        worker_cid,
        role="worker",
        slot="worker-fail",
        ops_dir=ops_dir,
    )

    # 1. PR_READY with @cos must NOT wake @l0
    pr_env = make_envelope(to="#pr-ready", kind=EnvelopeKind.PR_READY, message="PR #101 ready")
    blood_pr = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["route", "--ops-dir", str(ops_dir), "--transport", "live-mock"],
            stdin_data=json.dumps(pr_env.to_dict()),
        ),
        "route PR_READY with @cos",
    )
    assert blood_pr["woke_l0"] is False
    assert blood_pr["fallback_to_l0"] is False

    # 2. Remove @cos -> PR_READY must fail-open fallback to @l0
    unregister_entry("@cos", ops_dir=ops_dir)
    pr_env_fallback = make_envelope(to="#pr-ready", kind=EnvelopeKind.PR_READY, message="PR #102 ready")
    blood_pr_fb = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["route", "--ops-dir", str(ops_dir), "--transport", "live-mock"],
            stdin_data=json.dumps(pr_env_fallback.to_dict()),
        ),
        "route PR_READY fallback to @l0",
    )
    assert blood_pr_fb["fallback_to_l0"] is True

    # 3. URGENT (BLOCKED) with --fail-cids -> spools to .ops/bus_inbox/, readable by Python
    urgent_env = make_envelope(
        to="@lane:worker-fail",
        kind=EnvelopeKind.BLOCKED,
        message="Worker offline",
    )
    blood_urgent = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            [
                "route",
                "--ops-dir",
                str(ops_dir),
                "--transport",
                "live-mock",
                "--fail-cids",
                worker_cid,
            ],
            stdin_data=json.dumps(urgent_env.to_dict()),
        ),
        "route URGENT with fail-cids",
    )
    assert blood_urgent["spooled_count"] == 1
    spooled_items = list_inbox([worker_cid, "@lane:worker-fail"], ops_dir=ops_dir)
    assert len(spooled_items) == 1
    assert spooled_items[0]["idempotency_key"] == urgent_env.idempotency_key

    # 4. Coalescer: 4 distinct PROGRESS/MERGED -> should_flush == False, readable by Python
    coalesce_ops = tmp_path / ".ops_coalesce"
    coalesce_ops.mkdir(parents=True)
    envs = [
        make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message=f"tick {i}")
        for i in range(1, 4)
    ] + [make_envelope(to="@l0", kind=EnvelopeKind.MERGED, message="PR #200 merged")]

    for idx, item_env in enumerate(envs, start=1):
        res = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["coalesce", "append", "--ops-dir", str(coalesce_ops)],
                stdin_data=json.dumps(item_env.to_dict()),
            ),
            f"coalesce append #{idx}",
        )
        assert res["should_flush"] is False
        assert res["pending_count"] == idx

    # Python reads pending items written by Blood
    assert len(list_pending_digests(ops_dir=coalesce_ops)) == 4

    # Duplicate ignored
    dup_res = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["coalesce", "append", "--ops-dir", str(coalesce_ops)],
            stdin_data=json.dumps(envs[0].to_dict()),
        ),
        "coalesce append duplicate",
    )
    assert dup_res["duplicate"] is True
    assert dup_res["pending_count"] == 4

    # 5th triggers should_flush == True
    env_5 = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="tick 5")
    res_5 = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["coalesce", "append", "--ops-dir", str(coalesce_ops)],
            stdin_data=json.dumps(env_5.to_dict()),
        ),
        "coalesce append #5",
    )
    assert res_5["should_flush"] is True
    assert res_5["pending_count"] == 5

    # Blood coalesce flush -> canonical DIGEST (NORMAL, comms_coalescer)
    flushed_env = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["coalesce", "flush", "--ops-dir", str(coalesce_ops)],
        ),
        "coalesce flush",
    )
    assert flushed_env["kind"] == EnvelopeKind.DIGEST.value
    assert flushed_env["priority"] == EnvelopePriority.NORMAL.value
    assert flushed_env["sender_role"] == "comms_coalescer"
    assert list_pending_digests(ops_dir=coalesce_ops) == []

    # Idempotent dedup of flushed keys: re-appending flushed item is ignored
    reflush_dup = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["coalesce", "append", "--ops-dir", str(coalesce_ops)],
            stdin_data=json.dumps(envs[0].to_dict()),
        ),
        "coalesce append after flush (already flushed key)",
    )
    assert reflush_dup["duplicate"] is True
    assert reflush_dup["pending_count"] == 0

    # Blood append with --wave-complete -> should_flush == True, then Python flush_digest
    env_wc = make_envelope(to="@l0", kind=EnvelopeKind.PROGRESS, message="wave complete tick")
    res_wc = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["coalesce", "append", "--ops-dir", str(coalesce_ops), "--wave-complete"],
            stdin_data=json.dumps(env_wc.to_dict()),
        ),
        "coalesce append --wave-complete",
    )
    assert res_wc["should_flush"] is True
    py_flushed = flush_digest(ops_dir=coalesce_ops, reason="wave_complete")
    assert py_flushed is not None
    assert py_flushed.kind == EnvelopeKind.DIGEST
    assert py_flushed.priority == EnvelopePriority.NORMAL
    assert py_flushed.sender_role == "comms_coalescer"
    assert list_pending_digests(ops_dir=coalesce_ops) == []


# ---------------------------------------------------------------------------
# Section 5: Live Loopback TCP LedgerClient RPC Server & Tests (Zero bsqlite!)
# ---------------------------------------------------------------------------

class _LoopbackLedgerState:
    """Thread-safe in-memory ledger state backing the loopback JSON-lines v1 RPC server."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.fail_next_error: str | None = None
        self.reservations: dict[str, dict[str, Any]] = {}
        self.window_spend_usd: float = 0.0
        self.requests: list[dict[str, Any]] = []

    def handle(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("request_id", "")
        op = str(req.get("op") or "").strip().lower()
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        with self._lock:
            self.requests.append(req)
            if self.fail_next_error is not None:
                err_msg = self.fail_next_error
                self.fail_next_error = None
                return {
                    "schema_version": "1.0",
                    "ok": False,
                    "op": op,
                    "request_id": req_id,
                    "result": None,
                    "error": err_msg,
                }

            if op == "ping":
                result: Any = {"pong": True, "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            elif op == "summary":
                committed = [r for r in self.reservations.values() if r["state"] == "COMMITTED"]
                pending = [r for r in self.reservations.values() if r["state"] == "RESERVED"]
                spend = round(self.window_spend_usd, 12)
                result = {
                    "ledger_spend_usd": spend,
                    "window_spend_usd": spend,
                    "total_cost_usd": spend,
                    "reservation_count": len(self.reservations),
                    "committed_count": len(committed),
                    "pending_count": len(pending),
                }
            elif op == "reserve":
                res_id = str(params.get("reservation_id") or f"res-{len(self.reservations) + 1}")
                agent_id = str(params.get("agent_id") or "")
                scope_key = str(params.get("scope_key") or params.get("scope") or "default")
                estimated_raw = params.get("estimated_usd")
                if estimated_raw is None:
                    estimated_raw = params.get("amount_usd")
                estimated = float(estimated_raw or 0.0)
                lease_ttl_s = params.get("lease_ttl_s")
                now_val = params.get("now")
                rec = {
                    "reservation_id": res_id,
                    "agent_id": agent_id,
                    "scope_key": scope_key,
                    "estimated_usd": estimated,
                    "amount_usd": estimated,
                    "lease_ttl_s": lease_ttl_s,
                    "now": now_val,
                    "actual_usd": None,
                    "state": "RESERVED",
                }
                self.reservations[res_id] = rec
                result = dict(rec)
            elif op == "commit":
                res_id = str(params.get("reservation_id") or "")
                rec = self.reservations.get(res_id)
                if rec is None:
                    return {
                        "schema_version": "1.0",
                        "ok": False,
                        "op": op,
                        "request_id": req_id,
                        "result": None,
                        "error": f"unknown reservation_id: {res_id}",
                    }
                actual = float(params.get("actual_usd", rec["estimated_usd"]))
                rec["actual_usd"] = actual
                rec["state"] = "COMMITTED"
                if "now" in params:
                    rec["settled_at"] = params["now"]
                self.window_spend_usd = round(self.window_spend_usd + actual, 12)
                result = dict(rec)
            elif op == "rollback":
                res_id = str(params.get("reservation_id") or "")
                rec = self.reservations.get(res_id)
                if rec is None:
                    return {
                        "schema_version": "1.0",
                        "ok": False,
                        "op": op,
                        "request_id": req_id,
                        "result": None,
                        "error": f"unknown reservation_id: {res_id}",
                    }
                rec["state"] = "ROLLED_BACK"
                if "reason" in params:
                    rec["reason"] = str(params["reason"])
                if "now" in params:
                    rec["settled_at"] = params["now"]
                result = dict(rec)
            elif op in ("expire_settle", "expire-settle"):
                expired = 0
                for rec in self.reservations.values():
                    if rec["state"] == "RESERVED":
                        rec["state"] = "EXPIRED"
                        expired += 1
                result = {"expired_count": expired, "now": params.get("now")}
            else:
                return {
                    "schema_version": "1.0",
                    "ok": False,
                    "op": op,
                    "request_id": req_id,
                    "result": None,
                    "error": f"unknown op: {op}",
                }

        return {
            "schema_version": "1.0",
            "ok": True,
            "op": op,
            "request_id": req_id,
            "result": result,
            "error": None,
        }


class _ThreadedRpcServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, state: _LoopbackLedgerState) -> None:
        self.state = state
        super().__init__(("127.0.0.1", 0), _LedgerRpcHandler)


class _LedgerRpcHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _ThreadedRpcServer)
        while True:
            raw_line = self.rfile.readline()
            if not raw_line:
                break
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                req = json.loads(text)
            except json.JSONDecodeError as exc:
                resp = {
                    "schema_version": "1.0",
                    "ok": False,
                    "op": "",
                    "request_id": "",
                    "result": None,
                    "error": f"invalid json: {exc}",
                }
            else:
                resp = server.state.handle(req if isinstance(req, dict) else {})
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


@contextlib.contextmanager
def _LoopbackLedgerRpcServer() -> Iterator[tuple[str, int, _LoopbackLedgerState]]:
    state = _LoopbackLedgerState()
    server = _ThreadedRpcServer(state)
    host, port = server.server_address[0], int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield host, port, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _rpc_call(host: str, port: int, op: str, params: dict[str, Any] | None = None, req_id: str = "r1") -> dict[str, Any]:
    with socket.create_connection((host, port), timeout=5) as sock:
        payload = {
            "schema_version": "1.0",
            "request_id": req_id,
            "op": op,
            "params": params or {},
        }
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        with sock.makefile("r", encoding="utf-8") as reader:
            line = reader.readline()
            return json.loads(line)


def test_loopback_ledger_rpc_server_protocol_self_check() -> None:
    with _LoopbackLedgerRpcServer() as (host, port, state):
        ping = _rpc_call(host, port, "ping", req_id="p1")
        assert ping["ok"] is True
        assert ping["request_id"] == "p1"
        assert ping["schema_version"] == "1.0"

        res = _rpc_call(
            host,
            port,
            "reserve",
            {
                "agent_id": "worker-1",
                "scope_key": "blood-1c",
                "estimated_usd": 1.25,
                "lease_ttl_s": 60,
                "reservation_id": "r-10",
                "now": 1700000000,
            },
            req_id="p2",
        )
        assert res["ok"] is True
        assert res["result"]["state"] == "RESERVED"

        com = _rpc_call(
            host,
            port,
            "commit",
            {"reservation_id": "r-10", "actual_usd": 0.75, "now": 1700000010},
            req_id="p3",
        )
        assert com["ok"] is True
        assert com["result"]["state"] == "COMMITTED"

        res2 = _rpc_call(
            host,
            port,
            "reserve",
            {"agent_id": "worker-1", "scope_key": "blood-1c", "estimated_usd": 2.0, "reservation_id": "r-11"},
            req_id="p4",
        )
        assert res2["ok"] is True
        rb = _rpc_call(
            host,
            port,
            "rollback",
            {"reservation_id": "r-11", "reason": "cancelled", "now": 1700000020},
            req_id="p5",
        )
        assert rb["ok"] is True
        assert rb["result"]["state"] == "ROLLED_BACK"

        _rpc_call(
            host,
            port,
            "reserve",
            {"agent_id": "worker-1", "scope_key": "blood-1c", "estimated_usd": 0.5, "reservation_id": "r-12"},
            req_id="p6",
        )
        exp = _rpc_call(host, port, "expire_settle", {"now": 1700000100}, req_id="p7")
        assert exp["ok"] is True
        assert exp["result"]["expired_count"] == 1

        summary = _rpc_call(host, port, "summary", req_id="p8")
        assert summary["ok"] is True
        assert summary["result"]["ledger_spend_usd"] == pytest.approx(0.75)
        assert summary["result"]["total_cost_usd"] == pytest.approx(0.75)
        assert summary["result"]["window_spend_usd"] == pytest.approx(0.75)

        state.fail_next_error = "insufficient_budget"
        err_resp = _rpc_call(host, port, "summary", req_id="p9")
        assert err_resp["ok"] is False
        assert err_resp["error"] == "insufficient_budget"


def test_blood_ledger_client_live_loopback_rpc_all_ops(
    compiled_bus_comms_exe: Path,
) -> None:
    with _LoopbackLedgerRpcServer() as (host, port, state):
        addr = f"{host}:{port}"
        ping = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "ping"],
                stdin_data=json.dumps({}),
            ),
            "ledger ping",
        )
        assert ping["ok"] is True

        res = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "reserve"],
                stdin_data=json.dumps(
                    {
                        "agent_id": "worker-blood",
                        "scope_key": "blood-1c",
                        "estimated_usd": 1.5,
                        "lease_ttl_s": 60,
                        "reservation_id": "b-1",
                        "now": 1700000000,
                    }
                ),
            ),
            "ledger reserve",
        )
        assert res["ok"] is True

        com = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "commit"],
                stdin_data=json.dumps(
                    {
                        "reservation_id": "b-1",
                        "actual_usd": 0.5,
                        "now": 1700000010,
                    }
                ),
            ),
            "ledger commit",
        )
        assert com["ok"] is True

        _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "reserve"],
                stdin_data=json.dumps(
                    {
                        "agent_id": "worker-blood",
                        "scope_key": "blood-1c",
                        "estimated_usd": 0.25,
                        "reservation_id": "b-2",
                    }
                ),
            ),
            "ledger reserve b-2",
        )
        rb = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "rollback"],
                stdin_data=json.dumps(
                    {
                        "reservation_id": "b-2",
                        "reason": "test_rollback",
                        "now": 1700000020,
                    }
                ),
            ),
            "ledger rollback",
        )
        assert rb["ok"] is True

        _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "reserve"],
                stdin_data=json.dumps(
                    {
                        "agent_id": "worker-blood",
                        "scope_key": "blood-1c",
                        "estimated_usd": 0.1,
                        "reservation_id": "b-3",
                    }
                ),
            ),
            "ledger reserve b-3",
        )
        exp = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "expire-settle"],
                stdin_data=json.dumps({"now": 1700000100}),
            ),
            "ledger expire-settle",
        )
        assert exp["ok"] is True

        summary = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                ["ledger", "--addr", addr, "summary"],
                stdin_data=json.dumps({}),
            ),
            "ledger summary",
        )
        assert summary["ok"] is True
        assert summary["result"]["ledger_spend_usd"] == pytest.approx(0.5)
        assert summary["result"]["total_cost_usd"] == pytest.approx(0.5)
        assert summary["result"]["window_spend_usd"] == pytest.approx(0.5)

        # Error handling for {"ok":false,"error":"insufficient_budget"}
        state.fail_next_error = "insufficient_budget"
        err_proc = _run_blood_cli(
            compiled_bus_comms_exe,
            ["ledger", "--addr", addr, "reserve"],
            stdin_data=json.dumps(
                {
                    "agent_id": "worker-blood",
                    "scope_key": "blood-1c",
                    "estimated_usd": 9999.0,
                }
            ),
        )
        if err_proc.stdout.strip():
            err_body = json.loads(err_proc.stdout)
            assert err_body.get("ok") is False
            assert err_body.get("error") == "insufficient_budget"
        else:
            assert err_proc.returncode != 0

    # Error handling for unreachable/closed loopback port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        closed_port = int(probe_sock.getsockname()[1])
    closed_proc = _run_blood_cli(
        compiled_bus_comms_exe,
        ["ledger", "--addr", f"127.0.0.1:{closed_port}", "ping"],
        stdin_data=json.dumps({}),
    )
    assert closed_proc.returncode != 0 or json.loads(closed_proc.stdout).get("ok") is False


def test_blood_status_queries_live_ledger_rpc_without_sqlite(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    repo_root, ops_dir, shifts_dir = _create_realistic_ops_fixture(tmp_path)
    with _LoopbackLedgerRpcServer() as (host, port, _state):
        _rpc_call(
            host,
            port,
            "reserve",
            {
                "agent_id": "status-test",
                "scope_key": "default",
                "estimated_usd": 2.0,
                "reservation_id": "s-1",
            },
            req_id="sr1",
        )
        _rpc_call(
            host,
            port,
            "commit",
            {"reservation_id": "s-1", "actual_usd": 1.25},
            req_id="sr2",
        )

        status_json = _parse_json_stdout(
            _run_blood_cli(
                compiled_bus_comms_exe,
                [
                    "status",
                    "--json",
                    "--repo",
                    str(repo_root),
                    "--ops-dir",
                    str(ops_dir),
                    "--shifts-dir",
                    str(shifts_dir),
                    "--ledger-addr",
                    f"{host}:{port}",
                ],
            ),
            "blood status --json with live ledger RPC",
        )
        assert status_json["schema_version"] == STATUS_SCHEMA_VERSION
        assert status_json["cost"]["ledger_spend_usd"] == pytest.approx(1.25)
        assert (ops_dir / "budget_ledger.db").exists() is False


# ---------------------------------------------------------------------------
# Section 6: Realistic Ops Fixture, Schema Parity & 10-Run Benchmark Receipt
# ---------------------------------------------------------------------------

def _create_realistic_ops_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a realistic `.ops/` workspace for parity and performance tests."""
    repo_root = tmp_path / "fixture_repo"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    inbox_dir = ops_dir / "bus_inbox"
    smartscripts_dir = ops_dir / "smartscripts"

    shifts_dir.mkdir(parents=True)
    inbox_dir.mkdir(parents=True)
    smartscripts_dir.mkdir(parents=True)

    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "title": "Blood 1C Parity Verification",
                "state": "active",
                "objective": "Verify wire parity and native status latency.",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text(
        "# Current State\nActive wave running 25 shift lanes.\n",
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"schema_version": "1.0", "mode": "adaptive"}, indent=2),
        encoding="utf-8",
    )

    # 25 shift cards: 12 done, 10 working, 3 stuck
    statuses = (["done"] * 12) + (["working"] * 10) + (["stuck"] * 3)
    for idx, st in enumerate(statuses):
        card = {
            "schema_version": "1.0",
            "shift_id": f"lane-{idx:02d}",
            "lane": f"lane-{idx:02d}",
            "status": st,
            "model": "gemini-helium-medium",
            "cost_usd": round(0.01 * (idx + 1), 4),
            "ts_utc": f"2026-12-26T00:{idx:02d}:00Z",
            "summary": f"Synthetic lane {idx:02d} in state {st}",
        }
        (shifts_dir / f"lane-{idx:02d}.json").write_text(
            json.dumps(card, indent=2),
            encoding="utf-8",
        )

    # 3 bus_inbox queues with 5 envelopes total
    env_specs = [
        ("cos", "@cos", EnvelopeKind.PR_READY, "PR ready 1"),
        ("cos", "@cos", EnvelopeKind.PR_READY, "PR ready 2"),
        ("l0", "@l0", EnvelopeKind.BLOCKED, "Blocked on dep"),
        ("l0", "@l0", EnvelopeKind.HANDOFF, "Shift handoff"),
        ("lane-00", "@lane:lane-00", EnvelopeKind.DONE, "Lane 00 complete"),
    ]
    for q_name, target, kind, msg in env_specs:
        env = make_envelope(to=target, kind=kind, message=msg)
        q_file = inbox_dir / f"{q_name}.jsonl"
        with q_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"recipient_key": target, "idempotency_key": env.idempotency_key, "envelope": env.to_dict()}) + "\n")

    # All 5 telemetry JSONL streams
    for stream_name in JSONL_STREAMS:
        stream_path = ops_dir / stream_name
        lines = [
            json.dumps(
                {
                    "ts_utc": f"2026-12-26T00:0{i}:00Z",
                    "event": "telemetry_tick",
                    "status": "ok",
                    "cost_usd": 0.001,
                }
            )
            for i in range(4)
        ]
        stream_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # jev_receipts.jsonl with 3 records
    jev_lines = [
        json.dumps({"ts_utc": f"2026-12-26T00:1{i}:00Z", "cost_usd_est": 0.0025})
        for i in range(3)
    ]
    (ops_dir / "jev_receipts.jsonl").write_text("\n".join(jev_lines) + "\n", encoding="utf-8")

    # smartscripts/exec_receipts.jsonl with 2 records
    ss_lines = [
        json.dumps({"ts_utc": f"2026-12-26T00:2{i}:00Z", "script": f"check_{i}"})
        for i in range(2)
    ]
    (smartscripts_dir / "exec_receipts.jsonl").write_text("\n".join(ss_lines) + "\n", encoding="utf-8")

    return repo_root, ops_dir, shifts_dir


def _get_windows_peak_rss_bytes(proc_handle: int) -> int:
    """Query PeakWorkingSetSize on Windows via psapi (with K32 fallback)."""

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    pmc = _PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    for dll_name, fn_name in (
        ("psapi", "GetProcessMemoryInfo"),
        ("kernel32", "K32GetProcessMemoryInfo"),
    ):
        try:
            dll = getattr(ctypes.windll, dll_name)
            fn = getattr(dll, fn_name)
            fn.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            fn.restype = wintypes.BOOL
            if fn(wintypes.HANDLE(proc_handle), ctypes.byref(pmc), pmc.cb):
                return int(pmc.PeakWorkingSetSize)
        except (AttributeError, OSError, TypeError):
            continue
    return 0


def _find_gnu_time() -> str | None:
    """Locate GNU `time` on Linux to isolate child RSS from parent `exec_mmap` inheritance."""
    for candidate in ("/usr/bin/time", shutil.which("time")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _measure_linux_with_gnu_time(
    time_bin: str,
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[float, int, str, int] | None:
    """Measure `cmd` via GNU `time -f %M -o <file> -- <cmd>` on Linux.

    On Linux, `exec_mmap()` folds `old_mm->hiwater_rss` into `signal->maxrss`
    for direct children of pytest (~68 MB) under both `fork()` and `vfork()`/
    `posix_spawn()`. Spawning via the tiny `/usr/bin/time` binary (~1.5 MB RSS)
    gives the target grandchild a clean `mm_struct` baseline so `ru_maxrss`
    reflects the target executable's true peak RSS.
    """
    fd, rss_path = tempfile.mkstemp(prefix="blood_rss_", suffix=".txt")
    os.close(fd)
    try:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [time_bin, "-f", "%M", "-o", rss_path, "--", *cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        raw_lines = [
            line.strip()
            for line in Path(rss_path)
            .read_text(encoding="utf-8", errors="replace")
            .splitlines()
            if line.strip()
        ]
        if raw_lines and raw_lines[-1].isdigit():
            rss_kib = int(raw_lines[-1])
            if rss_kib > 0:
                return elapsed_ms, rss_kib * 1024, proc.stdout, int(proc.returncode)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(rss_path)
    return None


def _measure_process_spawn(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[float, int, str, int]:
    """Run `cmd` and return `(elapsed_ms, peak_rss_bytes, stdout, returncode)`."""
    if os.name == "nt":
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stdout, _stderr = proc.communicate(timeout=30)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        peak_rss = _get_windows_peak_rss_bytes(int(proc._handle))  # type: ignore[attr-defined]
        return elapsed_ms, peak_rss, stdout, int(proc.returncode or 0)

    if sys.platform.startswith("linux"):
        time_bin = _find_gnu_time()
        if time_bin is not None:
            measured = _measure_linux_with_gnu_time(time_bin, cmd, env=env, cwd=cwd)
            if measured is not None:
                return measured

    if hasattr(os, "posix_spawnp"):
        cwd_matches = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        spawn_cmd: list[str] | None = None
        if cwd_matches:
            spawn_cmd = cmd
        elif sys.platform.startswith("linux"):
            env_bin = shutil.which("env")
            if env_bin:
                spawn_cmd = [env_bin, "-C", str(cwd), "--", *cmd]

        if spawn_cmd is not None:
            t0 = time.perf_counter()
            r_fd: int | None = None
            w_fd: int | None = None
            err_fd: int | None = None
            pid: int | None = None
            waited = False
            try:
                r_fd, w_fd = os.pipe()
                err_fd = os.open(os.devnull, os.O_WRONLY)
                file_actions = [
                    (os.POSIX_SPAWN_DUP2, w_fd, 1),
                    (os.POSIX_SPAWN_CLOSE, r_fd),
                    (os.POSIX_SPAWN_CLOSE, w_fd),
                    (os.POSIX_SPAWN_DUP2, err_fd, 2),
                    (os.POSIX_SPAWN_CLOSE, err_fd),
                ]
                spawn_env = dict(os.environ) if env is None else dict(env)
                pid = os.posix_spawnp(
                    spawn_cmd[0],
                    spawn_cmd,
                    spawn_env,
                    file_actions=file_actions,
                )
                os.close(w_fd)
                w_fd = None
                os.close(err_fd)
                err_fd = None

                chunks: list[bytes] = []
                while True:
                    chunk = os.read(r_fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                os.close(r_fd)
                r_fd = None

                _pid, status, rusage = os.wait4(pid, 0)
                waited = True
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                stdout = b"".join(chunks).decode("utf-8", errors="replace")
                rc = os.waitstatus_to_exitcode(status)
                max_rss = int(rusage.ru_maxrss)
                peak_rss = max_rss if sys.platform == "darwin" else max_rss * 1024
                return elapsed_ms, peak_rss, stdout, rc
            finally:
                for fd_num in (w_fd, err_fd, r_fd):
                    if fd_num is not None:
                        with contextlib.suppress(OSError):
                            os.close(fd_num)
                if pid is not None and not waited:
                    with contextlib.suppress(OSError):
                        os.wait4(pid, 0)

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout = proc.stdout.read() if proc.stdout is not None else ""
    if proc.stdout is not None:
        proc.stdout.close()
    _pid, status, rusage = os.wait4(proc.pid, 0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    rc = os.waitstatus_to_exitcode(status)
    # Linux reports ru_maxrss in KiB; macOS reports bytes.
    max_rss = int(rusage.ru_maxrss)
    peak_rss = max_rss if sys.platform == "darwin" else max_rss * 1024
    return elapsed_ms, peak_rss, stdout, rc


def _percentile_95(values: list[float]) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def test_realistic_ops_fixture_and_python_status_baseline(tmp_path: Path) -> None:
    repo_root, _ops_dir, _shifts_dir = _create_realistic_ops_fixture(tmp_path)
    view = read_status(repo_root)
    assert view["schema_version"] == STATUS_SCHEMA_VERSION
    assert view["exit_code"] == 0
    assert view["progress"] == {"total": 25, "done": 12, "working": 10, "stuck": 3}
    assert view["cost"]["jev_calls"] == 3
    assert view["cost"]["jev_cost_usd"] == pytest.approx(0.0075)
    assert view["cost"]["smartscript_runs"] == 2
    assert view["cost"]["state"] == "measured"

    elapsed_ms, peak_rss_bytes, stdout, rc = _measure_process_spawn(
        [sys.executable, "-c", "print('ok')"]
    )
    assert rc == 0
    assert stdout.strip() == "ok"
    assert elapsed_ms > 0
    assert peak_rss_bytes > 0


def test_status_schema_parity_and_all_formatters(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    repo_root, ops_dir, shifts_dir = _create_realistic_ops_fixture(tmp_path)
    py_view = read_status(repo_root)
    common_status_args = [
        "--repo",
        str(repo_root),
        "--ops-dir",
        str(ops_dir),
        "--shifts-dir",
        str(shifts_dir),
    ]
    blood_view = _parse_json_stdout(
        _run_blood_cli(
            compiled_bus_comms_exe,
            ["status", "--json", *common_status_args],
        ),
        "blood status --json",
    )

    assert set(py_view.keys()).issubset(set(blood_view.keys())), (
        f"Missing status_view.v1 top-level keys in Blood output: "
        f"{sorted(set(py_view.keys()) - set(blood_view.keys()))}"
    )
    assert blood_view["schema_version"] == py_view["schema_version"]
    assert blood_view["mission"] == py_view["mission"]
    assert blood_view["progress"] == py_view["progress"]
    assert len(blood_view["lanes"]) == len(py_view["lanes"])

    def _lane_state_counts(lanes: list[dict[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for lane in lanes:
            st = str(lane.get("state") or lane.get("status") or "")
            counts[st] = counts.get(st, 0) + 1
        return counts

    assert _lane_state_counts(blood_view["lanes"]) == _lane_state_counts(py_view["lanes"])
    assert blood_view["bus_inbox"]["queue_count"] == 3
    assert blood_view["bus_inbox"]["pending_envelopes"] == 5
    assert blood_view["cost"]["jev_calls"] == py_view["cost"]["jev_calls"]
    assert blood_view["cost"]["smartscript_runs"] == py_view["cost"]["smartscript_runs"]
    assert blood_view["cost"]["jev_cost_usd"] == pytest.approx(py_view["cost"]["jev_cost_usd"])

    # Default --dad output invariants
    uuid_re = re.compile(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    )
    dad_proc = _run_blood_cli(
        compiled_bus_comms_exe,
        ["status", *common_status_args],
    )
    assert dad_proc.returncode == 0, f"status (default Dad-mode) failed: {dad_proc.stderr}"
    dad_out = dad_proc.stdout
    assert dad_out.strip()
    assert len(dad_out.splitlines()) <= 15
    assert uuid_re.search(dad_out) is None
    assert "{" not in dad_out and "}" not in dad_out
    for jargon in ("pcp_card", "headRefOid", "MAST"):
        assert jargon not in dad_out

    # Verify remaining human formatters exit 0 and satisfy invariants.
    for flag in ("--tree", "--swarm", "--verbose", "--summary"):
        proc = _run_blood_cli(
            compiled_bus_comms_exe,
            ["status", flag, *common_status_args],
        )
        assert proc.returncode == 0, f"status {flag} failed: {proc.stderr}"
        assert proc.stdout.strip()
        if flag == "--summary":
            assert len(proc.stdout.encode("utf-8")) <= MAX_SUMMARY_BYTES


def test_status_head_to_head_latency_and_rss_benchmark(
    compiled_bus_comms_exe: Path, tmp_path: Path
) -> None:
    repo_root, ops_dir, shifts_dir = _create_realistic_ops_fixture(tmp_path)
    blood_cmd = [
        str(compiled_bus_comms_exe),
        "status",
        "--json",
        "--repo",
        str(repo_root),
        "--ops-dir",
        str(ops_dir),
        "--shifts-dir",
        str(shifts_dir),
    ]
    python_cmd = [
        sys.executable,
        "-m",
        "fractalpus.status_reader",
        "--json",
        "--repo",
        str(repo_root),
    ]
    env = os.environ.copy()

    # Warm-up run each.
    _measure_process_spawn(blood_cmd, env=env, cwd=REPO_ROOT)
    _measure_process_spawn(python_cmd, env=env, cwd=REPO_ROOT)

    blood_times: list[float] = []
    blood_rss: list[int] = []
    python_times: list[float] = []
    python_rss: list[int] = []

    for _ in range(10):
        b_ms, b_mem, _b_out, b_rc = _measure_process_spawn(blood_cmd, env=env, cwd=REPO_ROOT)
        assert b_rc == 0
        blood_times.append(b_ms)
        blood_rss.append(b_mem)

        p_ms, p_mem, _p_out, p_rc = _measure_process_spawn(python_cmd, env=env, cwd=REPO_ROOT)
        assert p_rc == 0
        python_times.append(p_ms)
        python_rss.append(p_mem)

    blood_median_ms = round(statistics.median(blood_times), 3)
    blood_p95_ms = _percentile_95(blood_times)
    python_median_ms = round(statistics.median(python_times), 3)
    python_p95_ms = _percentile_95(python_times)
    speedup = round(python_median_ms / max(blood_median_ms, 0.001), 2)
    blood_peak_rss_bytes = max(blood_rss)
    python_peak_rss_bytes = max(python_rss)

    receipt = {
        "runs": 10,
        "blood_median_ms": blood_median_ms,
        "blood_p95_ms": blood_p95_ms,
        "python_median_ms": python_median_ms,
        "python_p95_ms": python_p95_ms,
        "speedup": speedup,
        "blood_peak_rss_bytes": blood_peak_rss_bytes,
        "python_peak_rss_bytes": python_peak_rss_bytes,
    }
    print(f"[BENCHMARK_RECEIPT] {json.dumps(receipt)}")

    assert blood_median_ms < 20.0, f"Expected blood median < 20ms, got {blood_median_ms}ms"
    assert speedup >= 5.0, f"Expected speedup >= 5x, got {speedup}x"
    assert 0 < blood_peak_rss_bytes < python_peak_rss_bytes, (
        f"Expected 0 < blood peak RSS ({blood_peak_rss_bytes}) < python peak RSS ({python_peak_rss_bytes})"
    )
