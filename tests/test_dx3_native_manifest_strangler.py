"""Strangler-Fig parity, caching, diagnostics, and hygiene tests for #8688.

Covers ``fractalpus.native_cutover.cutover_resolver_cell`` extracted from
``fractalpus.native_cutover.manifest`` (Epic #8679 / Issue #8688).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover import cutover_resolver_cell as cell
from fractalpus.native_cutover import manifest

_BASELINE_MANIFEST_LOC = 3437
_REPO_ROOT = Path(__file__).resolve().parents[1]
_MANIFEST_PATH = _REPO_ROOT / "fractalpus" / "native_cutover" / "manifest.py"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _write_binary(path: Path, data: bytes, *, executable: bool = False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if executable:
        path.chmod(path.stat().st_mode | 0o111)
    return _sha256_bytes(data)


def _make_manifest(
    *,
    target: str = "hooks",
    platform_name: str = "windows-x86_64",
    digest: str,
    size_bytes: int,
    abi_format: str = "PE",
    asset_name: str | None = None,
    installed_name: str | None = None,
) -> manifest.NativeReleaseManifest:
    resolved_asset = asset_name or manifest.asset_name_for(target, platform_name)
    resolved_installed = installed_name or manifest.installed_binary_name(
        target, platform_name
    )
    entry = manifest.PlatformBinaryEntry(
        target=target,
        platform=platform_name,
        asset_name=resolved_asset,
        installed_name=resolved_installed,
        sha256=digest,
        size_bytes=size_bytes,
        blood_version=manifest.BLOOD_TOOLCHAIN_VERSION,
        abi_format=abi_format,
    )
    return manifest.NativeReleaseManifest(
        schema_version=manifest.SCHEMA_VERSION,
        version="1.2.3",
        blood_toolchain_version=manifest.BLOOD_TOOLCHAIN_VERSION,
        generated_utc="2027-01-01T00:00:00Z",
        commit_sha="abcdef1234567890",
        entries=(entry,),
    )


def _valid_oracle_report(
    *,
    domain: str = "hooks",
    binary_sha256: str,
    vectors: int = 128,
    e_value: float = 100.0,
) -> dict[str, Any]:
    return {
        "target": domain,
        "promoted": True,
        "e_value": e_value,
        "parity_rate": 1.0,
        "parity_exact_match": True,
        "vectors_evaluated": vectors,
        "parity_total": vectors,
        "passed_vectors": vectors,
        "parity_passed": vectors,
        "parity_mismatches": 0,
        "partial_coverage": False,
        "binary_sha256": binary_sha256,
    }


def _bump_file_mtime(path: Path, content: str) -> None:
    """Write new content and guarantee a distinct stat mtime_ns."""
    before = path.stat().st_mtime_ns
    path.write_text(content, encoding="utf-8")
    after = path.stat().st_mtime_ns
    if after == before:
        os.utime(path, ns=(before + 10_000_000, before + 10_000_000))


def test_zero_circular_import_isolated_cell() -> None:
    """Loading cutover_resolver_cell.py directly must not eagerly import manifest."""
    cell_path = _REPO_ROOT / "fractalpus" / "native_cutover" / "cutover_resolver_cell.py"
    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('isolated_cutover_cell', {str(cell_path)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules['isolated_cutover_cell'] = mod; "
        "spec.loader.exec_module(mod); "
        "assert 'fractalpus.native_cutover.manifest' not in sys.modules, "
        "'manifest was eagerly imported by cutover_resolver_cell'; "
        "assert callable(mod.is_unified_native_binary)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_manifest_loc_strictly_below_baseline() -> None:
    """Strangler-Fig extraction must shrink manifest.py strictly below 3,437 LOC."""
    loc = len(_MANIFEST_PATH.read_text(encoding="utf-8").splitlines())
    assert loc < _BASELINE_MANIFEST_LOC, (
        f"Expected manifest.py LOC < {_BASELINE_MANIFEST_LOC}, got {loc}"
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("fractalpus-native", True),
        ("fractalpus-native.exe", True),
        ("fractalpus-nativew", True),
        ("fractalpus-nativew.exe", True),
        ("fractalpus-native-windows-x86_64.exe", True),
        ("fractalpus-nativew-linux-x86_64", True),
        ("fractalpus-native-manifest.json", False),
        ("fractalpus-native-SHA256SUMS.txt", False),
        ("fractalpus-native-notes.md", False),
        ("fractalpus-native-release.sha256", False),
        ("fractalpus-native-release.sig", False),
        ("fractalpus-native-unified-manifest.bin", False),
        ("fractalpus-hooks.exe", False),
        ("fractalpus-bus-comms", False),
    ],
)
def test_is_unified_native_binary_parity(
    tmp_path: Path, name: str, expected: bool
) -> None:
    candidate = tmp_path / name
    assert manifest.is_unified_native_binary(candidate) is expected
    assert cell.is_unified_native_binary(candidate) is expected
    assert manifest.is_unified_native_binary(name) == cell.is_unified_native_binary(name)


def test_canonical_domain_and_build_domain_argv_parity(tmp_path: Path) -> None:
    for raw, expected in (
        ("hooks", "hooks"),
        ("bus_comms", "bus-comms"),
        ("bus-comms", "bus-comms"),
        ("oracle_rsi", "oracle"),
        ("board_ship", "board"),
        ("quality_gates", "quality-gates"),
    ):
        assert manifest.canonical_domain_subcommand(raw) == expected
        assert cell.canonical_domain_subcommand(raw) == expected

    with pytest.raises(ValueError, match="Unsupported domain"):
        manifest.canonical_domain_subcommand("not-a-real-domain-xyz")
    with pytest.raises(ValueError, match="Unsupported domain"):
        cell.canonical_domain_subcommand("not-a-real-domain-xyz")

    unified_bin = tmp_path / "fractalpus-native.exe"
    legacy_bin = tmp_path / "fractalpus-hooks.exe"

    # Standard unified dispatch and duplicate subcommand deduplication
    assert manifest.build_domain_argv(unified_bin, "hooks", ["--flag"]) == (
        cell.build_domain_argv(unified_bin, "hooks", ["--flag"])
    )
    assert manifest.build_domain_argv(unified_bin, "hooks", ["hooks", "--flag"]) == [
        str(unified_bin),
        "hooks",
        "--flag",
    ]
    assert cell.build_domain_argv(unified_bin, "hooks", ["hooks", "--flag"]) == [
        str(unified_bin),
        "hooks",
        "--flag",
    ]

    # Allowed nested: bus-comms status
    nested_expected = [str(unified_bin), "bus-comms", "status", "--json"]
    assert (
        manifest.build_domain_argv(unified_bin, "bus_comms", ["status", "--json"])
        == nested_expected
    )
    assert (
        cell.build_domain_argv(unified_bin, "bus_comms", ["status", "--json"])
        == nested_expected
    )

    # Cross-domain rejection
    with pytest.raises(ValueError, match="cross_domain_argv_rejected"):
        manifest.build_domain_argv(unified_bin, "hooks", ["autopilot"])
    with pytest.raises(ValueError, match="cross_domain_argv_rejected"):
        cell.build_domain_argv(unified_bin, "hooks", ["autopilot"])

    # Legacy binary omits subcommand prefix
    assert manifest.build_domain_argv(legacy_bin, "hooks", ["--check"]) == [
        str(legacy_bin),
        "--check",
    ]
    assert cell.build_domain_argv(legacy_bin, "hooks", ["--check"]) == [
        str(legacy_bin),
        "--check",
    ]


def test_check_gui_trampoline_size_parity(tmp_path: Path) -> None:
    missing = tmp_path / "missingw.exe"
    assert manifest.check_gui_trampoline_size(missing) == cell.check_gui_trampoline_size(
        missing
    )
    assert manifest.check_gui_trampoline_size(missing)["reason"] == "missing"

    not_pe = tmp_path / "not_pe.exe"
    not_pe.write_bytes(b"\x7fELF" + b"\x00" * 64)
    res_not_pe = manifest.check_gui_trampoline_size(not_pe)
    assert res_not_pe == cell.check_gui_trampoline_size(not_pe)
    assert res_not_pe["ok"] is False
    assert res_not_pe["reason"] == "not_pe"

    valid_pe = tmp_path / "validw.exe"
    valid_pe.write_bytes(b"MZ" + b"\x00" * 1024)
    res_ok = manifest.check_gui_trampoline_size(valid_pe)
    assert res_ok == cell.check_gui_trampoline_size(valid_pe)
    assert res_ok["ok"] is True
    assert res_ok["reason"] == "ok"

    oversized_pe = tmp_path / "oversizedw.exe"
    oversized_pe.write_bytes(b"MZ" + b"\x00" * (cell.THIN_GUI_TRAMPOLINE_MAX_BYTES + 1))
    res_big = manifest.check_gui_trampoline_size(oversized_pe)
    assert res_big == cell.check_gui_trampoline_size(oversized_pe)
    assert res_big["ok"] is False
    assert res_big["reason"] == "oversized"


def test_validate_oracle_target_report_parity() -> None:
    sha = _sha256_bytes(b"valid-oracle-binary")
    wrong_sha = _sha256_bytes(b"different-binary")

    cases: list[tuple[dict[str, Any], str, bool, str]] = [
        (
            {"hooks": _valid_oracle_report(domain="hooks", binary_sha256=sha)},
            sha,
            True,
            "ok",
        ),
        (
            {
                "hooks": {
                    k: v
                    for k, v in _valid_oracle_report(
                        domain="hooks", binary_sha256=sha
                    ).items()
                    if k != "target"
                }
            },
            sha,
            False,
            "missing_embedded_target_identity:hooks",
        ),
        (
            {"hooks": _valid_oracle_report(domain="autopilot", binary_sha256=sha)},
            sha,
            False,
            "target_identity_mismatch:hooks:autopilot",
        ),
        (
            {
                "hooks": _valid_oracle_report(
                    domain="hooks", binary_sha256=sha, e_value=1.5
                )
            },
            sha,
            False,
            "oracle_e_value_below_threshold:hooks",
        ),
        (
            {
                "hooks": _valid_oracle_report(
                    domain="hooks", binary_sha256=sha, vectors=10
                )
            },
            sha,
            False,
            "oracle_partial_coverage:hooks:10<128",
        ),
        (
            {
                "hooks": {
                    k: v
                    for k, v in _valid_oracle_report(
                        domain="hooks", binary_sha256=sha
                    ).items()
                    if k != "binary_sha256"
                }
            },
            sha,
            False,
            "oracle_missing_binary_sha256:hooks",
        ),
        (
            {"hooks": _valid_oracle_report(domain="hooks", binary_sha256=wrong_sha)},
            sha,
            False,
            "oracle_binary_sha256_mismatch:hooks",
        ),
    ]

    for targets_map, actual_sha, exp_ok, exp_reason in cases:
        res_m = manifest.validate_oracle_target_report(
            targets_map,
            domain="hooks",
            actual_sha256=actual_sha,
            e_value_threshold=20.0,
        )
        res_c = cell.validate_oracle_target_report(
            targets_map,
            domain="hooks",
            actual_sha256=actual_sha,
            e_value_threshold=20.0,
        )
        assert res_m == res_c
        assert res_m[0] is exp_ok
        assert res_m[1] == exp_reason


def test_parse_sha256sums_and_mutation_isolation(tmp_path: Path) -> None:
    d1 = _sha256_bytes(b"bin-one")
    d2 = _sha256_bytes(b"bin-two")
    text = f"{d1}  fractalpus-hooks.exe\n{d2} *fractalpus-autopilot.exe\n"
    sums_path = tmp_path / manifest.SHA256SUMS_FILENAME
    sums_path.write_text(text, encoding="utf-8")

    # Text parity
    assert manifest.parse_sha256sums(text) == cell.parse_sha256sums(text)

    # File parity
    cell.clear_resolver_caches()
    parsed_m = manifest.parse_sha256sums(sums_path)
    parsed_c = cell.parse_sha256sums(sums_path)
    assert parsed_m == parsed_c == {
        "fractalpus-hooks.exe": d1,
        "fractalpus-autopilot.exe": d2,
    }

    # Returned dict must be a copy so mutating it never pollutes cache
    parsed_m["injected.exe"] = "0" * 64
    assert "injected.exe" not in cell.parse_sha256sums(sums_path)

    # Malformed line
    with pytest.raises(ValueError, match="Malformed SHA256SUMS line"):
        manifest.parse_sha256sums("not-a-valid-checksum-line\n")
    with pytest.raises(ValueError, match="Malformed SHA256SUMS line"):
        cell.parse_sha256sums("not-a-valid-checksum-line\n")

    # Conflicting duplicate
    conflict = f"{d1}  fractalpus-hooks.exe\n{d2}  fractalpus-hooks.exe\n"
    with pytest.raises(ValueError, match="Conflicting duplicate SHA256SUMS"):
        manifest.parse_sha256sums(conflict)
    with pytest.raises(ValueError, match="Conflicting duplicate SHA256SUMS"):
        cell.parse_sha256sums(conflict)


def test_resolve_manifest_entry_parity() -> None:
    digest = _sha256_bytes(b"payload")
    rel = _make_manifest(target="hooks", platform_name="windows-x86_64", digest=digest, size_bytes=7)

    by_tp_m = manifest._resolve_manifest_entry(rel, target="hooks", platform_name="windows-x86_64")
    by_tp_c = cell._resolve_manifest_entry(rel, target="hooks", platform_name="windows-x86_64")
    assert by_tp_m == by_tp_c
    assert by_tp_m is not None

    by_name_m = manifest._resolve_manifest_entry(rel, binary_name="fractalpus-hooks.exe")
    by_name_c = cell._resolve_manifest_entry(rel, binary_name="fractalpus-hooks.exe")
    assert by_name_m == by_name_c == by_tp_m

    assert manifest._resolve_manifest_entry(rel, binary_name="missing.exe") is None
    assert cell._resolve_manifest_entry(rel, binary_name="missing.exe") is None


def test_verify_binary_sha256_parity_and_diagnostics(tmp_path: Path) -> None:
    data = b"MZ" + b"real-hooks-binary"
    bin_path = tmp_path / "fractalpus-hooks.exe"
    actual_sha = _write_binary(bin_path, data)
    other_sha = _sha256_bytes(b"MZother")

    sums_path = tmp_path / manifest.SHA256SUMS_FILENAME
    sums_path.write_text(f"{actual_sha}  fractalpus-hooks.exe\n", encoding="utf-8")

    man_path = tmp_path / manifest.MANIFEST_FILENAME
    _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=actual_sha,
        size_bytes=len(data),
    ).write_json(man_path)

    # 1. Valid
    res_m = manifest.verify_binary_sha256(
        bin_path,
        sha256sums_path=sums_path,
        manifest_path=man_path,
        target="hooks",
        platform_name="windows-x86_64",
    )
    res_c = cell.verify_binary_sha256(
        bin_path,
        sha256sums_path=sums_path,
        manifest_path=man_path,
        target="hooks",
        platform_name="windows-x86_64",
    )
    assert res_m == res_c
    assert res_m.verified is True
    assert res_m.reason == "ok"

    # 2. Missing binary
    missing_res = manifest.verify_binary_sha256(tmp_path / "absent.exe", sha256sums_path=sums_path)
    assert missing_res == cell.verify_binary_sha256(
        tmp_path / "absent.exe", sha256sums_path=sums_path
    )
    assert missing_res.verified is False
    assert missing_res.tampered is False
    assert missing_res.reason == "binary_absent"

    # 3. SHA256 mismatch
    mismatch_res = manifest.verify_binary_sha256(bin_path, expected_sha256=other_sha)
    assert mismatch_res == cell.verify_binary_sha256(bin_path, expected_sha256=other_sha)
    assert mismatch_res.verified is False
    assert mismatch_res.tampered is True
    assert mismatch_res.reason == "sha256_mismatch"

    # 4. Missing from sums
    other_sums = tmp_path / "other-SHA256SUMS.txt"
    other_sums.write_text(f"{actual_sha}  fractalpus-autopilot.exe\n", encoding="utf-8")
    miss_sums_res = manifest.verify_binary_sha256(bin_path, sha256sums_path=other_sums)
    assert miss_sums_res == cell.verify_binary_sha256(bin_path, sha256sums_path=other_sums)
    assert miss_sums_res.reason == "missing_from_sha256sums: fractalpus-hooks.exe"

    # 5. Corrupt sums
    corrupt_sums = tmp_path / "corrupt-SHA256SUMS.txt"
    corrupt_sums.write_text("corrupt line without digest\n", encoding="utf-8")
    corrupt_res = manifest.verify_binary_sha256(bin_path, sha256sums_path=corrupt_sums)
    assert corrupt_res == cell.verify_binary_sha256(bin_path, sha256sums_path=corrupt_sums)
    assert corrupt_res.reason.startswith("invalid_sha256sums:")

    # 6. Sums / manifest mismatch
    bad_man = tmp_path / "mismatch-manifest.json"
    _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=other_sha,
        size_bytes=len(data),
    ).write_json(bad_man)
    sm_res = manifest.verify_binary_sha256(
        bin_path,
        sha256sums_path=sums_path,
        manifest_path=bad_man,
        target="hooks",
        platform_name="windows-x86_64",
    )
    assert sm_res == cell.verify_binary_sha256(
        bin_path,
        sha256sums_path=sums_path,
        manifest_path=bad_man,
        target="hooks",
        platform_name="windows-x86_64",
    )
    assert sm_res.tampered is True
    assert sm_res.reason == "sums_manifest_mismatch"

    # 7. Corrupt manifest fallback diagnostic
    corrupt_man = tmp_path / "corrupt-manifest.json"
    corrupt_man.write_text("{not valid json", encoding="utf-8")
    cm_res = manifest.verify_binary_sha256(
        bin_path, sha256sums_path=sums_path, manifest_path=corrupt_man
    )
    assert cm_res == cell.verify_binary_sha256(
        bin_path, sha256sums_path=sums_path, manifest_path=corrupt_man
    )
    assert cm_res.tampered is True
    assert cm_res.reason.startswith("invalid_manifest:")

    # 8. Missing manifest entry diagnostic
    unlisted_man = tmp_path / "unlisted-manifest.json"
    _make_manifest(
        target="autopilot",
        platform_name="windows-x86_64",
        digest=other_sha,
        size_bytes=len(data),
    ).write_json(unlisted_man)
    um_res = manifest.verify_binary_sha256(bin_path, manifest_path=unlisted_man)
    assert um_res == cell.verify_binary_sha256(bin_path, manifest_path=unlisted_man)
    assert um_res.tampered is True
    assert um_res.reason == "missing_from_manifest: fractalpus-hooks.exe"


def test_verify_manifest_directory_parity(tmp_path: Path) -> None:
    # 1. Missing SHA256SUMS
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    r_empty_m = manifest.verify_manifest_directory(empty_dir)
    r_empty_c = cell.verify_manifest_directory(empty_dir)
    assert r_empty_m == r_empty_c
    assert r_empty_m[manifest.SHA256SUMS_FILENAME].reason == "sha256sums_absent"

    # 2. Valid directory
    valid_dir = tmp_path / "valid"
    asset = manifest.asset_name_for("hooks", "windows-x86_64")
    data = b"MZ" + b"dist-payload"
    digest = _write_binary(valid_dir / asset, data)
    (valid_dir / manifest.SHA256SUMS_FILENAME).write_text(
        f"{digest}  {asset}\n", encoding="utf-8"
    )
    _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=digest,
        size_bytes=len(data),
    ).write_json(valid_dir / manifest.MANIFEST_FILENAME)

    r_ok_m = manifest.verify_manifest_directory(valid_dir)
    r_ok_c = cell.verify_manifest_directory(valid_dir)
    assert r_ok_m == r_ok_c
    assert r_ok_m[asset].verified is True

    # 3. Missing manifest when required
    no_man = tmp_path / "no_man"
    _write_binary(no_man / asset, data)
    (no_man / manifest.SHA256SUMS_FILENAME).write_text(
        f"{digest}  {asset}\n", encoding="utf-8"
    )
    r_nm_m = manifest.verify_manifest_directory(no_man, require_manifest=True)
    r_nm_c = cell.verify_manifest_directory(no_man, require_manifest=True)
    assert r_nm_m == r_nm_c
    assert r_nm_m[manifest.MANIFEST_FILENAME].reason == "manifest_absent"

    # 4. Corrupt manifest
    bad_man_dir = tmp_path / "bad_man"
    _write_binary(bad_man_dir / asset, data)
    (bad_man_dir / manifest.SHA256SUMS_FILENAME).write_text(
        f"{digest}  {asset}\n", encoding="utf-8"
    )
    (bad_man_dir / manifest.MANIFEST_FILENAME).write_text("{broken", encoding="utf-8")
    r_bm_m = manifest.verify_manifest_directory(bad_man_dir)
    r_bm_c = cell.verify_manifest_directory(bad_man_dir)
    assert r_bm_m == r_bm_c
    assert r_bm_m[manifest.MANIFEST_FILENAME].reason.startswith("invalid_manifest:")

    # 5. Sums / manifest mismatch
    mismatch_dir = tmp_path / "mismatch"
    _write_binary(mismatch_dir / asset, data)
    (mismatch_dir / manifest.SHA256SUMS_FILENAME).write_text(
        f"{digest}  {asset}\n", encoding="utf-8"
    )
    _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=_sha256_bytes(b"other"),
        size_bytes=len(data),
    ).write_json(mismatch_dir / manifest.MANIFEST_FILENAME)
    r_mm_m = manifest.verify_manifest_directory(mismatch_dir)
    r_mm_c = cell.verify_manifest_directory(mismatch_dir)
    assert r_mm_m == r_mm_c
    assert r_mm_m[asset].reason == "sums_manifest_mismatch"


def test_check_host_abi_preflight_parity(tmp_path: Path) -> None:
    fake_win_root = tmp_path / "fake_win"
    vc_dir = fake_win_root / "System32"
    vc_dir.mkdir(parents=True)

    pe_bin = tmp_path / "app.exe"
    _write_binary(pe_bin, b"MZ" + b"\x00" * 32)
    elf_bin = tmp_path / "app_linux"
    _write_binary(elf_bin, b"\x7fELF" + b"\x00" * 32, executable=True)
    macho_bin = tmp_path / "app_macos"
    _write_binary(macho_bin, b"\xcf\xfa\xed\xfe" + b"\x00" * 32, executable=True)
    bad_bin = tmp_path / "bad_magic.bin"
    _write_binary(bad_bin, b"NOPE" + b"\x00" * 32, executable=True)
    missing_bin = tmp_path / "missing.exe"

    # Missing VCRUNTIME140.dll
    r_miss_vc_m = manifest.check_host_abi_preflight(
        pe_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    r_miss_vc_c = cell.check_host_abi_preflight(
        pe_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    assert r_miss_vc_m == r_miss_vc_c
    assert r_miss_vc_m.ok is False
    assert r_miss_vc_m.vcruntime_present is False
    assert "vcruntime140_missing" in r_miss_vc_m.reason

    # Present VCRUNTIME140.dll + valid PE
    (vc_dir / "VCRUNTIME140.dll").write_bytes(b"MZ")
    r_pe_m = manifest.check_host_abi_preflight(
        pe_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    r_pe_c = cell.check_host_abi_preflight(
        pe_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    assert r_pe_m == r_pe_c
    assert r_pe_m.ok is True
    assert r_pe_m.binary_format == "PE"

    # Linux ELF
    r_elf_m = manifest.check_host_abi_preflight(elf_bin, platform_name="linux-x86_64")
    r_elf_c = cell.check_host_abi_preflight(elf_bin, platform_name="linux-x86_64")
    assert r_elf_m == r_elf_c
    assert r_elf_m.ok is True
    assert r_elf_m.binary_format == "ELF"

    # macOS Mach-O
    r_mac_m = manifest.check_host_abi_preflight(macho_bin, platform_name="macos-arm64")
    r_mac_c = cell.check_host_abi_preflight(macho_bin, platform_name="macos-arm64")
    assert r_mac_m == r_mac_c
    assert r_mac_m.ok is True
    assert r_mac_m.binary_format == "Mach-O"

    # Missing binary
    r_abs_m = manifest.check_host_abi_preflight(
        missing_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    r_abs_c = cell.check_host_abi_preflight(
        missing_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    assert r_abs_m == r_abs_c
    assert r_abs_m.ok is False
    assert r_abs_m.binary_format == "missing"

    # Invalid magic
    r_bad_m = manifest.check_host_abi_preflight(
        bad_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    r_bad_c = cell.check_host_abi_preflight(
        bad_bin, platform_name="windows-x86_64", system_root=fake_win_root
    )
    assert r_bad_m == r_bad_c
    assert r_bad_m.ok is False
    assert "invalid_pe_magic" in r_bad_m.reason


def test_resolver_cache_invalidation_and_sub_millisecond_latency(
    tmp_path: Path,
) -> None:
    cell.clear_resolver_caches()
    assert cell.get_resolver_cache_stats() == {
        "sha256sums_entries": 0,
        "manifest_entries": 0,
    }

    data_v1 = b"MZ" + b"cache-bench-v1"
    bin_path = tmp_path / "fractalpus-hooks.exe"
    sha_v1 = _write_binary(bin_path, data_v1)

    sums_path = tmp_path / manifest.SHA256SUMS_FILENAME
    sums_path.write_text(f"{sha_v1}  fractalpus-hooks.exe\n", encoding="utf-8")

    man_path = tmp_path / manifest.MANIFEST_FILENAME
    _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=sha_v1,
        size_bytes=len(data_v1),
    ).write_json(man_path)

    # Warm up both caches
    assert cell.parse_sha256sums(sums_path)["fractalpus-hooks.exe"] == sha_v1
    loaded_v1 = cell._load_manifest_cached(man_path)
    assert loaded_v1.entries[0].sha256 == sha_v1
    assert cell.get_resolver_cache_stats() == {
        "sha256sums_entries": 1,
        "manifest_entries": 1,
    }

    # Sub-millisecond warm cache benchmarks
    iterations = 100
    t0 = time.perf_counter()
    for _ in range(iterations):
        cell.parse_sha256sums(sums_path)
    avg_sums_ms = ((time.perf_counter() - t0) * 1000.0) / iterations

    t1 = time.perf_counter()
    for _ in range(iterations):
        cell._load_manifest_cached(man_path)
    avg_manifest_ms = ((time.perf_counter() - t1) * 1000.0) / iterations

    t2 = time.perf_counter()
    for _ in range(iterations):
        vr = manifest.verify_binary_sha256(
            bin_path,
            sha256sums_path=sums_path,
            manifest_path=man_path,
            target="hooks",
            platform_name="windows-x86_64",
        )
        assert vr.verified is True
    avg_verify_ms = ((time.perf_counter() - t2) * 1000.0) / iterations

    assert avg_sums_ms < 1.0, f"warm parse_sha256sums avg={avg_sums_ms:.4f}ms"
    assert avg_manifest_ms < 1.0, f"warm _load_manifest_cached avg={avg_manifest_ms:.4f}ms"
    # verify_binary_sha256 also performs live sha256_file() + is_file() NTFS syscalls
    assert avg_verify_ms < 5.0, f"warm verify_binary_sha256 avg={avg_verify_ms:.4f}ms"

    # Mutate files on disk and verify auto-invalidation without clear_resolver_caches()
    data_v2 = b"MZ" + b"cache-bench-v2-updated"
    sha_v2 = _write_binary(bin_path, data_v2)
    _bump_file_mtime(sums_path, f"{sha_v2}  fractalpus-hooks.exe\n")

    new_man = _make_manifest(
        target="hooks",
        platform_name="windows-x86_64",
        digest=sha_v2,
        size_bytes=len(data_v2),
    )
    _bump_file_mtime(man_path, new_man.to_json() if hasattr(new_man, "to_json") else "")
    if not hasattr(new_man, "to_json"):
        before_ns = man_path.stat().st_mtime_ns
        new_man.write_json(man_path)
        if man_path.stat().st_mtime_ns == before_ns:
            os.utime(man_path, ns=(before_ns + 10_000_000, before_ns + 10_000_000))

    assert cell.parse_sha256sums(sums_path)["fractalpus-hooks.exe"] == sha_v2
    loaded_v2 = cell._load_manifest_cached(man_path)
    assert loaded_v2.entries[0].sha256 == sha_v2
    assert manifest.verify_binary_sha256(
        bin_path,
        sha256sums_path=sums_path,
        manifest_path=man_path,
        target="hooks",
        platform_name="windows-x86_64",
    ).verified is True


def test_live_entrypoint_native_cutover_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Invoke live entrypoint fractalpus.native_cutover.__main__ exercising resolver cell."""
    import json

    from fractalpus.native_cutover import __main__ as nc_main

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    install_root = tmp_path / "install"
    asset = manifest.asset_name_for("hooks", "windows-x86_64")
    _write_binary(dist_dir / asset, b"MZ" + b"live-entrypoint-payload")

    manifest_rc = manifest.main(
        [
            "--dist-dir",
            str(dist_dir),
            "--version",
            "0.0.1-test",
        ]
    )
    assert manifest_rc == 0
    assert (dist_dir / manifest.MANIFEST_FILENAME).is_file()
    assert (dist_dir / manifest.SHA256SUMS_FILENAME).is_file()
    capsys.readouterr()

    rc_status = nc_main.main(
        [
            "status",
            "--repo-root",
            str(tmp_path),
            "--install-root",
            str(install_root),
            "--json",
        ]
    )
    assert rc_status == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    assert "breaker" in payload or "installed" in payload or "platform" in payload
