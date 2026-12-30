"""Live-runtime tests for autophagy entropy reaper, prompt retirement, and Borax shelfware pruning."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.autophagy.entropy_reaper_bot import (
    ArchiveBeforeDeleteReceipt,
    AutonomousPruningReport,
    archive_before_delete,
    run_autonomous_pruning_pipeline,
)
from fractalpus.autophagy.prompt_retirement_auditor import (
    scan_expired_reason_expiry_rules,
)
from fractalpus.consolidation.autophagy_cells.borax_shelfware import (
    collect_borax_pruning_candidates,
    detect_borax_cli_shelfware,
)
from fractalpus.rsi.immutable_rails import ImmutableRailViolation


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. Archive-before-delete receipt verification
# ---------------------------------------------------------------------------


def test_archive_before_delete_dry_run_preserves_file_and_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "skills" / "temp_obsolete.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = b"# Temporary rule\nDo not keep forever.\n"
    target.write_bytes(raw)
    expected_sha = hashlib.sha256(raw).hexdigest()
    archive_dir = tmp_path / ".ops" / "autophagy_archive"

    receipt = archive_before_delete(
        target,
        repo_root=tmp_path,
        archive_dir=archive_dir,
        candidate_id="cand-dry-1",
        source="prompt_retirement_auditor",
        reason="expired_rule",
        dry_run=True,
    )

    assert isinstance(receipt, ArchiveBeforeDeleteReceipt)
    assert receipt.dry_run is True
    assert receipt.deleted is False
    assert receipt.deleted_utc is None
    assert receipt.sha256 == expected_sha
    assert receipt.size_bytes == len(raw)
    assert target.is_file()
    assert not Path(receipt.archive_path).exists()
    assert not archive_dir.exists()


def test_archive_before_delete_live_archives_with_matching_sha256_then_deletes(
    tmp_path: Path,
) -> None:
    target = tmp_path / "skills" / "retire_me.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = b"---\nreason: temp\nexpiry: 2025-01-01\n---\nOld prompt content.\n"
    target.write_bytes(raw)
    expected_sha = hashlib.sha256(raw).hexdigest()
    archive_dir = tmp_path / ".ops" / "autophagy_archive"

    receipt = archive_before_delete(
        target,
        repo_root=tmp_path,
        archive_dir=archive_dir,
        candidate_id="cand-live-1",
        source="prompt_retirement_auditor",
        reason="expired_reason_expiry_rule",
        dry_run=False,
    )

    assert isinstance(receipt, ArchiveBeforeDeleteReceipt)
    assert receipt.dry_run is False
    assert receipt.deleted is True
    assert receipt.deleted_utc is not None
    assert not target.exists()

    archived = Path(receipt.archive_path)
    assert archived.is_file()
    assert archived.read_bytes() == raw
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == expected_sha

    meta = receipt.rollback_metadata
    assert meta["original_relpath"] == "skills/retire_me.md"
    assert meta["archive_path"] == str(archived)
    assert meta["sha256"] == expected_sha
    assert meta["size_bytes"] == len(raw)


@pytest.mark.parametrize(
    "immutable_relpath",
    [
        "pcp/base.md",
        "rules/AGENTS.md",
        "fractalpus/rsi/immutable_rails.py",
    ],
)
def test_archive_before_delete_blocks_immutable_rail_and_never_deletes(
    tmp_path: Path,
    immutable_relpath: str,
) -> None:
    protected = tmp_path / immutable_relpath
    protected.parent.mkdir(parents=True, exist_ok=True)
    original_text = "# Protected immutable rail\n"
    protected.write_text(original_text, encoding="utf-8")
    archive_dir = tmp_path / ".ops" / "autophagy_archive"

    with pytest.raises((ImmutableRailViolation, PermissionError)):
        archive_before_delete(
            protected,
            repo_root=tmp_path,
            archive_dir=archive_dir,
            candidate_id="cand-immutable",
            source="test",
            reason="attempt_protected_delete",
            dry_run=False,
        )

    assert protected.is_file()
    assert protected.read_text(encoding="utf-8") == original_text
    assert not archive_dir.exists()


# ---------------------------------------------------------------------------
# 2. Expired vs. active Reason+Expiry prompt retirement
# ---------------------------------------------------------------------------


def test_scan_expired_reason_expiry_flags_frontmatter_html_comment_and_inline_body(
    tmp_path: Path,
) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    (skills_dir / "fm_expired.md").write_text(
        "---\nreason: temporary migration shim\nexpiry: 2025-01-01\n---\n# Temp Rule\n",
        encoding="utf-8",
    )
    (skills_dir / "html_expired.md").write_text(
        "# Rule\n<!-- Reason: legacy workaround; Expiry: 2025-02-01 -->\nKeep clean.\n",
        encoding="utf-8",
    )
    (skills_dir / "inline_expired.md").write_text(
        "# Rule\n- Reason+Expiry: old fallback guard (Expiry: 2025-03-15)\n",
        encoding="utf-8",
    )

    findings = scan_expired_reason_expiry_rules(
        tmp_path,
        scan_dirs=("skills",),
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )

    by_path = {f.path: f for f in findings}
    assert "skills/fm_expired.md" in by_path
    assert "skills/html_expired.md" in by_path
    assert "skills/inline_expired.md" in by_path

    for rel, expected_kind in (
        ("skills/fm_expired.md", "frontmatter"),
        ("skills/html_expired.md", "html_comment"),
        ("skills/inline_expired.md", "body"),
    ):
        finding = by_path[rel]
        assert finding.category == "expired_reason_expiry_rule"
        assert finding.eligible_for_deletion is True
        assert finding.immutable_protected is False
        assert finding.metadata["is_expired"] is True
        assert finding.metadata["source_kind"] == expected_kind


def test_scan_expired_reason_expiry_zero_false_positives_for_active_future_permanent_and_fenced(
    tmp_path: Path,
) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    (skills_dir / "active_invariant.md").write_text(
        "# Core Invariant\nAlways verify receipts before claiming live success.\n",
        encoding="utf-8",
    )
    (skills_dir / "future_expiry.md").write_text(
        "---\nreason: long-term migration\nexpiry: 2099-01-01\n---\nStill active.\n",
        encoding="utf-8",
    )
    (skills_dir / "permanent_rule.md").write_text(
        "# Permanent\n<!-- Reason: safety rail; Expiry: never -->\nExpiry: permanent\n",
        encoding="utf-8",
    )
    (skills_dir / "fenced_example.md").write_text(
        "# Example\n```markdown\nexpiry: 2020-01-01\n<!-- Reason: demo; Expiry: 2020-02-01 -->\n```\n",
        encoding="utf-8",
    )

    findings = scan_expired_reason_expiry_rules(
        tmp_path,
        scan_dirs=("skills",),
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    assert findings == []


def test_scan_expired_reason_expiry_protects_immutable_rail_prompt_file(tmp_path: Path) -> None:
    base_md = tmp_path / "pcp" / "base.md"
    base_md.parent.mkdir(parents=True, exist_ok=True)
    base_md.write_text(
        "---\nreason: old note\nexpiry: 2024-05-01\n---\n# Base PCP\n",
        encoding="utf-8",
    )

    findings = scan_expired_reason_expiry_rules(
        tmp_path,
        scan_dirs=("pcp",),
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.path == "pcp/base.md"
    assert finding.category == "expired_reason_expiry_rule"
    assert finding.immutable_protected is True
    assert finding.eligible_for_deletion is False
    assert finding.metadata["is_expired"] is True


# ---------------------------------------------------------------------------
# 3. Borax shelfware detection & Pillar-4 fail-closed protection
# ---------------------------------------------------------------------------


def test_borax_shelfware_flags_proven_redundant_organ_and_protects_pillar4_fail_closed(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    eff_history = ops_dir / "consolidation" / "organ_effectiveness_history.jsonl"
    _write_jsonl(
        eff_history,
        [
            # Proven shelfware organ: invoked >= 5 across >= 2 waves, effective == 0,
            # with comparative evaluation showing redundancy / negative marginal utility.
            {
                "wave_id": "w1",
                "organ_id": "redundant_cli_organ",
                "invoked": 3,
                "effective": 0,
                "comparative_evaluation": {
                    "evaluated": True,
                    "redundant": True,
                    "negative_marginal_utility": True,
                },
            },
            {
                "wave_id": "w2",
                "organ_id": "redundant_cli_organ",
                "invoked": 3,
                "effective": 0,
                "comparative_evaluation": {
                    "evaluated": True,
                    "redundant": True,
                    "negative_marginal_utility": True,
                },
            },
            # UNREALIZED_POTENTIAL: invoked == 0 -> must NEVER be eligible for pruning.
            {"wave_id": "w1", "organ_id": "unrealized_organ", "invoked": 0, "effective": 0},
            {"wave_id": "w2", "organ_id": "unrealized_organ", "invoked": 0, "effective": 0},
            # ACTIVE_LOW_EFFECT: invoked > 0, effective == 0, no comparative evaluation.
            {"wave_id": "w1", "organ_id": "low_effect_organ", "invoked": 4, "effective": 0},
            {"wave_id": "w2", "organ_id": "low_effect_organ", "invoked": 4, "effective": 0},
            # Prevention guard: exempt from 0-effective Borax compost.
            {
                "wave_id": "w1",
                "organ_id": "secret_scanner",
                "organ_class": "prevention_guard",
                "invoked": 5,
                "effective": 0,
            },
            {
                "wave_id": "w2",
                "organ_id": "secret_scanner",
                "organ_class": "prevention_guard",
                "invoked": 5,
                "effective": 0,
            },
        ],
    )

    organ_ids = [
        "redundant_cli_organ",
        "unrealized_organ",
        "low_effect_organ",
        "secret_scanner",
    ]
    cli_report = detect_borax_cli_shelfware(
        ops_dir,
        min_zero_effective_waves=2,
        min_fair_eval_invocations=5,
        organ_ids=organ_ids,
    )

    assert "redundant_cli_organ" in cli_report["compost_ids"]
    assert "unrealized_organ" in cli_report["integration_gap_ids"]
    assert "low_effect_organ" in cli_report["active_low_effect_ids"]
    assert any(g["organ_id"] == "secret_scanner" for g in cli_report["protected_prevention_guards"])

    for protected_id in ("unrealized_organ", "low_effect_organ", "secret_scanner"):
        assert protected_id not in cli_report["compost_ids"]

    candidates = collect_borax_pruning_candidates(
        ops_dir,
        min_zero_effective_waves=2,
        min_fair_eval_invocations=5,
        organ_ids=organ_ids,
    )
    by_organ = {c["organ_id"]: c for c in candidates}

    proven = by_organ["redundant_cli_organ"]
    assert proven["eligible_for_pruning"] is True
    assert proven["archive_metadata"]["organ_id"] == "redundant_cli_organ"
    assert proven["archive_metadata"]["total_invoked"] == 6
    assert proven["archive_metadata"]["total_effective"] == 0

    assert by_organ["unrealized_organ"]["eligible_for_pruning"] is False
    assert by_organ["low_effect_organ"]["eligible_for_pruning"] is False
    assert by_organ["secret_scanner"]["eligible_for_pruning"] is False


# ---------------------------------------------------------------------------
# 4. Unified autonomous pruning pipeline
# ---------------------------------------------------------------------------


def _seed_pipeline_repo(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    ops_dir = tmp_path / ".ops"
    archive_dir = ops_dir / "autophagy_archive"

    expired_skill = tmp_path / "skills" / "expired_rule.md"
    expired_skill.parent.mkdir(parents=True, exist_ok=True)
    expired_skill.write_text(
        "---\nreason: obsolete workaround\nexpiry: 2025-01-15\n---\n# Expired\n",
        encoding="utf-8",
    )

    immutable_prompt = tmp_path / "pcp" / "base.md"
    immutable_prompt.parent.mkdir(parents=True, exist_ok=True)
    immutable_prompt.write_text(
        "---\nreason: immutable rail\nexpiry: 2025-01-01\n---\n# Immutable Base\n",
        encoding="utf-8",
    )

    extra_file = tmp_path / "scratch_obsolete.txt"
    extra_file.write_text("obsolete artifact to prune\n", encoding="utf-8")

    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {
                "wave_id": "w1",
                "organ_id": "stale_borax_organ",
                "invoked": 3,
                "effective": 0,
                "comparative_evaluation": {"evaluated": True, "redundant": True},
            },
            {
                "wave_id": "w2",
                "organ_id": "stale_borax_organ",
                "invoked": 3,
                "effective": 0,
                "comparative_evaluation": {"evaluated": True, "redundant": True},
            },
            {"wave_id": "w1", "organ_id": "unwired_organ", "invoked": 0, "effective": 0},
            {"wave_id": "w2", "organ_id": "unwired_organ", "invoked": 0, "effective": 0},
        ],
    )
    return ops_dir, archive_dir, expired_skill, immutable_prompt, extra_file


def test_run_autonomous_pruning_pipeline_dry_run_leaves_files_intact_and_writes_no_manifest(
    tmp_path: Path,
) -> None:
    ops_dir, archive_dir, expired_skill, immutable_prompt, extra_file = _seed_pipeline_repo(
        tmp_path
    )

    report = run_autonomous_pruning_pipeline(
        tmp_path,
        ops_dir=ops_dir,
        archive_dir=archive_dir,
        dry_run=True,
        scan_dirs=("pcp", "skills"),
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
        min_zero_effective_waves=2,
        min_fair_eval_invocations=5,
        enable_jev=False,
        git_log_output="",
        extra_prune_paths=("scratch_obsolete.txt",),
    )

    assert isinstance(report, AutonomousPruningReport)
    assert report.dry_run is True
    assert len(report.receipt_sha256) == 64
    assert report.pruned_count == 0
    assert report.archived_count == 0
    assert report.skipped_immutable_count >= 1
    assert report.manifest_path is None
    assert not (archive_dir / "pruning_manifest.json").exists()

    assert expired_skill.is_file()
    assert immutable_prompt.is_file()
    assert extra_file.is_file()


def test_run_autonomous_pruning_pipeline_live_archives_prunes_skips_immutable_and_writes_manifest(
    tmp_path: Path,
) -> None:
    ops_dir, archive_dir, expired_skill, immutable_prompt, extra_file = _seed_pipeline_repo(
        tmp_path
    )
    expected_shas = {
        "skills/expired_rule.md": hashlib.sha256(expired_skill.read_bytes()).hexdigest(),
        "scratch_obsolete.txt": hashlib.sha256(extra_file.read_bytes()).hexdigest(),
    }

    report = run_autonomous_pruning_pipeline(
        tmp_path,
        ops_dir=ops_dir,
        archive_dir=archive_dir,
        dry_run=False,
        scan_dirs=("pcp", "skills"),
        now_utc=datetime(2026, 6, 1, tzinfo=timezone.utc),
        min_zero_effective_waves=2,
        min_fair_eval_invocations=5,
        enable_jev=False,
        git_log_output="",
        extra_prune_paths=("scratch_obsolete.txt",),
    )

    assert isinstance(report, AutonomousPruningReport)
    assert report.dry_run is False
    assert len(report.receipt_sha256) == 64
    assert report.pruned_count == 2
    assert report.archived_count == 2
    assert report.skipped_immutable_count >= 1

    assert not expired_skill.exists()
    assert not extra_file.exists()
    assert immutable_prompt.is_file()

    manifest_file = archive_dir / "pruning_manifest.json"
    assert manifest_file.is_file()
    assert report.manifest_path == str(manifest_file)
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest_data["receipt_sha256"] == report.receipt_sha256
    assert manifest_data["pruned_count"] == 2

    assert len(report.receipts) == 2
    for receipt in report.receipts:
        archived = Path(receipt.archive_path)
        assert archived.is_file()
        assert receipt.deleted is True
        actual_sha = hashlib.sha256(archived.read_bytes()).hexdigest()
        assert actual_sha == receipt.sha256
        assert actual_sha == expected_shas[receipt.original_path]
