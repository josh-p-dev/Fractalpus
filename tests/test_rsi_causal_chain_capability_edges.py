"""Edge-case tests for causal_chain_collector and capability_proof (SK-3 / #6443)."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.rsi.capability_proof import (
    compute_certificate_sha256,
    issue_capability_certificate,
    verify_capability_certificate,
)
from fractalpus.rsi.causal_chain_collector import (
    CAUSAL_CHAINS_REL_PATH,
    _load_jsonl_records,
    collect_real_scar_causal_chains,
)

PURE_STDLIB_SOURCE = """
import math

def hyp(a: float, b: float) -> float:
    return math.hypot(a, b)
""".strip()


def _valid_chain_record(
    evidence_id: str,
    root_cause: str,
    *,
    recorded_utc: str | None = "2026-12-01T12:00:00Z",
) -> dict[str, object]:
    rec: dict[str, object] = {
        "evidence_id": evidence_id,
        "normalized_root_cause": root_cause,
        "pre_fix_baseline": {"passed": False, "command": "pytest -q tests/test_repro.py"},
        "disjoint_fix_pr": {
            "pr_number": 101,
            "commit_sha": "abc1234",
            "files": ["fractalpus/rsi/foo.py"],
            "permanent_gate_added": True,
        },
        "ci_green": True,
        "post_fix_replay": {"passed": True, "command": "pytest -q tests/test_repro.py"},
        "independent_regression_check": {"passed": True, "verifier": "ci"},
        "status": "resolved",
        "source": "live_incident",
    }
    if recorded_utc is not None:
        rec["recorded_utc"] = recorded_utc
    return rec


def test_load_jsonl_records_non_utf8_fails_closed(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.jsonl"
    corrupt.write_bytes(b"\xff\xfe\x00\x80invalid utf8")

    records, malformed, err = _load_jsonl_records(corrupt)
    assert records == []
    assert malformed == 0
    assert err == "read_error:UnicodeDecodeError"


def test_collect_excludes_missing_or_malformed_timestamps_in_window(tmp_path: Path) -> None:
    chains_path = tmp_path / CAUSAL_CHAINS_REL_PATH
    chains_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(_valid_chain_record("ev-valid", "valid window record", recorded_utc="2026-12-10T10:00:00Z")),
        json.dumps(_valid_chain_record("ev-missing-ts", "missing timestamp record", recorded_utc=None)),
        json.dumps(_valid_chain_record("ev-bad-ts", "malformed timestamp record", recorded_utc="not-a-timestamp")),
    ]
    chains_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = collect_real_scar_causal_chains(
        tmp_path,
        window_start_utc="2026-12-01T00:00:00Z",
        window_end_utc="2026-12-31T23:59:59Z",
    )
    kept_ids = [s["evidence_id"] for s in result["scars"]]
    assert kept_ids == ["ev-valid"]
    excluded_by_id = {e["evidence_id"]: e["reason"] for e in result["excluded"]}
    assert excluded_by_id["ev-missing-ts"] == "outside_window"
    assert excluded_by_id["ev-bad-ts"] == "outside_window"


def test_collect_rejects_nan_inf_constants_and_counts_malformed(tmp_path: Path) -> None:
    chains_path = tmp_path / CAUSAL_CHAINS_REL_PATH
    chains_path.parent.mkdir(parents=True, exist_ok=True)
    good = json.dumps(_valid_chain_record("ev-good", "good record"))
    bad_nan = '{"evidence_id": "ev-nan", "normalized_root_cause": "nan", "val": NaN}'
    bad_inf = '{"evidence_id": "ev-inf", "normalized_root_cause": "inf", "val": Infinity}'
    bad_json = "{not valid json"
    chains_path.write_text(f"{good}\n{bad_nan}\n{bad_inf}\n{bad_json}\n", encoding="utf-8")

    result = collect_real_scar_causal_chains(tmp_path)
    assert [s["evidence_id"] for s in result["scars"]] == ["ev-good"]
    info = result["sources_inspected"]["causal_chains"]
    assert info["records"] == 1
    assert info["malformed"] == 3
    assert info["error"] is None


def test_verify_capability_certificate_rejects_nan_and_inf_with_cert_01() -> None:
    cert = issue_capability_certificate(PURE_STDLIB_SOURCE, target="pure.py")
    assert cert.verified is True

    for bad_val in (math.nan, math.inf, -math.inf):
        forged = cert.to_dict()
        forged["extra_float"] = bad_val
        ok, _fresh, reasons = verify_capability_certificate(
            PURE_STDLIB_SOURCE, forged, target="pure.py"
        )
        assert ok is False
        assert any("[PC2-CERT-01]" in r for r in reasons), f"expected [PC2-CERT-01] for {bad_val}, got {reasons}"


def test_verify_capability_certificate_rejects_mismatched_metadata_with_cert_05() -> None:
    cert = issue_capability_certificate(PURE_STDLIB_SOURCE, target="pure.py", declared_capabilities=("pure_math",))
    assert cert.verified is True

    # Mismatched declared_capabilities
    bad_caps = cert.to_dict()
    bad_caps["declared_capabilities"] = ["other_cap"]
    bad_caps["certificate_sha256"] = compute_certificate_sha256(bad_caps)
    ok, _fresh, reasons = verify_capability_certificate(
        PURE_STDLIB_SOURCE, bad_caps, target="pure.py", declared_capabilities=("pure_math",)
    )
    assert ok is False
    assert any("[PC2-CERT-05]" in r and "declared_capabilities" in r for r in reasons)

    # Non-string declared_capabilities
    bad_caps_type = cert.to_dict()
    bad_caps_type["declared_capabilities"] = [123]
    ok, _fresh, reasons = verify_capability_certificate(
        PURE_STDLIB_SOURCE, bad_caps_type, target="pure.py", declared_capabilities=("pure_math",)
    )
    assert ok is False
    assert any("[PC2-CERT-05]" in r and "declared_capabilities" in r for r in reasons)

    # Mismatched block_mode
    bad_mode = cert.to_dict()
    bad_mode["block_mode"] = "evolve_block"
    bad_mode["certificate_sha256"] = compute_certificate_sha256(bad_mode)
    ok, _fresh, reasons = verify_capability_certificate(
        PURE_STDLIB_SOURCE, bad_mode, target="pure.py", declared_capabilities=("pure_math",)
    )
    assert ok is False
    assert any("[PC2-CERT-05]" in r and "block_mode" in r for r in reasons)

    # Mismatched block_count
    bad_count = cert.to_dict()
    bad_count["block_count"] = cert.block_count + 1
    bad_count["certificate_sha256"] = compute_certificate_sha256(bad_count)
    ok, _fresh, reasons = verify_capability_certificate(
        PURE_STDLIB_SOURCE, bad_count, target="pure.py", declared_capabilities=("pure_math",)
    )
    assert ok is False
    assert any("[PC2-CERT-05]" in r and "block_count" in r for r in reasons)


def test_verify_capability_certificate_accepts_valid_and_rejects_tampered() -> None:
    cert = issue_capability_certificate(PURE_STDLIB_SOURCE, target="pure.py")
    ok, fresh, reasons = verify_capability_certificate(PURE_STDLIB_SOURCE, cert, target="pure.py")
    assert ok is True
    assert fresh.verified is True
    assert reasons == []

    # Tampered sha256
    tampered = cert.to_dict()
    tampered["certificate_sha256"] = "0" * 64
    ok, _fresh, reasons = verify_capability_certificate(PURE_STDLIB_SOURCE, tampered, target="pure.py")
    assert ok is False
    assert any("[PC2-CERT-01]" in r for r in reasons)

    # Unverified flag
    unverified = cert.to_dict()
    unverified["verified"] = False
    unverified["certificate_sha256"] = compute_certificate_sha256(unverified)
    ok, _fresh, reasons = verify_capability_certificate(PURE_STDLIB_SOURCE, unverified, target="pure.py")
    assert ok is False
    assert any("[PC2-CERT-03]" in r for r in reasons)
