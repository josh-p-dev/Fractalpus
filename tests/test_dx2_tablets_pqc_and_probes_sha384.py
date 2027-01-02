"""Tests for DX-2 (#8685): organ_probes SHA-384 (tablets_federated signing exorcised in #9735)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fractalpus.organ_probes import _load_custom_module, discover_organ_probes
from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    generate_keypair,
)
from fractalpus.tablets_federated.schema import DomainPackTablet


def test_pqc_crypto_and_schema_survivor_smoke() -> None:
    kp = generate_keypair(DEFAULT_PQC_ALG)
    assert kp.public_key

    tablet = DomainPackTablet.create(
        domain_pack="general",
        title="DX-2 Survivor Schema Tablet",
        publisher_id="pub-dx2",
        invariants=("Always fail closed on invalid PQC quorum.",),
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2028-01-01T00:00:00Z",
    )
    assert tablet.domain_pack == "general"


def test_organ_probes_uses_sha384_and_zero_sha1(tmp_path: Path) -> None:
    probe_init = Path(__file__).resolve().parent.parent / "fractalpus" / "organ_probes" / "__init__.py"
    source = probe_init.read_text(encoding="utf-8")
    assert "sha1" not in source.lower()
    assert "hashlib.sha384(" in source

    custom_probe = tmp_path / "dx2_sample_probe.py"
    custom_probe.write_text(
        "ORGAN_PROBE_SPEC = {\n"
        '    "id": "dx2_sample",\n'
        '    "name": "DX-2 Sample Probe",\n'
        '    "audit_fn": lambda ctx: {"status": "ok"},\n'
        "}\n",
        encoding="utf-8",
    )
    mod = _load_custom_module(custom_probe, tmp_path)
    expected_digest = hashlib.sha384(f"{tmp_path}:{custom_probe}".encode()).hexdigest()[:12]
    assert expected_digest in mod.__name__

    records = discover_organ_probes(package_dir=tmp_path)
    assert len(records) == 1
    assert records[0]["id"] == "dx2_sample"
