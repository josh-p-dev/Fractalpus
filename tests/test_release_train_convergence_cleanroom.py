"""Behavioral fail-closed tests for release-train convergence proof and cross-OS cleanroom validation."""

from __future__ import annotations

import base64
import hashlib
import zipfile
from pathlib import Path

from fractalpus.release_train.autonomous_convergence_proof import (
    seal_proof_bundle,
    verify_3os_build_parity,
    verify_autonomous_convergence,
    verify_downstream_sync_convergence,
    verify_host_self_upgrade,
    verify_live_telemetry_non_regression,
    verify_micro_release_trigger,
    verify_proof_bundle,
)
from fractalpus.release_train.cross_os_cleanroom_release import (
    inspect_wheel,
    run_cross_os_cleanroom_crucible,
    verify_installed_site_convergence,
    verify_sterile_subprocess_import,
)

_VALID_SHA = "a" * 64


def _valid_convergence_spec() -> dict[str, object]:
    return {
        "release_version": "1.2.3",
        "rollback_target_version": "1.2.2",
        "micro_release_trigger": {
            "commit_count": 3,
            "min_commits": 1,
            "age_minutes": 15.0,
            "max_age_minutes": 60.0,
            "main_ci_green": True,
        },
        "build_parity_3os": {
            "platforms": {
                "windows": {
                    "wheel_sha256": _VALID_SHA,
                    "native_asset_sha256": _VALID_SHA,
                    "version": "1.2.3",
                },
                "linux": {
                    "wheel_sha256": _VALID_SHA,
                    "native_asset_sha256": _VALID_SHA,
                    "version": "1.2.3",
                },
                "macos": {
                    "wheel_sha256": _VALID_SHA,
                    "native_asset_sha256": _VALID_SHA,
                    "version": "1.2.3",
                },
            },
        },
        "host_self_upgrade": {
            "expected_version": "1.2.3",
            "installed_version": "1.2.3",
            "import_canary_passed": True,
        },
        "downstream_sync_convergence": {
            "target_version": "1.2.3",
            "repos": [
                {"repo": "org/app-a", "version": "1.2.3", "synced": True},
            ],
        },
        "live_telemetry_non_regression": {
            "baseline": {"latency_p95_ms": 100.0, "error_rate": 0.01},
            "candidate": {
                "latency_p95_ms": 102.0,
                "error_rate": 0.01,
                "health_score": 0.99,
            },
        },
        "public_private_airlock": {
            "public_artifacts": {"notes": "clean release notes"},
        },
    }


def _sha256_b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _build_wheel(
    path: Path,
    *,
    pkg: str = "demo_pkg",
    version: str = "1.0.0",
    record_override: str | None = None,
) -> Path:
    init_bytes = b'VALUE = 42\n'
    meta_bytes = f"Metadata-Version: 2.1\nName: {pkg}\nVersion: {version}\n".encode()
    dist_info = f"{pkg}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{pkg}/__init__.py", init_bytes)
        zf.writestr(f"{dist_info}/METADATA", meta_bytes)
        if record_override is not None:
            zf.writestr(f"{dist_info}/RECORD", record_override.encode("utf-8"))
        else:
            rec_lines = [
                f"{pkg}/__init__.py,sha256={_sha256_b64(init_bytes)},{len(init_bytes)}",
                f"{dist_info}/METADATA,sha256={_sha256_b64(meta_bytes)},{len(meta_bytes)}",
                f"{dist_info}/RECORD,,",
            ]
            zf.writestr(f"{dist_info}/RECORD", ("\n".join(rec_lines) + "\n").encode("utf-8"))
    return path


def test_valid_convergence_proof_and_seal_verification() -> None:
    report = verify_autonomous_convergence(_valid_convergence_spec())
    assert report.passed is True
    assert report.rollback_required is False
    assert verify_proof_bundle(report) is True

    tampered = report.to_dict()
    tampered["release_version"] = "9.9.9"
    assert verify_proof_bundle(tampered) is False
    assert verify_proof_bundle("not-a-mapping") is False  # type: ignore[arg-type]

    resealed = seal_proof_bundle(tampered)
    assert verify_proof_bundle(resealed) is True


def test_micro_release_trigger_fails_closed_on_timeout_string_bool_and_nan() -> None:
    base = {
        "commit_count": 3,
        "min_commits": 1,
        "age_minutes": 10.0,
        "max_age_minutes": 60.0,
        "main_ci_green": True,
    }
    assert verify_micro_release_trigger(base).passed is True
    assert verify_micro_release_trigger({**base, "timed_out": True}).passed is False
    assert verify_micro_release_trigger({**base, "status": "timed_out"}).passed is False
    assert verify_micro_release_trigger({**base, "main_ci_green": "false"}).passed is False
    assert verify_micro_release_trigger({**base, "commit_count": -1}).passed is False
    assert verify_micro_release_trigger({**base, "commit_count": "bad"}).passed is False
    assert verify_micro_release_trigger({**base, "age_minutes": float("inf")}).passed is False
    assert verify_micro_release_trigger({**base, "age_minutes": float("nan")}).passed is False


def test_3os_build_parity_fails_closed_on_timeout_status_and_missing_version() -> None:
    base = _valid_convergence_spec()["build_parity_3os"]
    assert isinstance(base, dict)
    assert verify_3os_build_parity(base).passed is True

    timed_out = {
        "platforms": {
            **base["platforms"],
            "linux": {**base["platforms"]["linux"], "timed_out": True},
        }
    }
    assert verify_3os_build_parity(timed_out).passed is False

    failed_status = {
        "platforms": {
            **base["platforms"],
            "macos": {**base["platforms"]["macos"], "status": "timeout"},
        }
    }
    assert verify_3os_build_parity(failed_status).passed is False

    missing_ver = {
        "platforms": {
            **base["platforms"],
            "windows": {
                "wheel_sha256": _VALID_SHA,
                "native_asset_sha256": _VALID_SHA,
                "version": "",
            },
        }
    }
    assert verify_3os_build_parity(missing_ver).passed is False


def test_host_upgrade_and_downstream_sync_fail_closed_on_string_bool_and_timeout() -> None:
    assert (
        verify_host_self_upgrade(
            {"expected_version": "1.0.0", "installed_version": "1.0.0", "import_canary_passed": "false"}
        ).passed
        is False
    )
    assert (
        verify_host_self_upgrade(
            {
                "expected_version": "1.0.0",
                "installed_version": "1.0.0",
                "import_canary_passed": True,
                "timed_out": True,
            }
        ).passed
        is False
    )
    assert (
        verify_downstream_sync_convergence(
            {
                "target_version": "1.0.0",
                "repos": [{"repo": "org/a", "version": "1.0.0", "synced": "false"}],
            }
        ).passed
        is False
    )
    assert (
        verify_downstream_sync_convergence(
            {
                "target_version": "1.0.0",
                "repos": [{"repo": "org/a", "version": "1.0.0", "synced": True, "timed_out": True}],
            }
        ).passed
        is False
    )


def test_live_telemetry_fails_closed_on_missing_timeout_nan_and_negative() -> None:
    assert verify_live_telemetry_non_regression({}).passed is False
    assert (
        verify_live_telemetry_non_regression(
            {
                "baseline": {"latency_p95_ms": 100.0, "error_rate": 0.0},
                "candidate": {"latency_p95_ms": float("nan"), "error_rate": 0.0, "health_score": 1.0},
            }
        ).passed
        is False
    )
    assert (
        verify_live_telemetry_non_regression(
            {
                "baseline": {"latency_p95_ms": 100.0, "error_rate": 0.0},
                "candidate": {"latency_p95_ms": 100.0, "error_rate": 0.0, "health_score": float("nan")},
            }
        ).passed
        is False
    )
    assert (
        verify_live_telemetry_non_regression(
            {
                "baseline": {"latency_p95_ms": 100.0, "error_rate": 0.0},
                "candidate": {"latency_p95_ms": -5.0, "error_rate": 0.0, "health_score": 1.0},
            }
        ).passed
        is False
    )
    assert (
        verify_live_telemetry_non_regression(
            {
                "timed_out": True,
                "baseline": {"latency_p95_ms": 100.0, "error_rate": 0.0},
                "candidate": {"latency_p95_ms": 100.0, "error_rate": 0.0, "health_score": 1.0},
            }
        ).passed
        is False
    )


def test_cleanroom_inspect_wheel_rejects_empty_record_and_traversal(tmp_path: Path) -> None:
    empty_rec = _build_wheel(tmp_path / "empty.whl", record_override="   \n")
    res_empty = inspect_wheel(empty_rec)
    assert res_empty["ok"] is False
    assert any("empty" in e.lower() for e in res_empty["errors"])

    traversal_rec = _build_wheel(
        tmp_path / "traversal.whl",
        record_override="../evil.py,sha256=abc,10\ndemo_pkg-1.0.0.dist-info/RECORD,,\n",
    )
    res_trav = inspect_wheel(traversal_rec)
    assert res_trav["ok"] is False
    assert any("traversal" in e.lower() for e in res_trav["errors"])


def test_cleanroom_site_convergence_rejects_missing_sha256_digest(tmp_path: Path) -> None:
    whl = _build_wheel(
        tmp_path / "nosha.whl",
        record_override=(
            "demo_pkg/__init__.py,,11\n"
            "demo_pkg-1.0.0.dist-info/METADATA,,46\n"
            "demo_pkg-1.0.0.dist-info/RECORD,,\n"
        ),
    )
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    with zipfile.ZipFile(whl, "r") as zf:
        zf.extractall(site_dir)

    res = verify_installed_site_convergence(site_dir, whl)
    assert res["ok"] is False
    assert any("sha256=" in e for e in res["errors"])


def test_cleanroom_crucible_rejects_empty_profiles_and_non_positive_timeout(tmp_path: Path) -> None:
    whl = _build_wheel(tmp_path / "demo_pkg-1.0.0-py3-none-any.whl")

    sterile = verify_sterile_subprocess_import(whl, timeout_seconds=0)
    assert sterile["ok"] is False

    receipt = run_cross_os_cleanroom_crucible(
        wheel_path=whl,
        profiles=(),
        timeout_seconds=0,
    )
    assert receipt.ok is False
    assert receipt.status == "failed"
    assert any("profile" in e.lower() for e in receipt.errors)
    assert any("timeout_seconds" in e for e in receipt.errors)
