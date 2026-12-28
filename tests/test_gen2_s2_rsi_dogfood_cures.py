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
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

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
            warnings.simplefilter("always", SyntaxWarning)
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
    _write_jsonl(logs_dir / "transcript.jsonl", compact_records)
    _write_jsonl(logs_dir / "transcript_full.jsonl", full_records)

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
                        "role": "researcher",
                        "brief_path": str(brief_a),
                    },
                    {
                        "slot": "scout-b",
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
        project_id="",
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
        warnings.simplefilter("always", SyntaxWarning)
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(ext, sample_source) for ext in extractors for _ in range(4)]
            for fut in futures:
                fut.result()

        ast_syntax_warnings = [w for w in caught if issubclass(w.category, SyntaxWarning)]
        assert not ast_syntax_warnings

        has_always_syntax_filter = any(
            entry[0] == "always" and entry[2] is SyntaxWarning
            for entry in warnings.filters
        )
        assert has_always_syntax_filter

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
