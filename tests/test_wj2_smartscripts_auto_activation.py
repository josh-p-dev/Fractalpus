"""Behavioral tests for SmartScripts auto-activation, consent, and honesty rails.

Pure-Python, zero-network tests using ``tmp_path`` fixtures only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from fractalpus.smartscripts.adhoc_interceptor import (
    build_interception_decision_receipt,
    clear_health_cache,
    distill_intercepted_trajectories,
    evaluate_shell_command,
    get_auto_activate_state,
)
from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition
from fractalpus.smartscripts.port_graph import PackPortNode, PortSpec
from fractalpus.smartscripts.project_bootstrap import (
    build_smartscripts_consent_notice,
    ensure_project_smartscripts,
    get_smartscripts_auto_activate_state,
    is_smartscripts_auto_activate_enabled,
    record_smartscripts_auto_activate_choice,
)

_WIN_ABS_PATH_RE = re.compile(r"(?i)[a-z]:[\\/]+")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^/]+/")


def _write_ops_config(repo_root: Path, payload: dict[str, object]) -> Path:
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return cfg_path


def _make_minimal_python_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample-repo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    return repo


def _minimal_compose_catalog() -> list[PackPortNode]:
    return [
        PackPortNode(
            pack_id="diff_reader",
            name="Diff Reader",
            category="git",
            description="produce git diff from repository",
            tags=("git", "diff"),
            consumes=(),
            produces=(PortSpec(port="diff", schema_type="GitDiff"),),
            estimated_cost_usd=0.0,
            estimated_latency_ms=5.0,
        ),
        PackPortNode(
            pack_id="pr_summarizer",
            name="PR Summarizer",
            category="review",
            description="summarize git diff into a pr summary",
            tags=("pr", "summary", "review"),
            consumes=(PortSpec(port="diff", schema_type="GitDiff"),),
            produces=(PortSpec(port="summary", schema_type="PrSummary"),),
            estimated_cost_usd=0.0,
            estimated_latency_ms=5.0,
        ),
    ]


@pytest.fixture(autouse=True)
def _reset_interceptor_cache() -> None:
    clear_health_cache()


# ---------------------------------------------------------------------------
# 1. project_bootstrap.py
# ---------------------------------------------------------------------------


def test_ensure_project_smartscripts_seeds_portable_packs_and_index(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)

    result = ensure_project_smartscripts(repo)

    assert result["status"] == "seeded"
    assert result["cached"] is False
    assert "python" in result["stacks"]
    assert result["seeded_packs"]

    index_path = repo / ".ops" / "smartscripts" / "capability_index.json"
    assert index_path.is_file()
    raw_index = index_path.read_text(encoding="utf-8")
    assert not _WIN_ABS_PATH_RE.search(raw_index)
    assert not _POSIX_HOME_RE.search(raw_index)

    for pack_id in result["seeded_packs"]:
        pack_path = repo / ".ops" / "smartscripts" / f"{pack_id}.smartscript.json"
        assert pack_path.is_file()
        raw_pack = pack_path.read_text(encoding="utf-8")
        assert not _WIN_ABS_PATH_RE.search(raw_pack)
        assert not _POSIX_HOME_RE.search(raw_pack)


def test_ensure_project_smartscripts_repeat_call_is_idempotent_noop(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)

    first = ensure_project_smartscripts(repo)
    second = ensure_project_smartscripts(repo)

    assert first["status"] == "seeded"
    assert second["status"] == "noop"
    assert second["cached"] is True
    assert second["fingerprint"] == first["fingerprint"]
    assert second["seeded_packs"] == first["seeded_packs"]


def test_auto_activate_choice_persists_and_updates_consent_notice(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)

    # Unset state
    assert get_smartscripts_auto_activate_state(repo) is None
    assert is_smartscripts_auto_activate_enabled(repo) is False
    assert build_smartscripts_consent_notice(repo) != ""

    # Opt in
    record_smartscripts_auto_activate_choice(repo, True)
    assert get_smartscripts_auto_activate_state(repo) is True
    assert is_smartscripts_auto_activate_enabled(repo) is True
    assert build_smartscripts_consent_notice(repo) == ""

    # Opt out
    record_smartscripts_auto_activate_choice(repo, False)
    assert get_smartscripts_auto_activate_state(repo) is False
    assert is_smartscripts_auto_activate_enabled(repo) is False
    assert build_smartscripts_consent_notice(repo) == ""


# ---------------------------------------------------------------------------
# 2. adhoc_interceptor.py
# ---------------------------------------------------------------------------


def test_interceptor_get_auto_activate_state_tri_state(tmp_path: Path) -> None:
    repo = tmp_path / "tri_state_repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    assert get_auto_activate_state(ops_dir) is None

    _write_ops_config(repo, {"smartscripts": {"auto_activate": True}})
    assert get_auto_activate_state(ops_dir) is True

    _write_ops_config(repo, {"smartscripts": {"auto_activate": False}})
    assert get_auto_activate_state(ops_dir) is False


def test_evaluate_shell_command_respects_auto_activate_false(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)
    _write_ops_config(repo, {"smartscripts": {"auto_activate": False}})

    decision = evaluate_shell_command(
        "python -c 'print(1)'",
        ws_root=repo,
        ops_dir=repo / ".ops",
        env={},
        write_ledger=False,
    )

    assert decision.mode == "off"
    assert decision.action == "allow"


def test_evaluate_shell_command_activates_when_true_and_fails_open(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)
    ops_dir = repo / ".ops"

    # Missing config -> fails open (allows command)
    missing_decision = evaluate_shell_command(
        "python -c 'print(1)'",
        ws_root=repo,
        ops_dir=ops_dir,
        env={},
        write_ledger=False,
    )
    assert missing_decision.action == "allow"

    # Corrupt config -> fails open (allows command)
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text("{corrupt json", encoding="utf-8")
    clear_health_cache()
    corrupt_decision = evaluate_shell_command(
        "python -c 'print(1)'",
        ws_root=repo,
        ops_dir=ops_dir,
        env={},
        write_ledger=False,
    )
    assert corrupt_decision.action == "allow"

    # Explicit auto_activate: true -> non-"off" mode, still fails open without healthy SmartScripts
    _write_ops_config(repo, {"smartscripts": {"auto_activate": True}})
    clear_health_cache()
    active_decision = evaluate_shell_command(
        "python -c 'print(1)'",
        ws_root=repo,
        ops_dir=ops_dir,
        env={},
        write_ledger=False,
    )
    assert active_decision.mode != "off"
    assert active_decision.action == "allow"


def test_distill_intercepted_trajectories_without_live_outcomes_stays_honest(
    tmp_path: Path,
) -> None:
    commands = [
        "pytest -q tests/unit",
        "pytest -q tests/unit",
        "pytest -q tests/unit",
    ]

    result = distill_intercepted_trajectories(
        commands,
        workflow_name="unit_check",
        store_dir=tmp_path / "distill_store",
        min_support=2,
    )

    effect = result["decision_effect"]
    assert effect["provenance"] == "dry_run"
    assert effect["claimed_state"] == "INVOKED"
    assert effect["behavioral_delta"]["changed"] is False
    assert result["replay_verified"] is False
    assert result["compiled_dag"] is None


def test_build_interception_decision_receipt_without_consumer_is_dry_run() -> None:
    receipt = build_interception_decision_receipt(
        action="deny",
        rule_id="test_rule",
        target_id="ship-and-verify",
        replacement_command="fractalpus smartscript run ship-and-verify",
        mode="enforce",
        estimated_tokens_saved=120,
    )

    effect = receipt["decision_effect"]
    assert effect["provenance"] == "dry_run"
    assert effect["claimed_state"] == "INVOKED"
    assert effect["estimated_savings"]["estimated"] is True
    assert effect["behavioral_delta"]["changed"] is False


# ---------------------------------------------------------------------------
# 3. autonomic_compose_hook.py
# ---------------------------------------------------------------------------


def test_suggest_composition_returns_none_when_auto_activate_false(tmp_path: Path) -> None:
    repo = _make_minimal_python_repo(tmp_path)
    _write_ops_config(repo, {"smartscripts": {"auto_activate": False}})

    suggestion = suggest_composition(
        "read git diff and then write pr summary",
        catalog=_minimal_compose_catalog(),
        repo_root=repo,
    )

    assert suggestion is None


def test_suggest_composition_returns_honest_metadata_when_auto_activate_true(
    tmp_path: Path,
) -> None:
    repo = _make_minimal_python_repo(tmp_path)
    _write_ops_config(repo, {"smartscripts": {"auto_activate": True}})

    suggestion = suggest_composition(
        "read git diff and then write pr summary",
        catalog=_minimal_compose_catalog(),
        repo_root=repo,
    )

    assert suggestion is not None
    assert suggestion["provenance"] == "suggestion_only"
    assert suggestion["savings_estimated"] is True
    assert suggestion["auto_activate"] is True
    assert suggestion["tier_used"] == "s0"
    assert os.path.isabs(str(repo))
