"""Behavioral tests for RSI lineage provenance & ephemeral promoter rollback hardening."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fractalpus.rsi.ephemeral_promoter import (
    EphemeralHelperReceipt,
    apply_helper_promotion_with_rollback,
    create_promotion_snapshot,
    rollback_promotion_snapshot,
    verify_receipt_integrity,
)
from fractalpus.rsi.lineage import (
    read_lineage,
    record_lineage_entry,
    verify_lineage_chain,
    verify_lineage_record,
)

# Synthetic Bucket-A host path fixtures built via concatenation (zero literals).
_WIN_LEAK = "C:" + "\\Us" + "ers\\" + "alice\\secret.py"
_POSIX_LEAK = "/ho" + "me/alice/secret.py"
_HASH_A = hashlib.sha256(b"alpha").hexdigest()
_HASH_B = hashlib.sha256(b"beta").hexdigest()


def test_valid_lineage_chain_passes(tmp_path: Path) -> None:
    rec1 = record_lineage_entry(
        tmp_path,
        {
            "mutation_id": "mut-1",
            "surface": "routing",
            "target_paths": ["fractalpus/rsi/lineage.py"],
            "diff_sha256": _HASH_A,
            "status": "promoted",
        },
    )
    rec2 = record_lineage_entry(
        tmp_path,
        {
            "mutation_id": "mut-2",
            "parent_mutation_id": "mut-1",
            "surface": "routing",
            "target_paths": ["fractalpus/rsi/ephemeral_promoter.py"],
            "diff_sha256": _HASH_B,
            "status": "promoted",
        },
    )
    assert verify_lineage_record(rec1) == (True, ())
    assert verify_lineage_record(rec2) == (True, ())

    loaded = read_lineage(tmp_path)
    ok, reasons = verify_lineage_chain(loaded)
    assert ok is True
    assert reasons == ()


def test_lineage_rejects_tampered_hash_and_invalid_sha(tmp_path: Path) -> None:
    rec = record_lineage_entry(
        tmp_path,
        {
            "mutation_id": "mut-tamper",
            "surface": "prompts",
            "diff_sha256": _HASH_A,
        },
    )
    tampered = dict(rec)
    tampered["diff_sha256"] = _HASH_B
    ok, reasons = verify_lineage_record(tampered)
    assert ok is False
    assert "provenance_digest_mismatch" in reasons

    with pytest.raises(ValueError, match="invalid_diff_sha256"):
        record_lineage_entry(
            tmp_path,
            {
                "mutation_id": "mut-bad-sha",
                "diff_sha256": "not-a-sha256",
            },
        )


def test_lineage_rejects_cycles_dangling_parent_and_missing_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing_mutation_id"):
        record_lineage_entry(tmp_path, {"surface": "routing"})

    with pytest.raises(ValueError, match="self_cycle_parent_mutation_id"):
        record_lineage_entry(
            tmp_path,
            {"mutation_id": "mut-self", "parent_mutation_id": "mut-self"},
        )

    # Dangling parent fails closed
    dangling_ok, dangling_reasons = verify_lineage_chain(
        [
            {
                "mutation_id": "mut-orphan",
                "parent_mutation_id": "mut-missing",
                "ts_utc": "2026-12-31T00:00:00Z",
            }
        ]
    )
    assert dangling_ok is False
    assert "dangling_parent:mut-orphan->mut-missing" in dangling_reasons

    # Multi-node cycle fails closed
    cycle_ok, cycle_reasons = verify_lineage_chain(
        [
            {
                "mutation_id": "mut-a",
                "parent_mutation_id": "mut-b",
                "ts_utc": "2026-12-31T00:00:00Z",
            },
            {
                "mutation_id": "mut-b",
                "parent_mutation_id": "mut-a",
                "ts_utc": "2026-12-31T00:00:00Z",
            },
        ]
    )
    assert cycle_ok is False
    assert any(r.startswith("lineage_cycle:") for r in cycle_reasons)


def test_lineage_rejects_host_path_leaks(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="host_path_leak"):
        record_lineage_entry(
            tmp_path,
            {"mutation_id": "mut-win", "target_paths": [_WIN_LEAK]},
        )

    with pytest.raises(ValueError, match="host_path_leak"):
        record_lineage_entry(
            tmp_path,
            {"mutation_id": "mut-posix", "rollback_handle": _POSIX_LEAK},
        )


def _make_receipt(content: str, *, helper_path: str = "scripts/sample_helper.py") -> EphemeralHelperReceipt:
    return EphemeralHelperReceipt(
        helper_path=helper_path,
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        task_id="task-1",
        repo_id="org/repo",
        exit_code=0,
        stdout_digest="abc123",
        ts_utc="2026-12-31T00:00:00Z",
    )


def test_promoter_receipt_integrity_and_leak_checks() -> None:
    good = _make_receipt("def ok() -> int:\n    return 1\n")
    assert verify_receipt_integrity(good) == (True, ())

    bad_hash = EphemeralHelperReceipt(
        helper_path="scripts/bad.py",
        content_sha256="short-hash",
        task_id="task-1",
        repo_id="org/repo",
        exit_code=0,
        stdout_digest="abc123",
        ts_utc="2026-12-31T00:00:00Z",
    )
    ok, reasons = verify_receipt_integrity(bad_hash)
    assert ok is False
    assert "invalid_content_sha256" in reasons

    leak_receipt = _make_receipt("x = 1\n", helper_path=_WIN_LEAK)
    ok, reasons = verify_receipt_integrity(leak_receipt)
    assert ok is False
    assert "unsafe_helper_path" in reasons


def test_promoter_rollback_restores_prior_file_and_cleans_new_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops = tmp_path / "ops"
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(parents=True)
    ops.mkdir(parents=True)

    existing_file = scripts_dir / "existing.py"
    original_content = "VALUE = 1\n"
    existing_file.write_text(original_content, encoding="utf-8")

    new_content = "VALUE = 2\n"
    receipt = _make_receipt(new_content, helper_path="scripts/existing.py")

    def _fail_hook(_dest: Path) -> None:
        raise RuntimeError("simulated post-write verification failure")

    with pytest.raises(RuntimeError, match="simulated post-write verification failure"):
        apply_helper_promotion_with_rollback(
            repo,
            ops,
            target_relpath="scripts/existing.py",
            helper_content=new_content,
            receipt=receipt,
            post_write_hook=_fail_hook,
        )
    assert existing_file.read_text(encoding="utf-8") == original_content

    # Newly created file should be deleted on failure.
    brand_new = scripts_dir / "brand_new.py"
    new_receipt = _make_receipt(new_content, helper_path="scripts/brand_new.py")
    with pytest.raises(RuntimeError, match="simulated post-write verification failure"):
        apply_helper_promotion_with_rollback(
            repo,
            ops,
            target_relpath="scripts/brand_new.py",
            helper_content=new_content,
            receipt=new_receipt,
            post_write_hook=_fail_hook,
        )
    assert not brand_new.exists()


def test_promoter_invalid_snapshot_fails_closed_without_corruption(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scripts_dir = repo / "scripts"
    scripts_dir.mkdir(parents=True)
    target = scripts_dir / "keep.py"
    target.write_text("KEEP = True\n", encoding="utf-8")

    snap = create_promotion_snapshot(repo, "scripts/keep.py")
    tampered = dict(snap)
    tampered["content_utf8"] = "CORRUPTED = True\n"
    with pytest.raises(ValueError, match="snapshot_digest_mismatch"):
        rollback_promotion_snapshot(repo, tampered)

    assert target.read_text(encoding="utf-8") == "KEEP = True\n"

    with pytest.raises(ValueError, match="invalid_snapshot"):
        rollback_promotion_snapshot(repo, None)  # type: ignore[arg-type]

    assert target.read_text(encoding="utf-8") == "KEEP = True\n"
