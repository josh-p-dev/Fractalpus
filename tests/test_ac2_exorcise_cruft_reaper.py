"""Behavioral tests for AC-2 #7947 Exorcise dead-rule & stale-cruft reaper."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from fractalpus.autophagy.exorcise_cruft_reaper import reap_cruft
from fractalpus.commands.exorcise_cmd import _dispatch_exorcise, cmd_exorcise


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_dry_run_and_apply_detect_and_purge_expired_and_superseded(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    rules_file = tmp_path / "rules.md"
    rules_file.write_text(
        "# Rules\n"
        "- Active note expiry=2027-06-01\n"
        "- Old note expiry=2026-01-15\n"
        "- Old utc note expires_utc=2026-12-31T00:00:00Z\n"
        "- Future utc note expires_utc=2027-01-02T00:00:00Z\n",
        encoding="utf-8",
    )

    superseded_file = tmp_path / "old_meta.json"
    superseded_file.write_text(
        json.dumps({"id": "old-1", "superseded_by": "new-2"}),
        encoding="utf-8",
    )

    scratch_file = tmp_path / ".ops" / "scratch" / "temp_dump.txt"
    scratch_file.parent.mkdir(parents=True)
    scratch_file.write_text("stale scratch output\n", encoding="utf-8")

    # Dry run: detects all three without mutating disk.
    dry_receipt = reap_cruft(tmp_path, apply=False, now_utc=now)
    assert dry_receipt.ok is True
    assert dry_receipt.mode == "dry_run"
    assert dry_receipt.archive_dir is None
    assert len(dry_receipt.candidates) == 3
    assert superseded_file.exists()
    assert scratch_file.exists()
    assert "Old note expiry=2026-01-15" in rules_file.read_text(encoding="utf-8")

    # Apply: archives originals + SHA-256 manifest, purges superseded/scratch, prunes expired lines.
    orig_rules_bytes = rules_file.read_bytes()
    orig_superseded_bytes = superseded_file.read_bytes()
    orig_scratch_bytes = scratch_file.read_bytes()

    receipt = reap_cruft(tmp_path, apply=True, now_utc=now)
    assert receipt.ok is True
    assert receipt.mode == "apply"
    assert receipt.rolled_back is False
    assert receipt.verifier_passed is True
    assert not superseded_file.exists()
    assert not scratch_file.exists()

    updated_rules = rules_file.read_text(encoding="utf-8")
    assert "Active note expiry=2027-06-01" in updated_rules
    assert "Future utc note expires_utc=2027-01-02T00:00:00Z" in updated_rules
    assert "Old note expiry=2026-01-15" not in updated_rules
    assert "Old utc note expires_utc=2026-12-31T00:00:00Z" not in updated_rules

    # Verify byte-for-byte archive and manifest SHA-256 digests.
    assert receipt.manifest_path is not None
    manifest = json.loads(Path(receipt.manifest_path).read_text(encoding="utf-8"))
    by_rel = {entry["relative_path"]: entry for entry in manifest["entries"]}
    assert by_rel["rules.md"]["sha256"] == _sha256(orig_rules_bytes)
    assert by_rel["old_meta.json"]["sha256"] == _sha256(orig_superseded_bytes)
    assert by_rel[".ops/scratch/temp_dump.txt"]["sha256"] == _sha256(orig_scratch_bytes)
    assert Path(by_rel["rules.md"]["archive_path"]).read_bytes() == orig_rules_bytes
    assert Path(by_rel["old_meta.json"]["archive_path"]).read_bytes() == orig_superseded_bytes
    assert Path(by_rel[".ops/scratch/temp_dump.txt"]["archive_path"]).read_bytes() == orig_scratch_bytes


def test_bucket_a_protected_invariants_are_never_stripped_or_purged(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    protected_rules = tmp_path / "safety.md"
    original_safety = (
        "- Never leak secrets or API key tokens expiry=2020-01-01\n"
        "- Canon Law 1 hybrid read / hardware write expiry=2020-01-01\n"
        "- Fail-closed security guard safety rail expiry=2020-01-01\n"
        "- Active non-expired note expiry=2028-01-01\n"
    )
    protected_rules.write_text(original_safety, encoding="utf-8")

    protected_meta = tmp_path / "canon_guard.json"
    original_meta = json.dumps({"note": "Canon Law 1 guard", "superseded_by": "legacy"})
    protected_meta.write_text(original_meta, encoding="utf-8")

    receipt = reap_cruft(tmp_path, apply=True, now_utc=now)
    assert receipt.ok is True
    assert receipt.purged_files == []
    assert receipt.pruned_files == []
    assert "safety.md" in receipt.skipped_protected
    assert "canon_guard.json" in receipt.skipped_protected
    assert protected_rules.read_text(encoding="utf-8") == original_safety
    assert protected_meta.read_text(encoding="utf-8") == original_meta


def test_invariant_verifier_failure_triggers_verified_byte_rollback(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)

    cruft = tmp_path / "old_note.json"
    orig_cruft = b'{"superseded_by": "v2"}\n'
    cruft.write_bytes(orig_cruft)

    rules = tmp_path / "notes.md"
    orig_rules = b"keep me\ndrop me expiry=2025-01-01\n"
    rules.write_bytes(orig_rules)

    # Case 1: verifier returns False.
    r_false = reap_cruft(
        tmp_path,
        apply=True,
        now_utc=now,
        archive_dir=tmp_path / "arch1",
        invariant_verifier=lambda _root: False,
    )
    assert r_false.ok is False
    assert r_false.rolled_back is True
    assert r_false.rollback_verified is True
    assert r_false.verifier_passed is False
    assert cruft.read_bytes() == orig_cruft
    assert rules.read_bytes() == orig_rules

    # Case 2: verifier raises an exception.
    def _boom(_root: Path) -> bool:
        raise RuntimeError("simulated Bucket-A regression")

    r_exc = reap_cruft(
        tmp_path,
        apply=True,
        now_utc=now,
        archive_dir=tmp_path / "arch2",
        invariant_verifier=_boom,
    )
    assert r_exc.ok is False
    assert r_exc.rolled_back is True
    assert r_exc.rollback_verified is True
    assert r_exc.verifier_passed is False
    assert "RuntimeError" in (r_exc.error or "")
    assert cruft.read_bytes() == orig_cruft
    assert rules.read_bytes() == orig_rules


def test_cli_reap_subcommand_flag_and_passthrough(tmp_path: Path, capsys, monkeypatch) -> None:
    scratch = tmp_path / ".ops" / "scratch" / "stale.log"
    scratch.parent.mkdir(parents=True)
    scratch.write_text("temp\n", encoding="utf-8")

    # `reap --dry-run --json`
    rc_dry = _dispatch_exorcise(["reap", "--dry-run", "--repo-root", str(tmp_path), "--json"])
    assert rc_dry == 0
    payload_dry = json.loads(capsys.readouterr().out)
    assert payload_dry["mode"] == "dry_run"
    assert scratch.exists()

    # `--reap-cruft --apply --json` via cmd_exorcise
    ns = argparse.Namespace(
        exorcise_args=["--reap-cruft", "--apply", "--repo-root", str(tmp_path), "--json"]
    )
    rc_apply = cmd_exorcise(ns)
    assert rc_apply == 0
    payload_apply = json.loads(capsys.readouterr().out)
    assert payload_apply["mode"] == "apply"
    assert payload_apply["ok"] is True
    assert not scratch.exists()

    # Passthrough to fractalpus.exorcist.main remains intact.
    captured: list[list[str]] = []

    def _fake_exorcist(argv: list[str]) -> int:
        captured.append(list(argv))
        return 7

    import fractalpus.exorcist as exorcist_mod

    monkeypatch.setattr(exorcist_mod, "main", _fake_exorcist)
    rc_pass = _dispatch_exorcise(["scan", "--verbose"])
    assert rc_pass == 7
    assert captured == [["scan", "--verbose"]]
