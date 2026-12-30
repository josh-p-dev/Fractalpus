"""Behavioral tests for Issue #4504 Mission Control v2 live data fixes.

Covers:
1. Live agent discovery across ``.ops/shifts/``, external ``ops_runtime_dir/shifts/``,
   and ``bus_directory.json`` (including deduplication by conversation_id, skipping
   ``*.staleness.json`` and archived cards, and ``parent_conversation_id`` mapping).
2. GH subprocess timeout default (>= 12.0s) and env/parameter configurability.
3. Astra sniper receipt status, verdict, and model parsing for real
   ``astra_runs/*.meta.json`` and ``sniper_*_DONE.json`` schemas.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.mission_control.data import (
    _DEFAULT_SUBPROCESS_TIMEOUT_S,
    collect_prs_and_ci,
    collect_substrates_status,
    collect_swarm_status,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Live Agent Discovery: shifts_dir (local + external) & bus_directory.json
# ---------------------------------------------------------------------------


def test_swarm_discovers_local_shifts_and_bus_directory_deduped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SHIFTS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_RUNTIME_DIR", raising=False)

    ops = tmp_path / ".ops"
    # bus_directory.json matches live Fractalpus schema (entries dict keyed by @role)
    _write_json(
        ops / "bus_directory.json",
        {
            "schema_version": "1.0",
            "entries": {
                "@l0": {
                    "role_key": "@l0",
                    "conversation_id": "cid-l0-exec",
                    "slot": "l0_exec",
                    "role": "coordinator",
                    "level": "L0",
                    "parent_cid": "cid-root",
                },
                "@cos": {
                    "role_key": "@cos",
                    "conversation_id": "cid-l1-cos",
                    "slot": "l1_cos",
                    "role": "chief_of_staff",
                    "level": "L1",
                    "parent_cid": "cid-l0-exec",
                },
                "@stale_archived": {
                    "role_key": "@stale_archived",
                    "conversation_id": "cid-l3-old",
                    "slot": "l3_old",
                    "role": "builder",
                    "level": "L3",
                },
            },
        },
    )

    shifts = ops / "shifts"
    # Active L2 shift card (duplicates nothing)
    _write_json(
        shifts / "cid-l2-lead.json",
        {
            "schema_version": "1.0",
            "conversation_id": "cid-l2-lead",
            "level": "L2",
            "role": "coordinator",
            "slot": "l2_mc_fix",
            "title": "Mission Control Fix L2",
            "parent_conversation_id": "cid-l1-cos",
            "status": "active",
        },
    )
    # Active L3 shift card
    _write_json(
        shifts / "cid-l3-builder.json",
        {
            "schema_version": "1.0",
            "conversation_id": "cid-l3-builder",
            "level": "L3",
            "role": "builder",
            "slot": "l3_lane_a",
            "title": "Lane A Builder",
            "parent_conversation_id": "cid-l2-lead",
            "status": "active",
        },
    )
    # Duplicate of @l0 from bus_directory.json — must NOT double-count
    _write_json(
        shifts / "cid-l0-exec.json",
        {
            "conversation_id": "cid-l0-exec",
            "level": "L0",
            "role": "coordinator",
            "status": "active",
        },
    )
    # Archived card — must be excluded (even if stale entry lingers in bus_directory.json)
    _write_json(
        shifts / "cid-l3-old.json",
        {
            "conversation_id": "cid-l3-old",
            "level": "L3",
            "role": "builder",
            "status": "archived",
        },
    )
    # Staleness sidecar — must be ignored
    _write_json(
        shifts / "cid-l3-builder.staleness.json",
        {
            "conversation_id": "cid-stale-sidecar",
            "level": "L3",
            "status": "active",
        },
    )

    swarm = collect_swarm_status(tmp_path)
    assert swarm["observed"] is True
    assert swarm["total_agents"] == 4
    assert swarm["counts"] == {"L0": 1, "L1": 1, "L2": 1, "L3": 1}

    l3_nodes = swarm["hierarchy"]["L3"]
    assert len(l3_nodes) == 1
    assert l3_nodes[0]["id"] == "cid-l3-builder"
    assert l3_nodes[0]["parent_id"] == "cid-l2-lead"
    assert l3_nodes[0]["status"] == "active"

    # Shift card metadata wins over bus_directory.json (status="active", not "unknown")
    assert swarm["hierarchy"]["L0"][0]["status"] == "active"

    # substrates.antigravity reflects the same live fleet
    sub = collect_substrates_status(tmp_path)
    assert sub["antigravity"]["observed"] is True
    assert sub["antigravity"]["total_agents"] == 4
    assert sub["antigravity"]["counts"] == {"L0": 1, "L1": 1, "L2": 1, "L3": 1}


def test_swarm_discovers_external_ops_runtime_dir_from_local_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_SHIFTS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_RUNTIME_DIR", raising=False)

    repo = tmp_path / "repo"
    ext_runtime = tmp_path / "ext_ops"
    _write_json(
        repo / ".ops" / "fractalpus.local.json",
        {"paths": {"ops_runtime_dir": str(ext_runtime)}},
    )
    _write_json(
        ext_runtime / "bus_directory.json",
        {
            "entries": {
                "@l0": {
                    "conversation_id": "ext-l0",
                    "level": "L0",
                    "role": "coordinator",
                }
            }
        },
    )
    _write_json(
        ext_runtime / "shifts" / "ext-l3.json",
        {
            "conversation_id": "ext-l3",
            "level": "L3",
            "role": "builder",
            "parent_conversation_id": "ext-l0",
            "status": "active",
        },
    )

    swarm = collect_swarm_status(repo)
    assert swarm["observed"] is True
    assert swarm["total_agents"] == 2
    assert swarm["counts"] == {"L0": 1, "L1": 0, "L2": 0, "L3": 1}

    sub = collect_substrates_status(repo)
    assert sub["antigravity"]["total_agents"] == 2


def test_swarm_discovers_external_shifts_dir_from_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_RUNTIME_DIR", raising=False)
    repo = tmp_path / "empty_repo"
    repo.mkdir()
    ext_shifts = tmp_path / "custom_runtime" / "shifts"
    _write_json(
        ext_shifts / "env-l1.json",
        {
            "conversation_id": "env-l1-cid",
            "level": "L1",
            "role": "domain_lead",
            "status": "active",
        },
    )
    monkeypatch.setenv("FRACTALPUS_SHIFTS_DIR", str(ext_shifts))

    swarm = collect_swarm_status(repo)
    assert swarm["observed"] is True
    assert swarm["total_agents"] == 1
    assert swarm["counts"]["L1"] == 1


# ---------------------------------------------------------------------------
# 2. GH Subprocess Timeout Default & Configurability
# ---------------------------------------------------------------------------


def test_gh_timeout_default_and_configurability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _DEFAULT_SUBPROCESS_TIMEOUT_S >= 12.0

    recorded_timeouts: list[float] = []

    def _fake_run(*_args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr="")

    with (
        patch("fractalpus.mission_control.data.shutil.which", return_value="gh"),
        patch("fractalpus.mission_control.data.subprocess.run", side_effect=_fake_run),
    ):
        # Default timeout
        monkeypatch.delenv("FRACTALPUS_MC_GH_TIMEOUT_S", raising=False)
        res = collect_prs_and_ci(tmp_path)
        assert res["observed"] is True
        assert recorded_timeouts[-1] == pytest.approx(12.0)

        # Env var override
        monkeypatch.setenv("FRACTALPUS_MC_GH_TIMEOUT_S", "25.5")
        res = collect_prs_and_ci(tmp_path)
        assert res["observed"] is True
        assert recorded_timeouts[-1] == pytest.approx(25.5)

        # Explicit parameter overrides env var
        res = collect_prs_and_ci(tmp_path, timeout_s=7.25)
        assert res["observed"] is True
        assert recorded_timeouts[-1] == pytest.approx(7.25)


def test_gh_timeout_message_uses_configured_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_MC_GH_TIMEOUT_S", "18.0")
    with (
        patch("fractalpus.mission_control.data.shutil.which", return_value="gh"),
        patch(
            "fractalpus.mission_control.data.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["gh"], timeout=18.0),
        ),
    ):
        res = collect_prs_and_ci(tmp_path)
    assert res["observed"] is False
    assert "18.0s" in res["reason"]


# ---------------------------------------------------------------------------
# 3. Astra Sniper Status, Verdict & Model Parsing
# ---------------------------------------------------------------------------


def test_astra_sniper_parses_real_meta_and_done_receipt_schemas(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"

    # Real PortableAstraReceipt (*.meta.json) — exit_code=0 -> completed / PASS
    _write_json(
        ops / "astra_runs" / "crucible_pass.meta.json",
        {
            "mode": "challenger",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "exit_code": 0,
            "elapsed_s": 810.28,
            "session_id": "sess-pass-1",
            "error": None,
            "skipped": False,
        },
    )
    # Real PortableAstraReceipt — nonzero exit_code -> failed / FAIL
    _write_json(
        ops / "astra_runs" / "crucible_fail.meta.json",
        {
            "mode": "audit",
            "model": "gpt-6.3-astra",
            "exit_code": 1,
            "session_id": "sess-fail-2",
            "error": "codex exited non-zero",
            "skipped": False,
        },
    )
    # Real sniper_*_DONE.json with ci_status="pass"
    _write_json(
        ops / "sniper_4286_DONE.json",
        {
            "conversation_id": "cid-4286",
            "issue": 4286,
            "issue_status": "status:in-review",
            "ci_status": "pass",
            "verification": {
                "ruff": {"exit_code": 0},
                "pytest": {"exit_code": 0},
            },
        },
    )
    # Real sniper_*_DONE.json without ci_status, deriving verdict from verification checks
    _write_json(
        ops / "sniper_4390_DONE.json",
        {
            "conversation_id": "cid-4390",
            "issue": 4351,
            "already_committed_and_pushed": True,
            "verification": {
                "pytest": {"exit_code": 0},
                "ruff_check": {"exit_code": 0},
            },
        },
    )
    # Real sniper_*_DONE.json with failing verification check
    _write_json(
        ops / "sniper_4400_DONE.json",
        {
            "conversation_id": "cid-4400",
            "verification": {
                "pytest": {"exit_code": 1},
            },
        },
    )

    sub = collect_substrates_status(tmp_path)
    ca = sub["codex_astra"]
    assert ca["observed"] is True
    assert ca["recent_count"] == 5
    by_id = {s["id"]: s for s in ca["snipers"]}

    assert by_id["sess-pass-1"]["status"] == "completed"
    assert by_id["sess-pass-1"]["verdict"] == "PASS"
    assert by_id["sess-pass-1"]["model"] == "gpt-6.3-astra"

    assert by_id["sess-fail-2"]["status"] == "failed"
    assert by_id["sess-fail-2"]["verdict"] == "FAIL"
    assert by_id["sess-fail-2"]["model"] == "gpt-6.3-astra"

    assert by_id["sniper_4286"]["status"] == "completed"
    assert by_id["sniper_4286"]["verdict"] == "PASS"

    assert by_id["sniper_4390"]["status"] == "completed"
    assert by_id["sniper_4390"]["verdict"] == "PASS"

    assert by_id["sniper_4400"]["status"] == "completed"
    assert by_id["sniper_4400"]["verdict"] == "FAIL"
