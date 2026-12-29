"""Crucible behavioral tests for ``fractalpus frontier-replay``.

Covers:
1. Unconditional CLI registration, discovery, help text, status contract,
   DecisionContractV1/DecisionEffectV1 emission, missing-module error handling,
   argument/state validation, and graceful status inspection.
2. Full end-to-end subprocess tests when both sibling F11 organ modules
   (``hippocampal_replay_index`` and ``auto_retraction_engine``) are installed.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands import frontier_memory_replay_cmd as cmd_mod

_MOD_REPLAY_INDEX = "fractalpus.stigmergic_board.hippocampal_replay_index"
_MOD_AUTO_RETRACTION = "fractalpus.consolidation.auto_retraction_engine"

_REPLAY_AVAILABLE = importlib.util.find_spec(_MOD_REPLAY_INDEX) is not None
_RETRACTION_AVAILABLE = importlib.util.find_spec(_MOD_AUTO_RETRACTION) is not None
_BOTH_AVAILABLE = _REPLAY_AVAILABLE and _RETRACTION_AVAILABLE


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m fractalpus.cli frontier-replay ...`` in a subprocess."""
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "frontier-replay", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _invoke_inproc(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    """Parse and execute ``cmd_mod.cmd_frontier_memory_replay`` in-process."""
    import argparse

    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="cmd")
    cmd_mod.register_parser(sub)
    ns = root.parse_args(["frontier-replay", *args])
    rc = cmd_mod.cmd_frontier_memory_replay(ns)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. Unconditional tests (must pass without sibling F11 modules)
# ---------------------------------------------------------------------------


def test_command_spec_registration_and_discovery() -> None:
    spec = get_command_spec("frontier-replay")
    assert spec is not None
    assert spec.name == "frontier-replay"
    assert spec.group == "frontier"
    assert callable(spec.register_parser)
    assert callable(spec.handler)
    assert cmd_mod.COMMAND_SPEC.name == "frontier-replay"
    assert cmd_mod.COMMAND_SPEC.group == "frontier"


def test_cli_help_lists_all_subcommands() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for subcmd in ("replay", "retract", "blast-radius", "verify", "status"):
        assert subcmd in proc.stdout


def test_cli_status_json_contract() -> None:
    proc = _run_cli("status", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "status"
    assert payload["total_organs"] == 2
    assert isinstance(payload["available_count"], int)
    assert 0 <= payload["available_count"] <= 2
    organs = payload["organs"]
    assert "hippocampal_replay_index" in organs
    assert "auto_retraction_engine" in organs


def test_decision_contract_and_effect_emission(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorded: list[dict[str, Any]] = []

    def _fake_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        recorded.append({"args": args, **kwargs})
        return {"ok": True}

    import fractalpus.octopus_ledger.emitter as emitter_mod

    monkeypatch.setattr(emitter_mod, "record_organ_activation", _fake_record)

    rc, out, _ = _invoke_inproc(["status", "--json"], capsys)
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert len(recorded) >= 1

    call = recorded[-1]
    assert "decision_contract" in call
    assert "decision_effect" in call
    contract = call["decision_contract"]
    effect = call["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == cmd_mod.ORGAN_ID
    assert contract["identified_consumer"] == cmd_mod.CONSUMER_ID
    assert effect["schema_version"] == "DecisionEffectV1"
    assert "behavioral_delta" in effect


def test_missing_replay_module_returns_structured_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cmd_mod, "_lazy_import_module", lambda _name: None)

    rc, out, _ = _invoke_inproc(["replay", "--demo", "--json"], capsys)
    assert rc == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload.get("error")


def test_missing_retraction_module_returns_structured_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_file = tmp_path / "retraction_graph.json"
    state_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cmd_mod, "_lazy_import_module", lambda _name: None)

    rc_retract, out_retract, _ = _invoke_inproc(
        [
            "retract",
            "--claim-id",
            "A",
            "--reason",
            "test refutation",
            "--expiry-utc",
            "2027-01-01T00:00:00Z",
            "--state-path",
            str(state_file),
            "--json",
        ],
        capsys,
    )
    assert rc_retract == 1
    assert json.loads(out_retract)["ok"] is False

    rc_blast, out_blast, _ = _invoke_inproc(
        [
            "blast-radius",
            "--claim-id",
            "A",
            "--state-path",
            str(state_file),
            "--json",
        ],
        capsys,
    )
    assert rc_blast == 1
    assert json.loads(out_blast)["ok"] is False


def test_verify_fail_on_violation_when_module_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cmd_mod, "_lazy_import_module", lambda _name: None)

    rc, out, _ = _invoke_inproc(["verify", "--json", "--fail-on-violation"], capsys)
    assert rc == 1
    payload = json.loads(out)
    assert payload["all_passed"] is False


def test_invalid_arguments_and_missing_state_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_file = tmp_path / "does_not_exist.json"

    # replay with invalid --top-k
    rc_topk, _, _ = _invoke_inproc(
        ["replay", "--top-k", "0", "--demo", "--json"], capsys
    )
    assert rc_topk == 2

    # replay with nonexistent --state-path and no --demo
    rc_replay_missing, out_replay_missing, _ = _invoke_inproc(
        ["replay", "--state-path", str(missing_file), "--json"], capsys
    )
    assert rc_replay_missing == 1
    assert json.loads(out_replay_missing)["ok"] is False

    # retract without --state-path
    rc_retract_no_path, out_retract_no_path, _ = _invoke_inproc(
        [
            "retract",
            "--claim-id",
            "A",
            "--reason",
            "bad premise",
            "--expiry-utc",
            "2027-01-01T00:00:00Z",
            "--json",
        ],
        capsys,
    )
    assert rc_retract_no_path == 1
    assert json.loads(out_retract_no_path)["ok"] is False

    # retract with nonexistent --state-path
    rc_retract_missing, out_retract_missing, _ = _invoke_inproc(
        [
            "retract",
            "--claim-id",
            "A",
            "--reason",
            "bad premise",
            "--expiry-utc",
            "2027-01-01T00:00:00Z",
            "--state-path",
            str(missing_file),
            "--json",
        ],
        capsys,
    )
    assert rc_retract_missing == 1
    assert json.loads(out_retract_missing)["ok"] is False

    # blast-radius with nonexistent --state-path
    rc_blast_missing, out_blast_missing, _ = _invoke_inproc(
        [
            "blast-radius",
            "--claim-id",
            "A",
            "--state-path",
            str(missing_file),
            "--json",
        ],
        capsys,
    )
    assert rc_blast_missing == 1
    assert json.loads(out_blast_missing)["ok"] is False


def test_status_graceful_on_missing_and_unknown_state_path(tmp_path: Path) -> None:
    missing = tmp_path / "missing_state.json"
    proc_missing = _run_cli("status", "--state-path", str(missing), "--json")
    assert proc_missing.returncode == 0, proc_missing.stderr
    assert json.loads(proc_missing.stdout)["ok"] is True

    unknown_file = tmp_path / "unknown.json"
    unknown_file.write_text(json.dumps({"arbitrary": True}), encoding="utf-8")
    proc_unknown = _run_cli("status", "--state-path", str(unknown_file), "--json")
    assert proc_unknown.returncode == 0, proc_unknown.stderr
    assert json.loads(proc_unknown.stdout)["ok"] is True


# ---------------------------------------------------------------------------
# 2. Full end-to-end tests (require both sibling F11 organ modules)
# ---------------------------------------------------------------------------


def _build_retraction_graph(state_path: Path) -> Any:
    """Create and persist a deterministic A -> B -> C, A -> D, E graph."""
    retract_mod = importlib.import_module(_MOD_AUTO_RETRACTION)
    engine = retract_mod.TransitiveAutoRetractionEngine()
    engine.register_claim("A", "Root premise A")
    engine.register_claim("B", "Derived B", premise_ids=("A",))
    engine.register_claim("C", "Derived C", premise_ids=("B",))
    engine.register_claim("D", "Derived D", premise_ids=("A",))
    engine.register_claim("E", "Independent E")
    engine.save(state_path)
    return retract_mod


def _build_replay_index(state_path: Path) -> Any:
    """Create and persist a deterministic HippocampalReplayIndex."""
    replay_mod = importlib.import_module(_MOD_REPLAY_INDEX)
    index = replay_mod.HippocampalReplayIndex(
        half_life_hours=24.0,
        now_fn=lambda: 1_700_000_000.0,
    )
    index.ingest_episode(
        replay_mod.ReplayEpisode(
            episode_id="ep-routine-1",
            motif_key="routine_check",
            summary="Routine heartbeat",
            outcome="routine",
            expected_prob=0.5,
            observed_outcome=0.5,
            timestamp_epoch=1_700_000_000.0,
        )
    )
    index.ingest_episode(
        replay_mod.ReplayEpisode(
            episode_id="ep-surprise-1",
            motif_key="critical_regression",
            summary="Unexpected production failure",
            outcome="failure",
            expected_prob=0.95,
            observed_outcome=0.0,
            timestamp_epoch=1_700_000_000.0,
        )
    )
    index.save(state_path)
    return replay_mod


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_verify_all_invariants_pass() -> None:
    proc = _run_cli("verify", "--json", "--fail-on-violation")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["all_passed"] is True
    assert payload["violated_count"] == 0

    by_name = {item["name"]: item for item in payload["invariants"]}
    for inv_name in (
        "exact_transitive_blast_radius",
        "poisoned_memory_reuse_fail_closed",
        "surprise_replay_and_privacy_airlock",
    ):
        assert inv_name in by_name
        assert by_name[inv_name]["passed"] is True


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_replay_demo_ranks_surprise_ahead_of_routine() -> None:
    proc = _run_cli("replay", "--demo", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "replay"
    result = payload["result"]
    motifs = result.get("motifs") or result.get("consolidated_motifs") or []
    assert len(motifs) >= 2
    assert motifs[0].get("mean_surprise", motifs[0].get("score", 1.0)) >= motifs[-1].get(
        "mean_surprise", motifs[-1].get("score", 0.0)
    )


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_replay_loads_persisted_state(tmp_path: Path) -> None:
    index_path = tmp_path / "replay_index.json"
    _build_replay_index(index_path)

    proc = _run_cli("replay", "--state-path", str(index_path), "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "replay"


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_blast_radius_does_not_mutate_state(tmp_path: Path) -> None:
    graph_path = tmp_path / "retraction_graph.json"
    retract_mod = _build_retraction_graph(graph_path)
    before_text = graph_path.read_text(encoding="utf-8")

    proc = _run_cli(
        "blast-radius",
        "--claim-id",
        "A",
        "--state-path",
        str(graph_path),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    blast = payload["blast_radius"]
    assert set(blast["affected_claim_ids"]) == {"A", "B", "C", "D"}
    assert "E" in blast["untouched_claim_ids"]

    # State file must not have been mutated
    assert graph_path.read_text(encoding="utf-8") == before_text
    reloaded = retract_mod.TransitiveAutoRetractionEngine.load(graph_path)
    assert reloaded.query_belief("C")["usable"] is True


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_retract_persists_signed_receipt_and_blocks_reuse(tmp_path: Path) -> None:
    graph_path = tmp_path / "retraction_graph.json"
    retract_mod = _build_retraction_graph(graph_path)

    proc = _run_cli(
        "retract",
        "--claim-id",
        "A",
        "--reason",
        "Contradicted by ground truth test",
        "--expiry-utc",
        "2027-01-01T00:00:00Z",
        "--evidence-digest",
        "sha256:deadbeef",
        "--state-path",
        str(graph_path),
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["signature_valid"] is True
    receipt = payload["receipt"]
    assert set(receipt["retracted_claim_ids"]) == {"A", "B", "C", "D"}
    assert "E" in receipt["untouched_active_claim_ids"]

    reloaded = retract_mod.TransitiveAutoRetractionEngine.load(graph_path)
    assert reloaded.query_belief("E")["usable"] is True
    assert reloaded.query_belief("C")["usable"] is False
    with pytest.raises(retract_mod.PoisonedBeliefError):
        reloaded.assert_active("C")


@pytest.mark.skipif(
    not _BOTH_AVAILABLE,
    reason="Sibling F11 modules not both installed in this worktree",
)
def test_e2e_status_reports_counts_from_both_saved_states(tmp_path: Path) -> None:
    _build_replay_index(tmp_path / "replay_index.json")
    _build_retraction_graph(tmp_path / "retraction_graph.json")

    proc = _run_cli("status", "--state-path", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["available_count"] == 2
    assert "state" in payload
