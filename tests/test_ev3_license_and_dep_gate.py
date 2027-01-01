"""Behavioral & adversarial tests for EV-3 (#8857) dependency drift & SPDX license gate."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.security.cbom_scanner import (
    check_cbom_dependency_and_license_gate,
    scan_repository,
)
from fractalpus.security.license_and_dep_gate import (
    VIOLATION_HASH_DRIFT,
    VIOLATION_MISSING_DECLARED_PACKAGE,
    VIOLATION_SPDX_DENIED_LICENSE,
    VIOLATION_SPDX_UNKNOWN_LICENSE,
    VIOLATION_UNDECLARED_EXTRA_PACKAGE,
    VIOLATION_UNPINNED_DEPENDENCY,
    VIOLATION_VERSION_DRIFT,
    DependencySnapshot,
    LicensePolicy,
    evaluate_dependency_and_license_gate,
    evaluate_spdx_expression,
)


def _sha256_hex(char: str) -> str:
    return char * 64


def _sha384_hex(char: str) -> str:
    return char * 96


def test_clean_manifest_passes_with_zero_violations() -> None:
    declared = [
        DependencySnapshot(
            name="requests",
            version="2.32.3",
            sha256=_sha256_hex("a"),
            spdx_license="Apache-2.0",
            pinned=True,
        ),
        DependencySnapshot(
            name="Click_Pkg",
            version="8.1.7",
            sha384=_sha384_hex("b"),
            spdx_license="BSD-3-Clause",
            pinned=True,
        ),
        DependencySnapshot(
            name="pytest",
            version="8.3.0",
            sha256=_sha256_hex("c"),
            spdx_license="MIT",
            pinned=True,
        ),
    ]
    installed = [
        DependencySnapshot(
            name="requests",
            version="2.32.3",
            sha256=_sha256_hex("A"),
            spdx_license="Apache-2.0",
            pinned=True,
        ),
        DependencySnapshot(
            name="click-pkg",
            version="8.1.7",
            sha384=_sha384_hex("b"),
            spdx_license="BSD-3-Clause",
            pinned=True,
        ),
        DependencySnapshot(
            name="pytest",
            version="8.3.0",
            sha256=_sha256_hex("c"),
            spdx_license="MIT",
            pinned=True,
        ),
    ]

    receipt = evaluate_dependency_and_license_gate(declared, installed)
    assert receipt.compliant is True
    assert receipt.violations == ()
    assert receipt.offending_packages == ()
    assert receipt.checked_packages == 3
    # Verify valid ISO-8601 UTC timestamp.
    parsed = datetime.fromisoformat(receipt.timestamp)
    assert parsed.tzinfo is not None
    payload = receipt.to_dict()
    assert payload["compliant"] is True
    assert payload["violations"] == []
    assert payload["offending_packages"] == []
    assert payload["checked_packages"] == 3


def test_unpinned_and_version_or_hash_drift_fail_closed() -> None:
    declared = [
        DependencySnapshot(
            name="unpinned-lib",
            version=None,
            spdx_license="MIT",
            pinned=False,
        ),
        DependencySnapshot(
            name="drifted-ver",
            version="1.2.0",
            sha256=_sha256_hex("1"),
            spdx_license="MIT",
            pinned=True,
        ),
        DependencySnapshot(
            name="drifted-sha256",
            version="2.0.0",
            sha256=_sha256_hex("2"),
            spdx_license="Apache-2.0",
            pinned=True,
        ),
        DependencySnapshot(
            name="drifted-sha384",
            version="3.0.0",
            sha384=_sha384_hex("3"),
            spdx_license="BSD-3-Clause",
            pinned=True,
        ),
    ]
    installed = [
        DependencySnapshot(
            name="unpinned-lib",
            version="0.9.0",
            spdx_license="MIT",
        ),
        DependencySnapshot(
            name="drifted-ver",
            version="1.2.1",
            sha256=_sha256_hex("1"),
            spdx_license="MIT",
        ),
        DependencySnapshot(
            name="drifted-sha256",
            version="2.0.0",
            sha256=_sha256_hex("f"),
            spdx_license="Apache-2.0",
        ),
        DependencySnapshot(
            name="drifted-sha384",
            version="3.0.0",
            sha384=_sha384_hex("e"),
            spdx_license="BSD-3-Clause",
        ),
    ]

    receipt = evaluate_dependency_and_license_gate(declared, installed)
    assert receipt.compliant is False
    codes_by_pkg = {(v.package, v.code) for v in receipt.violations}
    assert ("unpinned-lib", VIOLATION_UNPINNED_DEPENDENCY) in codes_by_pkg
    assert ("drifted-ver", VIOLATION_VERSION_DRIFT) in codes_by_pkg
    assert ("drifted-sha256", VIOLATION_HASH_DRIFT) in codes_by_pkg
    assert ("drifted-sha384", VIOLATION_HASH_DRIFT) in codes_by_pkg
    assert receipt.offending_packages == (
        "drifted-sha256",
        "drifted-sha384",
        "drifted-ver",
        "unpinned-lib",
    )


def test_undeclared_extra_package_fails_closed() -> None:
    declared = [
        DependencySnapshot(name="core-lib", version="1.0.0", spdx_license="MIT"),
    ]
    installed = [
        DependencySnapshot(name="core-lib", version="1.0.0", spdx_license="MIT"),
        DependencySnapshot(name="sneaky_extra", version="0.1.0", spdx_license="MIT"),
    ]

    receipt = evaluate_dependency_and_license_gate(declared, installed)
    assert receipt.compliant is False
    assert receipt.offending_packages == ("sneaky-extra",)
    assert len(receipt.violations) == 1
    assert receipt.violations[0].code == VIOLATION_UNDECLARED_EXTRA_PACKAGE
    assert receipt.violations[0].package == "sneaky-extra"


def test_missing_declared_package_fails_closed() -> None:
    declared = [
        DependencySnapshot(name="core-lib", version="1.0.0", spdx_license="MIT"),
        DependencySnapshot(name="Required.Dep", version="2.4.0", spdx_license="Apache-2.0"),
    ]
    installed = [
        DependencySnapshot(name="core-lib", version="1.0.0", spdx_license="MIT"),
    ]

    receipt = evaluate_dependency_and_license_gate(declared, installed)
    assert receipt.compliant is False
    assert receipt.offending_packages == ("required-dep",)
    assert len(receipt.violations) == 1
    assert receipt.violations[0].code == VIOLATION_MISSING_DECLARED_PACKAGE
    assert receipt.violations[0].package == "required-dep"


@pytest.mark.parametrize(
    ("pkg_name", "license_expr", "expected_code"),
    [
        ("copyleft-agpl", "AGPL-3.0-only", VIOLATION_SPDX_DENIED_LICENSE),
        ("copyleft-gpl", "GPL-3.0-only", VIOLATION_SPDX_DENIED_LICENSE),
        ("unknown-literal", "UNKNOWN", VIOLATION_SPDX_UNKNOWN_LICENSE),
        ("empty-license", "", VIOLATION_SPDX_UNKNOWN_LICENSE),
        ("missing-license", None, VIOLATION_SPDX_UNKNOWN_LICENSE),
        ("unrecognized-spdx", "Proprietary-Custom-9.9", VIOLATION_SPDX_UNKNOWN_LICENSE),
    ],
)
def test_disallowed_and_unknown_spdx_licenses_fail_closed(
    pkg_name: str,
    license_expr: str | None,
    expected_code: str,
) -> None:
    declared = [
        DependencySnapshot(name=pkg_name, version="1.0.0", spdx_license=license_expr),
    ]
    installed = [
        DependencySnapshot(name=pkg_name, version="1.0.0", spdx_license=license_expr),
    ]

    receipt = evaluate_dependency_and_license_gate(declared, installed)
    assert receipt.compliant is False
    assert receipt.offending_packages == (pkg_name,)
    assert len(receipt.violations) == 1
    assert receipt.violations[0].code == expected_code
    assert receipt.violations[0].package == pkg_name


@pytest.mark.parametrize(
    ("expression", "expected_status"),
    [
        ("MIT OR Apache-2.0", "allowed"),
        ("MIT OR AGPL-3.0-only", "allowed"),
        ("mit or agpl-3.0-only", "allowed"),
        ("MIT AND AGPL-3.0-only", "denied"),
        ("MIT AND BSD-3-Clause", "allowed"),
        ("(MIT AND BSD-3-Clause) OR AGPL-3.0-only", "allowed"),
        ("(MIT OR Apache-2.0) AND GPL-3.0-only", "denied"),
        ("AGPL-3.0-only OR GPL-3.0-only", "denied"),
        ("MIT AND (Apache-2.0 OR AGPL-3.0-only)", "allowed"),
        ("MIT AND UNKNOWN", "unknown"),
        ("NONE", "unknown"),
        ("(MIT", "unknown"),
    ],
)
def test_compound_spdx_expressions(expression: str, expected_status: str) -> None:
    status, _detail = evaluate_spdx_expression(expression, LicensePolicy())
    assert status == expected_status


def test_unknown_license_can_be_configured_open() -> None:
    policy = LicensePolicy(fail_closed_unknown=False)
    declared = [DependencySnapshot(name="legacy-pkg", version="1.0.0", spdx_license="UNKNOWN")]
    installed = [DependencySnapshot(name="legacy-pkg", version="1.0.0", spdx_license="UNKNOWN")]

    receipt = evaluate_dependency_and_license_gate(declared, installed, policy=policy)
    assert receipt.compliant is True
    assert receipt.violations == ()


def test_cbom_scanner_wiring_integration(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sample.py").write_text('ALGO = "ML-KEM-1024"\n', encoding="utf-8")

    # Default scan_repository keeps its canonical 4-key schema untouched.
    base_report = scan_repository(repo)
    assert "dependency_license_gate" not in base_report

    declared = [
        DependencySnapshot(name="good-dep", version="1.0.0", spdx_license="MIT"),
        DependencySnapshot(name="bad-dep", version="2.0.0", spdx_license="MIT AND AGPL-3.0-only"),
    ]
    installed = [
        DependencySnapshot(name="good-dep", version="1.0.0", spdx_license="MIT"),
        DependencySnapshot(name="bad-dep", version="2.0.0", spdx_license="MIT AND AGPL-3.0-only"),
    ]

    direct_receipt = check_cbom_dependency_and_license_gate(declared, installed)
    assert direct_receipt.compliant is False
    assert direct_receipt.offending_packages == ("bad-dep",)
    assert direct_receipt.violations[0].code == VIOLATION_SPDX_DENIED_LICENSE

    wired_report = scan_repository(
        repo,
        declared_dependencies=declared,
        installed_dependencies=installed,
    )
    assert "dependency_license_gate" in wired_report
    gate = wired_report["dependency_license_gate"]
    assert gate["compliant"] is False
    assert gate["offending_packages"] == ["bad-dep"]
    assert gate["violations"][0]["code"] == VIOLATION_SPDX_DENIED_LICENSE
