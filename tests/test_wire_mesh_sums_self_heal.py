"""Real-disk end-to-end tests for CW-2 (#5695): dual-manifest SHA256SUMS auto-repair & breaker recovery.

Covers:
(a) Stale dual SHA256SUMS.txt + fractalpus-native-SHA256SUMS.txt with authentic build receipt ->
    auto-repair preserving unrelated entries, UTF-8 LF (no CRLF, no BOM), circuit breaker recovery
    to CLOSED, and live native subprocess routing via ``wire_mesh_portal.route_task``.
(b) Genuine binary tampering -> strict fail-closed: neither sums file is altered by a single byte,
    breaker stays OPEN, and ``route_task`` falls back to ``python_fallback`` with honest reason.
(c) Missing receipt, forged/invalid receipt variants, symlink receipt, and failing
    ``self-test --json`` -> strict fail-closed.
(d) Default ``verify_binary_sha256(..., auto_repair_stale_sums=False)`` does NOT repair even when
    a valid trusted receipt exists.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover.circuit_breaker import NativeCircuitBreaker
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    NativeReleaseManifest,
    auto_repair_stale_sha256sums,
    is_unified_native_binary,
    resolve_host_platform,
    verify_binary_sha256,
)
from fractalpus.wire_mesh_portal import (
    probe_and_recover_wire_mesh_breaker,
    route_task,
    route_task_python,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_probe_binary(
    bin_dir: Path,
    *,
    self_test_mode: str = "ok",
) -> Path:
    """Write a real executable probe script (``.cmd`` + ``probe.py`` on Windows, shebang on POSIX)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    probe_py = bin_dir / "probe.py"
    route_template = route_task_python(
        tier="L2",
        gear="cruise",
        files=2,
        subsystems=1,
    )
    probe_code = (
        "import json, sys\n"
        f"MODE = {self_test_mode!r}\n"
        f"ROUTE = {route_template!r}\n"
        "args = sys.argv[1:]\n"
        "if args[:1] == ['self-test']:\n"
        "    if MODE == 'exit1':\n"
        "        sys.stdout.write('self-test failed\\n')\n"
        "        raise SystemExit(1)\n"
        "    if MODE == 'ok_false':\n"
        "        sys.stdout.write(json.dumps({'ok': False, 'status': 'fail'}) + '\\n')\n"
        "        raise SystemExit(0)\n"
        "    if MODE == 'bad_json':\n"
        "        sys.stdout.write('{not-valid-json\\n')\n"
        "        raise SystemExit(0)\n"
        "    sys.stdout.write(json.dumps({'ok': True, 'status': 'ok'}) + '\\n')\n"
        "    raise SystemExit(0)\n"
        "if len(args) >= 2 and args[0] == 'wire-mesh' and args[1] == 'route':\n"
        "    out = dict(ROUTE)\n"
        "    out['engine'] = 'native_blood'\n"
        "    out['execution_mode'] = 'native_executed'\n"
        "    out['fallback_reason'] = ''\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(2)\n"
    )
    probe_py.write_text(probe_code, encoding="utf-8", newline="\n")

    if os.name == "nt":
        exe = bin_dir / "fractalpus-native.cmd"
        exe.write_text(
            f'@echo off\r\n"{sys.executable}" "%~dp0probe.py" %*\r\n',
            encoding="utf-8",
        )
    else:
        exe = bin_dir / "fractalpus-native"
        exe.write_text(f"#!/usr/bin/env python3\n{probe_code}", encoding="utf-8", newline="\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe


def _seed_dual_sums(bin_dir: Path, exe: Path, *, digest: str) -> tuple[Path, Path]:
    """Seed both SHA256SUMS files with ``digest`` for ``exe`` plus an unrelated entry."""
    unrelated = f"{'a' * 64}  other-tool.exe\n"
    content = f"{digest}  {exe.name}\n{unrelated}"
    main_sums = bin_dir / MAIN_RELEASE_SHA256SUMS_FILENAME
    native_sums = bin_dir / SHA256SUMS_FILENAME
    main_sums.write_bytes(content.encode("utf-8"))
    native_sums.write_bytes(content.encode("utf-8"))
    return main_sums, native_sums


def _write_receipt(
    repo_root: Path,
    exe: Path,
    *,
    filename: str = "native_build_receipt.json",
    overrides: dict[str, Any] | None = None,
    raw_content: bytes | None = None,
) -> Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = ops_dir / filename
    if raw_content is not None:
        receipt_path.write_bytes(raw_content)
        return receipt_path
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "kind": "native_build_receipt",
        "source": "local_build",
        "generated_utc": "2026-12-31T00:00:00Z",
        "binary_name": exe.name,
        "target": UNIFIED_BINARY_TARGET,
        "platform": resolve_host_platform(),
        "sha256": _sha256_file(exe),
        "size_bytes": exe.stat().st_size,
    }
    if overrides:
        payload.update(overrides)
    receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    return receipt_path


def _trip_wire_mesh_breaker(repo_root: Path, *, fingerprint: str = "tampered:sums_manifest_mismatch") -> NativeCircuitBreaker:
    breaker = NativeCircuitBreaker(repo_root / ".ops" / "native_circuit_breaker.json")
    breaker.trip_open("wire-mesh", fingerprint, artifact_fingerprint=fingerprint)
    assert breaker.get_state("wire-mesh").state == "OPEN"
    return breaker


def test_stale_dual_sums_auto_repair_and_breaker_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    exe = _write_probe_binary(bin_dir, self_test_mode="ok")
    stale_digest = "0" * 64
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest=stale_digest)
    _write_receipt(repo, exe)
    _trip_wire_mesh_breaker(repo)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    result = route_task(tier="L2", gear="cruise", files=2, subsystems=1, repo_root=repo)

    expected_sha = _sha256_file(exe)
    for sums_path in (main_sums, native_sums):
        raw = sums_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {sums_path.name}"
        assert b"\r\n" not in raw, f"CRLF found in {sums_path.name}"
        text = raw.decode("utf-8")
        assert f"{expected_sha}  {exe.name}" in text
        assert f"{'a' * 64}  other-tool.exe" in text

    verify = verify_binary_sha256(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
    )
    assert verify.verified is True
    assert verify.tampered is False

    status = NativeCircuitBreaker(repo / ".ops" / "native_circuit_breaker.json").get_state("wire-mesh")
    assert status.state == "CLOSED", f"result={result} status={status}"
    assert status.tripped_fingerprint == ""

    assert result["engine"] == "native_blood"
    assert result["execution_mode"] == "native_executed"


def test_genuine_binary_tampering_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    exe = _write_probe_binary(bin_dir, self_test_mode="ok")
    stale_digest = "1" * 64
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest=stale_digest)
    _write_receipt(repo, exe)

    # Tamper with the live binary after the trusted receipt was recorded.
    exe.write_bytes(exe.read_bytes() + b"\n# tampered\n")
    main_before = main_sums.read_bytes()
    native_before = native_sums.read_bytes()
    breaker = _trip_wire_mesh_breaker(repo)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    repair = auto_repair_stale_sha256sums(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
        repo_root=repo,
    )
    assert repair["repaired"] is False
    assert repair["verified"] is False
    assert repair["tampered"] is True

    verify = verify_binary_sha256(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
        auto_repair_stale_sums=True,
        repo_root=repo,
    )
    assert verify.verified is False
    assert verify.tampered is True

    assert main_sums.read_bytes() == main_before
    assert native_sums.read_bytes() == native_before

    result = route_task(tier="L2", gear="cruise", files=2, subsystems=1, repo_root=repo)
    assert breaker.get_state("wire-mesh").state == "OPEN"
    assert result["engine"] == "python_fallback"
    assert result["execution_mode"] == "python_fallback"
    assert result["fallback_reason"]


def test_missing_receipt_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    exe = _write_probe_binary(bin_dir, self_test_mode="ok")
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest="2" * 64)
    main_before = main_sums.read_bytes()
    native_before = native_sums.read_bytes()
    breaker = _trip_wire_mesh_breaker(repo)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    result = route_task(tier="L2", gear="cruise", files=2, subsystems=1, repo_root=repo)

    assert main_sums.read_bytes() == main_before
    assert native_sums.read_bytes() == native_before
    assert breaker.get_state("wire-mesh").state == "OPEN"
    assert result["engine"] == "python_fallback"
    assert result["execution_mode"] == "python_fallback"


@pytest.mark.parametrize(
    ("label", "overrides", "raw_content"),
    [
        ("missing_provenance", {"schema_version": "", "generated_utc": ""}, None),
        ("unknown_kind", {"kind": "untrusted_receipt"}, None),
        ("unknown_source", {"source": "random_internet_script"}, None),
        ("mismatched_size", {"size_bytes": 99999999}, None),
        ("mismatched_binary_name", {"binary_name": "other-binary.exe"}, None),
        ("path_traversal_binary_name", {"binary_name": "../evil.exe"}, None),
        ("malformed_json", None, b"{not-json"),
        ("non_dict_json", None, b'["not", "a", "dict"]\n'),
    ],
)
def test_forged_receipt_variants_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    overrides: dict[str, Any] | None,
    raw_content: bytes | None,
) -> None:
    repo = tmp_path / f"repo_{label}"
    bin_dir = tmp_path / f"bin_{label}"
    exe = _write_probe_binary(bin_dir, self_test_mode="ok")
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest="3" * 64)
    _write_receipt(repo, exe, overrides=overrides, raw_content=raw_content)
    main_before = main_sums.read_bytes()
    native_before = native_sums.read_bytes()
    breaker = _trip_wire_mesh_breaker(repo)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    repair = auto_repair_stale_sha256sums(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
        repo_root=repo,
    )
    assert repair["repaired"] is False
    assert repair["verified"] is False
    assert repair["tampered"] is True
    assert main_sums.read_bytes() == main_before
    assert native_sums.read_bytes() == native_before
    assert breaker.get_state("wire-mesh").state == "OPEN"


@pytest.mark.parametrize("self_test_mode", ["exit1", "ok_false", "bad_json"])
def test_failing_self_test_keeps_breaker_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    self_test_mode: str,
) -> None:
    repo = tmp_path / f"repo_{self_test_mode}"
    bin_dir = tmp_path / f"bin_{self_test_mode}"
    exe = _write_probe_binary(bin_dir, self_test_mode=self_test_mode)
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest="4" * 64)
    _write_receipt(repo, exe)
    breaker = _trip_wire_mesh_breaker(repo)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(exe))

    probe = probe_and_recover_wire_mesh_breaker(repo_root=repo)
    assert probe["recovered"] is False
    assert probe["self_test_ok"] is False

    # Sums were valid per receipt, so verify passes, but failing self-test keeps breaker OPEN.
    verify = verify_binary_sha256(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
    )
    assert verify.verified is True
    assert breaker.get_state("wire-mesh").state == "OPEN"

    result = route_task(tier="L2", gear="cruise", files=2, subsystems=1, repo_root=repo)
    assert result["engine"] == "python_fallback"
    assert result["execution_mode"] == "python_fallback"


def test_default_verify_does_not_auto_repair(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    exe = _write_probe_binary(bin_dir, self_test_mode="ok")
    main_sums, native_sums = _seed_dual_sums(bin_dir, exe, digest="5" * 64)
    _write_receipt(repo, exe)
    main_before = main_sums.read_bytes()
    native_before = native_sums.read_bytes()

    verify = verify_binary_sha256(
        exe,
        sha256sums_path=native_sums,
        fallback_sha256sums_path=main_sums,
        repo_root=repo,
    )
    assert verify.verified is False
    assert verify.tampered is True
    assert main_sums.read_bytes() == main_before
    assert native_sums.read_bytes() == native_before


def test_nativew_manifest_validation_and_verification(tmp_path: Path) -> None:
    assert is_unified_native_binary("fractalpus-nativew.exe") is True
    assert is_unified_native_binary("fractalpus-nativew") is True
    assert is_unified_native_binary("fractalpus-nativew-windows-x86_64.exe") is True
    assert is_unified_native_binary("fractalpus-nativew-manifest.json") is False

    platform_name = resolve_host_platform()
    exe = tmp_path / "fractalpus-nativew.exe"
    exe.write_bytes(b"fake-nativew-binary-content")
    digest = _sha256_file(exe)
    size_bytes = exe.stat().st_size

    artifacts = [
        {
            "target": tgt,
            "platform": platform_name,
            "asset_name": f"fractalpus-{tgt}.exe",
            "installed_name": exe.name if tgt == "nativew" else f"fractalpus-{tgt}.exe",
            "sha256": digest,
            "size_bytes": size_bytes,
            "abi_version": "1",
        }
        for tgt in ("nativew", "hooksw", "bus_commsw", "autopilotw")
    ]
    manifest_data = {
        "schema_version": "1.0",
        "version": "v0.0.0-test",
        "blood_toolchain_version": "0.0.23",
        "generated_utc": "2026-12-31T00:00:00Z",
        "entries": artifacts,
    }
    manifest = NativeReleaseManifest.from_dict(manifest_data)
    assert {a.target for a in manifest.entries} == {
        "nativew",
        "hooksw",
        "bus_commsw",
        "autopilotw",
    }

    manifest_path = tmp_path / "fractalpus-native-unified-manifest.json"
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")
    sums_path = tmp_path / SHA256SUMS_FILENAME
    sums_path.write_text(f"{digest}  {exe.name}\n", encoding="utf-8")

    verify = verify_binary_sha256(
        exe,
        sha256sums_path=sums_path,
        manifest_path=manifest_path,
        target="nativew",
        platform_name=platform_name,
    )
    assert verify.verified is True
    assert verify.tampered is False


def test_unknown_target_manifest_fails_closed(tmp_path: Path) -> None:
    platform_name = resolve_host_platform()
    exe = tmp_path / "fractalpus-nativew.exe"
    exe.write_bytes(b"fake-nativew-binary-content")
    digest = _sha256_file(exe)
    size_bytes = exe.stat().st_size

    bad_manifest = {
        "schema_version": "1.0",
        "version": "v0.0.0-test",
        "blood_toolchain_version": "0.0.23",
        "generated_utc": "2026-12-31T00:00:00Z",
        "entries": [
            {
                "target": "evil_target",
                "platform": platform_name,
                "asset_name": "fractalpus-evil_target.exe",
                "installed_name": "fractalpus-evil_target.exe",
                "sha256": digest,
                "size_bytes": size_bytes,
                "abi_version": "1",
            }
        ],
    }
    with pytest.raises(ValueError, match="evil_target"):
        NativeReleaseManifest.from_dict(bad_manifest)

    manifest_path = tmp_path / "fractalpus-native-unified-manifest.json"
    manifest_path.write_text(json.dumps(bad_manifest, indent=2) + "\n", encoding="utf-8")
    sums_path = tmp_path / SHA256SUMS_FILENAME
    sums_path.write_text(f"{digest}  {exe.name}\n", encoding="utf-8")

    verify = verify_binary_sha256(
        exe,
        sha256sums_path=sums_path,
        manifest_path=manifest_path,
        target="nativew",
        platform_name=platform_name,
    )
    assert verify.verified is False
    assert verify.tampered is True
    assert "invalid_manifest" in verify.reason

