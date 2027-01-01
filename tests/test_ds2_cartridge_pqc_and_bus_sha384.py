"""Pure-stdlib PQC cartridge signing (SLH-DSA + SHA-384) and bus SHA-384 tests."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import warnings
from pathlib import Path

import pytest

from fractalpus.bus import _load_custom_module
from fractalpus.cartridges.composer import compose_cartridges
from fractalpus.cartridges.packager import export_cartridge, sign_cartridge
from fractalpus.cartridges.schema import (
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeV1,
    PrivacyScrubReport,
)
from fractalpus.security.pqc_crypto import (
    generate_keypair,
    sign_envelope,
    verify_envelope,
)


def _sample_cartridge() -> CartridgeV1:
    c = CartridgeV1(
        schema_version=CARTRIDGE_SCHEMA_VERSION,
        cartridge_id="pqc-test-cartridge",
        name="pqc-test-cartridge",
        version="1.0.0",
        created_utc="2027-01-01T00:00:00Z",
        source_stack=("python",),
        domain_tags=("security", "pqc"),
        overlays=(),
        squads=(),
        smartscripts=(),
        invariant_probes=(),
        privacy_scrub_report=PrivacyScrubReport(),
        provenance={"source": "unit-test"},
        bundle_sha256="",
    )
    return CartridgeV1(
        **{
            **c.__dict__,
            "bundle_sha256": c.compute_bundle_sha256(),
        }
    )


def test_bus_init_uses_sha384_not_sha1(tmp_path: Path) -> None:
    bus_init = Path(__file__).resolve().parent.parent / "fractalpus" / "bus" / "__init__.py"
    src = bus_init.read_text(encoding="utf-8")
    assert "sha1" not in src.lower()
    assert "hashlib.sha384" in src

    mod_dir = tmp_path / "custom_bus_mod"
    mod_dir.mkdir()
    mod_file = mod_dir / "sample_cmd.py"
    mod_file.write_text("VALUE = 42\n", encoding="utf-8")

    mod_name, mod = _load_custom_module(mod_file, mod_dir)
    assert mod is not None
    assert mod.VALUE == 42
    match = re.search(r"_([0-9a-f]{10})_", mod_name)
    assert match is not None, f"Expected 10-char hex dir_hash in {mod_name!r}"


def test_sign_cartridge_pqc_slh_dsa_and_verify() -> None:
    kp = generate_keypair(alg="slh-dsa-shake-256f")
    cartridge = _sample_cartridge()
    expected_sha384 = hashlib.sha384(cartridge.signing_bytes()).hexdigest()

    def _pqc_signer(payload: bytes) -> dict[str, object]:
        return sign_envelope(payload, kp, alg="slh-dsa-shake-256f").to_dict()

    signed = sign_cartridge(
        cartridge,
        None,
        kp.key_id,
        algorithm="slh-dsa-shake-256f",
        pqc_signer=_pqc_signer,
        pqc_strict=True,
    )
    sig = signed.signature
    assert sig is not None
    assert sig["algorithm"] == "slh-dsa-shake-256f"
    assert sig["key_id"] == kp.key_id
    assert sig["payload_sha384"] == expected_sha384
    assert sig["pqc"] is True

    envelope = json.loads(sig["sig_hex"])
    res = verify_envelope(envelope, kp.public_key, payload=cartridge.signing_bytes())
    assert res.ok is True

    tampered = CartridgeV1(**{**cartridge.__dict__, "version": "9.9.9"})
    tampered_sha384 = hashlib.sha384(tampered.signing_bytes()).hexdigest()
    assert tampered_sha384 != sig["payload_sha384"]
    bad_res = verify_envelope(envelope, kp.public_key, payload=tampered.signing_bytes())
    assert bad_res.ok is False


def test_legacy_ed25519_signer_warns_or_blocks_strict() -> None:
    cartridge = _sample_cartridge()

    def _legacy_signer(payload: bytes) -> bytes:
        return hashlib.sha256(payload).digest()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        signed = sign_cartridge(
            cartridge,
            None,
            "legacy-kid",
            algorithm="ed25519-envelope",
            ed25519_signer=_legacy_signer,
            pqc_strict=False,
        )
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    assert signed.signature is not None
    assert signed.signature["algorithm"] == "ed25519-envelope"

    with pytest.raises(ValueError, match="pqc_strict"):
        sign_cartridge(
            cartridge,
            None,
            "legacy-kid",
            algorithm="ed25519-envelope",
            ed25519_signer=_legacy_signer,
            pqc_strict=True,
        )


def test_export_and_compose_accept_pqc_kwargs() -> None:
    for fn in (export_cartridge, compose_cartridges):
        params = inspect.signature(fn).parameters
        assert "pqc_signer" in params
        assert "pqc_strict" in params
