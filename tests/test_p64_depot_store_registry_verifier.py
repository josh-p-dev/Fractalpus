"""Behavioral tests for P64.2 Depot store, registry, and verifier hardening.

Covers:
1. Content-addressed ``DepotStore`` blob storage, idempotent deduplication,
   and fail-closed tamper/malformed-digest detection.
2. ``DepotRegistry`` path-traversal rejection, signature-envelope preservation
   on ``add_entry``, deduplication of stale entries, and corrupt/non-object JSON
   rejection.
3. ``depot_verifier`` fail-closed SHA-256 validation (missing, malformed even
   when ``require_hash=False``, mismatch), HMAC-SHA256 signature verification,
   and strict base64 decoding in ``_decode_ed25519_bytes``.
4. ``DepotStore.verify_installed`` and ``get_pin`` hardening against tampered
   ``pins.json`` and ``record.json``.
"""

from __future__ import annotations

import binascii
import json
from pathlib import Path

import pytest

from fractalpus.depot.depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
    DepotRegistryError,
)
from fractalpus.depot.depot_store import DepotStore
from fractalpus.depot.depot_verifier import (
    DepotVerificationError,
    _decode_ed25519_bytes,
    compute_sha256,
    sign_manifest_hmac,
    verify_manifest_signature,
    verify_pack,
)

# ---------------------------------------------------------------------------
# 1. Content-addressed DepotStore blob storage
# ---------------------------------------------------------------------------


class TestDepotStoreBlobs:
    def test_put_has_verify_get_round_trip(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        data = b'{"name": "hello-world", "steps": []}\n'
        expected = compute_sha256(data)

        digest = store.put_blob(data)
        assert digest == expected
        assert store.has_blob(digest) is True
        assert store.has_blob(f"sha256:{digest}") is True

        vr = store.verify_blob(digest)
        assert vr.ok is True
        assert vr.verdict == "ALLOW"
        assert vr.reason == "ok"
        assert vr.sha256 == expected
        assert vr.expected_sha256 == expected
        assert vr.findings == []

        assert store.get_blob(digest) == data

    def test_put_blob_idempotent_deduplication(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        data = b"repeatable payload bytes"

        d1 = store.put_blob(data)
        d2 = store.put_blob(data)
        assert d1 == d2

        files = [p for p in store.blobs_dir.iterdir() if p.is_file()]
        assert len(files) == 1
        assert files[0].name == d1

    def test_put_blob_expected_sha256_matching_and_mismatching(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        data = b"verified content"
        actual = compute_sha256(data)

        assert store.put_blob(data, expected_sha256=actual) == actual
        assert store.put_blob(data, expected_sha256=f"sha256:{actual.upper()}") == actual

        wrong = "0" * 64
        with pytest.raises(DepotVerificationError) as exc_info:
            store.put_blob(b"other content", expected_sha256=wrong)
        assert exc_info.value.result.reason == "sha256_mismatch"
        assert exc_info.value.result.ok is False

        for bad in ("", "sha256:", "not-a-hex", "abc123"):
            with pytest.raises(ValueError):
                store.put_blob(data, expected_sha256=bad)

    def test_blob_read_side_tamper_detection_corrupt_and_truncated(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        data = b"integrity-protected blob payload"
        digest = store.put_blob(data)
        blob_path = store.blobs_dir / digest

        # Corrupt a byte
        blob_path.write_bytes(b"X" + data[1:])
        vr = store.verify_blob(digest)
        assert vr.ok is False
        assert vr.verdict == "BLOCK"
        assert vr.reason == "sha256_mismatch"
        with pytest.raises(DepotVerificationError) as exc_info:
            store.get_blob(digest)
        assert exc_info.value.result.reason == "sha256_mismatch"

        # Truncate to empty
        blob_path.write_bytes(b"")
        vr_trunc = store.verify_blob(digest)
        assert vr_trunc.ok is False
        assert vr_trunc.reason == "sha256_mismatch"
        with pytest.raises(DepotVerificationError):
            store.get_blob(digest)

    def test_missing_blob_and_malformed_digest(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        missing = "a" * 64

        assert store.has_blob(missing) is False
        vr_missing = store.verify_blob(missing)
        assert vr_missing.ok is False
        assert vr_missing.verdict == "BLOCK"
        assert vr_missing.reason == "missing_blob"
        with pytest.raises(DepotVerificationError) as exc_missing:
            store.get_blob(missing)
        assert exc_missing.value.result.reason == "missing_blob"

        for bad in ("", "sha256:", "not-a-hex", "z" * 64):
            assert store.has_blob(bad) is False
            vr_bad = store.verify_blob(bad)
            assert vr_bad.ok is False
            assert vr_bad.verdict == "BLOCK"
            assert vr_bad.reason == "malformed_sha256"
            with pytest.raises(DepotVerificationError) as exc_bad:
                store.get_blob(bad)
            assert exc_bad.value.result.reason == "malformed_sha256"


# ---------------------------------------------------------------------------
# 2. DepotRegistry path-safety & consistency
# ---------------------------------------------------------------------------


def _make_entry(
    pack_id: str = "depot/core/alpha",
    version: str = "1.0.0",
    sha256: str = "",
    payload_path: str | None = None,
    description: str = "Alpha pack",
) -> DepotPackEntry:
    _, namespace, name = pack_id.split("/", 2)
    return DepotPackEntry(
        pack_id=pack_id,
        namespace=namespace,
        name=name,
        version=version,
        sha256=sha256,
        payload_path=payload_path,
        description=description,
    )


class TestDepotRegistry:
    def test_indexing_resolve_search_list_and_load_sources(self, tmp_path: Path) -> None:
        base = tmp_path / "reg"
        base.mkdir()
        payload_bytes = b'{"steps": []}\n'
        payload_file = base / "alpha.json"
        payload_file.write_bytes(payload_bytes)
        digest = compute_sha256(payload_bytes)

        manifest_data = {
            "packs": [
                {
                    "pack_id": "depot/core/alpha",
                    "version": "1.0.0",
                    "sha256": digest,
                    "payload_path": "alpha.json",
                    "description": "Alpha test pack",
                }
            ]
        }
        manifest_path = base / "manifest.json"
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

        reg_file = DepotRegistry.from_json_file(manifest_path)
        assert len(reg_file.list_packs()) == 1
        assert reg_file.resolve("depot/core/alpha@1.0.0").sha256 == digest
        assert reg_file.resolve(f"depot/core/alpha@sha256:{digest}").version == "1.0.0"
        assert len(reg_file.search("alpha")) == 1
        assert reg_file.load_payload(reg_file.resolve("depot/core/alpha@1.0.0")) == payload_bytes

        pack_dir = tmp_path / "pack_dir"
        pack_dir.mkdir()
        (pack_dir / "beta.json").write_text(
            json.dumps(
                {
                    "pack_id": "depot/core/beta",
                    "version": "2.0.0",
                    "description": "Beta pack",
                }
            ),
            encoding="utf-8",
        )
        reg_dir = DepotRegistry.from_directory(pack_dir)
        assert len(reg_dir.list_packs()) == 1
        assert reg_dir.resolve("depot/core/beta@2.0.0").description == "Beta pack"

    def test_load_payload_rejects_path_traversal(self, tmp_path: Path) -> None:
        base = tmp_path / "reg"
        base.mkdir()
        outside = tmp_path / "secret.txt"
        outside.write_bytes(b"outside data")

        reg = DepotRegistry(manifest=DepotManifest(packs=()), base_dir=base)

        entry_rel = _make_entry(payload_path="../secret.txt")
        with pytest.raises(DepotRegistryError):
            reg.load_payload(entry_rel)

        entry_abs = _make_entry(payload_path=str(outside.resolve()))
        with pytest.raises(DepotRegistryError):
            reg.load_payload(entry_abs)

        reg_no_base = DepotRegistry(manifest=DepotManifest(packs=()), base_dir=None)
        with pytest.raises(DepotRegistryError):
            reg_no_base.load_payload(entry_rel)

    def test_add_entry_preserves_signature_envelope_and_deduplicates(self) -> None:
        manifest = DepotManifest(
            packs=(_make_entry(version="1.0.0", description="old", sha256="1" * 64),),
            signature="deadbeef",
            signature_alg="hmac-sha256",
            signer="ci-bot",
        )
        reg = DepotRegistry(manifest=manifest)

        # Replace existing (pack_id, version)
        updated = _make_entry(version="1.0.0", description="new", sha256="2" * 64)
        reg.add_entry(updated)

        assert reg.manifest.signature == "deadbeef"
        assert reg.manifest.signature_alg == "hmac-sha256"
        assert reg.manifest.signer == "ci-bot"

        packs = reg.list_packs()
        assert len(packs) == 1
        assert packs[0].description == "new"
        assert packs[0].sha256 == "2" * 64

    def test_from_directory_and_json_file_reject_corrupt_or_non_object_json(
        self, tmp_path: Path
    ) -> None:
        bad_dir = tmp_path / "bad_dir"
        bad_dir.mkdir()
        (bad_dir / "list.json").write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        with pytest.raises(DepotRegistryError):
            DepotRegistry.from_directory(bad_dir)

        corrupt_dir = tmp_path / "corrupt_dir"
        corrupt_dir.mkdir()
        (corrupt_dir / "broken.json").write_text("{not valid json", encoding="utf-8")
        with pytest.raises(DepotRegistryError):
            DepotRegistry.from_directory(corrupt_dir)

        non_obj_file = tmp_path / "array.json"
        non_obj_file.write_text(json.dumps(["a", "b"]), encoding="utf-8")
        with pytest.raises(DepotRegistryError):
            DepotRegistry.from_json_file(non_obj_file)

        corrupt_file = tmp_path / "broken.json"
        corrupt_file.write_text("{bad", encoding="utf-8")
        with pytest.raises(DepotRegistryError):
            DepotRegistry.from_json_file(corrupt_file)


# ---------------------------------------------------------------------------
# 3. depot_verifier fail-closed SHA-256 & cryptographic verification
# ---------------------------------------------------------------------------


class TestDepotVerifier:
    def test_missing_sha256_fails_closed_when_required(self) -> None:
        res = verify_pack(b'{"steps": []}', expected_sha256=None, require_hash=True, pack_id="p1")
        assert res.ok is False
        assert res.verdict == "BLOCK"
        assert res.reason == "missing_sha256"
        assert len(res.findings) >= 1
        assert res.findings[0]["rule_id"] == "DEPOT-SHA256-MISSING"

    @pytest.mark.parametrize("bad_digest", ["", "   ", "sha256:", "sha256:  ", "not-a-hex"])
    def test_malformed_sha256_fails_closed_even_when_require_hash_false(
        self, bad_digest: str
    ) -> None:
        res = verify_pack(
            b'{"steps": []}',
            expected_sha256=bad_digest,
            require_hash=False,
            pack_id="p1",
        )
        assert res.ok is False
        assert res.verdict == "BLOCK"
        assert res.reason == "malformed_sha256"
        assert len(res.findings) >= 1
        assert res.findings[0]["rule_id"] == "DEPOT-SHA256-MALFORMED"

    def test_mismatched_sha256_fails_closed_with_findings(self) -> None:
        payload = b'{"steps": []}'
        wrong = "f" * 64
        res = verify_pack(payload, expected_sha256=wrong, require_hash=True, pack_id="p1")
        assert res.ok is False
        assert res.verdict == "BLOCK"
        assert res.reason == "sha256_mismatch"
        assert len(res.findings) >= 1
        assert res.findings[0]["rule_id"] == "DEPOT-SHA256-MISMATCH"

    def test_hmac_sha256_valid_and_tampered(self) -> None:
        secret = b"test-hmac-signing-key-material"
        manifest = {"packs": [{"pack_id": "depot/core/x", "version": "1.0.0"}]}
        sig = sign_manifest_hmac(manifest, secret)
        signed = {
            **manifest,
            "signature": sig,
            "signature_alg": "hmac-sha256",
            "signer": "test-signer",
        }

        ok_res = verify_manifest_signature(signed, secret=secret, require_signature=True)
        assert ok_res.ok is True
        assert ok_res.verdict == "ALLOW"

        # Tampered manifest payload
        tampered = dict(signed)
        tampered["packs"] = [{"pack_id": "depot/core/x", "version": "9.9.9"}]
        bad_payload = verify_manifest_signature(tampered, secret=secret, require_signature=True)
        assert bad_payload.ok is False
        assert bad_payload.verdict == "BLOCK"

        # Malformed signature
        bad_sig = dict(signed)
        bad_sig["signature"] = "not-valid-hex-or-sig!!!"
        bad_sig_res = verify_manifest_signature(bad_sig, secret=secret, require_signature=True)
        assert bad_sig_res.ok is False
        assert bad_sig_res.verdict == "BLOCK"

    @pytest.mark.parametrize("bad_b64", ["!!!not-base64!!!", "abc", "a===b"])
    def test_decode_ed25519_bytes_rejects_malformed_base64(self, bad_b64: str) -> None:
        with pytest.raises((binascii.Error, ValueError)):
            _decode_ed25519_bytes(bad_b64, expected_len=32)


# ---------------------------------------------------------------------------
# 4. DepotStore.verify_installed & get_pin hardening
# ---------------------------------------------------------------------------


def _install_pack(store: DepotStore, base_dir: Path, pack_id: str, payload: bytes) -> tuple[str, object]:
    reg_dir = base_dir / "reg"
    reg_dir.mkdir(parents=True, exist_ok=True)
    payload_file = reg_dir / f"{pack_id.replace('/', '_')}.json"
    payload_file.write_bytes(payload)
    digest = compute_sha256(payload)
    entry = _make_entry(
        pack_id=pack_id,
        version="1.0.0",
        sha256=digest,
        payload_path=payload_file.name,
    )
    registry = DepotRegistry(manifest=DepotManifest(packs=(entry,)), base_dir=reg_dir)
    record = store.install(f"{pack_id}@1.0.0", registry)
    return digest, record


class TestDepotStoreInstalledHardening:
    def test_install_and_verify_installed_round_trip(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        payload = b'{"steps": []}\n'
        pack_id = "depot/core/safe"

        digest, record = _install_pack(store, tmp_path, pack_id, payload)
        assert record.pack_id == pack_id
        assert store.get_pin(pack_id) == digest

        vr = store.verify_installed(pack_id)
        assert vr.ok is True
        assert vr.verdict == "ALLOW"

    def test_tampered_pins_json_malformed_digest(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        payload = b'{"steps": []}\n'
        pack_id = "depot/core/pinned"

        _install_pack(store, tmp_path, pack_id, payload)
        pins_path = store.root / "pins.json"
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
        pins[pack_id] = "malformed-not-sha256"
        pins_path.write_text(json.dumps(pins), encoding="utf-8")

        with pytest.raises(ValueError):
            store.get_pin(pack_id)

        vr = store.verify_installed(pack_id)
        assert vr.ok is False
        assert vr.verdict == "BLOCK"
        assert vr.reason == "tampered"

    def test_tampered_record_json_pack_id_or_escaping_payload_path(self, tmp_path: Path) -> None:
        store = DepotStore(tmp_path / "depot")
        payload = b'{"steps": []}\n'
        pack_id = "depot/core/rec"

        _digest, record = _install_pack(store, tmp_path, pack_id, payload)
        record_path = Path(record.payload_path).parent / "record.json"
        original_data = json.loads(record_path.read_text(encoding="utf-8"))

        # Tamper pack_id mismatch
        bad_id = dict(original_data)
        bad_id["pack_id"] = "depot/evil/impostor"
        record_path.write_text(json.dumps(bad_id), encoding="utf-8")
        vr_id = store.verify_installed(pack_id)
        assert vr_id.ok is False
        assert vr_id.verdict == "BLOCK"
        assert vr_id.reason == "tampered"

        # Tamper payload_path to escape pack_dir
        outside = tmp_path / "outside.bin"
        outside.write_bytes(payload)
        bad_path = dict(original_data)
        bad_path["payload_path"] = str(outside.resolve())
        record_path.write_text(json.dumps(bad_path), encoding="utf-8")
        vr_path = store.verify_installed(pack_id)
        assert vr_path.ok is False
        assert vr_path.verdict == "BLOCK"
        assert vr_path.reason == "tampered"
