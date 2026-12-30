"""Behavioral tests for multi-seat parallel private Chrome CC0 asset acquisition."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.gh_cc0_acquire_cmd import (
    COMMAND_SPEC,
    cmd_gh_cc0_acquire,
    register_parser,
)
from fractalpus.ghost_hands.crucibles.cc0_browser_acquisition import (
    DEFAULT_CC0_CATALOG_SAMPLES,
    AssetChecksumError,
    CC0AssetSpec,
    CC0ProvenanceError,
    InputPurityViolationError,
    OsHeadroomSnapshot,
    PrivatePathViolationError,
    assert_canon_law_1_clean,
    build_acquisition_plan,
    execute_acquisition_plan,
    load_asset_manifest,
    probe_os_headroom,
    resolve_acquisition_capture_dir,
    validate_cc0_provenance,
    verify_acquisition_receipt,
    verify_asset_sha256,
)
from fractalpus.ghost_hands.purity_auditor import audit_capture_bundle

_REPO_ROOT = Path(__file__).resolve().parents[1]
_MODULE_PATH = (
    _REPO_ROOT / "fractalpus" / "ghost_hands" / "crucibles" / "cc0_browser_acquisition.py"
)


def _make_sample_assets(count: int) -> list[CC0AssetSpec]:
    return [
        CC0AssetSpec(
            asset_id=f"cc0_asset_{idx:02d}",
            title=f"CC0 Asset {idx}",
            catalog="polyhaven",
            source_url=f"https://polyhaven.com/a/cc0_asset_{idx:02d}",
            license_id="CC0-1.0",
            asset_kind="texture",
            search_query=f"cc0 asset {idx}",
        )
        for idx in range(1, count + 1)
    ]


# ---------------------------------------------------------------------------
# 1. Multi-seat OS headroom & zero invented caps
# ---------------------------------------------------------------------------


def test_probe_os_headroom_returns_live_snapshot() -> None:
    snap = probe_os_headroom()
    assert isinstance(snap, OsHeadroomSnapshot)
    assert snap.cpu_count >= 1
    assert snap.available_ram_mb > 0
    assert snap.total_ram_mb >= snap.available_ram_mb
    assert snap.headroom_seats >= 1
    assert snap.probe_source
    as_dict = snap.to_dict()
    assert as_dict["headroom_seats"] == snap.headroom_seats
    assert as_dict["cpu_count"] == snap.cpu_count


def test_build_acquisition_plan_scales_to_os_headroom_without_invented_caps(
    tmp_path: Path,
) -> None:
    high_headroom = OsHeadroomSnapshot(
        cpu_count=32,
        available_ram_mb=32768.0,
        total_ram_mb=65536.0,
        per_seat_ram_mb=512.0,
        per_seat_cpu_cores=0.5,
        headroom_seats=24,
        probe_source="test_override",
    )
    assets = _make_sample_assets(12)
    capture_dir = tmp_path / ".ops" / "captures" / "high_headroom_plan"

    plan = build_acquisition_plan(
        assets,
        capture_dir=capture_dir,
        repo_root=tmp_path,
        headroom_override=high_headroom,
    )

    assert len(plan.seats) == 12
    profile_dirs = {Path(seat.profile_dir) for seat in plan.seats}
    tab_groups = {seat.tab_group_name for seat in plan.seats}
    assert len(profile_dirs) == 12
    assert len(tab_groups) == 12
    for profile_dir in profile_dirs:
        assert str(capture_dir.resolve()) in str(profile_dir.resolve())
    assert len(plan.steps) >= len(assets)


def test_build_acquisition_plan_respects_os_headroom_bound(tmp_path: Path) -> None:
    tight_headroom = OsHeadroomSnapshot(
        cpu_count=4,
        available_ram_mb=2048.0,
        total_ram_mb=8192.0,
        per_seat_ram_mb=512.0,
        per_seat_cpu_cores=0.5,
        headroom_seats=3,
        probe_source="test_override",
    )
    assets = _make_sample_assets(7)
    capture_dir = tmp_path / ".ops" / "captures" / "tight_headroom_plan"

    plan = build_acquisition_plan(
        assets,
        capture_dir=capture_dir,
        repo_root=tmp_path,
        headroom_override=tight_headroom,
    )

    assert len(plan.seats) == 3


def test_static_zero_invented_caps_in_module() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    banned_patterns = [
        r"\bHARD_CAP_[A-Z0-9_]+\b",
        r"\bMAX_TABS\b",
        r"\bMAX_SEATS\b",
        r"\bMAX_WORKERS\b",
        r"\bclamp_[a-z0-9_]+_concurrency\b",
    ]
    for pattern in banned_patterns:
        assert re.search(pattern, source) is None, f"Found invented cap pattern: {pattern}"

    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert not node.id.startswith("HARD_CAP_")
            assert node.id not in {"MAX_TABS", "MAX_SEATS", "MAX_WORKERS"}
        elif isinstance(node, ast.FunctionDef):
            assert not (node.name.startswith("clamp_") and node.name.endswith("_concurrency"))


# ---------------------------------------------------------------------------
# 2. Canon Law 1 hard-ban enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"cmd": "python -c 'import urllib.request; urllib.request.urlopen(\"https://example.com\")'"},
        {"cmd": "curl -s https://polyhaven.com/a/test"},
        {"code": "requests.get('https://polyhaven.com/a/test')"},
        {"code": "import httpx; httpx.get('https://polyhaven.com/a/test')"},
        {"cdp": "Runtime.evaluate(expression='document.querySelector(\"a\").click()')"},
        {"win32": "WM_SETTEXT"},
        {"rpc": "xmlrpc.client.ServerProxy('http://localhost:8000')"},
        {"rpc": "jsonrpc.call('download')"},
        {"bypass": "osc_bypass('/download')"},
    ],
)
def test_assert_canon_law_1_clean_rejects_banned_shortcuts(payload: dict[str, str]) -> None:
    with pytest.raises(InputPurityViolationError):
        assert_canon_law_1_clean(payload)


@pytest.mark.parametrize("bad_backend", ["cdp_inject", "mock", "playwright_dom", "http_direct"])
def test_build_acquisition_plan_rejects_non_hardware_backend(
    tmp_path: Path, bad_backend: str
) -> None:
    capture_dir = tmp_path / ".ops" / "captures" / "bad_backend"
    with pytest.raises(InputPurityViolationError):
        build_acquisition_plan(
            _make_sample_assets(1),
            capture_dir=capture_dir,
            repo_root=tmp_path,
            input_backend=bad_backend,
        )


# ---------------------------------------------------------------------------
# 3. SHA-256 checksum & CC0 provenance
# ---------------------------------------------------------------------------


def test_verify_asset_sha256_passes_and_fails_closed(tmp_path: Path) -> None:
    asset_file = tmp_path / "wood_albedo.png"
    content = b"cc0-texture-binary-payload-v1"
    asset_file.write_bytes(content)
    expected = hashlib.sha256(content).hexdigest()

    assert verify_asset_sha256(asset_file, expected) == expected

    wrong_digest = "0" * 64
    with pytest.raises(AssetChecksumError):
        verify_asset_sha256(asset_file, wrong_digest)


@pytest.mark.parametrize("license_id", ["CC0-1.0", "CC0", "Public Domain Dedication"])
def test_validate_cc0_provenance_accepts_cc0_licenses(license_id: str) -> None:
    spec = CC0AssetSpec(
        asset_id="poly_rock_01",
        title="Rock 01",
        catalog="polyhaven",
        source_url="https://polyhaven.com/a/rock_01",
        license_id=license_id,
        asset_kind="texture",
    )
    validate_cc0_provenance(spec)


@pytest.mark.parametrize(
    ("license_id", "source_url"),
    [
        ("CC-BY-4.0", "https://polyhaven.com/a/rock_01"),
        ("MIT", "https://polyhaven.com/a/rock_01"),
        ("Proprietary", "https://polyhaven.com/a/rock_01"),
        ("CC0-1.0", "http://polyhaven.com/a/rock_01"),
        ("CC0-1.0", "ftp://polyhaven.com/a/rock_01"),
    ],
)
def test_validate_cc0_provenance_rejects_non_cc0_or_non_https(
    license_id: str, source_url: str
) -> None:
    spec = CC0AssetSpec(
        asset_id="bad_asset",
        title="Bad Asset",
        catalog="polyhaven",
        source_url=source_url,
        license_id=license_id,
        asset_kind="texture",
    )
    with pytest.raises(CC0ProvenanceError):
        validate_cc0_provenance(spec)


def test_load_asset_manifest_roundtrip(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_data = [spec.to_dict() for spec in DEFAULT_CC0_CATALOG_SAMPLES[:2]]
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    loaded = load_asset_manifest(manifest_path)
    assert len(loaded) == 2
    assert loaded[0].asset_id == DEFAULT_CC0_CATALOG_SAMPLES[0].asset_id


# ---------------------------------------------------------------------------
# 4. Cryptographic PurityReceiptChain + audit_capture_bundle + tamper detection
# ---------------------------------------------------------------------------


def test_execute_acquisition_plan_produces_verifiable_receipt_and_detects_tampering(
    tmp_path: Path,
) -> None:
    capture_dir = tmp_path / ".ops" / "captures" / "exec_verify"
    assets = _make_sample_assets(2)
    plan = build_acquisition_plan(
        assets,
        capture_dir=capture_dir,
        repo_root=tmp_path,
    )

    receipt = execute_acquisition_plan(plan)
    receipt_path = Path(receipt.receipt_path)
    bundle_path = Path(receipt.auditor_bundle_path)
    assert receipt_path.is_file()
    assert bundle_path.is_file()

    verify_result = verify_acquisition_receipt(receipt_path)
    assert verify_result["ok"] is True

    audit_result = audit_capture_bundle(bundle_path)
    assert audit_result.ok is True
    assert audit_result.exit_code == 0

    # Tamper with cc0_acquisition_receipt.json -> verify_acquisition_receipt must fail closed
    original_receipt_text = receipt_path.read_text(encoding="utf-8")
    tampered = json.loads(original_receipt_text)
    tampered["status"] = "tampered_status"
    receipt_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    tampered_receipt_result = verify_acquisition_receipt(receipt_path)
    assert tampered_receipt_result["ok"] is False

    # Restore receipt, then tamper with purity_audit_bundle.jsonl -> must fail closed
    receipt_path.write_text(original_receipt_text, encoding="utf-8")
    lines = bundle_path.read_text(encoding="utf-8").splitlines()
    assert lines
    first_entry = json.loads(lines[0])
    first_entry["pixel_delta_ratio"] = 0.0
    lines[0] = json.dumps(first_entry)
    bundle_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tampered_bundle_result = verify_acquisition_receipt(receipt_path)
    assert tampered_bundle_result["ok"] is False


# ---------------------------------------------------------------------------
# 5. Hard Privacy Rail
# ---------------------------------------------------------------------------


def test_resolve_acquisition_capture_dir_rejects_paths_outside_ops_captures(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    with pytest.raises(PrivatePathViolationError):
        resolve_acquisition_capture_dir(outside, repo_root=tmp_path)

    traversal = tmp_path / ".ops" / "captures" / ".." / "escape"
    with pytest.raises(PrivatePathViolationError):
        resolve_acquisition_capture_dir(traversal, repo_root=tmp_path)

    valid = tmp_path / ".ops" / "captures" / "ok_run"
    resolved = resolve_acquisition_capture_dir(valid, repo_root=tmp_path)
    assert resolved == valid.resolve()


# ---------------------------------------------------------------------------
# 6. Live CLI command discovery & dispatch
# ---------------------------------------------------------------------------


def test_cli_command_discovered_and_dispatches_plan_and_verify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discovered = discover_commands()
    names = set(discovered.keys()) if isinstance(discovered, dict) else {spec.name for spec in discovered}
    assert "gh-cc0-acquire" in names
    assert COMMAND_SPEC.name == "gh-cc0-acquire"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    capture_dir = _REPO_ROOT / ".ops" / "captures" / f"test_cli_{tmp_path.name}"
    try:
        args_plan = parser.parse_args(
            [
                "gh-cc0-acquire",
                "--plan-only",
                "--capture-dir",
                str(capture_dir),
                "--json",
            ]
        )
        rc_plan = cmd_gh_cc0_acquire(args_plan)
        assert rc_plan == 0
        plan_payload = json.loads(capsys.readouterr().out)
        assert "seats" in plan_payload or "plan" in plan_payload

        # Execute a real plan to produce a receipt, then verify it via CLI
        plan = build_acquisition_plan(
            _make_sample_assets(1),
            capture_dir=capture_dir / "verify",
            repo_root=_REPO_ROOT,
        )
        receipt = execute_acquisition_plan(plan)

        args_verify = parser.parse_args(
            [
                "gh-cc0-acquire",
                "--verify-receipt",
                str(receipt.receipt_path),
                "--json",
            ]
        )
        rc_verify = cmd_gh_cc0_acquire(args_verify)
        assert rc_verify == 0
        verify_payload = json.loads(capsys.readouterr().out)
        assert verify_payload.get("ok") is True
    finally:
        import shutil

        shutil.rmtree(capture_dir, ignore_errors=True)
