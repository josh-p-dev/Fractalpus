"""Behavioral tests for W1-1 (#5583): atomic dual-manifest co-commit,
fail-closed tampering, self-healing circuit breaker, and honest attribution.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fractalpus.cli_native_portal import record_native_portal_receipt
from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
    TargetBreakerState,
)
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher
from fractalpus.native_cutover.installer import mirror_installed_native_binary
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    SCHEMA_VERSION,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    NativeReleaseManifest,
    PlatformBinaryEntry,
    atomic_cocommit_slot_manifests,
    parse_sha256sums,
    sha256_file,
    verify_binary_sha256,
)
from fractalpus.upgrade_cells.local_main_sync import sync_windows_native_sha256sums
from fractalpus.wire_mesh_portal import (
    emit_wire_mesh_telemetry,
    route_task,
    run_bench,
)


def _write_dummy_binary(path: Path, payload: bytes = b"MZ\x00\x00fractalpus-native-test-v1") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest().lower()


def _flip_one_byte(path: Path, offset: int = 8) -> str:
    raw = bytearray(path.read_bytes())
    raw[offset] ^= 0x01
    path.write_bytes(bytes(raw))
    return hashlib.sha256(bytes(raw)).hexdigest().lower()


# ---------------------------------------------------------------------------
# Invariant 1: Atomic Dual-Manifest Co-Commit
# ---------------------------------------------------------------------------


def test_mirror_installed_native_binary_cocommits_sums_and_manifest(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    slot_dir = tmp_path / "slot"
    src_bin = src_dir / "fractalpus-native.exe"
    src_comp = src_dir / "fractalpus-nativew.exe"
    expected_sha = _write_dummy_binary(src_bin, b"MZ\x90\x00dummy-native-v2")
    comp_sha = _write_dummy_binary(src_comp, b"MZ\x90\x00dummy-nativew-v2")

    # Seed stale sums & manifest in destination slot
    stale_sha = "0" * 64
    slot_dir.mkdir(parents=True, exist_ok=True)
    (slot_dir / SHA256SUMS_FILENAME).write_text(
        f"{stale_sha}  fractalpus-native.exe\n", encoding="utf-8"
    )
    (slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME).write_text(
        f"{stale_sha}  fractalpus-native.exe\n", encoding="utf-8"
    )
    stale_manifest = NativeReleaseManifest(
        schema_version=SCHEMA_VERSION,
        version="0.0.1",
        blood_toolchain_version="0.0.23",
        generated_utc="2026-01-01T00:00:00Z",
        commit_sha="deadbeef",
        entries=(
            PlatformBinaryEntry(
                target=UNIFIED_BINARY_TARGET,
                platform="windows-x86_64",
                asset_name="fractalpus-native-windows-x86_64.exe",
                installed_name="fractalpus-native.exe",
                sha256=stale_sha,
                size_bytes=12,
                abi_format="PE",
            ),
        ),
        generation_id="gen-stale",
    )
    stale_manifest.write_json(slot_dir / UNIFIED_MANIFEST_FILENAME)

    receipt = mirror_installed_native_binary(
        src_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name="windows-x86_64",
        slots=[slot_dir],
        include_ambient=False,
    )
    assert receipt["ok"] is True
    assert receipt["sha256"] == expected_sha
    slot_res = receipt["slot_results"][0]
    assert slot_res["ok"] is True
    assert slot_res["companion_mirrored"] is True
    gen_id = slot_res["generation_id"]
    assert gen_id and gen_id != "gen-stale"

    # Both SHA256SUMS files and unified manifest must agree on exact binary SHA-256
    prefixed_sums = parse_sha256sums(slot_dir / SHA256SUMS_FILENAME)
    main_sums = parse_sha256sums(slot_dir / MAIN_RELEASE_SHA256SUMS_FILENAME)
    for sums in (prefixed_sums, main_sums):
        assert sums["fractalpus-native.exe"] == expected_sha
        assert sums["fractalpus-native-windows-x86_64.exe"] == expected_sha
        assert sums["fractalpus-nativew.exe"] == comp_sha
        assert sums["fractalpus-nativew-windows-x86_64.exe"] == comp_sha

    manifest = NativeReleaseManifest.load_json(slot_dir / UNIFIED_MANIFEST_FILENAME)
    assert manifest.generation_id == gen_id
    entry = manifest.entry_for(UNIFIED_BINARY_TARGET, "windows-x86_64")
    assert entry is not None
    assert entry.sha256 == expected_sha
    assert sha256_file(slot_dir / "fractalpus-native.exe") == expected_sha


def test_sync_windows_native_sha256sums_cocommits_manifest(tmp_path: Path) -> None:
    bin_dir = tmp_path / "local_bin"
    bin_path = bin_dir / "fractalpus-native.exe"
    expected_sha = _write_dummy_binary(bin_path, b"MZ\x90\x00sync-win-v1")
    sums_path = bin_dir / MAIN_RELEASE_SHA256SUMS_FILENAME
    sums_path.write_text(f"{'a' * 64}  fractalpus-native.exe\n", encoding="utf-8")

    ok = sync_windows_native_sha256sums(
        sums_path,
        expected_sha,
        binary_name="fractalpus-native.exe",
    )
    assert ok is True

    main_sums = parse_sha256sums(sums_path)
    prefixed_sums = parse_sha256sums(bin_dir / SHA256SUMS_FILENAME)
    for sums in (main_sums, prefixed_sums):
        assert sums["fractalpus-native.exe"] == expected_sha
        assert sums["fractalpus-native-windows-x86_64.exe"] == expected_sha

    manifest = NativeReleaseManifest.load_json(bin_dir / UNIFIED_MANIFEST_FILENAME)
    assert manifest.generation_id.startswith("gen-")
    entry = manifest.entry_for(UNIFIED_BINARY_TARGET, "windows-x86_64")
    assert entry is not None
    assert entry.sha256 == expected_sha


def test_manifest_load_json_backward_compat_without_generation_id(tmp_path: Path) -> None:
    digest = "b" * 64
    legacy_payload = {
        "schema_version": SCHEMA_VERSION,
        "version": "1.2.3",
        "blood_toolchain_version": "0.0.23",
        "generated_utc": "2026-01-01T00:00:00Z",
        "commit_sha": "abc123",
        "entries": [
            {
                "target": UNIFIED_BINARY_TARGET,
                "platform": "windows-x86_64",
                "asset_name": "fractalpus-native-windows-x86_64.exe",
                "installed_name": "fractalpus-native.exe",
                "sha256": digest,
                "size_bytes": 100,
                "blood_version": "0.0.23",
                "abi_format": "PE",
            }
        ],
    }
    legacy_path = tmp_path / "legacy_manifest.json"
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded = NativeReleaseManifest.load_json(legacy_path)
    assert loaded.generation_id == ""
    assert loaded.version == "1.2.3"
    assert "generation_id" not in loaded.to_dict()

    with_gen_payload = {**legacy_payload, "generation_id": "gen-20261231T000000Z-abcdef"}
    with_gen_path = tmp_path / "gen_manifest.json"
    with_gen_path.write_text(json.dumps(with_gen_payload), encoding="utf-8")
    loaded_gen = NativeReleaseManifest.load_json(with_gen_path)
    assert loaded_gen.generation_id == "gen-20261231T000000Z-abcdef"
    assert loaded_gen.to_dict()["generation_id"] == "gen-20261231T000000Z-abcdef"


# ---------------------------------------------------------------------------
# Invariant 2: Fail-Closed Real Tampering (Negative Control)
# ---------------------------------------------------------------------------


def test_one_byte_flip_fails_closed_in_manifest_and_dispatcher(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    native_dir = repo / ".ops" / "native"
    bin_path = native_dir / "fractalpus-native.exe"
    _write_dummy_binary(bin_path, b"MZ\x90\x00original-clean-binary")
    atomic_cocommit_slot_manifests(
        native_dir,
        target=UNIFIED_BINARY_TARGET,
        platform_name="windows-x86_64",
        binary_path=bin_path,
    )

    # Sanity: clean binary verifies
    clean_res = verify_binary_sha256(
        bin_path,
        sha256sums_path=native_dir / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=native_dir / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=native_dir / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
    )
    assert clean_res.verified is True
    assert clean_res.tampered is False

    # Flip 1 byte
    _flip_one_byte(bin_path, offset=6)

    tampered_manifest = verify_binary_sha256(
        bin_path,
        sha256sums_path=native_dir / SHA256SUMS_FILENAME,
        fallback_sha256sums_path=native_dir / MAIN_RELEASE_SHA256SUMS_FILENAME,
        manifest_path=native_dir / UNIFIED_MANIFEST_FILENAME,
        target=UNIFIED_BINARY_TARGET,
    )
    assert tampered_manifest.verified is False
    assert tampered_manifest.tampered is True
    assert tampered_manifest.reason == "sha256_mismatch"

    dispatcher = NativeHotPathDispatcher(
        repo,
        install_root=tmp_path / "empty_install_root",
        search_path=False,
    )
    tampered_dispatch = dispatcher._verify_candidate_binary(bin_path)
    assert tampered_dispatch.verified is False
    assert tampered_dispatch.tampered is True
    assert tampered_dispatch.reason == "sha256_mismatch"


def test_resolve_falls_through_missing_install_root_to_verified_ops_native(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    repo = tmp_path / "repo"
    ops_native = repo / ".ops" / "native"
    bin_path = ops_native / "fractalpus-native.exe"
    expected_sha = _write_dummy_binary(bin_path, b"MZ\x90\x00ops-native-verified")
    atomic_cocommit_slot_manifests(
        ops_native,
        target=UNIFIED_BINARY_TARGET,
        platform_name="windows-x86_64",
        binary_path=bin_path,
    )

    dispatcher = NativeHotPathDispatcher(
        repo,
        install_root=tmp_path / "missing_install_root",
        search_path=False,
    )
    exe, vr, source = dispatcher.resolve_verified_unified_binary()
    assert exe is not None
    assert vr.verified is True
    assert vr.tampered is False
    assert vr.actual_sha256 == expected_sha
    assert source == "repo_staged"

    # Now tamper the staged binary -> must still fail closed with tampered=True
    _flip_one_byte(bin_path, offset=5)
    exe2, vr2, _ = dispatcher.resolve_verified_unified_binary()
    assert vr2.verified is False
    assert vr2.tampered is True
    assert exe2 is not None  # returned for caller to trip breaker on tampered=True


# ---------------------------------------------------------------------------
# Invariant 3: Self-Healing Native Circuit Breaker
# ---------------------------------------------------------------------------


def test_breaker_state_backward_compat_missing_tripped_fingerprint() -> None:
    raw = {
        "target": "wire-mesh",
        "state": "OPEN",
        "failure_count": 3,
        "last_failure_epoch": 100.0,
        "opened_at_epoch": 100.0,
    }
    state = TargetBreakerState.from_dict(raw)
    assert state.target == "wire-mesh"
    assert state.state == CircuitState.OPEN
    assert state.tripped_fingerprint == ""


def test_breaker_open_to_half_open_to_closed_on_new_fingerprint(tmp_path: Path) -> None:
    now = [1000.0]
    cb = NativeCircuitBreaker(
        tmp_path / "cb.json",
        failure_threshold=1,
        cooldown_seconds=3600.0,
        clock=lambda: now[0],
    )
    old_fp = "1" * 64
    new_fp = "2" * 64

    cb.trip_open("wire-mesh", "tampered:sha256_mismatch", artifact_fingerprint=old_fp)
    st = cb.get_state("wire-mesh")
    assert st.state == CircuitState.OPEN
    assert st.tripped_fingerprint == old_fp

    # Same fingerprint within cooldown -> stays OPEN
    now[0] = 1010.0
    assert cb.allow_native("wire-mesh", artifact_fingerprint=old_fp) is False
    assert cb.get_state("wire-mesh").state == CircuitState.OPEN

    # New verified fingerprint bypasses stale cooldown -> OPEN -> HALF_OPEN
    assert cb.allow_native("wire-mesh", artifact_fingerprint=new_fp) is True
    st_half = cb.get_state("wire-mesh")
    assert st_half.state == CircuitState.HALF_OPEN
    assert st_half.probe_in_flight is True

    # Probe success -> HALF_OPEN -> CLOSED and clears tripped_fingerprint
    cb.record_success("wire-mesh")
    st_closed = cb.get_state("wire-mesh")
    assert st_closed.state == CircuitState.CLOSED
    assert st_closed.tripped_fingerprint == ""
    assert st_closed.probe_in_flight is False


def test_dispatcher_stays_open_when_binary_tampered_or_missing(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    cb_path = repo / ".ops" / "native_circuit_breaker.json"

    dispatcher = NativeHotPathDispatcher(
        repo,
        install_root=tmp_path / "empty_install",
        breaker_path=cb_path,
        search_path=False,
    )
    dispatcher.breaker.trip_open(
        "wire-mesh", "tampered:sha256_mismatch", artifact_fingerprint="3" * 64
    )

    res = dispatcher.dispatch(
        "wire-mesh",
        ["route"],
        fallback_fn=lambda: {"fallback": True},
    )
    assert res.used_native is False
    assert res.fallback_used is True
    assert res.value == {"fallback": True}
    assert dispatcher.breaker.get_state("wire-mesh").state == CircuitState.OPEN


# ---------------------------------------------------------------------------
# Invariant 4: Honest Attribution (@skeptic A3-5)
# ---------------------------------------------------------------------------


def test_wire_mesh_portal_route_and_bench_honest_modes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    route_res = route_task(
        tier="L3",
        gear="cruise",
        files=1,
        subsystems=1,
        repo_root=tmp_path,
    )
    assert route_res["engine"] == "python_fallback"
    assert route_res["execution_mode"] == "python_fallback"
    assert route_res["attribution_state"] == "python_fallback"

    bench_res = run_bench(iterations=5, repo_root=tmp_path)
    assert bench_res["engine"] == "python_fallback"
    assert bench_res["execution_mode"] == "python_fallback"
    assert bench_res["attribution_state"] == "python_fallback"


def test_emit_wire_mesh_telemetry_never_claims_effective_on_fallback_or_select(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Case A: python_fallback
    fb = emit_wire_mesh_telemetry(
        action="execute",
        consumer_id="test_consumer",
        activation_mechanism="test",
        before="none",
        after="routed",
        receipt_id="r-fb",
        effective=True,
        ops_dir=ops_dir,
        detail={"engine": "python_fallback", "execution_mode": "python_fallback"},
    )
    assert fb["decision_effect"]["claimed_state"] == "INVOKED"
    assert fb["decision_effect"]["behavioral_delta"]["changed"] is False
    assert fb["decision_effect"]["execution_mode"] == "python_fallback"

    # Case B: sums_manifest_mismatch fallback
    mismatch = emit_wire_mesh_telemetry(
        action="execute",
        consumer_id="test_consumer",
        activation_mechanism="test",
        before="none",
        after="fallback",
        receipt_id="r-mismatch",
        effective=True,
        ops_dir=ops_dir,
        detail={"fallback_reason": "sums_manifest_mismatch"},
    )
    assert mismatch["decision_effect"]["claimed_state"] == "INVOKED"
    assert mismatch["decision_effect"]["behavioral_delta"]["changed"] is False
    assert mismatch["decision_effect"]["execution_mode"] == "python_fallback"

    # Case C: pure route_selected / bench without consumer_verified
    sel = emit_wire_mesh_telemetry(
        action="route_select",
        consumer_id="test_consumer",
        activation_mechanism="test",
        before="none",
        after="selected",
        receipt_id="r-sel",
        effective=True,
        ops_dir=ops_dir,
        detail={"engine": "native_blood", "execution_mode": "route_selected"},
    )
    assert sel["decision_effect"]["claimed_state"] == "INVOKED"
    assert sel["decision_effect"]["behavioral_delta"]["changed"] is False
    assert sel["decision_effect"]["execution_mode"] == "route_selected"


def test_cli_native_portal_records_degraded_on_fallback_with_execution_mode(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "capability_ledger.jsonl"
    fb_receipt = record_native_portal_receipt(
        ledger,
        domain="wire-mesh",
        used_native=False,
        elapsed_ms=1.2,
        fallback_reason="sha256_mismatch",
    )
    assert fb_receipt["execution_mode"] == "python_fallback"
    fb_final = fb_receipt["events"][1]
    assert fb_final["state"] == "degraded"
    assert fb_final["stage"] == "degraded"
    assert fb_final["execution_mode"] == "python_fallback"

    nat_receipt = record_native_portal_receipt(
        ledger,
        domain="wire-mesh",
        used_native=True,
        elapsed_ms=0.5,
        binary_sha256="a" * 64,
    )
    assert nat_receipt["execution_mode"] == "native_executed"
    nat_final = nat_receipt["events"][1]
    assert nat_final["state"] == "effective"
    assert nat_final["execution_mode"] == "native_executed"
