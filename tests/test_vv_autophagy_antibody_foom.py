"""Behavioral tests for VV-3 (#7071): Autophagy, Prompt Retirement & Antibody/Wisdom S0 FOOM.

Covers:
- S0 digest/dedup/cluster bridge dispatch and explicit fallback receipts
- Redundant file-read avoidance in dead compatibility shim detection
- Active safety-invariant preservation (fail-closed rails, provenance, Bucket-A leaks)
- Non-negative real latency receipts (no fake speed claims, no invented caps)
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.autophagy import entropy_reaper_bot as reaper
from fractalpus.autophagy import prompt_retirement_auditor as prompt_auditor
from fractalpus.graveyard_cells import astra_antibody_compiler as antibody
from fractalpus.graveyard_cells import wisdom_pipeline as wisdom


def _assert_s0_receipt_shape(receipt: dict[str, object]) -> None:
    assert "backend" in receipt
    assert "used_native" in receipt
    assert isinstance(receipt["used_native"], bool)
    assert "fallback_reason" in receipt
    assert "elapsed_ms" in receipt
    assert isinstance(receipt["elapsed_ms"], (int, float))
    assert float(receipt["elapsed_ms"]) >= 0.0


def test_entropy_reaper_s0_digest_and_dedup_receipts(tmp_path: Path) -> None:
    digest = reaper._sha256_canonical({"k": "v"})
    assert len(digest) == 64
    receipts = reaper.get_last_s0_receipts()
    assert "native_digest" in receipts
    _assert_s0_receipt_shape(receipts["native_digest"])

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    gy = ops_dir / "graveyard.jsonl"
    expired_entry = {
        "scar_id": "scar-exp-1",
        "status": "active",
        "expires_utc": "2020-01-01T00:00:00Z",
        "file": "missing_module.py",
        "symbol": "foo",
        "error_signature": "ValueError: boom",
        "mast_category": "runtime",
    }
    duplicate_entry = dict(expired_entry)
    gy.write_text(
        json.dumps(expired_entry) + "\n" + json.dumps(duplicate_entry) + "\n",
        encoding="utf-8",
    )

    findings = reaper.detect_obsolete_scars(tmp_path, ops_dir=ops_dir)
    # Duplicate scar should be deduplicated by S0 dedup bridge.
    assert len(findings) == 1
    assert findings[0].safe_auto_pr is False
    receipts = reaper.get_last_s0_receipts()
    assert "scar_dedup" in receipts
    _assert_s0_receipt_shape(receipts["scar_dedup"])


def test_entropy_reaper_reads_each_py_file_once_for_shims(tmp_path: Path) -> None:
    (tmp_path / "alpha.py").write_text("import os\nVALUE = 1\n", encoding="utf-8")
    (tmp_path / "old_compat_shim.py").write_text(
        '"""Compatibility shim."""\nX = 2\n',
        encoding="utf-8",
    )
    read_counts: dict[str, int] = {}
    orig_read_text = Path.read_text

    def _counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.suffix == ".py" and self.resolve().is_relative_to(tmp_path.resolve()):
            key = self.name
            read_counts[key] = read_counts.get(key, 0) + 1
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(Path, "read_text", _counting_read_text):
        findings = reaper.detect_dead_compatibility_shims(tmp_path)

    assert any(f.path == "old_compat_shim.py" for f in findings)
    assert all(f.safe_auto_pr is False for f in findings)
    assert read_counts.get("alpha.py", 0) == 1
    assert read_counts.get("old_compat_shim.py", 0) == 1


def test_prompt_auditor_s0_digest_and_pillar4_invariants() -> None:
    digest_a = prompt_auditor.sha256_canonical({"a": 1, "b": 2})
    digest_b = prompt_auditor.sha256_canonical({"b": 2, "a": 1})
    assert digest_a == digest_b
    assert len(digest_a) == 64

    receipts = prompt_auditor.get_last_s0_receipts()
    assert "sha256_canonical" in receipts
    _assert_s0_receipt_shape(receipts["sha256_canonical"])

    # Zero invocations never justify deletion.
    cls_zero = prompt_auditor.classify_pillar4_retirement(
        organ_id="example_organ",
        invoked=0,
        effective=0,
        live_waves=0,
    )
    assert cls_zero.eligible_for_deletion is False

    # Synthetic provenance never justifies deletion.
    cls_synth = prompt_auditor.classify_pillar4_retirement(
        organ_id="example_organ",
        invoked=10,
        effective=0,
        live_waves=5,
        provenance="synthetic",
    )
    assert cls_synth.eligible_for_deletion is False


def test_astra_antibody_s0_digest_and_safety_checks() -> None:
    rid1 = antibody._deterministic_rule_id("astra-p1", "seed-vv3")
    rid2 = antibody._deterministic_rule_id("astra-p1", "seed-vv3")
    assert rid1 == rid2
    assert rid1.startswith("astra-p1-")

    receipts = antibody.get_last_s0_receipts()
    assert "deterministic_rule_id" in receipts
    _assert_s0_receipt_shape(receipts["deterministic_rule_id"])

    # v2 scar missing receipt_verified / trust_tier must fail closed.
    assert antibody._has_valid_v2_receipt_provenance({"schema_version": "2.0"}) is False

    # Synthetic secret prefix must be caught by Bucket-A leak guard.
    fake_secret = "ghp_" + "A" * 24
    assert antibody._has_bucket_a_leak(fake_secret) is True


def test_wisdom_pipeline_s0_digest_cluster_and_effectiveness() -> None:
    item_id = wisdom._make_item_id({"summary": "test boom", "timestamp": "2026-12-31T00:00:00Z"})
    assert item_id.startswith("wisdom-")

    receipts = wisdom.get_last_s0_receipts()
    assert "digest_text" in receipts
    _assert_s0_receipt_shape(receipts["digest_text"])

    cluster_res = wisdom.cluster_wisdom_items(
        [
            {"id": "1", "text": "just markdown prose"},
            {"id": "2", "text": "ValueError: bad input at line 42"},
            {"id": "3", "text": "ValueError: bad input at line 99"},
        ],
        force_python=True,
    )
    assert cluster_res["ok"] is True
    assert cluster_res["used_native"] is False
    assert cluster_res["fallback_reason"] == "force_python"
    _assert_s0_receipt_shape(cluster_res)
    assert cluster_res["cluster_count"] == 1
    assert cluster_res["noise_filtered"] == 1

    # Effectiveness fails closed without independent verification and prevented_receipt.
    rec_unverified = wisdom.WisdomScarReceipt(
        item_id="w-1",
        retrieved=True,
        delivered=True,
        used=True,
        prevented=True,
        independent_outcome_verified=False,
        prevented_receipt="",
    )
    assert wisdom.evaluate_effectiveness(rec_unverified)["effective"] is False

    rec_verified = wisdom.WisdomScarReceipt(
        item_id="w-2",
        retrieved=True,
        delivered=True,
        used=True,
        prevented=True,
        independent_outcome_verified=True,
        prevented_receipt="pytest-pass-123",
    )
    assert wisdom.evaluate_effectiveness(rec_verified)["effective"] is True


def test_all_modules_handle_native_unavailable_gracefully() -> None:
    with patch(
        "fractalpus.merkle_provenance.native_digest_bridge.digest_text",
        side_effect=OSError("native binary unavailable"),
    ):
        assert len(reaper._sha256_canonical({"x": 1})) == 64
        assert len(prompt_auditor.sha256_canonical({"x": 1})) == 64
        assert antibody._deterministic_rule_id("p", "s").startswith("p-")
        assert wisdom._make_item_id({"summary": "fallback"}).startswith("wisdom-")

    with pytest.raises(ValueError):
        wisdom.WisdomScarReceipt(item_id="w-bad").record_stage("nonexistent_stage")
