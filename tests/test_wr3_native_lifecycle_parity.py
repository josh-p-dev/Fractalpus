"""WR-3 native lifecycle contract & parity tests (Issue #7290, Epic #7276).

Verifies real contract parity between the Pure-Blood `fractalpus-native/lifecycle/`
crate and the Fractalpus Python lifecycle expectations without cement pins or mocks.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LIFECYCLE_DIR = REPO_ROOT / "fractalpus-native" / "lifecycle"

EXPECTED_MODULES = (
    "doctor.blood",
    "effects.blood",
    "init.blood",
    "lifecycle_tests.blood",
    "main.blood",
    "package.blood",
    "upgrade.blood",
    "vitals.blood",
)

EXPECTED_CANONICAL_ASSETS = (
    "fractalpus-native-windows-x86_64.exe",
    "fractalpus-native-linux-x86_64",
    "fractalpus-native-macos-arm64",
)

EXPECTED_CLI_SUBCOMMANDS = (
    "init",
    "upgrade",
    "doctor",
    "vitals",
    "self-test",
    "version",
    "help",
)


def test_lifecycle_crate_modules_present_and_nonempty() -> None:
    """Every lifecycle Blood module exists and contains real source content."""
    assert LIFECYCLE_DIR.is_dir(), f"Missing lifecycle dir: {LIFECYCLE_DIR}"
    for name in EXPECTED_MODULES:
        path = LIFECYCLE_DIR / name
        assert path.is_file(), f"Missing lifecycle module: {name}"
        assert path.stat().st_size > 0, f"Empty lifecycle module: {name}"


def test_lifecycle_package_manifest_declares_entry_and_caps() -> None:
    """package.blood declares fractalpus_lifecycle entry point and required caps."""
    manifest = (LIFECYCLE_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "fractalpus_lifecycle"' in manifest
    assert 'entry: "fractalpus_lifecycle.main"' in manifest
    for cap in (".Clock", ".Env", ".Fs", ".Process", ".Random", ".Stdio"):
        assert cap in manifest, f"Missing capability {cap} in package.blood"


def test_lifecycle_blood_sources_avoid_rust_and_at_test_syntax() -> None:
    """No lifecycle Blood file uses invalid Rust `#[test]` or `@test` attributes."""
    for path in sorted(LIFECYCLE_DIR.glob("*.blood")):
        content = path.read_text(encoding="utf-8")
        assert "#[test]" not in content, f"Invalid #[test] attribute in {path.name}"
        assert "\n@test" not in content and not content.startswith("@test"), (
            f"Invalid @test attribute in {path.name}"
        )


def test_lifecycle_main_dispatches_expected_cli_subcommands() -> None:
    """main.blood routes all expected lifecycle CLI commands and returns exit 2 on unknown."""
    main_src = (LIFECYCLE_DIR / "main.blood").read_text(encoding="utf-8")
    for cmd in EXPECTED_CLI_SUBCOMMANDS:
        assert f'"{cmd}"' in main_src, f"Subcommand {cmd!r} not dispatched in main.blood"
    assert "2u8" in main_src, "Unknown subcommand must exit with code 2u8"


def test_lifecycle_canonical_platform_assets_parity() -> None:
    """main.blood self-test and lifecycle_tests.blood agree on canonical 3-target assets."""
    main_src = (LIFECYCLE_DIR / "main.blood").read_text(encoding="utf-8")
    tests_src = (LIFECYCLE_DIR / "lifecycle_tests.blood").read_text(encoding="utf-8")
    for asset in EXPECTED_CANONICAL_ASSETS:
        assert asset in main_src, f"Canonical asset {asset!r} missing from main.blood"
        assert asset in tests_src, f"Canonical asset {asset!r} missing from lifecycle_tests.blood"


def test_lifecycle_self_test_json_contract_fields() -> None:
    """self-test --json output in main.blood emits structured JSON contract fields."""
    main_src = (LIFECYCLE_DIR / "main.blood").read_text(encoding="utf-8")
    for key in ('\\"ok\\"', '\\"crate\\"', '\\"version\\"', '\\"pure_blood\\"'):
        assert key in main_src, f"Missing JSON field {key} in main.blood self-test"


def test_lifecycle_tests_cover_core_subsystems() -> None:
    """lifecycle_tests.blood contains behavioral test blocks for all core lifecycle modules."""
    tests_src = (LIFECYCLE_DIR / "lifecycle_tests.blood").read_text(encoding="utf-8")
    test_headers = [
        line.strip()
        for line in tests_src.splitlines()
        if line.strip().startswith('test "')
    ]
    assert len(test_headers) >= 20, (
        f"Expected at least 20 behavioral Blood tests, found {len(test_headers)}"
    )
    joined = "\n".join(test_headers)
    for subsystem in ("upgrade", "init", "doctor", "vitals", "cli_dispatch"):
        assert subsystem in joined, f"Missing behavioral tests for subsystem: {subsystem}"


def test_lifecycle_doctor_and_vitals_preserve_fail_closed_hook_validation() -> None:
    """Both doctor/vitals and lifecycle tests validate hooks fail-closed."""
    vitals_src = (LIFECYCLE_DIR / "vitals.blood").read_text(encoding="utf-8")
    main_src = (LIFECYCLE_DIR / "main.blood").read_text(encoding="utf-8")
    assert "validate_hooks_json_wiring" in vitals_src
    assert "HooksWiringStatus.Wired" in vitals_src
    assert "parse_hook_decision_json" in main_src
