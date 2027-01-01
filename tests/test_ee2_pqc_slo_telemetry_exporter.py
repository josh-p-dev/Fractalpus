"""Tests for EE-2 #8732: CNSA 2.0 PQC-Signed SLH-DSA + SHA-384 SLO Telemetry Exporter."""

from __future__ import annotations

import base64
import copy
import json

import pytest

from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_SIGNATURE_INVALID,
    generate_keypair,
)
from fractalpus.vitals import (
    SLO_BUNDLE_SCHEMA_VERSION,
    SignedSloTelemetryBundle,
    collect_slo_metrics,
    compute_latency_histogram,
    export_signed_slo_bundle,
    redact_bucket_a,
    verify_slo_bundle,
)


def _win_path() -> str:
    return "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "repo" + "\\" + "file.py"


def _win_slash_path() -> str:
    return "D:" + "/" + "work" + "/" + "project" + "/" + "notes.md"


def _mac_path() -> str:
    return "/" + "Users" + "/" + "alice" + "/" + "src" + "/" + "app.py"


def _linux_path() -> str:
    return "/" + "home" + "/" + "bob" + "/" + ".config" + "/" + "settings.json"


def test_compute_latency_histogram_empty() -> None:
    hist = compute_latency_histogram([])
    assert hist.count == 0
    assert hist.min_ms == 0.0
    assert hist.max_ms == 0.0
    assert hist.mean_ms == 0.0
    assert hist.p50_ms == 0.0
    assert hist.p95_ms == 0.0
    assert hist.p99_ms == 0.0
    assert hist.to_dict() == {
        "count": 0,
        "min_ms": 0.0,
        "max_ms": 0.0,
        "mean_ms": 0.0,
        "p50_ms": 0.0,
        "p95_ms": 0.0,
        "p99_ms": 0.0,
    }


def test_compute_latency_histogram_single_element() -> None:
    hist = compute_latency_histogram([42.5])
    assert hist.count == 1
    assert hist.min_ms == 42.5
    assert hist.max_ms == 42.5
    assert hist.mean_ms == 42.5
    assert hist.p50_ms == 42.5
    assert hist.p95_ms == 42.5
    assert hist.p99_ms == 42.5


def test_compute_latency_histogram_unsorted_multi_element() -> None:
    # Unsorted 1..100
    samples = list(reversed(range(1, 101)))
    hist = compute_latency_histogram(samples)
    assert hist.count == 100
    assert hist.min_ms == 1.0
    assert hist.max_ms == 100.0
    assert hist.mean_ms == pytest.approx(50.5)
    assert hist.p50_ms == pytest.approx(50.5)
    assert hist.p95_ms == pytest.approx(95.05)
    assert hist.p99_ms == pytest.approx(99.01)


def test_collect_slo_metrics_all_categories() -> None:
    metrics = collect_slo_metrics(
        hook_latencies_ms=[10.0, 2.0, 6.0],
        sqlite_wal_latencies_ms=[1.5, 4.5, 3.0, 2.0],
        autopilot_latencies_ms=[100.0],
    )
    assert {"hook", "sqlite_wal", "autopilot"}.issubset(metrics)
    assert metrics["hook"]["count"] == 3
    assert metrics["hook"]["p50_ms"] == pytest.approx(6.0)
    assert metrics["sqlite_wal"]["count"] == 4
    assert metrics["sqlite_wal"]["min_ms"] == pytest.approx(1.5)
    assert metrics["sqlite_wal"]["max_ms"] == pytest.approx(4.5)
    assert metrics["autopilot"]["count"] == 1
    assert metrics["autopilot"]["p99_ms"] == pytest.approx(100.0)


def test_redact_bucket_a_paths_and_secrets() -> None:
    win_p = _win_path()
    win_sp = _win_slash_path()
    mac_p = _mac_path()
    lin_p = _linux_path()
    payload = {
        "paths": [win_p, win_sp, mac_p, lin_p],
        "nested": {
            "bearer": "Bearer abc123.def456.ghi789",
            "sk": "sk-" + "test1234567890",
            "api_key": "api_key=" + "supersecretvalue",
            "token": "token=" + "tokval123",
            "password": "password=" + "pwval456",
            "secret": "secret=" + "secval789",
        },
        "clean_num": 7,
    }
    redacted = redact_bucket_a(payload)
    assert redacted["paths"] == [
        "[REDACTED_PATH]",
        "[REDACTED_PATH]",
        "[REDACTED_PATH]",
        "[REDACTED_PATH]",
    ]
    assert redacted["nested"]["bearer"] == "Bearer [REDACTED_SECRET]"
    assert redacted["nested"]["sk"] == "[REDACTED_SECRET]"
    assert redacted["nested"]["api_key"] == "api_key=[REDACTED_SECRET]"
    assert redacted["nested"]["token"] == "token=[REDACTED_SECRET]"
    assert redacted["nested"]["password"] == "password=[REDACTED_SECRET]"
    assert redacted["nested"]["secret"] == "secret=[REDACTED_SECRET]"
    assert redacted["clean_num"] == 7


def test_export_and_verify_round_trip_slh_dsa_sha384() -> None:
    keypair = generate_keypair(DEFAULT_PQC_ALG)
    win_p = _win_path()
    bundle = export_signed_slo_bundle(
        hook_latencies_ms=[12.0, 4.0, 8.0, 20.0],
        sqlite_wal_latencies_ms=[1.0, 2.0, 3.0],
        autopilot_latencies_ms=[50.0, 75.0, 100.0],
        keypair=keypair,
        metadata={"source": win_p, "auth": "Bearer tok_xyz"},
        created_utc="2027-01-01T00:00:00Z",
        deterministic=True,
    )
    assert bundle.schema_version == SLO_BUNDLE_SCHEMA_VERSION
    assert bundle.digest_alg == "SHA-384"
    assert bytes.fromhex(bundle.payload_sha384)
    assert bundle.payload["metadata"]["source"] == "[REDACTED_PATH]"
    assert bundle.payload["metadata"]["auth"] == "Bearer [REDACTED_SECRET]"

    res = verify_slo_bundle(bundle, keypair.public_key)
    assert res.ok is True
    assert res.alg == DEFAULT_PQC_ALG
    assert res.error_code is None

    # JSON round-trip
    raw_json = bundle.to_json()
    loaded = SignedSloTelemetryBundle.from_json(raw_json)
    res_json = verify_slo_bundle(loaded, keypair.public_key)
    assert res_json.ok is True


def test_tamper_metric_fails_closed() -> None:
    keypair = generate_keypair(DEFAULT_PQC_ALG)
    bundle = export_signed_slo_bundle(
        hook_latencies_ms=[5.0, 10.0, 15.0],
        keypair=keypair,
        deterministic=True,
    )
    tampered = copy.deepcopy(bundle.to_dict())
    tampered["payload"]["metrics"]["hook"]["p50_ms"] = 10.1
    res = verify_slo_bundle(tampered, keypair.public_key)
    assert res.ok is False
    assert res.error_code == ERR_SIGNATURE_INVALID


def test_tamper_digest_fails_closed() -> None:
    keypair = generate_keypair(DEFAULT_PQC_ALG)
    bundle = export_signed_slo_bundle(
        hook_latencies_ms=[5.0, 10.0],
        keypair=keypair,
        deterministic=True,
    )
    tampered = copy.deepcopy(bundle.to_dict())
    first_char = "0" if tampered["payload_sha384"][0] != "0" else "1"
    tampered["payload_sha384"] = first_char + tampered["payload_sha384"][1:]
    res = verify_slo_bundle(tampered, keypair.public_key)
    assert res.ok is False
    assert res.error_code == ERR_SIGNATURE_INVALID


def test_tamper_signature_fails_closed() -> None:
    keypair = generate_keypair(DEFAULT_PQC_ALG)
    bundle = export_signed_slo_bundle(
        hook_latencies_ms=[5.0, 10.0],
        keypair=keypair,
        deterministic=True,
    )
    tampered = copy.deepcopy(bundle.to_dict())
    sig_bytes = bytearray(base64.b64decode(tampered["signature_envelope"]["signature_b64"]))
    sig_bytes[0] ^= 0x01
    tampered["signature_envelope"]["signature_b64"] = base64.b64encode(sig_bytes).decode("ascii")
    res = verify_slo_bundle(tampered, keypair.public_key)
    assert res.ok is False
    assert res.error_code == ERR_SIGNATURE_INVALID


def test_wrong_public_key_fails_closed() -> None:
    kp1 = generate_keypair(DEFAULT_PQC_ALG)
    kp2 = generate_keypair(DEFAULT_PQC_ALG)
    bundle = export_signed_slo_bundle(
        sqlite_wal_latencies_ms=[2.0, 4.0],
        keypair=kp1,
        deterministic=True,
    )
    res = verify_slo_bundle(bundle, kp2.public_key)
    assert res.ok is False
    assert res.error_code == ERR_SIGNATURE_INVALID


def test_malformed_bundle_fails_closed() -> None:
    kp = generate_keypair(DEFAULT_PQC_ALG)
    for bad in ("{not-json", json.dumps({"schema_version": "1.0"}), {"payload": "nope"}, 12345):
        res = verify_slo_bundle(bad, kp.public_key)
        assert res.ok is False
        assert res.error_code == ERR_SIGNATURE_INVALID
