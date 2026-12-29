"""Hostile red-team behavioral tests for Wave-3 R1 Reopen Wisdom (#4078)."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from fractalpus.commands.frontier_reopen_wisdom_cmd import (
    _dispatch_frontier_reopen_wisdom,
)
from fractalpus.commands.reopen_ideas_cmd import (
    FAST_IGNORED_DIRS as CMD_FAST_IGNORED_DIRS,
    _dispatch_reopen_ideas,
    scan_reopen_ideas_fast,
)
from fractalpus.pilots.reopen_ideas import intake_engine
import fractalpus.reopen_radar as reopen_radar
from fractalpus.reopen_radar import (
    DEFAULT_TELEMETRY_REGISTRY,
    FAST_IGNORED_DIRS,
    DecisionContractV1,
    DecisionEffectV1,
    ReopenRadarRegistry,
    TelemetryMetricSpec,
    TelemetryRegistry,
    TriggerCondition,
    UngroundedPredicateError,
    bind_s2_predicates,
    fast_iter_repo_files,
    sync_graveyard_wisdom,
    verify_decision_contract,
    verify_decision_effect,
    verify_reopen_wisdom_invariants,
)


def _seed_hostile_worktrees_repo(tmp_path: Path, dummy_count: int = 1250) -> Path:
    """Create a fixture repo with 1,250+ nested .worktrees trap files & build caches."""
    repo = tmp_path / "hostile_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "real_module.py").write_text(
        "def ok() -> int:\n    return 42\n",
        encoding="utf-8",
    )

    wt_root = repo / ".worktrees"
    for bucket in range(10):
        sub = wt_root / f"wt-{bucket}" / "nested"
        sub.mkdir(parents=True)
        for idx in range(dummy_count // 10):
            (sub / f"trap_{bucket}_{idx}.py").write_text(
                "# TODO(blocked-by: fake_worktree_blocker): trap clean_micro_releases >= 1\n",
                encoding="utf-8",
            )

    for cache_dir in (".blood", "node_modules", "target", "dist", "build", ".venv"):
        cdir = repo / cache_dir / "pkg"
        cdir.mkdir(parents=True)
        (cdir / "noise.py").write_text(
            "# TODO(blocked-by: fake_cache_blocker): trap\n",
            encoding="utf-8",
        )
    return repo


def test_sub_second_worktrees_immunity_and_ignored_dirs_restoration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """1,250+ .worktrees files must yield 0 scanned worktree files in < 500ms."""
    repo = _seed_hostile_worktrees_repo(tmp_path, dummy_count=1250)
    original_ignored = intake_engine._IGNORED_DIRS

    t0 = time.perf_counter()
    iterated = list(fast_iter_repo_files(repo))
    iter_ms = (time.perf_counter() - t0) * 1000.0
    assert iter_ms < 500.0
    assert len(iterated) == 1
    assert iterated[0].name == "real_module.py"
    assert not any(".worktrees" in p.parts for p in iterated)

    fast_payload = scan_reopen_ideas_fast(repo, use_s2=False, dry_run=True)
    assert intake_engine._IGNORED_DIRS == original_ignored
    assert fast_payload["worktrees_pruned"] is True
    assert fast_payload["elapsed_ms"] < 500.0
    assert fast_payload["mined_count"] == 0
    assert fast_payload["scanned_files"] == 1
    assert ".worktrees" in fast_payload["ignored_dirs"]
    assert ".worktrees" in CMD_FAST_IGNORED_DIRS
    assert ".worktrees" in FAST_IGNORED_DIRS

    rc = _dispatch_reopen_ideas(
        ["scan", "--repo-root", str(repo), "--no-s2", "--dry-run", "--json"]
    )
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert intake_engine._IGNORED_DIRS == original_ignored
    assert cli_payload["worktrees_pruned"] is True
    assert cli_payload["elapsed_ms"] < 500.0
    assert cli_payload["mined_count"] == 0
    assert cli_payload["scanned_files"] == 1


def test_zero_phantom_predicate_binding_and_cli_ground_check_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Phantom & misspelled metric_keys must fail closed with structured suggestions."""
    with pytest.raises(UngroundedPredicateError) as phantom_exc:
        bind_s2_predicates(
            [{"metric_key": "phantom_nonexistent_metric", "operator": ">=", "threshold": 1}]
        )
    assert phantom_exc.value.metric_key == "phantom_nonexistent_metric"
    assert isinstance(phantom_exc.value.to_dict()["suggested_keys"], list)

    with pytest.raises(UngroundedPredicateError) as typo_exc:
        bind_s2_predicates(
            [{"metric_key": "clean_micro_relase", "operator": ">=", "threshold": 5}]
        )
    assert "clean_micro_releases" in typo_exc.value.suggested_keys

    # Alias normalization resolves cleanly to canonical key.
    bound = bind_s2_predicates(
        [{"metric_key": "clean-releases", "operator": ">=", "threshold": 3}]
    )
    assert len(bound) == 1
    assert bound[0].metric_key == "clean_micro_releases"
    assert bound[0].operator == ">="
    assert bound[0].threshold == 3

    # Custom isolated registry supports dynamic registration & unregistration.
    custom_reg = TelemetryRegistry()
    custom_reg.register(
        TelemetryMetricSpec(
            key="custom_throughput_ops",
            description="Custom ops/sec",
            value_type="float",
            aliases=("custom-ops",),
        )
    )
    custom_bound = bind_s2_predicates(
        [TriggerCondition("custom-ops", ">", 100.0)],
        registry=custom_reg,
    )
    assert custom_bound[0].metric_key == "custom_throughput_ops"
    assert custom_reg.unregister("custom_throughput_ops") is True
    assert custom_reg.is_registered("custom_throughput_ops") is False

    # CLI ground-check --fail-on-violation returns non-zero on phantom key.
    bad_rc = _dispatch_frontier_reopen_wisdom(
        [
            "ground-check",
            "--repo-root",
            str(tmp_path),
            "--metric-key",
            "phantom_nonexistent_metric",
            "--json",
            "--fail-on-violation",
        ]
    )
    assert bad_rc == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["ok"] is False
    assert bad_out["ungrounded_count"] == 1

    good_rc = _dispatch_frontier_reopen_wisdom(
        [
            "ground-check",
            "--repo-root",
            str(tmp_path),
            "--metric-key",
            "clean_micro_releases",
            "--json",
            "--fail-on-violation",
        ]
    )
    assert good_rc == 0
    good_out = json.loads(capsys.readouterr().out)
    assert good_out["ok"] is True


def test_live_threshold_unlock_with_signed_contract_and_effect(tmp_path: Path) -> None:
    """Dormant graveyard hypothesis stays dormant at 2 and unlocks at 6 with signed receipts."""
    repo = tmp_path / "wisdom_repo"
    (repo / ".ops").mkdir(parents=True)
    graveyard_file = repo / ".ops" / "graveyard.jsonl"
    graveyard_file.write_text(
        json.dumps(
            {
                "hypothesis_id": "hyp-auto-upgrade-v2",
                "title": "Enable default-ON downstream auto-upgrade",
                "status": "dormant",
                "conditions": [
                    {
                        "metric_key": "clean_micro_releases",
                        "operator": ">=",
                        "threshold": 5,
                        "unit": "releases",
                    }
                ],
                "reason_deferred": "Awaiting 5 clean micro-releases",
            }
        )
        + "\n"
        + json.dumps(
            {
                "hypothesis_id": "hyp-phantom-rejected",
                "title": "Phantom metric should be rejected fail-closed",
                "status": "dormant",
                "conditions": [
                    {
                        "metric_key": "phantom_ghost_signal",
                        "operator": ">=",
                        "threshold": 1,
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # First sync at clean_micro_releases=2 -> stays dormant, 0 unlocks, phantom rejected.
    before = sync_graveyard_wisdom(
        repo,
        metrics_override={"clean_micro_releases": 2},
        dry_run=False,
        strict=False,
        now_utc="2026-12-28T10:00:00Z",
    )
    assert before.ingested_count == 1
    assert before.rejected_ungrounded_count == 1
    assert before.unlocked_count == 0
    assert len(before.contracts) == 1
    assert verify_decision_contract(before.contracts[0]) is True

    reg = ReopenRadarRegistry(repo_root=repo)
    hyp_before = reg.get("hyp-auto-upgrade-v2")
    assert hyp_before is not None
    assert hyp_before.status == "dormant"
    assert reg.get("hyp-phantom-rejected") is None

    # Second sync at clean_micro_releases=6 -> transitions dormant -> reopened_for_trial.
    after = sync_graveyard_wisdom(
        repo,
        metrics_override={"clean_micro_releases": 6},
        dry_run=False,
        strict=False,
        now_utc="2026-12-28T11:00:00Z",
    )
    assert after.unlocked_count == 1
    assert after.unlocked_ids == ("hyp-auto-upgrade-v2",)
    assert len(after.effects) == 1

    effect = after.effects[0]
    assert isinstance(effect, DecisionEffectV1)
    assert effect.status_before == "dormant"
    assert effect.status_after == "reopened_for_trial"
    assert effect.unlocked is True
    assert effect.trigger_receipt is not None
    assert isinstance(effect.trigger_receipt.get("signature"), str)
    assert len(effect.trigger_receipt["signature"]) == 64
    assert verify_decision_effect(effect) is True
    assert DecisionEffectV1.from_dict(effect.to_dict()) == effect

    contract_roundtrip = DecisionContractV1.from_dict(before.contracts[0].to_dict())
    assert contract_roundtrip == before.contracts[0]
    assert verify_decision_contract(contract_roundtrip) is True

    reloaded = ReopenRadarRegistry(repo_root=repo)
    hyp_after = reloaded.get("hyp-auto-upgrade-v2")
    assert hyp_after is not None
    assert hyp_after.status == "reopened_for_trial"

    receipts_file = repo / ".ops" / "graveyard_wisdom_receipts.jsonl"
    assert receipts_file.is_file()
    persisted_lines = [
        json.loads(line)
        for line in receipts_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r.get("schema_version") == "decision_contract.v1" for r in persisted_lines)
    assert any(r.get("schema_version") == "decision_effect.v1" for r in persisted_lines)


def test_frontier_reopen_wisdom_cli_e2e_and_package_exports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise all frontier-reopen-wisdom CLI subcommands and package exports."""
    repo = tmp_path / "cli_repo"
    (repo / ".ops").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    # Package exports present and live.
    assert "clean_micro_releases" in DEFAULT_TELEMETRY_REGISTRY.canonical_keys()
    assert callable(reopen_radar.bind_s2_predicates)
    assert callable(reopen_radar.sync_graveyard_wisdom)
    assert callable(reopen_radar.verify_reopen_wisdom_invariants)

    for subcmd, extra in (
        ("scan-fast", ["--no-s2", "--dry-run", "--json"]),
        ("ground-check", ["--json", "--fail-on-violation"]),
        ("wisdom-sync", ["--dry-run", "--json"]),
        ("verify", ["--json", "--fail-on-violation"]),
        ("status", ["--json"]),
    ):
        rc = _dispatch_frontier_reopen_wisdom(
            [subcmd, "--repo-root", str(repo), *extra]
        )
        assert rc == 0, f"{subcmd} returned {rc}"
        out = json.loads(capsys.readouterr().out)
        if subcmd != "scan-fast":
            assert out.get("ok") is True
        else:
            assert out.get("worktrees_pruned") is True

    inv = verify_reopen_wisdom_invariants(repo)
    assert inv["ok"] is True
    assert inv["violations"] == []
