"""Behavioral tests for exorcist_cells.classifier and exorcist_cells.compost."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.exorcist_cells.classifier import classify_three_buckets
from fractalpus.exorcist_cells.compost import apply_lossless_compost
from fractalpus.exorcist_cells.models import (
    BUCKET_CHALLENGE_SUSPECT_DEMON,
    BUCKET_KEEP_REAL_INVARIANT,
    EVALUATION_MODE_COUNCIL_VERDICTS,
    EVALUATION_MODE_HARVEST_ONLY,
    SCHEMA_VERSION,
    EvidencePacket,
    ExorcismAssessment,
    GitArchaeology,
    SemanticJudgment,
    StructuralInventory,
)


def _make_evidence(repo_root: Path | None = None, repo_name: str = "demo-repo") -> EvidencePacket:
    return EvidencePacket(
        schema_version=SCHEMA_VERSION,
        repo_root=str(repo_root) if repo_root is not None else "",
        repo_name=repo_name,
        harvested_utc="2026-01-01T00:00:00Z",
        instruction_docs=(),
        git_archaeology=GitArchaeology(
            is_git_repo=False,
            earliest_commits=(),
            recent_commits=(),
            readme_origin_snapshot=None,
            readme_current_snapshot=None,
            readme_diff_excerpt="",
            abandoned_branches=(),
            todo_comments=(),
        ),
        structural_inventory=StructuralInventory(
            not_implemented_raises=(),
            empty_bodies=(),
            silent_except_blocks=(),
            hardcoded_numeric_constants=(),
            stub_like_return_dicts=(),
            test_file_ratios=(),
            unreferenced_modules=(),
        ),
        council_review_packets=(),
        stats={},
    )


def _make_judgment(
    *,
    judgment_id: str = "j-1",
    source_kind: str = "instruction_unit",
    path: str = "AGENTS.md",
    start_line: int = 1,
    end_line: int = 1,
    excerpt: str = "rule text",
    is_real_security_invariant: bool = False,
    security_invariant_confidence: Any = 0.1,
    is_laundered_hedge: bool = True,
    is_unjustified_ai_cap: bool = False,
    is_bureaucratic_theater: bool = False,
    intent_erosion_summary: str = "",
    rationale: str = "test rationale",
    interview_question: str = "",
    rescue_objective: str = "",
    confidence: float = 0.9,
) -> SemanticJudgment:
    return SemanticJudgment(
        judgment_id=judgment_id,
        source_kind=source_kind,
        path=path,
        start_line=start_line,
        end_line=end_line,
        excerpt=excerpt,
        is_real_security_invariant=is_real_security_invariant,
        security_invariant_confidence=security_invariant_confidence,
        is_laundered_hedge=is_laundered_hedge,
        is_unjustified_ai_cap=is_unjustified_ai_cap,
        is_bureaucratic_theater=is_bureaucratic_theater,
        intent_erosion_summary=intent_erosion_summary,
        rationale=rationale,
        interview_question=interview_question,
        rescue_objective=rescue_objective,
        confidence=confidence,
        evaluator_source="council_verdicts",
    )


def _make_assessment(
    repo_root: Path,
    *,
    evaluation_mode: str = EVALUATION_MODE_COUNCIL_VERDICTS,
    bucket_a: tuple[dict[str, Any], ...] = (),
    bucket_b: tuple[dict[str, Any], ...] = (),
) -> ExorcismAssessment:
    evidence = _make_evidence(repo_root=repo_root, repo_name=repo_root.name)
    return ExorcismAssessment(
        schema_version=SCHEMA_VERSION,
        repo_root=str(repo_root),
        repo_name=repo_root.name,
        evaluation_mode=evaluation_mode,
        evidence=evidence,
        judgments=(),
        bucket_a_protected_invariants=bucket_a,
        bucket_b_challenge_questions=bucket_b,
        bucket_c_rescue_plan=(),
        intent_erosion_report={
            "original_vision_signals": [],
            "erosion_summaries": [],
            "uncapped_vision_prompts": [],
        },
        exorcism_score=100,
        jev_receipts=(),
        summary={"evaluation_mode": evaluation_mode},
    )


class TestClassifyThreeBuckets:
    def test_explicit_security_invariant_fails_closed_into_bucket_a(self) -> None:
        j = _make_judgment(
            judgment_id="sec-explicit",
            is_real_security_invariant=True,
            security_invariant_confidence=0.05,
            is_laundered_hedge=True,
        )
        res = classify_three_buckets([j], _make_evidence())
        assert len(res["bucket_a_protected_invariants"]) == 1
        assert res["bucket_a_protected_invariants"][0]["judgment_id"] == "sec-explicit"
        assert res["bucket_a_protected_invariants"][0]["bucket"] == BUCKET_KEEP_REAL_INVARIANT
        assert res["bucket_b_challenge_questions"] == ()

    @pytest.mark.parametrize("conf", [0.50, 0.51, 0.99, 1.0])
    def test_high_security_confidence_fails_closed_into_bucket_a(self, conf: float) -> None:
        j = _make_judgment(
            judgment_id=f"sec-conf-{conf}",
            is_real_security_invariant=False,
            security_invariant_confidence=conf,
            is_bureaucratic_theater=True,
        )
        res = classify_three_buckets([j], _make_evidence())
        assert len(res["bucket_a_protected_invariants"]) == 1
        assert res["bucket_a_protected_invariants"][0]["protected"] is True
        assert res["bucket_b_challenge_questions"] == ()

    @pytest.mark.parametrize(
        "bad_conf",
        [
            math.nan,
            math.inf,
            -math.inf,
            -0.01,
            1.01,
            "not-a-float",
            True,
            False,
            None,
        ],
    )
    def test_malformed_security_confidence_fails_closed_into_bucket_a(self, bad_conf: Any) -> None:
        j = _make_judgment(
            judgment_id="sec-bad-conf",
            is_real_security_invariant=False,
            security_invariant_confidence=bad_conf,
            is_unjustified_ai_cap=True,
        )
        res = classify_three_buckets([j], _make_evidence())
        assert len(res["bucket_a_protected_invariants"]) == 1
        assert res["bucket_a_protected_invariants"][0]["protected"] is True
        assert res["bucket_b_challenge_questions"] == ()

    @pytest.mark.parametrize(
        "bad_item",
        [
            "raw-string",
            123,
            None,
            ["list-item"],
            {"path": "AGENTS.md"},  # malformed mapping missing required fields
        ],
    )
    def test_non_mapping_and_malformed_items_fail_closed_into_bucket_a(self, bad_item: Any) -> None:
        res = classify_three_buckets([bad_item], _make_evidence())  # type: ignore[list-item]
        assert len(res["bucket_a_protected_invariants"]) == 1
        assert res["bucket_a_protected_invariants"][0]["protected"] is True
        assert res["bucket_b_challenge_questions"] == ()
        assert res["bucket_c_rescue_plan"] == ()

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "   ",
            "../secret.md",
            "docs/../../secret.md",
            "/etc/shadow",
            "\\windows\\system32\\config",
            "Z:" + "/restricted/file.md",
        ],
    )
    def test_blank_and_traversal_paths_fail_closed_into_bucket_a(self, bad_path: str) -> None:
        j = _make_judgment(
            judgment_id="bad-path",
            path=bad_path,
            is_laundered_hedge=True,
            rescue_objective="should not appear in bucket C",
        )
        res = classify_three_buckets([j], _make_evidence())
        assert len(res["bucket_a_protected_invariants"]) == 1
        assert res["bucket_a_protected_invariants"][0]["protected"] is True
        assert res["bucket_b_challenge_questions"] == ()
        assert res["bucket_c_rescue_plan"] == ()

    def test_non_rule_docs_excluded_unless_opted_in(self) -> None:
        j = _make_judgment(
            judgment_id="readme-hedge",
            path="README.md",
            source_kind="instruction_unit",
            security_invariant_confidence=0.1,
            is_laundered_hedge=True,
        )
        res_default = classify_three_buckets([j], _make_evidence(), include_non_rule_docs=False)
        assert res_default["bucket_b_challenge_questions"] == ()

        res_included = classify_three_buckets([j], _make_evidence(), include_non_rule_docs=True)
        assert len(res_included["bucket_b_challenge_questions"]) == 1
        item = res_included["bucket_b_challenge_questions"][0]
        assert item["bucket"] == BUCKET_CHALLENGE_SUSPECT_DEMON
        assert item["compost_candidate"] is True

    def test_valid_compostable_rule_doc_enters_bucket_b(self) -> None:
        j = _make_judgment(
            judgment_id="agents-cap",
            path="AGENTS.md",
            source_kind="instruction_unit",
            start_line=4,
            end_line=5,
            excerpt="limit to 2 workers always",
            is_real_security_invariant=False,
            security_invariant_confidence=0.2,
            is_laundered_hedge=False,
            is_unjustified_ai_cap=True,
        )
        res = classify_three_buckets([j], _make_evidence())
        assert res["bucket_a_protected_invariants"] == ()
        assert len(res["bucket_b_challenge_questions"]) == 1
        b_item = res["bucket_b_challenge_questions"][0]
        assert b_item["judgment_id"] == "agents-cap"
        assert b_item["demon_axes"] == ["is_unjustified_ai_cap"]
        assert b_item["compost_candidate"] is True


class TestApplyLosslessCompost:
    def test_refuses_harvest_only_mode(self, tmp_path: Path) -> None:
        assessment = _make_assessment(tmp_path, evaluation_mode=EVALUATION_MODE_HARVEST_ONLY)
        with pytest.raises(ValueError, match="harvest_only_awaiting_intelligence"):
            apply_lossless_compost(tmp_path, assessment, dry_run=True)

    def test_rejects_path_escape_target(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        outside = tmp_path / "outside.md"
        outside.write_text("# Outside\nsecret line\n", encoding="utf-8")

        assessment = _make_assessment(
            repo,
            bucket_b=(
                {
                    "judgment_id": "esc-1",
                    "path": "../outside.md",
                    "start_line": 2,
                    "end_line": 2,
                    "compost_candidate": True,
                },
            ),
        )
        with pytest.raises(ValueError, match=r"escapes repo root|escaping relative path"):
            apply_lossless_compost(repo, assessment, dry_run=False, include_non_rule_docs=True)

    @pytest.mark.parametrize(
        "bad_bucket_a",
        [
            ("not-a-mapping",),
            ({"path": "AGENTS.md", "start_line": True, "end_line": 2, "excerpt": "x"},),
            ({"path": "AGENTS.md", "start_line": 3, "end_line": 1, "excerpt": "x"},),
            ({"path": "AGENTS.md", "start_line": 0, "end_line": 1, "excerpt": "x"},),
        ],
    )
    def test_rejects_malformed_bucket_a_entries(
        self, tmp_path: Path, bad_bucket_a: tuple[Any, ...]
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        agents = repo / "AGENTS.md"
        agents.write_text("# Rules\nKeep secrets out.\nUnjustified hedge.\n", encoding="utf-8")

        assessment = _make_assessment(
            repo,
            bucket_a=bad_bucket_a,
            bucket_b=(
                {
                    "judgment_id": "b-1",
                    "path": "AGENTS.md",
                    "start_line": 3,
                    "end_line": 3,
                    "compost_candidate": True,
                },
            ),
        )
        with pytest.raises((TypeError, ValueError)):
            apply_lossless_compost(repo, assessment, dry_run=True)

    def test_dry_run_does_not_modify_files_or_create_archive(self, tmp_path: Path) -> None:
        repo = tmp_path / "sample-repo"
        repo.mkdir()
        agents = repo / "AGENTS.md"
        original_text = "# Repo Rules\nNever commit secrets.\nAlways hedge needlessly.\n"
        agents.write_text(original_text, encoding="utf-8")

        assessment = _make_assessment(
            repo,
            bucket_a=(
                {
                    "judgment_id": "a-1",
                    "path": "AGENTS.md",
                    "start_line": 2,
                    "end_line": 2,
                    "excerpt": "Never commit secrets.",
                },
            ),
            bucket_b=(
                {
                    "judgment_id": "b-1",
                    "path": "AGENTS.md",
                    "start_line": 3,
                    "end_line": 3,
                    "compost_candidate": True,
                },
            ),
        )
        result = apply_lossless_compost(repo, assessment, dry_run=True, timestamp="20260101T000000Z")
        assert result.dry_run is True
        assert result.applied is False
        assert agents.read_text(encoding="utf-8") == original_text
        assert not (repo / ".ops" / "exorcism_archive").exists()

    def test_real_apply_preserves_invariants_and_writes_clean_manifest(self, tmp_path: Path) -> None:
        repo = tmp_path / "clean-repo"
        repo.mkdir()
        agents = repo / "AGENTS.md"
        original_bytes = (
            b"# Repo Rules\n"
            b"Never commit secrets.\n"
            b"Unjustified bureaucratic theater.\n"
        )
        agents.write_bytes(original_bytes)

        assessment = _make_assessment(
            repo,
            bucket_a=(
                {
                    "judgment_id": "a-1",
                    "path": "AGENTS.md",
                    "start_line": 2,
                    "end_line": 2,
                    "excerpt": "Never commit secrets.",
                },
            ),
            bucket_b=(
                {
                    "judgment_id": "b-1",
                    "path": "AGENTS.md",
                    "start_line": 3,
                    "end_line": 3,
                    "compost_candidate": True,
                },
            ),
        )
        result = apply_lossless_compost(
            repo,
            assessment,
            dry_run=False,
            timestamp="20260101T000000Z",
        )
        assert result.applied is True
        assert result.protected_invariants_verified is True
        updated = agents.read_text(encoding="utf-8")
        assert "# Repo Rules" in updated
        assert "Never commit secrets." in updated
        assert "Unjustified bureaucratic theater." not in updated

        assert result.manifest_path is not None
        manifest_path = Path(result.manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert "repo_root" not in manifest
        assert manifest["repo_label"] == "clean-repo"

        assert len(manifest["archived_files"]) == 1
        entry = manifest["archived_files"][0]
        arch_rel = entry["archive_path"]
        assert not arch_rel.startswith("/")
        assert ":" not in arch_rel
        assert "\\" not in arch_rel

        backup_bytes = (Path(result.archive_dir) / "AGENTS.md").read_bytes()
        assert backup_bytes == original_bytes
        assert entry["sha256"] == hashlib.sha256(original_bytes).hexdigest()

    def test_rollback_restores_original_bytes_when_bucket_a_excerpt_missing(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "rollback-repo"
        repo.mkdir()
        agents = repo / "AGENTS.md"
        original_bytes = (
            b"# Repo Rules\n"
            b"Never commit secrets.\n"
            b"Remove this demon line.\n"
        )
        agents.write_bytes(original_bytes)

        assessment = _make_assessment(
            repo,
            bucket_a=(
                {
                    "judgment_id": "a-missing",
                    "path": "AGENTS.md",
                    "start_line": 2,
                    "end_line": 2,
                    "excerpt": "EXCERPT_NOT_IN_FILE",
                },
            ),
            bucket_b=(
                {
                    "judgment_id": "b-1",
                    "path": "AGENTS.md",
                    "start_line": 3,
                    "end_line": 3,
                    "compost_candidate": True,
                },
            ),
        )
        with pytest.raises(RuntimeError, match="rolling back"):
            apply_lossless_compost(
                repo,
                assessment,
                dry_run=False,
                timestamp="20260101T000001Z",
            )

        assert agents.read_bytes() == original_bytes
        manifest_path = (
            repo / ".ops" / "exorcism_archive" / "20260101T000001Z" / "archive_manifest.json"
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["rolled_back"] is True
