"""Tests for GZ-3 live wheel-subpackage, hook-shim & native-binary parity drift verifier."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.upgrade_cells.live_wheel_hook_parity_drift_verifier import (
    HookShimSpec,
    verify_live_wheel_hook_parity_drift,
)
from fractalpus.upgrade_cells.native_bin_parity import (
    sha256_file,
    write_unified_manifest,
)

FIXED_TS = "2027-01-01T00:00:00+00:00"
SHA384_RE = re.compile(r"^[0-9a-f]{96}$")


def _make_synced_fixture(tmp_path: Path, version: str = "5.21.42", epoch: int = 7) -> dict[str, object]:
    pkg_root = tmp_path / "pkg"
    (pkg_root / "upgrade_cells").mkdir(parents=True)
    (pkg_root / "upgrade_cells" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "hooks").mkdir(parents=True)
    (pkg_root / "hooks" / "__init__.py").write_text("", encoding="utf-8")

    hook_file = tmp_path / "hook_shim.py"
    hook_file.write_text("# shim v1\n", encoding="utf-8")
    hook_sha = sha256_file(hook_file)

    bin_a = tmp_path / "bin_a" / "fractalpus_native"
    bin_b = tmp_path / "bin_b" / "fractalpus_native"
    bin_a.parent.mkdir()
    bin_b.parent.mkdir()
    bin_a.write_bytes(b"native-binary-payload-v1")
    bin_b.write_bytes(b"native-binary-payload-v1")

    manifest = tmp_path / "fractalpus-native-unified-manifest.json"
    write_unified_manifest(
        manifest,
        binary_path=bin_a,
        version=version,
        binary_dirs=[bin_a, bin_b],
        extra={"epoch": epoch},
    )
    return {
        "pkg_root": pkg_root,
        "hook_file": hook_file,
        "hook_sha": hook_sha,
        "bin_a": bin_a,
        "bin_b": bin_b,
        "manifest": manifest,
        "version": version,
        "epoch": epoch,
    }


def test_synchronized_install_passes_with_deterministic_sha384(tmp_path: Path) -> None:
    fx = _make_synced_fixture(tmp_path)
    kwargs = {
        "expected_version": fx["version"],
        "expected_epoch": fx["epoch"],
        "expected_subpackages": ["upgrade_cells", "hooks"],
        "package_root": fx["pkg_root"],
        "hook_shims": [
            HookShimSpec(
                name="pcp_recovery",
                path=fx["hook_file"],
                expected_version=fx["version"],
                actual_version=fx["version"],
                expected_sha256=fx["hook_sha"],
            )
        ],
        "interpreter_versions": {"py311": "5.21.42", "py312": "5.21.42"},
        "manifest_path": fx["manifest"],
        "binary_paths": [fx["bin_a"], fx["bin_b"]],
        "checked_at_utc": FIXED_TS,
    }
    r1 = verify_live_wheel_hook_parity_drift(**kwargs)
    r2 = verify_live_wheel_hook_parity_drift(**kwargs)

    assert r1.parity_ok is True
    assert r1.ok is True
    assert r1.violations == ()
    assert r1.native_manifest_status == "ok"
    assert SHA384_RE.match(r1.digest_sha384)
    assert r1.digest_sha384 == r2.digest_sha384

    serialized = r1.to_dict()
    assert "eta" not in json.dumps(serialized).lower()


def test_missing_wheel_subpackage_fails_closed(tmp_path: Path) -> None:
    fx = _make_synced_fixture(tmp_path)
    report = verify_live_wheel_hook_parity_drift(
        expected_version=fx["version"],
        expected_subpackages=["upgrade_cells", "hooks", "missing_cell"],
        package_root=fx["pkg_root"],
        checked_at_utc=FIXED_TS,
    )
    assert report.parity_ok is False
    assert report.missing_subpackages == ("missing_cell",)
    assert any(v.code == "WHEEL_SUBPACKAGE_MISSING" for v in report.violations)


def test_stale_native_epoch_and_minor_version_skew_fail_closed(tmp_path: Path) -> None:
    fx = _make_synced_fixture(tmp_path, version="5.21.41", epoch=6)
    report = verify_live_wheel_hook_parity_drift(
        expected_version="5.21.42",
        expected_epoch=7,
        manifest_path=fx["manifest"],
        binary_paths=[fx["bin_a"]],
        checked_at_utc=FIXED_TS,
    )
    codes = {v.code for v in report.violations}
    assert report.parity_ok is False
    assert "NATIVE_VERSION_SKEW" in codes
    assert "NATIVE_EPOCH_MISMATCH" in codes


def test_binary_sha256_mismatch_and_missing_binary_fail_closed(tmp_path: Path) -> None:
    fx = _make_synced_fixture(tmp_path)
    fx["bin_b"].write_bytes(b"corrupted-binary-payload")
    missing_bin = tmp_path / "bin_c" / "fractalpus_native"

    report = verify_live_wheel_hook_parity_drift(
        expected_version=fx["version"],
        expected_epoch=fx["epoch"],
        manifest_path=fx["manifest"],
        binary_paths=[fx["bin_a"], fx["bin_b"], missing_bin],
        checked_at_utc=FIXED_TS,
    )
    codes = {v.code for v in report.violations}
    assert report.parity_ok is False
    assert "NATIVE_BINARY_SHA256_MISMATCH" in codes
    assert "NATIVE_BINARY_MISSING" in codes


def test_hook_shim_missing_version_drift_and_sha256_mismatch_fail_closed(tmp_path: Path) -> None:
    fx = _make_synced_fixture(tmp_path)
    report = verify_live_wheel_hook_parity_drift(
        expected_version=fx["version"],
        hook_shims=[
            HookShimSpec(
                name="missing_shim",
                path=tmp_path / "does_not_exist.py",
                expected_version="5.21.42",
            ),
            HookShimSpec(
                name="drifted_shim",
                path=fx["hook_file"],
                expected_version="5.21.42",
                actual_version="5.21.40",
                expected_sha256="0" * 64,
            ),
        ],
        checked_at_utc=FIXED_TS,
    )
    codes = {v.code for v in report.violations}
    assert report.parity_ok is False
    assert set(report.drifted_hook_shims) == {"drifted_shim", "missing_shim"}
    assert "HOOK_SHIM_MISSING" in codes
    assert "HOOK_SHIM_VERSION_DRIFT" in codes
    assert "HOOK_SHIM_SHA256_MISMATCH" in codes


def test_multi_interpreter_python_skew_fails_closed(tmp_path: Path) -> None:
    report = verify_live_wheel_hook_parity_drift(
        expected_version="5.21.42",
        interpreter_versions={"py311": "5.21.40", "py312": "5.21.42"},
        checked_at_utc=FIXED_TS,
    )
    assert report.parity_ok is False
    assert report.lagging_interpreters == ("py311",)
    assert any(v.code == "PYTHON_INTERPRETER_SKEW" for v in report.violations)


def test_missing_and_corrupt_native_manifest_fail_closed(tmp_path: Path) -> None:
    missing_report = verify_live_wheel_hook_parity_drift(
        expected_version="5.21.42",
        manifest_path=tmp_path / "absent-manifest.json",
        checked_at_utc=FIXED_TS,
    )
    assert missing_report.parity_ok is False
    assert missing_report.native_manifest_status == "missing"
    assert any(v.code == "NATIVE_MANIFEST_MISSING" for v in missing_report.violations)

    corrupt_path = tmp_path / "corrupt-manifest.json"
    corrupt_path.write_text("{not-json", encoding="utf-8")
    corrupt_report = verify_live_wheel_hook_parity_drift(
        expected_version="5.21.42",
        manifest_path=corrupt_path,
        checked_at_utc=FIXED_TS,
    )
    assert corrupt_report.parity_ok is False
    assert corrupt_report.native_manifest_status == "corrupt"
    assert any(v.code == "NATIVE_MANIFEST_CORRUPT" for v in corrupt_report.violations)
    assert corrupt_report.digest_sha384 != missing_report.digest_sha384
