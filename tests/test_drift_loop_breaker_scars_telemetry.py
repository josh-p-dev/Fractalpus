"""Behavioral tests for #6035 drift-recompile loop breaker, proprioception, ops_miner, and slug hygiene."""

from __future__ import annotations

import collections
from pathlib import Path
from types import SimpleNamespace

from fractalpus.autopilot.subsystems import proprioception
from fractalpus.rsi_propose_cells.ops_miner import (
    _is_ops_ledger_jsonl,
    _is_real_error_signature,
    _is_transcript_name,
    _scan_text_signals,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    AutoHealOutcome,
    DeoptDiagnosis,
    compute_recommended_timeout_s,
    dedup_pending_pre_invocation_notices,
    scrub_machine_paths_from_slug,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    _filter_drifted_packs_with_guard,
    _is_virtual_fleet_target,
)


def test_virtual_fleet_target_and_cooldown_guard(tmp_path: Path) -> None:
    assert _is_virtual_fleet_target("fleet.sync_board") is True
    assert _is_virtual_fleet_target("FLEET.heal") is True
    assert _is_virtual_fleet_target("merge-closeout") is False

    virtual = SimpleNamespace(skill_id="fleet.drift_check", to_dict=lambda: {"skill_id": "fleet.drift_check"})
    real = SimpleNamespace(skill_id="merge-closeout", to_dict=lambda: {"skill_id": "merge-closeout", "sha": "abc"})

    allowed_1, skipped_1 = _filter_drifted_packs_with_guard(
        [virtual, real], tmp_path, cooldown_sec=300.0, now_ts=1000.0
    )
    assert [r.skill_id for r in allowed_1] == ["merge-closeout"]
    assert skipped_1 == ["fleet.drift_check"]

    allowed_2, skipped_2 = _filter_drifted_packs_with_guard(
        [real], tmp_path, cooldown_sec=300.0, now_ts=1100.0
    )
    assert allowed_2 == []
    assert skipped_2 == ["merge-closeout"]

    allowed_3, skipped_3 = _filter_drifted_packs_with_guard(
        [real], tmp_path, cooldown_sec=300.0, now_ts=1400.0
    )
    assert [r.skill_id for r in allowed_3] == ["merge-closeout"]
    assert skipped_3 == []


def test_deopt_helpers_timeout_notices_slug_and_health_state() -> None:
    timeout_s = compute_recommended_timeout_s(
        [{"cmd": "a"}, {"cmd": "b", "timeout_s": 20.0}],
        base_timeout_s=10.0,
    )
    assert timeout_s == 35.0

    notices = [
        {"key": "expired", "ts": 100.0, "message": "old"},
        {"key": "dup", "ts": 990.0, "message": "first"},
        {"key": "dup", "ts": 995.0, "message": "second"},
    ]
    kept = dedup_pending_pre_invocation_notices(notices, ttl_seconds=60.0, now_ts=1000.0)
    assert [n["key"] for n in kept] == ["dup"]
    assert kept[0]["message"] == "first"

    win_slug = scrub_machine_paths_from_slug("jit-" + "C:" + "/U" + "sers/alice/repo/tool.py")
    assert "Users" not in win_slug
    assert "alice" not in win_slug
    posix_home = "/" + "home" + "/" + "bob"
    posix_slug = scrub_machine_paths_from_slug("jit-" + posix_home + "/project/run.sh")
    assert posix_home not in posix_slug

    diag = DeoptDiagnosis(
        skill_id="merge-closeout",
        cause_class="dirty_done_json",
        deopt_code="POST_COMMIT_DEOPT",
        reason="untracked DONE.json",
        safe_to_repair=True,
    )
    outcome = AutoHealOutcome(
        skill_id="merge-closeout",
        healed=True,
        promoted=True,
        status="healed",
        diagnosis=diag,
        recommended_timeout_s=timeout_s,
    )
    payload = outcome.to_dict()
    assert payload["health_state"] == "healthy"
    assert payload["recommended_timeout_s"] == 35.0


def test_proprioception_reads_raw_counts_active_shifts(tmp_path: Path, monkeypatch) -> None:
    def _fake_probe(repo_root: Path):
        return {"raw_counts": {"active_shifts": 3}, "metrics": {}}

    def _fake_critic(snapshot):
        return {"health_state": "drift_warning"}

    def _fake_reflexes(snapshot, verdict, ops_dir=None, dry_run=False):
        return {"actions_taken": []}

    monkeypatch.setattr(
        proprioception,
        "_resolve_dependencies",
        lambda: (
            {
                "fractalpus.autopilot.proprioception.probes": _fake_probe,
                "fractalpus.autopilot.proprioception.critic": _fake_critic,
                "fractalpus.autopilot.proprioception.reflexes": _fake_reflexes,
            },
            [],
        ),
    )

    result = proprioception.run_proprioception(tmp_path)
    assert result["status"] == "ok"
    assert result["classification"] == "drift_warning"
    assert result["active_shifts"] == 3
    assert result["raw_counts"]["active_shifts"] == 3


def test_ops_miner_excludes_ledgers_and_filters_prose_errors() -> None:
    assert _is_ops_ledger_jsonl(Path(".ops/fleet_heal_receipts.jsonl")) is True
    assert _is_ops_ledger_jsonl(Path(".ops/events.jsonl")) is True
    assert _is_transcript_name(Path(".ops/fleet_heal_receipts.jsonl")) is False
    assert _is_transcript_name(Path(".ops/session_transcript.jsonl")) is True

    assert _is_real_error_signature("the-file-is-not-found") is False
    assert _is_real_error_signature("none") is False
    assert _is_real_error_signature("jsondecodeerror") is True
    assert _is_real_error_signature("timeout-waiting-for-ci") is True

    events: list[dict] = []
    error_counts: collections.Counter[str] = collections.Counter()
    error_receipts: dict[str, str] = {}
    _scan_text_signals("Error: the file is not there", "ops/a.jsonl", events, error_counts, error_receipts)
    assert error_counts == collections.Counter()
    _scan_text_signals("Error: JSONDecodeError in payload", "ops/b.jsonl", events, error_counts, error_receipts)
    assert len(error_counts) == 1
