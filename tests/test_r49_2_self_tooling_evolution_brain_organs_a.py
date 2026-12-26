"""Behavioral tests for R49-2 self-tooling evolution brain organs (part A).

Covers:
1. fractalpus.cognitive_profiler.profile_repo_cognitive_state
2. fractalpus.library_compressor.compress_repo_trajectories
3. fractalpus.invention_synthesizer.synthesize_repo_inventions
4. End-to-end pipeline chaining all 3 organs on a single temporary repo
5. Empty-repo / no-repetition honest effective=False edge cases
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.autophagy import score_organ_roi_from_ledger
from fractalpus.capability_discovery import _read_ledger_summary_fast
from fractalpus.cognitive_profiler import profile_repo_cognitive_state
from fractalpus.invention_synthesizer import synthesize_repo_inventions
from fractalpus.library_compressor import compress_repo_trajectories
from fractalpus.octopus_brain import (
    ORGAN_CAPABILITY_IDS,
    read_ledger_events,
    run_self_tooling_cycle,
    summarize_organ_ledger,
)

REQUIRED_CANDIDATE_KEYS = {
    "candidate_id",
    "name",
    "description",
    "kind",
    "steps",
    "command_template",
    "target_paths",
    "touches_network",
    "destructive",
    "requires_auth",
    "estimated_ms_saved",
    "estimated_tokens_saved",
    "source_primitive_id",
}


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _read_ledger_events(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _populate_sample_repo(root: Path) -> Path:
    """Create a realistic temporary repo with stack markers, traces, scars, and trajectories."""
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample-pkg"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "engine.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (root / "pkg" / "untested_helper.py").write_text(
        "def helper():\n    return 2\n", encoding="utf-8"
    )
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_engine.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )

    ops_dir = root / ".ops"
    _write_jsonl(
        ops_dir / "cognitive_traces.jsonl",
        [
            {
                "event_type": "tool_call",
                "tool_name": "run_command",
                "signature": "sig_pytest_timeout",
                "status": "bailout",
                "duration_ms": 1200,
                "ts_utc": "2026-01-01T00:00:00Z",
            },
            {
                "event_type": "tool_call",
                "tool_name": "run_command",
                "signature": "sig_pytest_timeout",
                "status": "error",
                "duration_ms": 950,
                "ts_utc": "2026-01-01T00:01:00Z",
            },
            {
                "event_type": "tool_call",
                "tool_name": "run_command",
                "signature": "sig_lint_ok",
                "status": "ok",
                "duration_ms": 150,
                "ts_utc": "2026-01-01T00:02:00Z",
            },
        ],
    )
    _write_jsonl(
        ops_dir / "scars.jsonl",
        [
            {
                "id": "scar_timeout_1",
                "signature": "sig_pytest_timeout",
                "status": "open",
                "reason": "Flaky subprocess timeout on Windows",
            },
            {
                "id": "scar_import_2",
                "signature": "sig_circular_import",
                "status": "open",
                "reason": "Circular import between pkg modules",
            },
        ],
    )
    _write_jsonl(
        ops_dir / "trajectories.jsonl",
        [
            {
                "task_id": "task_1",
                "steps": [
                    "pytest tests/test_alpha.py -q",
                    "ruff check src/alpha.py",
                ],
            },
            {
                "task_id": "task_2",
                "steps": [
                    "pytest tests/test_beta.py -q",
                    "ruff check src/beta.py",
                ],
            },
            {
                "task_id": "task_3",
                "steps": [
                    "pytest tests/test_gamma.py -q",
                    "ruff check src/gamma.py",
                ],
            },
        ],
    )
    return root


def test_profile_repo_cognitive_state_real_repo(tmp_path: Path) -> None:
    repo = _populate_sample_repo(tmp_path)

    result = profile_repo_cognitive_state(repo, execution_id="exec_prof_1")

    assert result["organ"] == "cognitive_profiler"
    assert result["execution_id"] == "exec_prof_1"
    assert result["effective"] is True
    assert result["trace_count"] == 3
    assert result["scar_count"] == 2
    assert result["tokens_saved_est"] > 0
    assert result["ms_saved"] > 0
    assert result["ledger_events_emitted"] == 2

    idioms = result["stack_idioms"]
    assert "python:pyproject" in idioms
    assert "pytest:tests_dir" in idioms

    hotspots = result["failure_hotspots"]
    assert len(hotspots) >= 2
    top = hotspots[0]
    assert top["signature"] == "sig_pytest_timeout"
    assert top["severity"] == "high"
    assert top["count"] == 3  # 2 failed traces + 1 open scar

    blindspot_kinds = {b["kind"] for b in result["blindspots"]}
    assert "unresolved_scars" in blindspot_kinds
    assert "high_failure_unguarded_signature" in blindspot_kinds
    assert "untested_modules" in blindspot_kinds
    assert "missing_ci_config" in blindspot_kinds

    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger_path)
    stages = [e["stage"] for e in events]
    assert stages == ["invoked", "effective"]
    assert all(e["capability_id"] == "cognitive_profiler" for e in events)
    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] == 1
    assert summary["effective"] == 1


def test_compress_repo_trajectories_extracts_and_persists(tmp_path: Path) -> None:
    repo = _populate_sample_repo(tmp_path)

    result = compress_repo_trajectories(repo, execution_id="exec_comp_1")

    assert result["organ"] == "library_compressor"
    assert result["effective"] is True
    assert result["primitive_count"] >= 1
    assert result["trajectories_analyzed"] >= 3
    assert result["tokens_saved_est"] > 0
    assert result["ms_saved"] > 0

    persisted_path = Path(result["persisted_path"])
    assert persisted_path == repo / ".ops" / "octopus_tools" / "compressed_primitives.json"
    assert persisted_path.is_file()

    persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
    assert persisted["organ"] == "library_compressor"
    assert persisted["primitive_count"] == result["primitive_count"]
    assert len(persisted["primitives"]) == result["primitive_count"]

    # Confirm at least one parameterized DreamCoder-style primitive was extracted
    parameterized = [p for p in result["primitives"] if p.get("parameters")]
    assert parameterized, f"Expected parameterized primitives, got: {result['primitives']}"
    prim = parameterized[0]
    assert prim["occurrences"] >= 2
    assert any("{" in step and "}" in step for step in prim["steps"])
    assert prim["tokens_saved_est"] > 0
    assert prim["ms_saved"] > 0

    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    events = _read_ledger_events(ledger_path)
    assert [e["stage"] for e in events] == ["invoked", "effective"]
    assert all(e["capability_id"] == "library_compressor" for e in events)
    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] == 1
    assert summary["effective"] == 1


def test_synthesize_repo_inventions_direct_and_file_loading(tmp_path: Path) -> None:
    repo = tmp_path / "synth_repo"
    repo.mkdir(parents=True)

    # 1. Direct primitives + profile hotspots/languages
    direct_primitives = [
        {
            "primitive_id": "cprim_local_pytest",
            "name": "local_pytest_runner",
            "steps": ["pytest {path_0} -q", "ruff check {path_0}"],
            "target_paths": ["tests/test_engine.py"],
            "occurrences": 3,
            "tokens_saved_est": 120,
            "ms_saved": 45.0,
        }
    ]
    profile = {
        "hotspots": [
            {
                "path": "fractalpus/core.py",
                "command": "python -m pytest -q tests/test_core.py",
                "estimated_ms_saved": 180.0,
                "estimated_tokens_saved": 250,
            }
        ],
        "languages": ["python"],
    }

    direct_result = synthesize_repo_inventions(
        repo,
        profile=profile,
        primitives=direct_primitives,
        execution_id="exec_synth_direct",
    )

    assert direct_result["organ"] == "invention_synthesizer"
    assert direct_result["effective"] is True
    assert direct_result["candidate_count"] >= 3  # 1 primitive + 1 hotspot + 1 python stack
    assert direct_result["tokens_saved_est"] > 0
    assert direct_result["ms_saved"] > 0

    for cand in direct_result["candidates"]:
        assert REQUIRED_CANDIDATE_KEYS.issubset(cand.keys())
        assert cand["kind"] in {"smartscript", "local_tool"}
        assert isinstance(cand["steps"], list) and len(cand["steps"]) >= 1
        assert isinstance(cand["touches_network"], bool)
        assert isinstance(cand["destructive"], bool)
        assert isinstance(cand["requires_auth"], bool)
        assert cand["estimated_ms_saved"] > 0
        assert cand["estimated_tokens_saved"] > 0
        assert cand["source_primitive_id"]

    # Local pytest/ruff candidate must be completely safe
    local_cand = next(
        c for c in direct_result["candidates"] if c["source_primitive_id"] == "cprim_local_pytest"
    )
    assert local_cand["touches_network"] is False
    assert local_cand["destructive"] is False
    assert local_cand["requires_auth"] is False

    # 2. Load primitives from .ops/octopus_tools/compressed_primitives.json when primitives=None
    prim_file = repo / ".ops" / "octopus_tools" / "compressed_primitives.json"
    prim_file.parent.mkdir(parents=True, exist_ok=True)
    prim_file.write_text(
        json.dumps(
            {
                "primitives": [
                    {
                        "primitive_id": "cprim_net_deploy",
                        "name": "publish_release",
                        "command_template": "curl -s https://example.com/api && gh release create v1",
                    },
                    {
                        "primitive_id": "cprim_destructive_clean",
                        "name": "hard_reset_clean",
                        "command_template": "git reset --hard HEAD && rm -rf build/",
                    },
                    {
                        "primitive_id": "cprim_auth_login",
                        "name": "registry_login",
                        "command_template": "tool login --token $API_TOKEN",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded_result = synthesize_repo_inventions(
        repo,
        primitives=None,
        execution_id="exec_synth_loaded",
    )
    assert loaded_result["effective"] is True
    assert loaded_result["candidate_count"] == 3

    by_src = {c["source_primitive_id"]: c for c in loaded_result["candidates"]}
    assert by_src["cprim_net_deploy"]["touches_network"] is True
    assert by_src["cprim_net_deploy"]["destructive"] is False
    assert by_src["cprim_destructive_clean"]["destructive"] is True
    assert by_src["cprim_destructive_clean"]["touches_network"] is False
    assert by_src["cprim_auth_login"]["requires_auth"] is True
    assert by_src["cprim_auth_login"]["destructive"] is False

    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] == 2
    assert summary["effective"] == 2


def test_end_to_end_three_organ_pipeline(tmp_path: Path) -> None:
    repo = _populate_sample_repo(tmp_path)

    prof = profile_repo_cognitive_state(repo, execution_id="e2e_prof")
    comp = compress_repo_trajectories(repo, execution_id="e2e_comp")
    synth = synthesize_repo_inventions(
        repo,
        profile=prof,
        primitives=None,  # loads compressed_primitives.json written by comp
        execution_id="e2e_synth",
    )

    assert prof["effective"] is True
    assert comp["effective"] is True
    assert synth["effective"] is True

    assert prof["tokens_saved_est"] > 0 and prof["ms_saved"] > 0
    assert comp["tokens_saved_est"] > 0 and comp["ms_saved"] > 0
    assert synth["tokens_saved_est"] > 0 and synth["ms_saved"] > 0

    ledger_path = repo / ".ops" / "capability_ledger.jsonl"
    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] == 3
    assert summary["effective"] == 3

    events = _read_ledger_events(ledger_path)
    invoked_caps = {e["capability_id"] for e in events if e.get("stage") == "invoked"}
    effective_caps = {e["capability_id"] for e in events if e.get("stage") == "effective"}
    expected_caps = {"cognitive_profiler", "library_compressor", "invention_synthesizer"}
    assert invoked_caps == effective_caps == expected_caps
    for result in (prof, comp, synth):
        invocation, success = [e for e in events if e["capability_id"] == result["organ"]]
        assert success["parent_event_id"] == invocation["event_id"]
        assert success["execution_id"] == invocation["execution_id"]
        for key in ("tokens_saved_est", "ms_saved"):
            assert invocation["detail"][key] == 0
            assert success["detail"][key] == result[key]


def test_empty_repo_and_no_repetition_honest_ineffective(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir(parents=True)

    # 1. cognitive_profiler on empty repo
    prof = profile_repo_cognitive_state(empty_repo, execution_id="empty_prof")
    assert prof["effective"] is False
    assert prof["tokens_saved_est"] == 0
    assert prof["ms_saved"] == 0.0

    # 2. library_compressor on repo with only non-repeating unique steps
    _write_jsonl(
        empty_repo / ".ops" / "trajectories.jsonl",
        [
            {"task_id": "u1", "steps": ["echo alpha"]},
            {"task_id": "u2", "steps": ["python --version"]},
            {"task_id": "u3", "steps": ["git status"]},
        ],
    )
    comp = compress_repo_trajectories(empty_repo, execution_id="empty_comp")
    assert comp["effective"] is False
    assert comp["primitive_count"] == 0
    assert comp["tokens_saved_est"] == 0
    assert comp["ms_saved"] == 0.0

    # 3. invention_synthesizer with zero primitives and empty profile
    synth = synthesize_repo_inventions(
        empty_repo,
        profile=None,
        primitives=None,
        execution_id="empty_synth",
    )
    assert synth["effective"] is False
    assert synth["candidate_count"] == 0
    assert synth["tokens_saved_est"] == 0
    assert synth["ms_saved"] == 0.0

    ledger_path = empty_repo / ".ops" / "capability_ledger.jsonl"
    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] == 3
    assert summary["effective"] == 0

    events = _read_ledger_events(ledger_path)
    assert len(events) == 3
    assert all(e["stage"] == "invoked" for e in events)


def test_cycle_records_one_wave_from_supplied_inputs_and_profile(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    trajectory = {"steps": ["review_widget --summary"]}
    _write_jsonl(tmp_path / ".ops" / "trajectories.jsonl", [trajectory])
    outcome = {
        "candidate_id": "widget",
        "ok": True,
        "fitness": 0.95,
        "e_value": 1000,
        "tokens_saved_est": 51,
        "ms_saved": 10.5,
    }
    report = run_self_tooling_cycle(
        tmp_path,
        trajectories=[trajectory, trajectory],
        outcomes=[outcome],
        execution_id="widget-wave",
    )
    organs = report["organs"]
    compression = organs["library_compressor"]
    assert compression["trajectories_analyzed"] == 2
    (primitive,) = compression["primitives"]
    assert primitive["occurrences"] == 2
    candidates = organs["invention_synthesizer"]["candidates"]
    assert {c["source_primitive_id"] for c in candidates} == {
        primitive["primitive_id"], "profile_stack_python_pyproject"
    }
    assert {c["candidate_id"] for c in report["pending_approval"]} == {
        c["candidate_id"] for c in candidates
    }
    assert report["promoted"] == []
    assert organs["map_elites"]["inserted"] == 1
    assert organs["evolution"]["evaluated"] == 1
    (winner,) = organs["evolution"]["promoted_strategies"]
    assert winner["candidate_id"] == "widget"
    assert "autophagy" not in organs["autophagy"]["organ_scores"]

    events = read_ledger_events(tmp_path)
    assert len(events) == 2 * len(ORGAN_CAPABILITY_IDS)
    assert {e["execution_id"] for e in events} == {"widget-wave"}
    for name in ORGAN_CAPABILITY_IDS:
        invoked, effective = [e for e in events if e["capability_id"] == name]
        assert (invoked["state"], effective["state"]) == ("invoked", "effective")
        assert effective["parent_event_id"] == invoked["event_id"]
        assert report["ledger_summary"][name]["observation_waves"] == 1
    for key in ("tokens_saved_est", "ms_saved"):
        expected = organs["cognitive_profiler"][key] + compression[key] + outcome[key]
        assert sum(e["detail"][key] for e in events) == expected
        assert organs["autophagy"][key] == expected


def test_empty_cycles_never_turn_invocations_into_successes(tmp_path: Path) -> None:
    for wave in ("first", "second"):
        report = run_self_tooling_cycle(tmp_path, execution_id=wave)
        assert all(result["effective"] is False for result in report["organs"].values())
        events = [e for e in read_ledger_events(tmp_path) if e["execution_id"] == wave]
        assert len(events) == len(ORGAN_CAPABILITY_IDS)
        assert {e["capability_id"] for e in events} == set(ORGAN_CAPABILITY_IDS)
        assert all(e["state"] == "invoked" for e in events)
        assert all(s["effective"] == 0 for s in report["ledger_summary"].values())


def test_legacy_invoked_savings_are_not_credited_again(tmp_path: Path) -> None:
    rows = [
        {
            "capability_id": "library_compressor",
            "state": state,
            "execution_id": "once",
            "detail": {"tokens_saved_est": 19, "ms_saved": 6.5},
        }
        for state in ("invoked", "effective")
    ]
    _write_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl", rows)
    summary = summarize_organ_ledger(tmp_path)["library_compressor"]
    roi = score_organ_roi_from_ledger(tmp_path, emit_ledger=False)
    assert summary["tokens_saved_est"] == roi["tokens_saved_est"] == 19
    assert summary["ms_saved"] == roi["ms_saved"] == 6.5


def test_no_credit_for_replaying_an_existing_archive(tmp_path: Path) -> None:
    winning = {
        "candidate_id": "winner",
        "ok": True,
        "fitness": 0.95,
        "e_value": 1000,
        "tokens_saved_est": 100,
        "ms_saved": 12.5,
    }
    run_self_tooling_cycle(tmp_path, outcomes=[winning], execution_id="initial")
    report = run_self_tooling_cycle(tmp_path, outcomes=[], execution_id="replay")
    evolution = report["organs"]["evolution"]
    assert evolution["evaluated"] == 1
    assert evolution["effective"] is False
    assert evolution["tokens_saved_est"] == evolution["ms_saved"] == 0
    assert [
        e["state"] for e in read_ledger_events(tmp_path) if e["execution_id"] == "replay"
    ] == ["invoked"] * len(ORGAN_CAPABILITY_IDS)
    summary = report["ledger_summary"]
    assert sum(v["tokens_saved_est"] for v in summary.values()) == 100
    assert sum(v["ms_saved"] for v in summary.values()) == 12.5
