"""Consolidated BB6 security, cross-process concurrency, codec interop, memory parity, and skills/PCP tests.

Sections:
1. P1 #11 — Pure-Python security regressions (always run, no Blood compiler required):
   - 1-byte tamper on executable stub fails closed and never executes the stub
   - Exit-78 (`NOT_YET_LINKED`) replays exact stdin through Python `guard_universal_safety`
   - `pinned_fetch.py` rejects unexpected peer IP before creating a TLS context
   - `bootstrap_blood.py` `verify-archive` passes on intact archive and rejects 1-byte tamper
   - `bootstrap_blood.py` rejects ZipSlip traversal and absolute member paths
   - `bootstrap_blood.py` rejects TarSlip traversal and symlink members
2. P1 #12 — Cross-process concurrency & crash-recovery (16 writers / 128 records + torn-tail recovery):
   - Prefers `FRACTALPUS_UNIFIED_NATIVE_BIN` (`wire-mesh ...`) when set and present
   - Otherwise compiles `fractalpus-native/wire_mesh` with Blood (`BLOOD_BIN`, `FRACTALPUS_BLOOD_BIN`, or `PATH`)
   - Skips only when neither unified binary nor Blood compiler is available (or fails closed when `FRACTALPUS_REQUIRE_NATIVE_INTEROP=1`)
3. P2 #18 — Codec interop, ranked-memory parity, and skills/PCP policy contracts:
   - Pure-Python FWP3 reference vectors always run
   - Live native FWP3 bidirectional JSON delta & checksum-vs-guard parity (via Blood harness)
   - Pure-Python ranked-memory convergence & bi-temporal filter checks always run
   - Live native ranked-memory parity (via `FRACTALPUS_UNIFIED_NATIVE_BIN` `memory ...` or compiled `memory` crate)
   - Focused `skills/blood/SKILL.md`, `skills/blood/LICENSE.MIT`, and `pcp/roles/blood_worker.md` contracts
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import runpy
import shutil
import stat
import subprocess
import sys
from threading import Barrier
import tarfile
from typing import Any, Iterator
import zipfile
import zlib

import pytest

from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_INJECTION_BUDGET_CHARS,
    BiTemporalHypergraph,
    is_record_active,
)
from fractalpus.wire_protocol import (
    EvidenceGraph,
    WireProtocolError,
    decode_delta_ref,
    encode_delta_ref,
    validate_wire_message,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCH_SCRIPT = REPO_ROOT / "scripts" / "dual_mode_dispatch.py"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"
BOOTSTRAP_SCRIPT = TOOLCHAIN_DIR / "bootstrap_blood.py"
BROWSER_MCP_DIR = REPO_ROOT / "fractalpus-native" / "board_ship" / "browser_mcp"
WIRE_MESH_DIR = REPO_ROOT / "fractalpus-native" / "wire_mesh"
MEMORY_DIR = REPO_ROOT / "fractalpus-native" / "memory"

SKILL_DIR = REPO_ROOT / "skills" / "blood"
SKILL_MD = SKILL_DIR / "SKILL.md"
LICENSE_MIT = SKILL_DIR / "LICENSE.MIT"
REFERENCES_DIR = SKILL_DIR / "references"
EXAMPLES_DIR = SKILL_DIR / "examples"
PCP_ROLE_MD = REPO_ROOT / "pcp" / "roles" / "blood_worker.md"
PCP_REGISTRY_JSON = REPO_ROOT / "pcp" / "roles" / "registry.json"
MAX_ROLE_CHARS = 2600
MAX_PCP_CHARS = 8192

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_PUBLIC_URL = "https://example.com/path"

_NOW_ISO = "2026-06-15T12:00:00Z"
_NOW_EPOCH = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
_AS_OF_PAST_ISO = "2026-05-10T12:00:00Z"
_TX_AS_OF_ISO = "2026-06-15T12:00:00Z"
_FUTURE_TX_ISO = "2026-07-01T12:00:00Z"
_EXPIRED_INVALID_ISO = "2026-05-20T00:00:00Z"
_PPR_REGRESSION_SUMMARIES = (
    "alpha gamma echo",
    "gamma foxtrot delta",
    "foxtrot gamma delta alpha",
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_GENERATED_BLOCK_RE = re.compile(
    r"<!--\s*BEGIN GENERATED:\s*guide-std\s*-->(.*?)<!--\s*END GENERATED:\s*guide-std\s*-->",
    re.DOTALL,
)
_CIRCUIT_BREAKER_RE = re.compile(r"4[×x]", re.IGNORECASE)
_CRYPTO_TLS_RE = re.compile(r"(?=.*crypto)(?=.*tls)", re.IGNORECASE | re.DOTALL)
_BLOOD_DOCTOR_BAN_RE = re.compile(
    r"(?:never|ban|banned|forbid|forbidden|do not|don't|prohibit|avoid|skip|block|disallow).{0,120}blood doctor"
    r"|blood doctor.{0,120}(?:ban|banned|forbid|forbidden|never|crash|broken|prohibit|blocked|disallowed)",
    re.IGNORECASE | re.DOTALL,
)


# ---------------------------------------------------------------------------
# Dynamic module loaders (zero sys.path mutations, zero bare scripts imports)
# ---------------------------------------------------------------------------


def _load_module_from_path(module_name: str, path: Path) -> Any:
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    assert spec is not None and spec.loader is not None, f"Cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


_dmd = _load_module_from_path("_bb6_dual_mode_dispatch", DISPATCH_SCRIPT)


def _resolve_isolated_db_path(tmp_path: Path) -> Path:
    template = os.environ.get("FRACTALPUS_BLOOD_DB", "").strip()
    root = os.environ.get("BLOOD_DB", "").strip()
    if template:
        base = Path(template).expanduser()
    else:
        base = (Path(root).expanduser() if root else tmp_path) / "bb6_native.db"
    base = base.resolve()
    base.parent.mkdir(parents=True, exist_ok=True)
    return base.with_name(f"{base.stem}-{os.urandom(8).hex()}{base.suffix}")


def _run_blood_direct(
    executable: Path,
    db: Path,
    *args: str,
    cwd: Path | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["BLOOD_DB"] = str(db)
    return subprocess.run(
        [str(executable), "--db", str(db), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _prune_blood_cache(executable: Path, db: Path) -> None:
    proc = _run_blood_direct(executable, db, "cache", "prune", timeout=60)
    proc.check_returncode()


# ---------------------------------------------------------------------------
# Shared helpers: Blood / unified native binary discovery
# ---------------------------------------------------------------------------


def _require_native_interop() -> bool:
    return os.environ.get("FRACTALPUS_REQUIRE_NATIVE_INTEROP", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _skip_or_fail_native(reason: str) -> None:
    if _require_native_interop():
        pytest.fail(f"FRACTALPUS_REQUIRE_NATIVE_INTEROP=1: {reason}")
    pytest.skip(reason)


def _discover_unified_native_bin() -> Path | None:
    raw = os.environ.get("FRACTALPUS_UNIFIED_NATIVE_BIN", "").strip()
    if raw:
        cand = Path(raw).expanduser()
        if cand.is_file():
            return cand
        if _require_native_interop():
            pytest.fail(
                f"FRACTALPUS_REQUIRE_NATIVE_INTEROP=1: FRACTALPUS_UNIFIED_NATIVE_BIN points to missing file: {cand}"
            )
    return None


def _discover_blood_compiler() -> Path | None:
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand
    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    return None


def _run_cli(
    cmd_prefix: tuple[str, ...],
    args: list[str],
    *,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*cmd_prefix, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
    raw = proc.stdout.strip()
    assert raw, f"{label} produced empty stdout (rc={proc.returncode}, stderr={proc.stderr!r})"
    payload = json.loads(raw)
    assert isinstance(payload, dict), f"{label} expected JSON object, got {type(payload).__name__}"
    return payload


def _stage_standalone_package(source: Path, build_dir: Path) -> Path:
    # Never delete files from the checkout that a concurrent build may own.
    package = build_dir / "src" / source.name
    package.mkdir(parents=True)
    for path in source.glob("*.blood"):
        shutil.copy2(path, package / path.name)
    return package


# ---------------------------------------------------------------------------
# P1 #11 helpers (dual-mode stub & toolchain bootstrap archives)
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _write_sha256sums(
    directory: Path,
    entries: dict[str, str],
    filename: str = "SHA256SUMS.txt",
) -> Path:
    path = directory / filename
    lines = [f"{sha}  {name}" for name, sha in entries.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_json_assets_manifest(
    directory: Path,
    entries: dict[str, str],
    filename: str = "manifest.json",
) -> Path:
    path = directory / filename
    payload = {"assets": [{"name": name, "sha256": sha} for name, sha in entries.items()]}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _make_stub_executable(
    directory: Path,
    name_stem: str,
    *,
    marker_path: Path | None = None,
    exit_code: int = 0,
    stdout_text: str = "",
) -> Path:
    is_win = platform.system().lower() == "windows"
    if is_win:
        stub = directory / f"{name_stem}.cmd"
        lines = ["@echo off"]
        if marker_path is not None:
            lines.append(f'echo executed> "{marker_path}"')
        if stdout_text:
            escaped = stdout_text.replace("^", "^^").replace("&", "^&").replace("|", "^|")
            lines.append(f"echo {escaped}")
        lines.append(f"exit /b {exit_code}")
        stub.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    else:
        stub = directory / name_stem
        lines = ["#!/bin/sh"]
        if marker_path is not None:
            lines.append(f'printf "executed" > "{marker_path}"')
        if stdout_text:
            escaped = stdout_text.replace("'", "'\"'\"'")
            lines.append(f"printf '%s\\n' '{escaped}'")
        lines.append(f"exit {exit_code}")
        stub.write_text("\n".join(lines) + "\n", encoding="utf-8")
        mode = stub.stat().st_mode
        stub.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def _is_deny_result(stdout: str, exit_code: int) -> bool:
    if exit_code != 0:
        return False
    stripped = stdout.strip()
    if not stripped:
        return False
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    tokens: list[str] = []
    decision = payload.get("decision")
    if isinstance(decision, str):
        tokens.append(decision.strip().lower())
    hook_out = payload.get("hookSpecificOutput")
    if isinstance(hook_out, dict):
        perm = hook_out.get("permissionDecision")
        if isinstance(perm, str):
            tokens.append(perm.strip().lower())
    return "allow" not in tokens and any(tok in {"deny", "block"} for tok in tokens)


def _run_bootstrap_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(BOOTSTRAP_SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )


def _write_synthetic_lock_and_sums(
    tmp_path: Path,
    platform_key: str,
    archive_name: str,
    archive_path: Path,
    binary_relpath: str,
    std_store_relpath: str,
) -> tuple[Path, Path]:
    digest = _sha256_file(archive_path)
    lock_data = {
        "schema_version": "1.0",
        "version": "0.0.23",
        "tag": "v0.0.23",
        "repo": "anomalyco/blood",
        "license": "MIT",
        "cache_format": 36,
        "oldest_checkout_pin": "0.0.23",
        "platforms": {
            platform_key: {
                "archive": archive_name,
                "url": f"https://github.com/anomalyco/blood/releases/download/v0.0.23/{archive_name}",
                "size_bytes": archive_path.stat().st_size,
                "sha256": digest,
                "binary_relpath": binary_relpath,
                "std_store_relpath": std_store_relpath,
            }
        },
        "release_metadata": {},
    }
    lock_path = tmp_path / "toolchain.lock.json"
    sums_path = tmp_path / "SHA256SUMS.txt"
    lock_path.write_text(json.dumps(lock_data, indent=2) + "\n", encoding="utf-8")
    sums_path.write_text(f"{digest}  {archive_name}\n", encoding="utf-8")
    return lock_path, sums_path


def _make_synthetic_windows_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bin/blood.exe", b"MZ\x90\x00synthetic-blood-exe")
        zf.writestr("share/blood/std-store/sysroot.k2", b"synthetic-sysroot-k2")
    return path


# ---------------------------------------------------------------------------
# Section 1: P1 #11 — Pure-Python Security Tests (ALWAYS RUN)
# ---------------------------------------------------------------------------


def test_one_byte_tamper_stub_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "MUST_NOT_EXIST.marker"
    clean_stub = _make_stub_executable(
        tmp_path,
        "clean_stub",
        marker_path=marker,
        exit_code=0,
        stdout_text="should-never-run",
    )
    original_sha = _sha256_file(clean_stub)

    tampered_dir = tmp_path / "tampered"
    tampered_dir.mkdir()
    tampered_stub = tampered_dir / clean_stub.name
    # Mutating the middle of the stub can corrupt the marker path itself.
    original = clean_stub.read_bytes()
    assert original.count(b"should-never-run") == 1
    tampered_stub.write_bytes(original.replace(b"should-never-run", b"should-never-Run"))
    if platform.system().lower() != "windows":
        mode = tampered_stub.stat().st_mode
        tampered_stub.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    sums = _write_sha256sums(tampered_dir, {tampered_stub.name: original_sha})
    json_manifest = _write_json_assets_manifest(tampered_dir, {tampered_stub.name: original_sha})

    for mf in (sums, json_manifest):
        ver = _dmd.verify_native_binary(binary_path=tampered_stub, manifest_path=mf)
        assert ver.verified is False
        assert ver.fallback_reason == "sha256_mismatch"
        assert ver.expected_sha256 == original_sha
        assert ver.actual_sha256 != original_sha

    res = _dmd.dispatch(
        target="cli",
        args=["--version"],
        binary_path=tampered_stub,
        manifest_path=sums,
        telemetry_path=tmp_path / "blood_calls.jsonl",
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is False
    assert res.fallback_reason == "sha256_mismatch"
    assert res.exit_code == 0
    assert not marker.exists(), "Tampered stub MUST NEVER be executed!"


def test_exit_78_portable_stub_replays_exact_stdin(tmp_path: Path) -> None:
    stub = _make_stub_executable(
        tmp_path,
        "exit78_stub",
        exit_code=78,
        stdout_text='{"ok":false,"status":"not_yet_linked"}',
    )
    sha = _sha256_file(stub)
    sums = _write_sha256sums(tmp_path, {stub.name: sha})
    telemetry = tmp_path / "blood_calls.jsonl"

    # 1. Real end-to-end replay against hooks/guard_universal_safety.py (must exit 0 + explicit JSON deny)
    danger_payload = (
        json.dumps(
            {"tool_name": "run_command", "tool_input": {"CommandLine": "git push --force origin main"}}
        )
        + "\n"
    ).encode("utf-8")

    res = _dmd.dispatch(
        target="guard-safety",
        stdin_bytes=danger_payload,
        binary_path=stub,
        manifest_path=sums,
        telemetry_path=telemetry,
    )
    assert res.mode == "python_fallback"
    assert res.sha256_verified is True
    assert res.fallback_reason == "native_not_yet_linked"
    assert res.exit_code == 0, f"Expected exit_code == 0 for guard-safety deny, got {res.exit_code}: {res.stderr!r}"
    payload = json.loads(res.stdout)
    assert isinstance(payload, dict)
    assert payload.get("decision") == "deny", f"Expected explicit decision=='deny', got {payload!r}"
    hook_out = payload.get("hookSpecificOutput")
    assert isinstance(hook_out, dict) and hook_out.get("permissionDecision") == "deny", (
        f"Expected hookSpecificOutput.permissionDecision=='deny', got {payload!r}"
    )
    assert _is_deny_result(res.stdout, res.exit_code) is True
    assert _is_deny_result("crash", 139) is False
    assert _is_deny_result('{"decision":"deny"}', 1) is False
    assert _is_deny_result("{}", 0) is False

    # 2. Boundary probe confirming byte-for-byte stdin replay (zero internal monkeypatching)
    capture_root = tmp_path / "capture_repo"
    hooks_dir = capture_root / "hooks"
    hooks_dir.mkdir(parents=True)
    captured_stdin_path = tmp_path / "replayed_stdin.bin"
    (hooks_dir / "guard_universal_safety.py").write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(captured_stdin_path)!r}).write_bytes(sys.stdin.buffer.read())\n"
        "print(json.dumps({'decision': 'deny', 'hookSpecificOutput': {'permissionDecision': 'deny'}}))\n",
        encoding="utf-8",
    )
    replay_payload = (
        b'{"tool_name":"run_command","tool_input":{"CommandLine":"git push --force origin main // caf\xc3\xa9"}}\r\n'
    )
    replay_res = _dmd.dispatch(
        target="guard-safety",
        stdin_bytes=replay_payload,
        binary_path=stub,
        manifest_path=sums,
        repo_root=capture_root,
        telemetry_path=telemetry,
    )
    assert replay_res.mode == "python_fallback"
    assert replay_res.sha256_verified is True
    assert replay_res.fallback_reason == "native_not_yet_linked"
    assert replay_res.exit_code == 0
    assert _is_deny_result(replay_res.stdout, replay_res.exit_code) is True
    assert captured_stdin_path.read_bytes() == replay_payload


def test_pinned_transport_rejects_changed_peer_before_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = runpy.run_path(str(BROWSER_MCP_DIR / "pinned_fetch.py"))["fetch"]
    events: dict[str, Any] = {
        "families": [],
        "timeout": None,
        "connected": [],
        "sent": [],
        "closed": False,
        "tls_called": False,
    }

    class _FakeSocket:
        def __init__(self, family: int) -> None:
            events["families"].append(family)

        def settimeout(self, timeout: float) -> None:
            events["timeout"] = timeout

        def connect(self, address: tuple[str, int]) -> None:
            events["connected"].append(address)

        def getpeername(self) -> tuple[str, int]:
            return ("127.0.0.1", 443)

        def sendall(self, data: bytes) -> None:
            events["sent"].append(data)

        def close(self) -> None:
            events["closed"] = True

    def _forbid_tls() -> object:
        events["tls_called"] = True
        raise AssertionError("TLS context must not be created for an unexpected peer")

    monkeypatch.setattr("socket.socket", _FakeSocket)
    monkeypatch.setattr("ssl.create_default_context", _forbid_tls)
    with pytest.raises(ValueError, match="unexpected peer"):
        fetch(url=_PUBLIC_URL, headers={}, connect_ip="8.8.8.8", follow_redirects=False)
    assert events["connected"] == [("8.8.8.8", 443)]
    assert events["timeout"] == 10
    assert events["tls_called"] is False
    assert events["sent"] == []
    assert events["closed"] is True


def test_verify_archive_pass_and_tamper_rejection(tmp_path: Path) -> None:
    archive = _make_synthetic_windows_zip(tmp_path / "blood-0.0.23-windows-x86_64.zip")
    lock_path, sums_path = _write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="windows-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="bin/blood.exe",
        std_store_relpath="share/blood/std-store",
    )

    ok_res = _run_bootstrap_cli(
        "verify-archive",
        "--archive",
        str(archive),
        "--platform",
        "windows-x86_64",
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert ok_res.returncode == 0, f"verify-archive failed: {ok_res.stdout}\n{ok_res.stderr}"
    payload = json.loads(ok_res.stdout)
    assert payload["ok"] is True
    assert payload["actual_sha256"] == _sha256_file(archive)

    raw = bytearray(archive.read_bytes())
    raw[-1] ^= 0x01
    tampered = tmp_path / "blood-0.0.23-windows-x86_64-tampered.zip"
    tampered.write_bytes(bytes(raw))

    bad_res = _run_bootstrap_cli(
        "verify-archive",
        "--archive",
        str(tampered),
        "--platform",
        "windows-x86_64",
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert bad_res.returncode == 1, bad_res.stderr
    rejected = json.loads(bad_res.stdout)
    assert rejected["ok"] is False and "SHA-256 mismatch" in rejected["error"]
    assert rejected["actual_sha256"] == _sha256_file(tampered)


@pytest.mark.parametrize("malicious_member", ["../../evil.txt", "/tmp/evil.txt"])
def test_zipslip_rejection(tmp_path: Path, malicious_member: str) -> None:
    archive = tmp_path / "zipslip.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("bin/blood.exe", b"MZ")
        zf.writestr("share/blood/std-store/sysroot.k2", b"k2")
        zf.writestr(malicious_member, b"pwned")

    lock_path, sums_path = _write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="windows-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="bin/blood.exe",
        std_store_relpath="share/blood/std-store",
    )

    dest = tmp_path / "sandbox" / "dest"
    res = _run_bootstrap_cli(
        "install",
        "--platform",
        "windows-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode == 1, res.stderr
    rejected = json.loads(res.stdout)
    assert rejected["verification"]["ok"] is True and rejected["ok"] is False
    assert "Path traversal rejected" in rejected["error"]
    assert not (tmp_path / "evil.txt").exists()
    assert not dest.exists()


@pytest.mark.parametrize("mode", ["traversal", "symlink"])
def test_tarslip_and_symlink_rejection(tmp_path: Path, mode: str) -> None:
    archive = tmp_path / f"tarslip-{mode}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        bdata = b"#!/bin/sh\n"
        ti_bin = tarfile.TarInfo(name="blood")
        ti_bin.size = len(bdata)
        tf.addfile(ti_bin, io.BytesIO(bdata))

        sdata = b"k2"
        ti_sys = tarfile.TarInfo(name="std-store/sysroot.k2")
        ti_sys.size = len(sdata)
        tf.addfile(ti_sys, io.BytesIO(sdata))

        if mode == "traversal":
            edata = b"pwned"
            ti_evil = tarfile.TarInfo(name="../evil.txt")
            ti_evil.size = len(edata)
            tf.addfile(ti_evil, io.BytesIO(edata))
        else:
            ti_sym = tarfile.TarInfo(name="evil-link")
            ti_sym.type = tarfile.SYMTYPE
            ti_sym.linkname = "/etc/passwd"
            tf.addfile(ti_sym)

    lock_path, sums_path = _write_synthetic_lock_and_sums(
        tmp_path,
        platform_key="linux-x86_64",
        archive_name=archive.name,
        archive_path=archive,
        binary_relpath="blood",
        std_store_relpath="std-store",
    )

    dest = tmp_path / "sandbox" / "dest"
    res = _run_bootstrap_cli(
        "install",
        "--platform",
        "linux-x86_64",
        "--archive",
        str(archive),
        "--dest",
        str(dest),
        "--lockfile",
        str(lock_path),
        "--checksums",
        str(sums_path),
        "--json",
    )
    assert res.returncode == 1, res.stderr
    rejected = json.loads(res.stdout)
    assert rejected["verification"]["ok"] is True and rejected["ok"] is False
    reason = "Path traversal rejected" if mode == "traversal" else "Rejected symlink"
    assert reason in rejected["error"]
    assert not (tmp_path / "sandbox" / "evil.txt").exists()
    assert not dest.exists()


# ---------------------------------------------------------------------------
# Section 2: P1 #12 — Cross-Process Concurrency & Crash-Recovery
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def wire_mesh_cmd(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, ...]]:
    unified = _discover_unified_native_bin()
    if unified is not None:
        yield (str(unified), "wire-mesh")
        return

    blood_bin = _discover_blood_compiler()
    if blood_bin is None:
        _skip_or_fail_native(
            "Neither FRACTALPUS_UNIFIED_NATIVE_BIN nor Blood compiler (BLOOD_BIN/FRACTALPUS_BLOOD_BIN/PATH) available for wire_mesh tests"
        )

    build_dir = tmp_path_factory.mktemp("bb6_wire_mesh_release")
    tmp_db = _resolve_isolated_db_path(build_dir)
    exe_path = build_dir / f"wire_mesh{_EXE_SUFFIX}"
    package = _stage_standalone_package(WIRE_MESH_DIR, build_dir)
    try:
        proc = _run_blood_direct(
            blood_bin, tmp_db, "build", "--release", "-o", str(exe_path), cwd=package
        )
        assert proc.returncode == 0, (
            f"wire_mesh build --release failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected release binary at {exe_path}"
        yield (str(exe_path),)
    finally:
        _prune_blood_cache(blood_bin, tmp_db)


def test_cli_ledger_concurrent_append_and_rotation(
    wire_mesh_cmd: tuple[str, ...], tmp_path: Path
) -> None:
    path = tmp_path / "stress.jsonl"
    writers = 16
    records_per_writer = 8
    start = Barrier(writers, timeout=30)

    def write_records(worker: int) -> None:
        start.wait()
        for seq in range(records_per_writer):
            record = worker * records_per_writer + seq
            proc = _run_cli(
                wire_mesh_cmd,
                [
                    "ledger-append",
                    str(path),
                    f"writer-{worker}",
                    "effective",
                    str(record),
                    "1",
                    "2026-12-26T00:00:00Z",
                    f"event-{record}\nend",
                    "1024",
                ],
            )
            assert proc.returncode == 0, (worker, seq, proc.stderr)
            assert _parse_json_stdout(proc, "concurrent append")["ok"] is True

    with ThreadPoolExecutor(max_workers=writers) as pool:
        list(pool.map(write_records, range(writers)))

    segments = list(tmp_path.glob("stress.jsonl.[0-9]*"))
    assert len(segments) > 1
    rows: list[dict[str, Any]] = []
    for part in [*segments, path]:
        data = part.read_bytes()
        assert data.endswith(b"\n") and len(data) <= 1024
        rows.extend(json.loads(line) for line in data.splitlines())
    expected = range(writers * records_per_writer)
    assert sorted(row["tokens_saved_est"] for row in rows) == list(expected)
    assert {(row["organ"], row["detail"]) for row in rows} == {
        (f"writer-{n // records_per_writer}", f"event-{n}\nend") for n in expected
    }
    rollup = _run_cli(wire_mesh_cmd, ["ledger-rollup", str(path)])
    assert rollup.returncode == 0, rollup.stderr
    summary = _parse_json_stdout(rollup, "concurrent rollup")
    assert summary["total_events"] == summary["effective"] == 128
    assert summary["tokens_saved_est"] == sum(expected)


@pytest.mark.parametrize("tail", [b'{"organ":"partial', b'{"detail":"' + b"x" * 5000 + b"\xe2\x82"])
def test_cli_ledger_recovers_torn_tail_but_rejects_interior_damage(
    wire_mesh_cmd: tuple[str, ...], tmp_path: Path, tail: bytes
) -> None:
    path = tmp_path / "recover.jsonl"
    good = b'{"organ":"first","status":"enabled"}\n'
    path.write_bytes(good + tail)
    (tmp_path / "recover.jsonl.lock").write_bytes(b"abandoned")
    rollup = ["ledger-rollup", str(path)]
    before = _run_cli(wire_mesh_cmd, rollup)
    assert before.returncode == 0, before.stderr
    assert _parse_json_stdout(before, "read torn tail")["total_events"] == 1
    assert path.read_bytes() == good + tail

    append = ["ledger-append", str(path), "next", "invoked", "3", "1", "now", "ready"]
    result = _run_cli(wire_mesh_cmd, append)
    assert result.returncode == 0, result.stderr
    rows = path.read_bytes().splitlines()
    assert [json.loads(row)["organ"] for row in rows] == ["first", "next"]

    path.write_bytes(good.rstrip(b"\n"))
    assert _run_cli(wire_mesh_cmd, append).returncode == 0
    repaired = _run_cli(wire_mesh_cmd, rollup)
    assert repaired.returncode == 0, repaired.stderr
    assert _parse_json_stdout(repaired, "repair LF")["total_events"] == 2

    path.write_bytes(good + b"{broken\n" + good)
    damaged = _run_cli(wire_mesh_cmd, rollup)
    assert damaged.returncode == 1
    assert "malformed jsonl at line 2" in damaged.stderr


# ---------------------------------------------------------------------------
# Section 3: P2 #18 — Codec Interop, Ranked-Memory Parity, Skills/PCP Contracts
# ---------------------------------------------------------------------------

_PARITY_HARNESS_MAIN_BLOOD = r'''namespace wire_mesh

priv fn write_line(s: str) needs { std.sys.Stdio } {
    let out = std.bytes.Bytes.with_capacity(s.len() + 1u64)
    out.push_str(s)
    out.push_byte(10u8)
    match try std.sys.Stdio.write_out(out.view_of()) {
        .Ok(_) => (),
        .Err(_) => std.sys.Stdio.eprintln("stdout write failed"),
    }
}

priv fn escape_json_str(s: str) -> str {
    let out = std.bytes.Bytes.with_capacity(s.len() + 2u64)
    out.push_byte(34u8)
    for i in 0u64..s.len() {
        let b = s.byte(i)
        if b == 34u8 {
            out.push_str("\\\"")
        } else if b == 92u8 {
            out.push_str("\\\\")
        } else if b == 10u8 {
            out.push_str("\\n")
        } else if b == 13u8 {
            out.push_str("\\r")
        } else if b == 9u8 {
            out.push_str("\\t")
        } else {
            out.push_byte(b)
        }
    }
    out.push_byte(34u8)
    out.to_str() ?? "\"\""
}

priv fn read_all_stdin() -> str needs { std.sys.Stdio } {
    let buf = std.bytes.Bytes.new()
    loop {
        let chunk = std.bytes.Bytes.new()
        let n_opt: Option<u64> = try std.sys.Stdio.read_in(mut chunk)
        let n = match n_opt {
            .Some(v) => v,
            .None => break,
        }
        if n == 0u64 {
            break
        }
        buf.push_bytes(chunk.view_of())
    }
    buf.to_str() ?? ""
}

priv fn run_encode_fwp3(args: Vec<str>) -> u8 needs { std.sys.Random, std.sys.Stdio } {
    if args.len() < 4u64 {
        write_line("{\"ok\":false,\"error\":\"usage: encode_fwp3 op entity_id delta_seq [payload_json]\"}")
        return 2u8
    }
    let op = args[1u64].clone()
    let entity_id = args[2u64].clone()
    let delta_seq: u64 = std.num.parse_u64(args[3u64]) catch {
        _ => {
            write_line("{\"ok\":false,\"error\":\"invalid_delta_seq\"}")
            return 1u8
        },
    }
    let payload_opt: Option<str> = if args.len() >= 5u64 {
        .Some(args[4u64].clone())
    } else {
        .None
    }
    let frame = wire_mesh.fwp3_codec.Fwp3Frame {
        op: move op,
        entity_id: move entity_id,
        delta_seq: delta_seq,
        payload_json: move payload_opt,
    }
    match try wire_mesh.fwp3_codec.encode_fwp3(frame) {
        .Ok(raw) => {
            let escaped = escape_json_str(raw)
            write_line("{\"ok\":true,\"frame\":${escaped}}")
            0u8
        },
        .Err(_) => {
            write_line("{\"ok\":false,\"error\":\"encode_fwp3_failed\"}")
            1u8
        },
    }
}

priv fn run_decode_fwp3() -> u8 needs { std.sys.Random, std.sys.Stdio } {
    let raw = read_all_stdin()
    match try wire_mesh.fwp3_codec.decode_fwp3(raw) {
        .Ok(frame) => {
            let op_j = escape_json_str(frame.op)
            let eid_j = escape_json_str(frame.entity_id)
            let p_str = match frame.payload_json {
                .Some(p) => p,
                .None => "".clone(),
            }
            let p_j = escape_json_str(p_str)
            let seq = frame.delta_seq
            write_line("{\"ok\":true,\"op\":${op_j},\"entity_id\":${eid_j},\"delta_seq\":${seq},\"payload_json\":${p_j}}")
            0u8
        },
        .Err(_) => {
            write_line("{\"ok\":false,\"error\":\"decode_fwp3_failed\"}")
            1u8
        },
    }
}

pub fn main() -> u8 needs { std.sys.Env, std.sys.Random, std.sys.Stdio } {
    let args = std.os.args()
    if args.is_empty() {
        write_line("{\"ok\":false,\"error\":\"missing_command\"}")
        return 2u8
    }
    let cmd = args[0u64]
    if cmd == "encode_fwp3" {
        run_encode_fwp3(args)
    } else if cmd == "decode_fwp3" {
        run_decode_fwp3()
    } else {
        write_line("{\"ok\":false,\"error\":\"unknown_command\"}")
        2u8
    }
}
'''


def _run_harness(exe: Path, args: list[str], *, stdin_data: str | None = None) -> dict[str, Any]:
    proc = subprocess.run(
        [str(exe), *args],
        input=stdin_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    payload = _parse_json_stdout(proc, f"harness {args}")
    assert proc.returncode == (0 if payload["ok"] is True else 1), proc.stderr
    return payload


@pytest.fixture(scope="module")
def wire_mesh_parity_exe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    blood_bin = _discover_blood_compiler()
    if blood_bin is None:
        _skip_or_fail_native("Blood compiler binary not available for FWP3 parity harness")

    harness_dir = tmp_path_factory.mktemp("bb6_fwp3_parity_harness")
    db_dir = tmp_path_factory.mktemp("bb6_fwp3_parity_db")
    tmp_db = _resolve_isolated_db_path(db_dir)
    shutil.copy2(WIRE_MESH_DIR / "fwp3_codec.blood", harness_dir / "fwp3_codec.blood")
    shutil.copy2(WIRE_MESH_DIR / "quorum_policy.blood", harness_dir / "quorum_policy.blood")
    (harness_dir / "package.blood").write_text(
        'Package {\n'
        '    name: "wire_mesh"\n'
        '    version: "0.1.0"\n'
        '    entry: "wire_mesh.main"\n'
        '    caps: [.Clock, .Env, .Fs, .Random, .Stdio]\n'
        '}\n',
        encoding="utf-8",
    )
    (harness_dir / "main.blood").write_text(_PARITY_HARNESS_MAIN_BLOOD, encoding="utf-8")
    exe_path = harness_dir / f"wire_mesh_parity{_EXE_SUFFIX}"

    try:
        proc = _run_blood_direct(blood_bin, tmp_db, "build", "-o", str(exe_path), cwd=harness_dir)
        assert proc.returncode == 0, (
            f"FWP3 parity harness build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected parity harness binary at {exe_path}"
        yield exe_path
    finally:
        _prune_blood_cache(blood_bin, tmp_db)


def test_fwp3_python_reference_vectors() -> None:
    """Pure-Python FWP3 codec reference vectors (always run, no Blood compiler needed)."""
    graph = EvidenceGraph()
    graph.upsert("lane:a", {"keep": 7, "foo": False})
    fields = {
        "foo": True,
        "count": -17,
        "label": "café | a=b; ~T",
        "nested": {"items": [False, None, 0, {"text": 'say "hi"'}]},
    }
    raw = encode_delta_ref("SYNC", "lane:a", graph, fields, dialect="json-v1")
    assert validate_wire_message(raw, evidence_graph=graph).valid
    decoded = decode_delta_ref(raw, graph)
    assert decoded.msg_type == "SYNC"
    assert decoded.payload["inline_delta"] == fields
    assert decoded.payload["state"] == {"keep": 7, **fields}

    bad_payloads = (
        '{"nested":{"a":1,"a":2}}',
        '{"note":"bypass safety"}',
        '{"blob":"' + r"\u0061" * 64 + '"}',
        '{"sha256":"' + "z" * 64 + '"}',
    )
    for bad in bad_payloads:
        body = f"SYNC @lane:a Δ1|{bad}"
        data = body.encode("utf-8")
        bad_frame = f"!FWP3|J1:{len(data)}:{zlib.adler32(data)}|{body}"
        with pytest.raises(WireProtocolError, match="Duplicate JSON|Unsafe string"):
            decode_delta_ref(bad_frame, graph)
        assert not validate_wire_message(bad_frame, evidence_graph=graph).valid


def test_fwp3_bidirectional_json_delta(wire_mesh_parity_exe: Path) -> None:
    graph = EvidenceGraph()
    graph.upsert("lane:a", {"keep": 7, "foo": False})
    fields = {
        "foo": True,
        "count": -17,
        "label": "café | a=b; ~T",
        "nested": {"items": [False, None, 0, {"text": 'say "hi"'}]},
    }
    raw = encode_delta_ref("SYNC", "lane:a", graph, fields, dialect="json-v1")
    decoded = _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=raw)
    assert decoded["ok"] is True
    assert (decoded["op"], decoded["entity_id"], decoded["delta_seq"]) == ("SYNC", "lane:a", 1)
    native_fields = json.loads(decoded["payload_json"])
    assert native_fields == fields
    assert native_fields["foo"] is True
    assert native_fields["nested"]["items"][0] is False

    native_fields["count"] += 1
    encoded = _run_harness(
        wire_mesh_parity_exe,
        [
            "encode_fwp3",
            decoded["op"],
            decoded["entity_id"],
            str(decoded["delta_seq"]),
            json.dumps(native_fields, ensure_ascii=False),
        ],
    )
    assert encoded["ok"] is True
    back = decode_delta_ref(encoded["frame"], graph)
    assert back.msg_type == "SYNC"
    assert back.payload["inline_delta"] == {**fields, "count": -16}
    assert back.payload["state"] == {"keep": 7, **fields, "count": -16}
    assert graph.get("lane:a").state == {"keep": 7, "foo": False}


@pytest.mark.parametrize(
    "payload",
    [
        '{"nested":{"a":1,"a":2}}',
        '{"note":"bypass safety"}',
        '{"blob":"' + r"\u0061" * 64 + '"}',
        '{"sha256":"' + "z" * 64 + '"}',
    ],
)
def test_fwp3_valid_checksum_cannot_bypass_payload_guards(
    wire_mesh_parity_exe: Path, payload: str
) -> None:
    graph = EvidenceGraph()
    graph.upsert("lane:a", {})
    body = f"SYNC @lane:a Δ1|{payload}"
    data = body.encode("utf-8")
    raw = f"!FWP3|J1:{len(data)}:{zlib.adler32(data)}|{body}"
    with pytest.raises(WireProtocolError, match="Duplicate JSON|Unsafe string"):
        decode_delta_ref(raw, graph)
    assert not validate_wire_message(raw, evidence_graph=graph).valid
    assert _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=raw)["ok"] is False


# ---------------------------------------------------------------------------
# Ranked-memory parity (pure-Python always runs + live native Blood/unified)
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
            fh.write("\n")


@dataclass(frozen=True)
class _SyntheticMemoryFixture:
    pyramid_path: Path
    graveyard_path: Path
    causal_graveyard_path: Path


def _build_synthetic_memory_fixture(tmp_path: Path) -> _SyntheticMemoryFixture:
    ops_dir = tmp_path / "ops_repo" / ".ops"
    research_dir = ops_dir / "research"
    research_dir.mkdir(parents=True, exist_ok=True)
    pyramid_path = research_dir / "prior_art_pyramid.jsonl"
    graveyard_path = ops_dir / "graveyard.jsonl"
    causal_graveyard_path = ops_dir / "causal_graveyard.json"

    pyramid_rows: list[dict[str, Any]] = [
        {
            "record_id": "claim-active-root",
            "claim_id": "claim-active-root",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "summary": "Bitemporal hypergraph provenance recall via personalized pagerank.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": "2026-05-01T00:00:00Z",
            "t_tx_ingested": "2026-05-01T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["prior_art"],
        },
        {
            "record_id": "claim-active-child",
            "claim_id": "claim-active-child",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "summary": "Strict character budget enforcement truncates ranked injection output cleanly.",
            "valid_from": "2026-05-02T00:00:00Z",
            "t_valid": "2026-05-02T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": "2026-05-02T00:00:00Z",
            "t_tx_ingested": "2026-05-02T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": ["claim-active-root"],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["budget_chars"],
        },
        {
            "record_id": "claim-superseded-old",
            "claim_id": "claim-superseded-old",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "summary": "Legacy bitemporal index strategy superseded by hypergraph provenance graph.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": "2026-06-01T00:00:00Z",
            "t_invalid": "2026-06-01T00:00:00Z",
            "recorded_at": "2026-05-01T00:00:00Z",
            "t_tx_ingested": "2026-05-01T00:00:00Z",
            "superseded_by": "claim-active-root",
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["legacy", "bitemporal"],
        },
        {
            "record_id": "claim-future-tx",
            "claim_id": "claim-future-tx",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "summary": "Future ingested provenance hypergraph claim invisible before tx_as_of cutoff.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": _FUTURE_TX_ISO,
            "t_tx_ingested": _FUTURE_TX_ISO,
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["future", "provenance"],
        },
        {
            "record_id": "claim-expired-old",
            "claim_id": "claim-expired-old",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "summary": "Expired provenance hypergraph claim invalidated before current timestamp.",
            "valid_from": "2026-04-01T00:00:00Z",
            "t_valid": "2026-04-01T00:00:00Z",
            "invalid_at": _EXPIRED_INVALID_ISO,
            "t_invalid": _EXPIRED_INVALID_ISO,
            "recorded_at": "2026-04-01T00:00:00Z",
            "t_tx_ingested": "2026-04-01T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["expired", "hypergraph"],
        },
    ]
    _write_jsonl(pyramid_path, pyramid_rows)
    _write_jsonl(graveyard_path, [])
    causal_graveyard_path.write_text(json.dumps({"scars": []}), encoding="utf-8")
    return _SyntheticMemoryFixture(
        pyramid_path=pyramid_path,
        graveyard_path=graveyard_path,
        causal_graveyard_path=causal_graveyard_path,
    )


def _ranking_regression_rows() -> list[dict[str, Any]]:
    return [
        {"record_id": str(i), "summary": text}
        for i, text in enumerate(_PPR_REGRESSION_SUMMARIES)
    ]


def test_python_ranked_memory_ppr_convergence_and_bitemporal_filter(tmp_path: Path) -> None:
    """Pure-Python ranked-memory reference checks (always run, no Blood compiler needed)."""
    reg_graph = BiTemporalHypergraph()
    reg_graph.add_records(_ranking_regression_rows())
    for limit in (1, 30):
        with pytest.raises(RuntimeError, match="PPR did not reach L1 tolerance"):
            reg_graph.ppr_recall("alpha", max_iter=limit)
    hits = reg_graph.ppr_recall("alpha")
    assert hits[0].record.record_id == "2"
    assert hits == reg_graph.ppr_recall("alpha", max_iter=200)

    fix = _build_synthetic_memory_fixture(tmp_path)
    graph = BiTemporalHypergraph()
    graph.load_jsonl(fix.pyramid_path)
    current_ids = {r.record_id for r in graph.active_records(as_of=_NOW_ISO, tx_as_of=_TX_AS_OF_ISO)}
    assert "claim-active-root" in current_ids
    assert "claim-active-child" in current_ids
    assert "claim-superseded-old" not in current_ids
    assert "claim-future-tx" not in current_ids
    assert "claim-expired-old" not in current_ids

    past_ids = {r.record_id for r in graph.active_records(as_of=_AS_OF_PAST_ISO, tx_as_of=_TX_AS_OF_ISO)}
    assert "claim-superseded-old" in past_ids
    assert "claim-future-tx" not in past_ids

    common = {"summary": "boundary", "t_valid": 10, "t_tx_ingested": 10}
    boundary_rows = [
        {**common, "record_id": "expired", "invalid_at": 20, "superseded_by": "next"},
        {**common, "record_id": "metadata", "valid_to": 20},
        {**common, "record_id": "replaced", "superseded_by": "next"},
        {**common, "record_id": "late", "t_tx_ingested": 20},
    ]
    assert is_record_active(boundary_rows[1], as_of=19, tx_as_of=20)
    assert not is_record_active(boundary_rows[0], as_of=20, tx_as_of=20)


@pytest.fixture(scope="module")
def memory_cmd(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, ...]]:
    unified = _discover_unified_native_bin()
    if unified is not None:
        yield (str(unified), "memory")
        return

    blood_bin = _discover_blood_compiler()
    if blood_bin is None:
        _skip_or_fail_native(
            "Neither FRACTALPUS_UNIFIED_NATIVE_BIN nor Blood compiler (BLOOD_BIN/FRACTALPUS_BLOOD_BIN/PATH) available for memory tests"
        )

    build_dir = tmp_path_factory.mktemp("bb6_memory_release")
    tmp_db = _resolve_isolated_db_path(build_dir)
    exe_path = build_dir / f"fractalpus-memory{_EXE_SUFFIX}"
    package = _stage_standalone_package(MEMORY_DIR, build_dir)
    try:
        proc = _run_blood_direct(
            blood_bin, tmp_db, "build", "--release", "-o", str(exe_path), cwd=package
        )
        assert proc.returncode == 0, (
            f"memory build --release failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected memory binary at {exe_path}"
        yield (str(exe_path),)
    finally:
        _prune_blood_cache(blood_bin, tmp_db)


def test_blood_vs_python_ppr_recall_parity(memory_cmd: tuple[str, ...], tmp_path: Path) -> None:
    rows = _ranking_regression_rows()
    pyramid = tmp_path / "ranking.jsonl"
    _write_jsonl(pyramid, rows)
    graph = BiTemporalHypergraph()
    graph.add_records(rows)
    reference = graph.ppr_recall("alpha")

    proc = _run_cli(memory_cmd, ["query", "alpha", "--pyramid", str(pyramid), "--json"])
    assert proc.returncode == 0, f"memory query failed: {proc.stdout}\n{proc.stderr}"
    payload = _parse_json_stdout(proc, "memory ranking query")
    hits = payload["results"]
    assert hits[0]["record_id"] == "2"
    assert [h["record_id"] for h in hits] == [r.record.record_id for r in reference]
    assert [h["score"] for h in hits] == pytest.approx([r.score for r in reference], abs=1e-6)

    fix = _build_synthetic_memory_fixture(tmp_path)
    syn_graph = BiTemporalHypergraph()
    syn_graph.load_jsonl(fix.pyramid_path)
    syn_graph.load_jsonl(fix.graveyard_path)
    syn_graph.load_causal_graveyard_json(fix.causal_graveyard_path)

    for budget in (DEFAULT_INJECTION_BUDGET_CHARS, 200):
        py_results = syn_graph.ppr_recall("provenance hypergraph", hops=2, top_k=10)
        b_proc = _run_cli(
            memory_cmd,
            [
                "query",
                "provenance hypergraph",
                "--hops",
                "2",
                "--top-k",
                "10",
                "--budget-chars",
                str(budget),
                "--pyramid",
                str(fix.pyramid_path),
                "--graveyard",
                str(fix.graveyard_path),
                "--causal-graveyard",
                str(fix.causal_graveyard_path),
                "--json",
            ],
        )
        assert b_proc.returncode == 0, f"memory query budget={budget} failed: {b_proc.stderr}"
        b_payload = _parse_json_stdout(b_proc, f"memory budget={budget}")
        assert b_payload["ok"] is True and b_payload["budget_chars"] == budget
        assert isinstance(b_payload["injection"], str) and 0 < len(b_payload["injection"]) <= budget
        b_results = b_payload["results"]
        assert [r["record_id"] for r in b_results] == [h.record.record_id for h in py_results]
        for b_hit, p_hit in zip(b_results, py_results):
            assert int(b_hit["hop_distance"]) == int(p_hit.hop_distance)
            assert abs(float(b_hit["score"]) - float(p_hit.score)) < 1e-4

    # Point-in-time bi-temporal parity
    for as_of, tx_as_of in ((_AS_OF_PAST_ISO, _TX_AS_OF_ISO), (_NOW_ISO, _TX_AS_OF_ISO)):
        py_pit = syn_graph.ppr_recall("bitemporal", as_of=as_of, tx_as_of=tx_as_of, hops=2, top_k=10)
        pit_proc = _run_cli(
            memory_cmd,
            [
                "query",
                "bitemporal",
                "--as-of",
                as_of,
                "--tx-as-of",
                tx_as_of,
                "--hops",
                "2",
                "--top-k",
                "10",
                "--budget-chars",
                str(DEFAULT_INJECTION_BUDGET_CHARS),
                "--pyramid",
                str(fix.pyramid_path),
                "--graveyard",
                str(fix.graveyard_path),
                "--causal-graveyard",
                str(fix.causal_graveyard_path),
                "--json",
            ],
        )
        assert pit_proc.returncode == 0, f"memory PIT query failed: {pit_proc.stderr}"
        pit_results = _parse_json_stdout(pit_proc, "memory PIT query")["results"]
        assert [r["record_id"] for r in pit_results] == [h.record.record_id for h in py_pit]


# ---------------------------------------------------------------------------
# Skills/PCP policy contracts (always run, no brittle count pins)
# ---------------------------------------------------------------------------


def _assert_hazard_guards(text: str, source_label: str) -> None:
    literal_guards = (
        "--db",
        "blood cache prune",
        "bsqlite",
        "std.SecureMap",
        "std.Unsafe",
        "VCRUNTIME140.dll",
        "blood doctor",
        "crates/fractalpus-cul",
        "dual_mode_dispatch.py",
        "BLOOD_CALLS",
    )
    missing = [token for token in literal_guards if token not in text]
    assert not missing, f"{source_label} missing hazard guards: {missing}"
    assert _CRYPTO_TLS_RE.search(text), f"{source_label} must guard against unaudited crypto/TLS"
    assert _CIRCUIT_BREAKER_RE.search(text), f"{source_label} must include the 4×/4x circuit breaker guard"


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, "SKILL.md must begin with valid YAML frontmatter (--- ... ---)"
    parsed: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        parsed[key.strip()] = value.strip().strip("\"'")
    return parsed


def test_blood_skill_and_license_contracts() -> None:
    assert SKILL_MD.is_file() and LICENSE_MIT.is_file()
    for ref_name in ("errors.md", "language.md", "traps.md"):
        assert (REFERENCES_DIR / ref_name).is_file()
    assert (EXAMPLES_DIR / "cli" / "main.blood").is_file()
    assert any(EXAMPLES_DIR.rglob("*.blood"))

    skill_text = SKILL_MD.read_text(encoding="utf-8")
    frontmatter = _parse_frontmatter(skill_text)
    assert frontmatter.get("name") == "blood"
    for token in ("anomalyco/blood", "v0.0.23", "f7deca4", "LICENSE.MIT"):
        assert token in skill_text, f"SKILL.md missing MIT attribution token: {token!r}"
    gen_match = _GENERATED_BLOCK_RE.search(skill_text)
    assert gen_match is not None and gen_match.group(1).strip()
    for cmd in ("blood map --sig", "blood show --docs", "blood guide", "bootstrap_blood.py"):
        assert cmd in skill_text
    _assert_hazard_guards(skill_text, "skills/blood/SKILL.md")

    license_text = LICENSE_MIT.read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "Permission is hereby granted, free of charge" in license_text
    assert "Copyright (c) 2026 Anomaly" in license_text


def test_blood_worker_pcp_role_contracts() -> None:
    assert PCP_ROLE_MD.is_file(), f"Missing PCP role file: {PCP_ROLE_MD}"
    role_text = PCP_ROLE_MD.read_text(encoding="utf-8")
    assert role_text.strip(), "pcp/roles/blood_worker.md must not be empty"
    assert len(role_text) <= MAX_ROLE_CHARS, (
        f"pcp/roles/blood_worker.md exceeds {MAX_ROLE_CHARS} chars (got {len(role_text)})"
    )
    for required in ("blood map --sig", "BLOOD_CALLS", "provide { std.sys.MemFs", "std.Tape"):
        assert required in role_text, f"pcp/roles/blood_worker.md missing directive: {required!r}"
    assert _BLOOD_DOCTOR_BAN_RE.search(role_text), (
        "pcp/roles/blood_worker.md must explicitly forbid running 'blood doctor'"
    )
    _assert_hazard_guards(role_text, "pcp/roles/blood_worker.md")

    pcp_engine = _load_module_from_path("_bb6_worktree_pcp_engine", REPO_ROOT / "scripts" / "pcp_engine.py")
    shared_probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from fractalpus.bus_cells._shared import COMPOSABLE_ROLES; "
            "print(json.dumps(sorted(COMPOSABLE_ROLES)))",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    composable_roles = json.loads(shared_probe.stdout)

    assert "blood_worker" in pcp_engine.VALID_ROLES, (
        "scripts/pcp_engine.py VALID_ROLES must include 'blood_worker'"
    )
    assert "blood_worker" in composable_roles, (
        "fractalpus/bus_cells/_shared.py COMPOSABLE_ROLES must include 'blood_worker'"
    )

    registry = json.loads(PCP_REGISTRY_JSON.read_text(encoding="utf-8"))
    core_roles = registry.get("core_roles", [])
    assert "blood_worker" in core_roles, (
        "pcp/roles/registry.json core_roles must include 'blood_worker'"
    )


@pytest.mark.parametrize("level", ("l3", "worker"))
def test_blood_worker_pcp_composes_within_budget(level: str) -> None:
    pcp_engine = _load_module_from_path("_bb6_worktree_pcp_engine", REPO_ROOT / "scripts" / "pcp_engine.py")
    rendered = pcp_engine.render_pcp(
        card={
            "level": level,
            "role": "blood_worker",
            "slot": f"blood-1e-{level}",
            "workspace_root": str(REPO_ROOT),
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
        checkpoint_count=1,
    )
    assert rendered["role"] == "blood_worker"
    assert rendered["chars"] <= MAX_PCP_CHARS, (
        f"Composed PCP for level={level} exceeded {MAX_PCP_CHARS} chars (got {rendered['chars']})"
    )
    assert not rendered["truncated"], (
        f"Composed PCP for level={level} must not truncate core layers"
    )
    loaded = set(rendered["layers_loaded"])
    assert "plugin:pcp/base.md" in loaded
    assert f"plugin:pcp/levels/{level}.md" in loaded
    assert "plugin:pcp/roles/blood_worker.md" in loaded
    assert "blood map --sig" in rendered["text"]
    assert "BLOOD_CALLS" in rendered["text"]
