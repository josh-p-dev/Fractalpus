"""Behavioral & adversarial tests for RSI-4A (#9678): outcome hooks & negative ledger."""

from __future__ import annotations

import json
import pathlib
import subprocess

from fractalpus.bus.retire_cells.outcome_hooks import (
    _extract_retire_routing_metadata,
    _record_active_bai_and_specialist_memory_on_retire,
)
from fractalpus.routing_economy import RoutingEconomy, record_routing_economy_outcome
from scripts.config_loader import MODEL_SLUG_GEMINI_HELIUM_MEDIUM


def _init_temp_git_repo(repo_dir: pathlib.Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)
    (repo_dir / "README.md").write_text("temp\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True, text=True)
    head = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return head.stdout.strip()


def test_extract_metadata_prefers_real_sources_and_git_head(tmp_path: pathlib.Path) -> None:
    repo_dir = tmp_path / "repo"
    head_sha = _init_temp_git_repo(repo_dir)

    meta = _extract_retire_routing_metadata(
        evidence={"done_sentinel_found": True, "done_sentinel_data": {"verifier_verdict": "pass"}},
        five_state="VERIFIED_PASS",
        card={"model": "deepseek-v4.1-flash-1214"},
        worktree_path=repo_dir,
        repo_root=repo_dir,
    )
    assert meta["model"] == "deepseek-v4.1-flash-1214"
    assert meta["candidate_sha"] == head_sha
    assert meta["ci_bounced"] is False
    assert meta["done_present"] is True


def test_missing_done_json_degrades_gracefully_without_fake_reward(tmp_path: pathlib.Path) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)
    head_sha = _init_temp_git_repo(repo_dir)

    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-missing-done",
        role_val="builder",
        gear_val="sniper",
        task_family="coding",
        overlay_ids=[],
        squad_id="polyglot-swe-squad",
        hat_ids=[],
        specialist_id="builder",
        evidence={"outcome_verified": True},
        five_state="VERIFIED_PASS",
        card={"model": MODEL_SLUG_GEMINI_HELIUM_MEDIUM},
        worktree_path=repo_dir,
    )
    assert res["model"] == MODEL_SLUG_GEMINI_HELIUM_MEDIUM
    assert res["candidate_sha"] == head_sha
    assert res["done_present"] is False
    assert res["ci_bounced"] is False
    assert res.get("routing_ledger_recorded") is True

    ledger_lines = (ops_dir / "routing_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 1
    row = json.loads(ledger_lines[0])
    assert row["model"] == MODEL_SLUG_GEMINI_HELIUM_MEDIUM
    assert row["candidate_sha"] == head_sha
    assert row["done_present"] is False
    assert row["reward_scalar"] is None


def test_ci_bounce_wires_negative_ledger_and_nonzero_welford_m2(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    state_path = ops_dir / "routing_economy_state.json"

    # First record a 1.0 first-pass green merge
    green = record_routing_economy_outcome(
        ops_dir=ops_dir,
        quality=1.0,
        verified=True,
        context={"role": "builder", "task_family": "coding"},
    )
    assert green["recorded"] is True
    arm_id = green["arm_id"]

    # Now retire a lane with a real CI bounce
    res = _record_active_bai_and_specialist_memory_on_retire(
        target_ops=ops_dir,
        cid="cid-bounce-1",
        role_val="builder",
        gear_val="sniper",
        task_family="coding",
        overlay_ids=[],
        squad_id="polyglot-swe-squad",
        hat_ids=[],
        specialist_id="builder",
        evidence={
            "done_sentinel_found": True,
            "done_sentinel_data": {
                "model": "test-model",
                "candidate_sha": "abc123def456",
                "ci_bounced": True,
                "verifier_verdict": "ci_bounce",
            },
            "outcome_verified": True,
            "first_pass_ci": False,
        },
        five_state="VERIFIED_FAIL",
    )
    assert res["ci_bounced"] is True
    assert res["negative_ledger_ingested"] >= 1
    assert state_path.is_file()

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["negative_ledger_path"] is not None
    assert persisted["negative_ledger_path"].endswith("routing_negative_ledger.jsonl")

    arms_data = persisted["bai_racer"]["arms"]
    # Verify non-zero Welford variance (m2 > 0.0) when mixing 1.0 and 0.0
    m2_nonzero = [k for k, v in arms_data.items() if float(v.get("m2", 0.0)) > 0.0]
    assert len(m2_nonzero) >= 1
    assert arm_id in arms_data

    # Reload via RoutingEconomy and verify negative_ledger_path round-trips
    reloaded = RoutingEconomy(state_path=state_path)
    assert reloaded.negative_ledger_path is not None
    assert reloaded.negative_ledger_path.endswith("routing_negative_ledger.jsonl")
