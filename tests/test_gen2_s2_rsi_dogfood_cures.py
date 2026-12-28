"""Behavioral regression tests for Gen-2 Shift 2 Live RSI Dogfood Cures (Issue #3606).

Covers:
1. Antigravity transcript harvesting: compact preference, sidecar & authoritative
   foreign-workspace skipping, selective lossless hydration of truncated human
   turns from transcript_full.jsonl, preservation of non-truncated turns, and
   fallback to transcript_full.jsonl when compact transcript is absent.
2. Launch manifest read_only / red_handoff / touches_architecture schema
   validation, council manifest read_only emission, and PlanContractV1 gate
   enforcement for strictly read-only vs. mutating/architectural multi-lane
   launches.
3. Zero SyntaxWarnings across auditor AST extractors/scanners when parsing
   Python source containing invalid escape sequences.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
import warnings

import pytest

from fractalpus.auditor_cells.cap_eradication_gate import scan_cap_source
from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence
from fractalpus.auditor_cells.tdd_slop_extractor import extract_tdd_slop_guard_evidence
from fractalpus.auditor_cells.tdd_theater import extract_tdd_theater_ast_evidence
from fractalpus.bus.launch import _enforce_plan_contract_gate
from fractalpus.bus_cells.manifest_launch_cell import _validate_launch_manifest_schema
from fractalpus.exorcist_cells.evaluator_jev import emit_council_manifest
from fractalpus.intent_archaeology.harvesters.antigravity import harvest_antigravity


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _make_session_dir(brain_root: Path, session_id: str) -> Path:
    logs_dir = brain_root / session_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return brain_root / session_id


# ---------------------------------------------------------------------------
# Bug 1: Antigravity harvester compact preference & selective hydration
# ---------------------------------------------------------------------------


def test_antigravity_prefers_compact_transcript_and_skips_noisy_assistant_lines(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-compact")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "assistant", "content": "x" * 200_000},
        {"role": "user", "content": "Implement compact transcript preference.", "timestamp": "2026-12-28T01:00:00Z"},
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "assistant", "content": "y" * 200_000},
        {"role": "user", "content": "Full-only variant should not be read when compact is untruncated.", "timestamp": "2026-12-28T01:00:00Z"},
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 1
    assert result.skipped_other_repo_sessions == 0
    assert any(p.text == "Implement compact transcript preference." for p in result.prompts)
    assert all(p.source_file.endswith("transcript.jsonl") for p in result.prompts)


def test_antigravity_skips_session_on_sidecar_foreign_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    foreign = tmp_path / "other-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-sidecar-foreign")
    logs_dir = session_dir / ".system_generated" / "logs"

    (session_dir / "metadata.json").write_text(
        json.dumps({"workspace_root": str(foreign)}),
        encoding="utf-8",
    )
    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {"role": "user", "content": "Should be skipped due to foreign sidecar.", "timestamp": "2026-12-28T01:00:00Z"},
        ],
    )

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 0
    assert result.skipped_other_repo_sessions == 1
    assert not result.prompts


def test_antigravity_aborts_session_on_authoritative_foreign_workspace_record(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    foreign = tmp_path / "other-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-auth-foreign")
    logs_dir = session_dir / ".system_generated" / "logs"

    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {"role": "user", "content": "Prompt before foreign marker.", "timestamp": "2026-12-28T01:00:00Z"},
            {"role": "system", "workspace_root": str(foreign)},
            {"role": "user", "content": "Prompt after foreign marker.", "timestamp": "2026-12-28T01:01:00Z"},
        ],
    )

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 0
    assert result.skipped_other_repo_sessions == 1
    assert not result.prompts


def test_antigravity_hydrates_truncated_turns_and_preserves_untruncated_turns(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-hydrate")
    logs_dir = session_dir / ".system_generated" / "logs"

    full_prompt_text = "Complete untruncated user prompt detailing all architectural requirements."
    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Short intact prompt.", "timestamp": "2026-12-28T01:00:00Z"},
        {
            "role": "user",
            "content": "Complete untruncated...",
            "truncated_fields": ["content"],
            "timestamp": "2026-12-28T01:01:00Z",
        },
        {
            "role": "user",
            "content": "",
            "timestamp": "2026-12-28T01:02:00Z",
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Short intact prompt.", "timestamp": "2026-12-28T01:00:00Z"},
        {"role": "user", "content": full_prompt_text, "timestamp": "2026-12-28T01:01:00Z"},
        {"role": "user", "content": "Hydrated from empty compact content.", "timestamp": "2026-12-28T01:02:00Z"},
    ]
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert result.matching_sessions == 1
    assert "Short intact prompt." in texts
    assert full_prompt_text in texts
    assert "Hydrated from empty compact content." in texts
    assert "Complete untruncated..." not in texts


def test_antigravity_falls_back_to_full_transcript_when_compact_missing(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-full-only")
    logs_dir = session_dir / ".system_generated" / "logs"

    _write_jsonl(
        logs_dir / "transcript_full.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {"role": "user", "content": "Fallback prompt from full transcript.", "timestamp": "2026-12-28T01:00:00Z"},
        ],
    )

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 1
    assert any(p.text == "Fallback prompt from full transcript." for p in result.prompts)


# ---------------------------------------------------------------------------
# Bug 2: Manifest boolean flags & PlanContractV1 read-only gate
# ---------------------------------------------------------------------------


def test_manifest_schema_accepts_boolean_control_flags() -> None:
    manifest = {
        "conversations": [{"slot": "scout", "brief": "Inspect repository state."}],
        "read_only": True,
        "red_handoff": False,
        "touches_architecture": False,
    }
    assert _validate_launch_manifest_schema(manifest) is None


@pytest.mark.parametrize("field", ["read_only", "red_handoff", "touches_architecture"])
@pytest.mark.parametrize("bad_value", ["yes", 1, []])
def test_manifest_schema_rejects_non_boolean_control_flags(field: str, bad_value: object) -> None:
    manifest = {
        "conversations": [{"slot": "scout", "brief": "Inspect repository state."}],
        field: bad_value,
    }
    err = _validate_launch_manifest_schema(manifest)
    assert isinstance(err, dict)
    assert err.get("field") == field
    assert "boolean" in str(err.get("error", "")).lower()


def test_emit_council_manifest_marks_manifest_read_only(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    manifest_out = tmp_path / "out" / "manifest.json"
    evidence = SimpleNamespace(
        council_review_packets=[],
        repo_name="repo",
        harvested_utc="2026-12-28T01:00:00Z",
    )

    emit_council_manifest(repo, evidence, manifest_out)
    payload = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert payload.get("read_only") is True


def test_plan_contract_gate_allows_strictly_read_only_multi_lane_launch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    receipt = _enforce_plan_contract_gate(
        repo_root=repo,
        ops_dir=None,
        work_id="read-only-council",
        target_paths=[],
        planned_globs=[],
        lane_count=4,
        role="researcher",
        read_only=True,
        touches_architecture=False,
    )
    assert receipt["ok"] is True
    assert receipt["skipped"] is True


@pytest.mark.parametrize(
    ("target_paths", "planned_globs", "touches_architecture"),
    [
        (["fractalpus/bus/launch.py"], [], False),
        ([], ["fractalpus/bus/*.py"], False),
        ([], [], True),
    ],
)
def test_plan_contract_gate_fails_closed_when_read_only_mutates_or_touches_architecture(
    tmp_path: Path,
    target_paths: list[str],
    planned_globs: list[str],
    touches_architecture: bool,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=repo,
            ops_dir=None,
            work_id="invalid-read-only-launch",
            target_paths=target_paths,
            planned_globs=planned_globs,
            lane_count=2,
            role="researcher",
            read_only=True,
            touches_architecture=touches_architecture,
        )


# ---------------------------------------------------------------------------
# Bug 3: Zero SyntaxWarnings on invalid escape sequences in auditor scanners
# ---------------------------------------------------------------------------


def test_auditor_ast_extractors_suppress_syntax_warnings_on_invalid_escapes() -> None:
    sample_source = 'REGEX = "\\d+\\s+\\w+"\nWINDOWS_PATH = "C:\\projects\\data\\report.txt"\n'
    extractors = (
        lambda src: extract_hard_cap_ast_evidence(src, path="sample.py"),
        lambda src: extract_tdd_theater_ast_evidence(src, path="sample.py"),
        lambda src: extract_tdd_slop_guard_evidence(src, path="sample.py"),
        lambda src: scan_cap_source(src, path="sample.py"),
    )
    for extractor in extractors:
        with warnings.catch_warnings(record=True) as caught:
            extractor(sample_source)
        syntax_warnings = [w for w in caught if issubclass(w.category, SyntaxWarning)]
        assert not syntax_warnings


# ---------------------------------------------------------------------------
# Astra Findings #1-#6: Adversarial Peer-Review Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


def test_antigravity_hydration_rejects_assistant_record_at_same_index(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-hydrate-assistant")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Truncated human...",
            "truncated_fields": ["content"],
            "timestamp": "2026-12-28T02:00:00Z",
        },
        {
            "role": "user",
            "content": "",
            "timestamp": "2026-12-28T02:01:00Z",
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "assistant",
            "content": "ASSISTANT_SECRET_TEXT_SHOULD_NOT_BE_HARVESTED_1",
            "timestamp": "2026-12-28T02:00:00Z",
        },
        {
            "role": "assistant",
            "content": "ASSISTANT_SECRET_TEXT_SHOULD_NOT_BE_HARVESTED_2",
            "timestamp": "2026-12-28T02:01:00Z",
        },
    ]
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "ASSISTANT_SECRET_TEXT_SHOULD_NOT_BE_HARVESTED_1" not in texts
    assert "ASSISTANT_SECRET_TEXT_SHOULD_NOT_BE_HARVESTED_2" not in texts


def test_antigravity_hydration_rejects_foreign_workspace_record_at_same_index(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-hydrate-foreign")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Truncated local prompt...",
            "truncated_fields": ["content"],
            "timestamp": "2026-12-28T02:02:00Z",
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "FOREIGN_WORKSPACE_PROMPT_MUST_NOT_LEAK",
            "cwd": str(foreign),
            "workspace_root": str(foreign),
            "timestamp": "2026-12-28T02:02:00Z",
        },
    ]
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "FOREIGN_WORKSPACE_PROMPT_MUST_NOT_LEAK" not in texts


@pytest.mark.parametrize(
    ("identity_field", "compact_value", "full_value"),
    [
        ("step_index", 2, 99),
        ("id", "msg-compact-2", "msg-full-99"),
        ("timestamp", "2026-12-28T02:03:00Z", "2026-12-28T09:59:59Z"),
    ],
)
def test_antigravity_hydration_rejects_mismatched_identity_field(
    tmp_path: Path,
    identity_field: str,
    compact_value: object,
    full_value: object,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, f"sess-hydrate-id-{identity_field}")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Truncated identity prompt...",
            "truncated_fields": ["content"],
            identity_field: compact_value,
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "MISMATCHED_IDENTITY_TEXT_MUST_NOT_HYDRATE",
            identity_field: full_value,
        },
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "MISMATCHED_IDENTITY_TEXT_MUST_NOT_HYDRATE" not in texts


def test_plan_contract_gate_explicit_read_only_false_overrides_scout_role(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=repo,
            ops_dir=None,
            work_id="explicit-read-only-false",
            target_paths=[],
            planned_globs=[],
            lane_count=2,
            role="researcher",
            read_only=False,
            touches_architecture=False,
        )


def test_cmd_launch_explicit_read_only_false_overrides_read_only_tag(tmp_path: Path) -> None:
    import argparse
    from fractalpus.bus.launch import cmd_launch

    repo = tmp_path / "repo"
    repo.mkdir()
    brief_a = tmp_path / "brief_a.md"
    brief_b = tmp_path / "brief_b.md"
    brief_a.write_text("Inspect module A.\n", encoding="utf-8")
    brief_b.write_text("Inspect module B.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "work_id": "explicit-false-overrides-tag",
                "read_only": False,
                "tags": ["read-only"],
                "conversations": [
                    {
                        "slot": "scout-a",
                        "title": "Scout A",
                        "role": "researcher",
                        "brief_path": str(brief_a),
                    },
                    {
                        "slot": "scout-b",
                        "title": "Scout B",
                        "role": "verifier",
                        "brief_path": str(brief_b),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo),
        ops_dir=None,
        dry_run=True,
        work_id="explicit-false-overrides-tag",
        project_id="test-project-id",
        slot="",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
    )
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        cmd_launch(args)


@pytest.mark.parametrize("field", ["read_only", "red_handoff", "touches_architecture"])
def test_manifest_schema_rejects_false_string_control_flags(field: str) -> None:
    manifest = {
        "conversations": [{"slot": "scout", "brief": "Inspect repository state."}],
        field: "false",
    }
    err = _validate_launch_manifest_schema(manifest)
    assert isinstance(err, dict)
    assert err.get("field") == field
    assert "boolean" in str(err.get("error", "")).lower()


@pytest.mark.parametrize(
    ("read_only", "red_handoff", "touches_architecture"),
    [
        ("false", False, False),
        (False, "false", False),
        (False, False, "false"),
    ],
)
def test_plan_contract_gate_does_not_coerce_false_string_to_true(
    tmp_path: Path,
    read_only: object,
    red_handoff: object,
    touches_architecture: object,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=repo,
            ops_dir=None,
            work_id="string-false-flag-launch",
            target_paths=[],
            planned_globs=[],
            lane_count=2,
            role="researcher",
            read_only=read_only,  # type: ignore[arg-type]
            red_handoff=red_handoff,  # type: ignore[arg-type]
            touches_architecture=touches_architecture,  # type: ignore[arg-type]
        )


def test_antigravity_falls_back_to_full_when_compact_transcript_is_empty(tmp_path: Path) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-empty-compact")
    logs_dir = session_dir / ".system_generated" / "logs"

    (logs_dir / "transcript.jsonl").write_text("", encoding="utf-8")
    _write_jsonl(
        logs_dir / "transcript_full.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {
                "role": "user",
                "content": "Lossless fallback prompt when compact transcript is 0 bytes.",
                "timestamp": "2026-12-28T02:10:00Z",
            },
        ],
    )

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 1
    assert any(
        p.text == "Lossless fallback prompt when compact transcript is 0 bytes."
        for p in result.prompts
    )


def test_auditor_ast_extractors_preserve_syntax_warning_filters_under_concurrency() -> None:
    sample_source = 'REGEX = "\\d+\\s+\\w+"\nWINDOWS_PATH = "C:\\projects\\data\\report.txt"\n'
    extractors = (
        lambda src: extract_hard_cap_ast_evidence(src, path="sample.py"),
        lambda src: extract_tdd_theater_ast_evidence(src, path="sample.py"),
        lambda src: extract_tdd_slop_guard_evidence(src, path="sample.py"),
        lambda src: scan_cap_source(src, path="sample.py"),
    )

    with warnings.catch_warnings(record=True) as caught:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(ext, sample_source) for ext in extractors for _ in range(4)]
            for fut in futures:
                fut.result()

        ast_syntax_warnings = [w for w in caught if issubclass(w.category, SyntaxWarning)]
        assert not ast_syntax_warnings

        warnings.warn("probe-syntax-warning", SyntaxWarning)
        probe_warnings = [
            w for w in caught
            if issubclass(w.category, SyntaxWarning) and "probe-syntax-warning" in str(w.message)
        ]
        assert len(probe_warnings) == 1


@pytest.mark.parametrize("bad_tags", [1, "read-only", ["ok", 42]])
def test_manifest_schema_rejects_malformed_tags(bad_tags: object) -> None:
    manifest = {
        "conversations": [{"slot": "scout", "brief": "Inspect repository state."}],
        "tags": bad_tags,
    }
    err = _validate_launch_manifest_schema(manifest)
    assert isinstance(err, dict)
    assert err.get("field") == "tags"


@pytest.mark.parametrize("valid_tags", [["read-only", "council"], None])
def test_manifest_schema_accepts_valid_tags_or_none(valid_tags: object) -> None:
    manifest = {
        "conversations": [{"slot": "scout", "brief": "Inspect repository state."}],
        "tags": valid_tags,
    }
    assert _validate_launch_manifest_schema(manifest) is None


# ---------------------------------------------------------------------------
# Final Astra Fix Pass Items #1-#5: Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("foreign_position", ["before", "after"])
def test_antigravity_hydration_rejects_session_on_foreign_workspace_in_full_transcript(
    tmp_path: Path,
    foreign_position: str,
) -> None:
    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, f"sess-full-foreign-{foreign_position}")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Truncated local prompt...",
            "truncated_fields": ["content"],
            "timestamp": "2026-12-28T03:00:00Z",
        },
    ]
    hydrated_turn = {
        "role": "user",
        "content": "Full local prompt text that must be rejected due to foreign marker.",
        "timestamp": "2026-12-28T03:00:00Z",
    }
    foreign_marker = {"role": "system", "workspace_root": str(foreign)}
    if foreign_position == "before":
        full_records = [foreign_marker, hydrated_turn]
    else:
        full_records = [
            {"role": "system", "workspace_root": str(repo)},
            hydrated_turn,
            foreign_marker,
        ]
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 0
    assert result.skipped_other_repo_sessions == 1
    assert not result.prompts


def test_antigravity_hydration_rejects_substitution_without_shared_identity_fields(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-no-shared-id")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "local prompt alpha",
            "truncated_fields": ["content"],
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "completely different beta",
        },
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "completely different beta" not in texts
    assert "local prompt alpha" in texts


def test_antigravity_hydration_rejects_empty_full_replacement_and_preserves_compact(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-empty-full-replacement")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "id": "msg-usable-1",
            "content": "usable compact prompt",
            "truncated_fields": ["content"],
            "timestamp": "2026-12-28T03:05:00Z",
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "id": "msg-usable-1",
            "content": "",
            "timestamp": "2026-12-28T03:05:00Z",
        },
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "usable compact prompt" in texts
    assert "" not in texts


def test_plan_contract_gate_single_lane_scout_obeys_read_only_false(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True)
    new_organ_files = ["fractalpus/brand_new_organ/mod_0.py"]
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=repo,
            ops_dir=None,
            work_id="single-lane-scout-read-only-false",
            target_paths=new_organ_files,
            planned_globs=new_organ_files,
            lane_count=1,
            role="researcher",
            read_only=False,
            touches_architecture=False,
        )


def test_cmd_launch_releases_reserving_slots_on_plan_contract_rejection(tmp_path: Path) -> None:
    import argparse
    from fractalpus.bus.launch import cmd_launch

    repo = tmp_path / "repo"
    repo.mkdir()
    brief_a = tmp_path / "brief_a.md"
    brief_b = tmp_path / "brief_b.md"
    brief_a.write_text("Inspect module A.\n", encoding="utf-8")
    brief_b.write_text("Inspect module B.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "work_id": "reserving-release-check",
                "read_only": False,
                "tags": ["read-only"],
                "conversations": [
                    {
                        "slot": "scout-a",
                        "title": "Scout A",
                        "role": "researcher",
                        "brief_path": str(brief_a),
                    },
                    {
                        "slot": "scout-b",
                        "title": "Scout B",
                        "role": "verifier",
                        "brief_path": str(brief_b),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo),
        ops_dir=None,
        dry_run=False,
        work_id="reserving-release-check",
        project_id="test-project-id",
        slot="",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
    )
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        cmd_launch(args)

    on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
    reserving_entries = [
        entry for entry in on_disk.get("conversations", [])
        if isinstance(entry, dict) and entry.get("status") == "reserving"
    ]
    assert not reserving_entries

    # Immediate corrected retry as strictly read-only must not be blocked by stale reserving state.
    # Stub the external ConversationService RPC boundary so the unit test never spawns live conversations.
    from unittest.mock import patch
    from fractalpus.bus import resolve_org_bus

    ob = resolve_org_bus()
    on_disk["read_only"] = True
    manifest_path.write_text(json.dumps(on_disk), encoding="utf-8")
    retry_args = argparse.Namespace(**{**vars(args), "dry_run": True})
    rpc_calls: list[dict[str, object]] = []

    def _fake_create_conv(**kwargs: object) -> tuple[dict[str, str], str]:
        idx = len(rpc_calls) + 1
        rpc_calls.append(dict(kwargs))
        return {"id": f"00000000-0000-0000-0000-00000000000{idx}"}, "gemini-helium-medium"

    with patch.object(ob, "create_full_conversation", side_effect=_fake_create_conv):
        cmd_launch(retry_args)
    assert rpc_calls


def test_parse_python_ast_quiet_does_not_suppress_independent_thread_syntax_warning() -> None:
    from fractalpus.auditor_cells.hard_cap_ast import (
        _AST_SCAN_SENTINEL_FILENAME,
        parse_python_ast_quiet,
    )

    escape_source = 'VALUE = "\\d+\\s+\\w+"'

    def _run_quiet() -> None:
        parse_python_ast_quiet(escape_source)

    def _run_independent_compile() -> None:
        compile("1 is 2", "other_thread.py", "exec")

    with warnings.catch_warnings(record=True) as caught:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_run_quiet) for _ in range(6)]
            futures.append(pool.submit(_run_independent_compile))
            for fut in futures:
                fut.result()

    sentinel_warnings = [
        w for w in caught
        if issubclass(w.category, SyntaxWarning)
        and w.filename == _AST_SCAN_SENTINEL_FILENAME
    ]
    assert not sentinel_warnings

    independent_warnings = [
        w for w in caught
        if issubclass(w.category, SyntaxWarning)
        and w.filename == "other_thread.py"
    ]
    assert independent_warnings


# ---------------------------------------------------------------------------
# Final Polish Pass Items #1-#4: Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


def test_mutation_verifier_is_not_read_only_scout_and_fails_closed(tmp_path: Path) -> None:
    from fractalpus.bus.launch import _READ_ONLY_SCOUT_ROLES

    assert "mutation_verifier" not in _READ_ONLY_SCOUT_ROLES

    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        _enforce_plan_contract_gate(
            repo_root=repo,
            ops_dir=None,
            work_id="mutation-verifier-multi-lane",
            target_paths=[],
            planned_globs=[],
            lane_count=2,
            role="mutation_verifier",
            read_only=None,
            touches_architecture=False,
        )


def test_hydrate_lines_from_full_fails_closed_on_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.intent_archaeology.harvesters.antigravity import _hydrate_lines_from_full

    repo = tmp_path / "target-repo"
    repo.mkdir()
    full_path = tmp_path / "transcript_full.jsonl"
    _write_jsonl(
        full_path,
        [
            {"role": "system", "workspace_root": str(repo)},
            {"role": "user", "content": "Unreachable full record.", "timestamp": "2026-12-28T04:00:00Z"},
        ],
    )

    real_open = Path.open

    def _failing_open(self: Path, *args: object, **kwargs: object):
        if self == full_path:
            raise OSError("simulated read failure")
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", _failing_open)

    hydrated, foreign_turns, foreign_hit = _hydrate_lines_from_full(full_path, {1}, repo)
    assert hydrated == {}
    assert foreign_turns == set()
    assert foreign_hit is True


def test_cmd_launch_one_preserves_read_only_none_when_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    from fractalpus.bus import launch as launch_mod, resolve_org_bus

    repo = tmp_path / "repo"
    (repo / "fractalpus").mkdir(parents=True)
    brief = tmp_path / "brief.md"
    brief.write_text("Inspect repository.\n", encoding="utf-8")

    ob = resolve_org_bus()

    def _raise_rpc_boundary(**_kwargs: object) -> tuple[dict[str, str], str]:
        raise RuntimeError("RPC_BOUNDARY_REACHED")

    monkeypatch.setattr(ob, "create_full_conversation", _raise_rpc_boundary)

    new_organ_paths = ["fractalpus/brand_new_organ/m0.py"]
    args = argparse.Namespace(
        repo_root=str(repo),
        ops_dir=None,
        work_id="launch-one-read-only-none",
        role="researcher",
        brief_file=str(brief),
        tags="",
        level="L2",
        allow_l0_model=False,
        parent_cid="",
        epic="",
        issue="",
        registry_json="",
        auto_role_layer=False,
        no_auto_overlay=True,
        no_central_index=True,
        ignore_disk_guard=True,
        dry_run=False,
        slot="scout-1",
        title="Scout 1",
        project_id="test-project-id",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
        model="",
        owned_glob=new_organ_paths,
        target_paths=new_organ_paths,
        planned_globs=[],
        lane_count=1,
        touches_architecture=False,
        red_handoff=False,
    )
    assert not hasattr(args, "read_only")

    with pytest.raises(RuntimeError, match="RPC_BOUNDARY_REACHED"):
        launch_mod.cmd_launch_one(args)

    args.read_only = False
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        launch_mod.cmd_launch_one(args)


def test_antigravity_falls_back_to_full_when_compact_has_only_non_human_records(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-compact-non-human")
    logs_dir = session_dir / ".system_generated" / "logs"

    _write_jsonl(
        logs_dir / "transcript.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {"role": "assistant", "content": "Assistant-only turn in compact transcript."},
        ],
    )
    _write_jsonl(
        logs_dir / "transcript_full.jsonl",
        [
            {"role": "system", "workspace_root": str(repo)},
            {
                "role": "user",
                "content": "Fallback human prompt recovered from full transcript.",
                "timestamp": "2026-12-28T04:10:00Z",
            },
        ],
    )

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 1
    assert result.skipped_other_repo_sessions == 0
    assert any(
        p.text == "Fallback human prompt recovered from full transcript."
        for p in result.prompts
    )


# ---------------------------------------------------------------------------
# Astra P1 Audit Fixes: Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


def test_antigravity_untruncated_compact_rejects_foreign_workspace_in_full_transcript(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-untruncated-full-foreign")
    logs_dir = session_dir / ".system_generated" / "logs"

    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Untruncated human prompt.", "timestamp": "2026-12-28T05:00:00Z"},
        {"role": "system", "workspace_root": str(foreign)},
    ]
    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Untruncated human prompt.", "timestamp": "2026-12-28T05:00:00Z"},
        {"role": "assistant", "content": "Done."},
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 0
    assert result.skipped_other_repo_sessions == 1
    assert not result.prompts


def test_antigravity_stale_compact_uses_newer_full_transcript_turns(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-stale-compact")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "First human turn.", "timestamp": "2026-12-28T05:01:00Z"},
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "First human turn.", "timestamp": "2026-12-28T05:01:00Z"},
        {"role": "user", "content": "Second newer human turn.", "timestamp": "2026-12-28T05:02:00Z"},
    ]
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert result.matching_sessions == 1
    assert "First human turn." in texts
    assert "Second newer human turn." in texts


def test_antigravity_hydration_rejects_reverse_substring_containment(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-reverse-containment")
    logs_dir = session_dir / ".system_generated" / "logs"

    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "deploy this release"},
    ]
    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Do not deploy this release",
            "truncated_fields": ["content"],
        },
    ]
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert result.matching_sessions == 1
    assert "Do not deploy this release" in texts
    assert "deploy this release" not in texts


def test_cmd_launch_rejects_mutating_roles_with_read_only_tag(tmp_path: Path) -> None:
    import argparse
    from fractalpus.bus.launch import cmd_launch

    repo = tmp_path / "repo"
    repo.mkdir()
    brief_a = tmp_path / "brief_a.md"
    brief_b = tmp_path / "brief_b.md"
    brief_a.write_text("Build feature A.\n", encoding="utf-8")
    brief_b.write_text("Verify mutations on feature A.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "work_id": "mutating-roles-read-only-tag",
                "tags": ["read-only"],
                "conversations": [
                    {
                        "slot": "lane-builder",
                        "title": "Builder Lane",
                        "role": "builder",
                        "brief_path": str(brief_a),
                    },
                    {
                        "slot": "lane-mut-verifier",
                        "title": "Mutation Verifier Lane",
                        "role": "mutation_verifier",
                        "brief_path": str(brief_b),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo),
        ops_dir=None,
        dry_run=True,
        work_id="mutating-roles-read-only-tag",
        project_id="test-project-id",
        slot="",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
    )
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        cmd_launch(args)


# ---------------------------------------------------------------------------
# Astra Audit Pass-Zero Seal: 3 P1 + 3 P2 Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


def test_antigravity_nested_role_substring_does_not_bypass_foreign_workspace_check(
    tmp_path: Path,
) -> None:
    import os

    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-nested-role-foreign")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Untruncated local turn.", "timestamp": "2026-12-28T06:00:00Z"},
    ]
    full_records = [
        {
            "role": "system",
            "workspace_root": str(foreign),
            "metadata": {"role": "assistant", "note": "nested role substring"},
        },
        {"role": "user", "content": "Untruncated local turn.", "timestamp": "2026-12-28T06:00:00Z"},
    ]
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"
    _write_jsonl(full_path, full_records)
    _write_jsonl(compact_path, compact_records)
    os.utime(full_path, (1_700_000_000, 1_700_000_000))
    os.utime(compact_path, (1_700_000_010, 1_700_000_010))

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 0
    assert result.skipped_other_repo_sessions == 1
    assert not result.prompts


def test_antigravity_untruncated_compact_turn_dropped_when_full_record_has_foreign_workspace(
    tmp_path: Path,
) -> None:
    import os

    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-untruncated-foreign-turn")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Local turn should stay.", "timestamp": "2026-12-28T06:01:00Z"},
        {"role": "user", "content": "Foreign turn must drop.", "timestamp": "2026-12-28T06:02:00Z"},
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Local turn should stay.", "timestamp": "2026-12-28T06:01:00Z"},
        {
            "role": "user",
            "content": "Foreign turn must drop.",
            "cwd": str(foreign),
            "timestamp": "2026-12-28T06:02:00Z",
        },
    ]
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"
    _write_jsonl(full_path, full_records)
    _write_jsonl(compact_path, compact_records)
    os.utime(full_path, (1_700_000_000, 1_700_000_000))
    os.utime(compact_path, (1_700_000_010, 1_700_000_010))

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert result.matching_sessions == 1
    assert "Local turn should stay." in texts
    assert "Foreign turn must drop." not in texts


def test_cmd_launch_multi_lane_omitted_read_only_requires_plan_contract(tmp_path: Path) -> None:
    import argparse
    from fractalpus.bus.launch import cmd_launch

    repo = tmp_path / "repo"
    repo.mkdir()
    brief_a = tmp_path / "brief_scout_a.md"
    brief_b = tmp_path / "brief_scout_b.md"
    brief_a.write_text("Scout lane A.\n", encoding="utf-8")
    brief_b.write_text("Scout lane B.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest_omitted_ro.json"
    manifest_path.write_text(
        json.dumps(
            {
                "work_id": "multi-lane-omitted-read-only",
                "conversations": [
                    {
                        "slot": "scout-a",
                        "title": "Scout A",
                        "role": "researcher",
                        "brief_path": str(brief_a),
                    },
                    {
                        "slot": "scout-b",
                        "title": "Scout B",
                        "role": "skeptic",
                        "brief_path": str(brief_b),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    args = argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo),
        ops_dir=None,
        dry_run=True,
        work_id="multi-lane-omitted-read-only",
        project_id="test-project-id",
        slot="",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
    )
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        cmd_launch(args)


def test_antigravity_falls_back_to_full_when_compact_has_zero_workspace_metadata(
    tmp_path: Path,
) -> None:
    import os

    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-compact-no-ws")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "assistant", "content": "No workspace metadata in compact."},
        {"role": "user", "content": "Recover via full workspace metadata.", "timestamp": "2026-12-28T06:03:00Z"},
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {"role": "user", "content": "Recover via full workspace metadata.", "timestamp": "2026-12-28T06:03:00Z"},
    ]
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"
    _write_jsonl(full_path, full_records)
    _write_jsonl(compact_path, compact_records)
    os.utime(full_path, (1_700_000_000, 1_700_000_000))
    os.utime(compact_path, (1_700_000_020, 1_700_000_020))

    result = harvest_antigravity(repo, roots=[brain_root])
    assert result.matching_sessions == 1
    assert any(p.text == "Recover via full workspace metadata." for p in result.prompts)


def test_antigravity_hydrated_prompt_id_stable_across_compact_mtime_changes(
    tmp_path: Path,
) -> None:
    import os

    repo = tmp_path / "target-repo"
    repo.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-stable-hydrated-pid")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Hydrated prompt...",
            "truncated_fields": ["content"],
        },
    ]
    full_records = [
        {"role": "system", "workspace_root": str(repo)},
        {
            "role": "user",
            "content": "Hydrated prompt with full details and no explicit timestamp.",
        },
    ]
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"
    _write_jsonl(full_path, full_records)
    _write_jsonl(compact_path, compact_records)
    os.utime(full_path, (1_700_000_000, 1_700_000_000))
    os.utime(compact_path, (1_700_000_010, 1_700_000_010))

    res_first = harvest_antigravity(repo, roots=[brain_root])
    assert len(res_first.prompts) == 1
    pid_first = res_first.prompts[0].prompt_id

    os.utime(compact_path, (1_700_000_500, 1_700_000_500))
    res_second = harvest_antigravity(repo, roots=[brain_root])
    assert len(res_second.prompts) == 1
    pid_second = res_second.prompts[0].prompt_id

    assert pid_first == pid_second


def test_cmd_launch_single_lane_omitted_read_only_preserves_none_parity(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    receipt = _enforce_plan_contract_gate(
        repo_root=repo,
        ops_dir=None,
        work_id="single-lane-omitted-ro",
        target_paths=["fractalpus/bus/launch.py"],
        planned_globs=["fractalpus/bus/launch.py"],
        lane_count=1,
        role="researcher",
        read_only=None,
        touches_architecture=False,
    )
    assert receipt["ok"] is True


# ---------------------------------------------------------------------------
# Final 2 P1 Fixes on 27e0ef86: Regression Tests (Issue #3606)
# ---------------------------------------------------------------------------


def test_antigravity_misaligned_blank_lines_in_full_transcript_rejects_foreign_turn(
    tmp_path: Path,
) -> None:
    import os

    repo = tmp_path / "target-repo"
    foreign = tmp_path / "foreign-repo"
    repo.mkdir()
    foreign.mkdir()
    brain_root = tmp_path / "brain"
    session_dir = _make_session_dir(brain_root, "sess-misaligned-blank-lines")
    logs_dir = session_dir / ".system_generated" / "logs"

    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"

    compact_path.write_text(
        json.dumps({"role": "system", "workspace_root": str(repo)})
        + "\n"
        + json.dumps({"role": "user", "content": "User B foreign turn.", "timestamp": "2026-12-28T07:00:00Z"})
        + "\n",
        encoding="utf-8",
    )
    full_path.write_text(
        json.dumps({"role": "system", "workspace_root": str(repo)})
        + "\n\n"
        + json.dumps(
            {
                "role": "user",
                "content": "User B foreign turn.",
                "cwd": str(foreign),
                "timestamp": "2026-12-28T07:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(full_path, (1_700_000_000, 1_700_000_000))
    os.utime(compact_path, (1_700_000_010, 1_700_000_010))

    result = harvest_antigravity(repo, roots=[brain_root])
    texts = {p.text for p in result.prompts}
    assert "User B foreign turn." not in texts
    assert not result.prompts


def test_cmd_launch_retries_preflight_when_role_or_owned_globs_changes_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import argparse
    from fractalpus.bus.launch import cmd_launch

    repo = tmp_path / "repo"
    repo.mkdir()
    brief_a = tmp_path / "brief_concurrent_a.md"
    brief_b = tmp_path / "brief_concurrent_b.md"
    brief_a.write_text("Inspect module A.\n", encoding="utf-8")
    brief_b.write_text("Inspect module B.\n", encoding="utf-8")
    manifest_path = tmp_path / "manifest_concurrent.json"
    initial_manifest = {
        "work_id": "concurrent-role-globs-retry",
        "read_only": True,
        "conversations": [
            {
                "slot": "lane-a",
                "title": "Lane A",
                "role": "researcher",
                "owned_globs": [],
                "brief_path": str(brief_a),
            },
            {
                "slot": "lane-b",
                "title": "Lane B",
                "role": "researcher",
                "owned_globs": [],
                "brief_path": str(brief_b),
            },
        ],
    }
    manifest_path.write_text(json.dumps(initial_manifest), encoding="utf-8")

    real_read_text = Path.read_text
    mutated = False

    def _mutate_manifest_during_preflight(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal mutated
        text = real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]
        if self == brief_a and not mutated:
            mutated = True
            updated = json.loads(real_read_text(manifest_path, encoding="utf-8"))
            updated["conversations"][0]["role"] = "builder"
            updated["conversations"][0]["owned_globs"] = ["src/a.py"]
            manifest_path.write_text(json.dumps(updated), encoding="utf-8")
        return text

    monkeypatch.setattr(Path, "read_text", _mutate_manifest_during_preflight)

    args = argparse.Namespace(
        manifest=str(manifest_path),
        repo_root=str(repo),
        ops_dir=None,
        dry_run=True,
        work_id="concurrent-role-globs-retry",
        project_id="test-project-id",
        slot="",
        shifts_dir=None,
        no_gh_issue=True,
        allow_peer_takeover=False,
    )
    with pytest.raises(RuntimeError, match="PLAN_CONTRACT_REQUIRED"):
        cmd_launch(args)
    assert mutated is True
