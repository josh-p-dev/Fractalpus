"""FB-3 (#9864) behavioral tests: bandit lock safety, outcome unstick, models show precedence."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.commands.gear_cmd import cmd_gear_set, cmd_models_set, cmd_models_show
from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
    normalize_complexity_bucket as leaf_normalize_complexity_bucket,
)
from fractalpus.routing.bandit_cells.ledger_feedback_cell import (
    extract_verified_feedback_rows,
    replay_routing_ledger_feedback,
)
from fractalpus.routing.bandit_cells.receipts import (
    RoutingDecisionReceiptV1,
    TierOutcomeLedgerEntryV1,
)
from fractalpus.routing.thompson_bandit import (
    BANDIT_GEARS,
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
    normalize_complexity_bucket,
)


def test_concurrent_cold_import_no_deadlock() -> None:
    """8-thread cold import of thompson_bandit and bandit_cells completes without deadlock."""
    script = r"""
import concurrent.futures, importlib, json

modules = [
    "fractalpus.routing.thompson_bandit",
    "fractalpus.routing.bandit_cells.thompson_select",
    "fractalpus.routing.bandit_cells.receipts",
    "fractalpus.routing.bandit_cells.ledger_feedback_cell",
    "fractalpus.routing.bandit_cells.models",
    "fractalpus.routing.bandit_cells.thompson_core",
    "fractalpus.routing.bandit_cells.thompson_io",
    "fractalpus.routing.bandit_cells.complexity_bucket_leaf",
]

def _load(name):
    mod = importlib.import_module(name)
    return mod.__name__

with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    futures = [ex.submit(_load, m) for m in modules]
    results = [f.result(timeout=15.0) for f in futures]

print(json.dumps({"loaded": results, "count": len(results)}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["count"] == 8
    assert normalize_complexity_bucket is leaf_normalize_complexity_bucket


def test_receipts_populate_timestamp_and_verified_fields() -> None:
    """RoutingDecisionReceiptV1 and TierOutcomeLedgerEntryV1 emit timestamp_utc and outcome_verified."""
    rdr = RoutingDecisionReceiptV1(
        receipt_id="rdr-fb3-001",
        active_gear="high",
        selected={"model": "gemini-4-pro", "role": "builder"},
    )
    rdr_dict = rdr.to_dict()
    assert rdr_dict["timestamp_utc"]
    assert "T" in rdr_dict["timestamp_utc"]
    assert rdr_dict["active_gear"] == "high"
    assert rdr_dict["selected"]["model"] == "gemini-4-pro"

    entry = TierOutcomeLedgerEntryV1(
        entry_id="toe-fb3-001",
        receipt_id="rdr-fb3-001",
        active_gear="high",
        model="gemini-4-pro",
        outcome_verified=True,
        merged=True,
        first_pass_ci=True,
    )
    entry_dict = entry.to_dict()
    assert entry_dict["timestamp_utc"]
    assert entry_dict["outcome_verified"] is True
    assert entry_dict["active_gear"] == "high"
    assert entry_dict["model"] == "gemini-4-pro"


def test_feedback_replay_unsticks_thompson_from_prior(tmp_path: Path) -> None:
    """Replaying verified ledger rows populates model/gear and moves select() off thompson_prior."""
    ledger_path = tmp_path / "routing_ledger.jsonl"
    rows = [
        {
            "event": "routing_outcome",
            "model": "gemini-4-pro",
            "active_gear": "high",
            "level": "L2",
            "role": "builder",
            "complexity_bucket": "medium",
            "repo_stack": "python",
            "outcome_verified": True,
            "pass_at_1": True,
            "pr_number": 9864,
            "timestamp_utc": "2027-01-01T23:00:00+00:00",
        },
        {
            "event": "routing_outcome",
            "model": "gemini-4-flash",
            "model_tier": "worker",
            "level": "L2",
            "role": "builder",
            "complexity_bucket": "medium",
            "repo_stack": "python",
            "outcome_verified": True,
            "pass_at_1": True,
            "pr_number": 9865,
            "timestamp_utc": "2027-01-01T23:05:00+00:00",
        },
        {
            "event": "routing_outcome",
            "model": "",
            "active_gear": "cruise",
            "outcome_verified": False,
            "pass_at_1": True,
        },
    ]
    ledger_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    extracted = extract_verified_feedback_rows(ledger_path)
    assert extracted["verified_samples"] == 2
    assert extracted["unverified_skipped"] == 1
    for item in extracted["rows"]:
        assert item["gear"] in BANDIT_GEARS
        assert item["active_gear"] == item["gear"]
        assert item["model"]
        assert item["outcome_verified"] is True
        assert item["timestamp_utc"]

    bandit = ContextualThompsonBandit(seed=42)
    prior_sel = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        emit_ledger=False,
    )
    assert prior_sel.source == "thompson_prior"
    assert prior_sel.has_empirical_evidence is False

    summary = replay_routing_ledger_feedback(ledger_path, bandit=bandit)
    assert summary["bandit_ingested"] == 2
    assert summary["arm_posteriors"]["high"]["model"] == "gemini-4-pro"
    assert summary["arm_posteriors"]["cruise"]["model"] == "gemini-4-flash"

    emp_sel = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        emit_ledger=False,
    )
    assert emp_sel.source == "thompson_empirical"
    assert emp_sel.has_empirical_evidence is True
    assert emp_sel.observations >= 2


def test_empirical_receipt_preserves_metadata_and_updates_posterior() -> None:
    """EmpiricalOutcomeReceipt keeps model/active_gear/timestamp_utc and updates Thompson posteriors."""
    receipt = EmpiricalOutcomeReceipt.from_mapping(
        {
            "active_gear": "cruise",
            "model": "gemini-4-flash",
            "timestamp_utc": "2027-01-01T23:10:00+00:00",
            "pass_at_1": True,
            "level": "L3",
            "role": "builder",
            "complexity_bucket": "low",
            "repo_stack": "python",
            "pr_number": 9866,
        }
    )
    assert receipt.gear == "cruise"
    assert receipt.active_gear == "cruise"
    assert receipt.model == "gemini-4-flash"
    assert receipt.timestamp_utc == "2027-01-01T23:10:00+00:00"

    bandit = ContextualThompsonBandit(seed=7)
    assert bandit.ingest_empirical_receipt(receipt) is True
    sel = bandit.select(
        level="L3",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
        emit_ledger=False,
    )
    assert sel.source == "thompson_empirical"
    assert sel.has_empirical_evidence is True


def test_models_show_per_tier_precedence_and_shadow_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """models show uses per-tier precedence and reports active_gear, tier_sources, and shadow_warnings."""
    repo = tmp_path / "fb3_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    user_cfg = tmp_path / "user_config.json"
    user_cfg.write_text(json.dumps({"models": {"l2": "gemini-4-flash"}}), encoding="utf-8")
    repo_cfg = ops / "fractalpus.json"
    repo_cfg.write_text(
        json.dumps(
            {
                "gear_state": {"active_gear": "cruise", "default": "cruise", "min_gear": "eco", "max_gear": "overdrive"},
                "models": {"l2": "gemini-4-pro"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)

    rc_show = cmd_models_show(argparse.Namespace(repo=str(repo), config=None, json=True))
    assert rc_show == 0
    show_out = json.loads(capsys.readouterr().out)
    assert show_out["models"]["l2"] == "gemini-4-pro"
    assert show_out["tier_sources"]["l2"] == "explicit_config"
    assert show_out["active_gear"] == "cruise"
    assert any("l2" in w for w in show_out["shadow_warnings"])

    # Writing user config l2 is shadowed by repo-local .ops/fractalpus.json
    rc_set = cmd_models_set(
        argparse.Namespace(
            l0=None,
            l1=None,
            l2="gemini-4-flash",
            l3=None,
            l3_subagent=None,
            worker=None,
            subagent=None,
            peer_sniper=None,
            ban=None,
            ban_mode=None,
            unban=None,
            clear_bans=False,
            repo=str(repo),
            config=str(user_cfg),
        )
    )
    assert rc_set == 0
    set_io = capsys.readouterr()
    assert "warning:" in set_io.err
    assert "shadowed" in set_io.err
    assert "l2" in set_io.err

    # Writing user config gear=high is shadowed by repo-local gear_state=cruise
    rc_gear = cmd_gear_set(
        argparse.Namespace(
            gear="high",
            scope="org",
            min_gear="eco",
            max_gear="overdrive",
            override=False,
            repo=str(repo),
            config=str(user_cfg),
            json=True,
        )
    )
    assert rc_gear == 0
    gear_io = capsys.readouterr()
    gear_payload = json.loads(gear_io.out)
    assert gear_payload["shadow_warnings"]
    assert any("shadowed" in w for w in gear_payload["shadow_warnings"])
    assert "warning:" in gear_io.err
