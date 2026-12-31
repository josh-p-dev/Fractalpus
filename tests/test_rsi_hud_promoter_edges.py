"""Behavioral edge tests for organism_hud and ephemeral_promoter (SM-3 #6463)."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.ephemeral_promoter import (
    EphemeralHelperReceipt,
    apply_helper_promotion_with_rollback,
    default_receipts_path,
    detect_promotable_helpers,
    load_helper_receipts,
    propose_helper_promotion,
    record_helper_receipt,
)
from fractalpus.rsi.organism_hud import (
    OrganismHudSnapshot,
    _coerce_finite_float,
    _coerce_int,
    collect_organism_hud,
    render_organism_hud,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_receipt(
    *,
    content_sha256: str,
    task_id: str,
    helper_path: str = "tmp/helper_tool.py",
    repo_id: str = "repo-a",
    exit_code: int = 0,
    stdout_digest: str = "ok-digest",
    ts_utc: str = "2026-12-31T00:00:00+00:00",
    command_summary: str = "python helper_tool.py",
) -> EphemeralHelperReceipt:
    return EphemeralHelperReceipt(
        helper_path=helper_path,
        content_sha256=content_sha256,
        task_id=task_id,
        repo_id=repo_id,
        exit_code=exit_code,
        stdout_digest=stdout_digest,
        ts_utc=ts_utc,
        command_summary=command_summary,
    )


def test_hud_rejects_non_finite_json_constants(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "organ_activation_audit.json").write_text(
        '{"active_count": NaN, "total_count": Infinity}',
        encoding="utf-8",
    )
    (ops / "orphan_sweep_audit.json").write_text(
        '{"orphan_count": -Infinity, "scanned_count": 5}',
        encoding="utf-8",
    )

    snap = collect_organism_hud(tmp_path, now_utc=datetime(2026, 12, 31, tzinfo=timezone.utc))
    assert snap.organ_activation_audit["status"] == "unavailable"
    assert snap.orphan_sweep_audit["status"] == "unavailable"
    assert math.isfinite(snap.elapsed_ms)


def test_hud_rejects_inconsistent_organ_activation_counts(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    (ops / "organ_activation_audit.json").write_text(
        json.dumps({"active_count": 9, "total_count": 4}),
        encoding="utf-8",
    )

    snap = collect_organism_hud(tmp_path, now_utc=datetime(2026, 12, 31, tzinfo=timezone.utc))
    assert snap.organ_activation_audit["status"] == "unavailable"
    assert snap.organ_activation_audit["ratio"] == 0.0
    assert "inconsistent" in snap.organ_activation_audit["summary"]


def test_hud_render_guards_non_finite_elapsed_ms() -> None:
    section = {"status": "unavailable", "summary": "unavailable"}
    snap = OrganismHudSnapshot(
        schema_version="1.0",
        generated_utc="2026-12-31T00:00:00+00:00",
        repo_root="/repo",
        elapsed_ms=float("nan"),
        organ_activation_audit=section,
        orphan_sweep_audit=section,
        degraded_organs=section,
        compounding_scorecard=section,
        depot_parity=section,
        multiseat=section,
        release_version={"status": "ok", "version": "n/a", "source_path": "n/a"},
    )
    rendered = render_organism_hud(snap)
    assert "nanms" not in rendered.lower()
    assert "0.0ms" in rendered


def test_hud_coercion_rejects_booleans_and_non_finite() -> None:
    assert _coerce_int(True) is None
    assert _coerce_int(float("nan")) is None
    assert _coerce_int(float("inf")) is None
    assert _coerce_finite_float(True, 1.5) == 1.5
    assert _coerce_finite_float(float("nan"), 2.0) == 2.0
    assert _coerce_finite_float("Infinity", 3.0) == 3.0
    assert _coerce_finite_float("-Infinity", 4.0) == 4.0


def test_load_helper_receipts_strict_fails_on_malformed_row(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    receipts_file = default_receipts_path(ops)
    receipts_file.parent.mkdir(parents=True, exist_ok=True)
    good_sha = _sha256("print('ok')\n")
    good = _make_receipt(content_sha256=good_sha, task_id="t1").to_dict()
    bad = {"helper_path": "tmp/bad.py", "exit_code": "not-an-int"}
    receipts_file.write_text(json.dumps(good) + "\n" + json.dumps(bad) + "\n", encoding="utf-8")

    assert len(load_helper_receipts(ops)) == 1
    with pytest.raises(ValueError, match="malformed helper receipt"):
        load_helper_receipts(ops, strict=True)


def test_detect_promotable_helpers_skips_unverified_integrity_receipts(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    bad_sha = "not-a-valid-sha256"
    assert record_helper_receipt(ops, _make_receipt(content_sha256=bad_sha, task_id="t1"))
    assert record_helper_receipt(ops, _make_receipt(content_sha256=bad_sha, task_id="t2"))

    unsafe_sha = _sha256("print('unsafe')\n")
    assert record_helper_receipt(
        ops,
        _make_receipt(content_sha256=unsafe_sha, task_id="t1", helper_path="../escape.py"),
    )
    assert record_helper_receipt(
        ops,
        _make_receipt(content_sha256=unsafe_sha, task_id="t2", helper_path="../escape.py"),
    )

    assert detect_promotable_helpers(ops, min_disjoint_tasks=2) == []


def test_propose_helper_promotion_rejects_content_sha_mismatch(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    real_content = "def helper() -> int:\n    return 42\n"
    real_sha = _sha256(real_content)
    assert record_helper_receipt(ops, _make_receipt(content_sha256=real_sha, task_id="t1"))
    assert record_helper_receipt(ops, _make_receipt(content_sha256=real_sha, task_id="t2"))

    rejected = propose_helper_promotion(
        ops,
        real_sha,
        helper_content="def helper() -> int:\n    return 999\n",
        target_relpath="scripts/sample_helper.py",
        repo_root=tmp_path,
    )
    assert rejected["eligible"] is False
    assert rejected["proposed"] is False
    assert "content_sha256_mismatch" in rejected["reasons"]

    accepted = propose_helper_promotion(
        ops,
        real_sha,
        helper_content=real_content,
        target_relpath="scripts/sample_helper.py",
        repo_root=tmp_path,
    )
    assert accepted["eligible"] is True
    assert accepted["proposed"] is True
    assert accepted["target_path"] == "scripts/sample_helper.py"


def test_apply_helper_promotion_rolls_back_on_hook_failure(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    target = tmp_path / "scripts" / "existing_helper.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    original = "# original\n"
    target.write_text(original, encoding="utf-8")

    new_content = "# promoted\n"
    receipt = _make_receipt(content_sha256=_sha256(new_content), task_id="t1")

    def _boom(_dest: Path) -> None:
        raise RuntimeError("post-write verification failed")

    with pytest.raises(RuntimeError, match="post-write verification failed"):
        apply_helper_promotion_with_rollback(
            tmp_path,
            ops,
            target_relpath="scripts/existing_helper.py",
            helper_content=new_content,
            receipt=receipt,
            post_write_hook=_boom,
        )

    assert target.read_text(encoding="utf-8") == original
