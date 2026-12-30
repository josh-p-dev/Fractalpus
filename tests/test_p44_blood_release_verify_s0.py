"""Tests for P44-1 Pure-Blood S0 release_verify_s0 Python wiring and fallback parity."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from fractalpus.release_train.packaging_parity_auditor import (
    audit_native_manifest_surface,
    audit_packaging_parity,
    audit_wheel_surface,
    compute_manifest_sha256_s0,
    resolve_release_verify_s0_binary,
    verify_packaging_parity_s0,
)
from fractalpus.release_train.precut_hard_gate import (
    run_precut_hard_gate,
    scan_nul_canary,
    verify_precut_invariants_s0,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_minimal_repo(tmp_path: Path, version: str = "1.2.3") -> Path:
    repo = tmp_path / "repo"
    pkg = repo / "fractalpus"
    pkg.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{version}"\n\n'
        '[tool.setuptools.packages.find]\nwhere = ["."]\ninclude = ["fractalpus*"]\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": version}),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")
    return repo


def _build_wheel_from_repo(repo: Path, wheel_path: Path, version: str = "1.2.3") -> Path:
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(
            f"fractalpus-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        )
        for py_file in sorted((repo / "fractalpus").rglob("*.py")):
            rel = py_file.relative_to(repo).as_posix()
            zf.write(py_file, arcname=rel)
    return wheel_path


def test_resolve_binary_respects_disable_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for disabled in ("0", "off", "false", "disabled", "OFF"):
        monkeypatch.setenv("FRACTALPUS_RELEASE_VERIFY_S0_BIN", disabled)
        assert resolve_release_verify_s0_binary() is None


def test_compute_manifest_sha256_s0_order_independent_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_RELEASE_VERIFY_S0_BIN", "off")
    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    file_a.write_bytes(b"alpha")
    file_b.write_bytes(b"beta")

    res_ab = compute_manifest_sha256_s0(
        [
            {"path": "a.txt", "file_path": str(file_a), "sha256": ""},
            {"path": "b.txt", "file_path": str(file_b), "sha256": ""},
        ]
    )
    res_ba = compute_manifest_sha256_s0(
        [
            {"path": "b.txt", "file_path": str(file_b), "sha256": ""},
            {"path": "a.txt", "file_path": str(file_a), "sha256": ""},
        ]
    )
    assert res_ab["ok"] is True
    assert res_ab["used_native"] is False
    assert res_ab["entry_count"] == 2
    assert res_ab["manifest_sha256"] == res_ba["manifest_sha256"]


def test_verify_packaging_parity_s0_detects_drift_and_tampering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_RELEASE_VERIFY_S0_BIN", "off")
    expected = [
        {"path": "a.py", "sha256": _sha256_bytes(b"one")},
        {"path": "b.py", "sha256": _sha256_bytes(b"two")},
    ]
    actual = [
        {"path": "a.py", "sha256": _sha256_bytes(b"tampered")},
        {"path": "c.py", "sha256": _sha256_bytes(b"extra")},
    ]
    res = verify_packaging_parity_s0("wheel", "1.0.0", "2.0.0", expected, actual)
    assert res["ok"] is False
    assert res["used_native"] is False
    assert res["missing_files"] == ["b.py"]
    assert res["extra_files"] == ["c.py"]
    assert any("version_mismatch:expected=1.0.0,actual=2.0.0" in d for d in res["drift_details"])
    assert any("sha256_mismatch:a.py:" in d for d in res["drift_details"])
    assert len(res["receipt_sha256"]) == 64


def test_verify_precut_invariants_s0_detects_nul_and_zero_fill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_RELEASE_VERIFY_S0_BIN", "off")
    clean = tmp_path / "clean.txt"
    with_nul = tmp_path / "nul.txt"
    zero_fill = tmp_path / "zero.txt"
    clean.write_bytes(b"hello")
    with_nul.write_bytes(b"abc\x00def")
    zero_fill.write_bytes(b"\x00" * 16)

    res = verify_precut_invariants_s0("1.0.0", "1.0.0", [clean, with_nul, zero_fill])
    assert res["ok"] is False
    assert res["verdict"] == "block"
    assert res["used_native"] is False
    assert res["scanned_files"] == 3
    assert res["corrupted_count"] == 2
    reasons = {item["path"]: item["reason"] for item in res["corrupted_files"]}
    assert reasons[str(with_nul)] == "nul_byte_detected"
    assert reasons[str(zero_fill)] == "zero_fill_corrupted"

    mismatch = verify_precut_invariants_s0("1.0.0", "0.9.9", [clean])
    assert mismatch["ok"] is False
    assert mismatch["version_ok"] is False


def test_live_entrypoints_dispatch_with_s0_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_RELEASE_VERIFY_S0_BIN", "off")
    repo = _create_minimal_repo(tmp_path)
    wheel = _build_wheel_from_repo(repo, tmp_path / "fractalpus-1.2.3-py3-none-any.whl")

    artifact = tmp_path / "bin_tool.bin"
    artifact.write_bytes(b"binary-content")
    manifest = tmp_path / "native_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": "1.2.3",
                "artifacts": {
                    "bin_tool": {
                        "path": str(artifact),
                        "sha256": _sha256_bytes(b"binary-content"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    wheel_res = audit_wheel_surface(repo, wheel)
    assert wheel_res.ok is True

    native_res = audit_native_manifest_surface(repo, manifest)
    assert native_res.ok is True

    parity_res = audit_packaging_parity(repo, wheel_path=wheel, native_manifest=manifest)
    assert parity_res.ok is True

    canary_res = scan_nul_canary([repo])
    assert canary_res["corrupted_count"] == 0
    assert isinstance(canary_res.get("s0_receipt"), dict)
    assert canary_res["s0_receipt"]["used_native"] is False

    gate_report = run_precut_hard_gate(
        repo,
        static_only=True,
        wheel_path=wheel,
        native_manifest=manifest,
        scan_roots=[repo],
    )
    assert gate_report.passed is True
    assert gate_report.verdict == "pass"


def test_native_and_python_fallback_parity_when_available(tmp_path: Path) -> None:
    binary = resolve_release_verify_s0_binary()
    if binary is None:
        pytest.skip("native release_verify_s0 binary not built in this worktree")

    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    file_a.write_bytes(b"alpha")
    file_b.write_bytes(b"beta")

    entries = [
        {"path": "b.txt", "file_path": str(file_b), "sha256": ""},
        {"path": "a.txt", "file_path": str(file_a), "sha256": ""},
    ]
    native_m = compute_manifest_sha256_s0(entries, force_python_fallback=False)
    py_m = compute_manifest_sha256_s0(entries, force_python_fallback=True)
    assert native_m["used_native"] is True
    assert py_m["used_native"] is False
    assert native_m["manifest_sha256"] == py_m["manifest_sha256"]

    expected = [
        {"path": "a.py", "sha256": _sha256_bytes(b"one")},
        {"path": "b.py", "sha256": _sha256_bytes(b"two")},
    ]
    actual = [
        {"path": "a.py", "sha256": _sha256_bytes(b"tampered")},
        {"path": "c.py", "sha256": _sha256_bytes(b"extra")},
    ]
    native_p = verify_packaging_parity_s0("wheel", "1.0.0", "2.0.0", expected, actual)
    py_p = verify_packaging_parity_s0(
        "wheel", "1.0.0", "2.0.0", expected, actual, force_python_fallback=True
    )
    assert native_p["used_native"] is True
    assert py_p["used_native"] is False
    assert native_p["ok"] == py_p["ok"]
    assert native_p["missing_files"] == py_p["missing_files"]
    assert native_p["extra_files"] == py_p["extra_files"]
    assert native_p["drift_details"] == py_p["drift_details"]
    assert native_p["receipt_sha256"] == py_p["receipt_sha256"]
