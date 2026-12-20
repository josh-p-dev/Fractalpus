"""Regression tests for Wave 15 CUL honesty, Jev routing row validation, and merge_train Jev detection."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import behavioral_crosscheck  # noqa: E402
import jev_adapter  # noqa: E402
import merge_train  # noqa: E402
import org_vitals  # noqa: E402


# ---------------------------------------------------------------------------
# Bug 1: _check_cul_outcomes & _derive_health_state honesty
# ---------------------------------------------------------------------------


def _write_cul_outcomes(repo: Path, rows: list[dict[str, Any]]) -> Path:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    path = ops_dir / "cul_outcomes.jsonl"
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )
    return path


def _make_config(repo: Path, *, cul_enabled: bool = True, jev_enabled: bool = False) -> Path:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "cul": {
                    "enabled": cul_enabled,
                    "outcomes_log_path": ".ops/cul_outcomes.jsonl",
                },
                "jev": {
                    "enabled": jev_enabled,
                },
            }
        ),
        encoding="utf-8",
    )
    return cfg_path


def test_cul_all_abstained_alarms_and_degrades_health(tmp_path: Path) -> None:
    rows = [
        {"backend": "python_gate", "task_success": False, "abstained": True, "action_latency_ms": 0.0}
        for _ in range(3)
    ]
    _write_cul_outcomes(tmp_path, rows)
    cfg_path = _make_config(tmp_path, cul_enabled=True, jev_enabled=False)

    result, alarms = org_vitals._check_cul_outcomes(tmp_path, tmp_path / ".ops", {"enabled": True})
    assert result["status"] == "alarm"
    assert result["cul_outcomes_count"] == 3
    assert result["cul_live_success_count"] == 0
    assert result["cul_abstention_rate"] == 1.0
    assert result["cul_task_success_rate"] == 0.0
    assert any(a.get("code") == "CUL_ALL_ABSTAINED" and a.get("severity") == "alarm" for a in alarms)

    report = org_vitals.run_vitals(repo_root=tmp_path, config_path=cfg_path, fast_local_only=True)
    assert report["health_state"] == "degraded"

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(_SCRIPTS_DIR / "org_vitals.py"),
            "--repo-root",
            str(tmp_path),
            "--config-path",
            str(cfg_path),
            "--fast-local-only",
            "--assert-live",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode != 0


def test_cul_mixed_failed_non_abstained_emits_no_live_success(tmp_path: Path) -> None:
    rows = [
        {"backend": "python_gate", "task_success": False, "abstained": False, "action_latency_ms": 12.5},
        {"backend": "python_gate", "task_success": False, "abstained": True, "action_latency_ms": 0.0},
    ]
    _write_cul_outcomes(tmp_path, rows)
    cfg_path = _make_config(tmp_path, cul_enabled=True, jev_enabled=False)

    result, alarms = org_vitals._check_cul_outcomes(tmp_path, tmp_path / ".ops", {"enabled": True})
    assert result["status"] == "alarm"
    assert result["cul_live_success_count"] == 0
    assert result["cul_abstention_rate"] == 0.5
    assert any(a.get("code") == "CUL_NO_LIVE_SUCCESS" and a.get("severity") == "alarm" for a in alarms)

    report = org_vitals.run_vitals(repo_root=tmp_path, config_path=cfg_path, fast_local_only=True)
    assert report["health_state"] == "degraded"


def test_cul_genuine_live_success_is_ok(tmp_path: Path) -> None:
    rows = [
        {"backend": "python_gate", "task_success": True, "abstained": False, "action_latency_ms": 18.0},
        {"backend": "python_gate", "task_success": False, "abstained": True, "action_latency_ms": 0.0},
    ]
    _write_cul_outcomes(tmp_path, rows)

    result, alarms = org_vitals._check_cul_outcomes(tmp_path, tmp_path / ".ops", {"enabled": True})
    assert result["status"] == "ok"
    assert result["cul_live_success_count"] == 1
    assert result["cul_task_success_rate"] == 0.5
    assert result["cul_abstention_rate"] == 0.5
    assert alarms == []


def test_cul_missing_and_empty_preserve_behavior(tmp_path: Path) -> None:
    res_disabled, alarms_disabled = org_vitals._check_cul_outcomes(
        tmp_path, tmp_path / ".ops", {"enabled": False}
    )
    assert res_disabled["status"] == "disabled"
    assert res_disabled["cul_outcomes_count"] == 0
    assert alarms_disabled == []

    _write_cul_outcomes(tmp_path, [])
    res_enabled, alarms_enabled = org_vitals._check_cul_outcomes(
        tmp_path, tmp_path / ".ops", {"enabled": True}
    )
    assert res_enabled["status"] == "no_opportunity"
    assert res_enabled["cul_outcomes_count"] == 0
    assert alarms_enabled == []


# ---------------------------------------------------------------------------
# Bug 2: _is_valid_jev_routing_row nested status & ranking_source
# ---------------------------------------------------------------------------


def test_jev_done_audit_nested_status_validation() -> None:
    now = time.time()
    ok_row = {
        "event": "jev_done_audit",
        "ts": now,
        "result": {"jev_status": "ok"},
    }
    assert org_vitals._is_valid_jev_routing_row(ok_row, now_ts=now, max_age_s=3600.0) is True

    for bad_status in ("error", "offline", "dry_run"):
        bad_row = {
            "event": "jev_done_audit",
            "ts": now,
            "result": {"jev_status": bad_status},
        }
        assert org_vitals._is_valid_jev_routing_row(bad_row, now_ts=now, max_age_s=3600.0) is False


def test_jev_crosscheck_rank_source_validation() -> None:
    now = time.time()
    live_row = {
        "event": "jev_crosscheck_rank",
        "ts": now,
        "ranking_source": "jev_live",
    }
    assert org_vitals._is_valid_jev_routing_row(live_row, now_ts=now, max_age_s=3600.0) is True

    for bad_source in ("fixture", "jev_file", "deterministic_fallback"):
        bad_row = {
            "event": "jev_crosscheck_rank",
            "ts": now,
            "ranking_source": bad_source,
        }
        assert org_vitals._is_valid_jev_routing_row(bad_row, now_ts=now, max_age_s=3600.0) is False

    offline_row = {
        "event": "jev_crosscheck_rank",
        "ts": now,
        "ranking_source": "jev_live",
        "offline": True,
    }
    assert org_vitals._is_valid_jev_routing_row(offline_row, now_ts=now, max_age_s=3600.0) is False


def test_jev_routing_row_stale_timestamp_rejected() -> None:
    now = time.time()
    stale_row = {
        "event": "jev_done_audit",
        "ts": now - 90000.0,
        "result": {"jev_status": "ok"},
    }
    assert org_vitals._is_valid_jev_routing_row(stale_row, now_ts=now, max_age_s=86400.0) is False


def test_jev_routing_row_stale_ts_utc_and_timestamp_utc_rejected() -> None:
    from datetime import datetime, timezone

    now = time.time()
    stale_iso = datetime.fromtimestamp(now - 90000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    done_audit_stale = {
        "event": "jev_done_audit",
        "ts_utc": stale_iso,
        "result": {"jev_status": "ok"},
    }
    crosscheck_stale = {
        "event": "jev_crosscheck_rank",
        "timestamp_utc": stale_iso,
        "ranking_source": "jev_live",
    }
    assert org_vitals._is_valid_jev_routing_row(done_audit_stale, now_ts=now, max_age_s=86400.0) is False
    assert org_vitals._is_valid_jev_routing_row(crosscheck_stale, now_ts=now, max_age_s=86400.0) is False


def test_jev_invalid_source_rejected_even_with_nested_ok_status() -> None:
    now = time.time()
    for bad_source in ("fixture", "jev_file", "deterministic_fallback"):
        row = {
            "event": "jev_done_audit",
            "ts": now,
            "source": bad_source,
            "result": {"jev_status": "ok"},
        }
        assert org_vitals._is_valid_jev_routing_row(row, now_ts=now, max_age_s=3600.0) is False


def test_cul_raw_count_live_success_not_masked_by_rounded_rates(tmp_path: Path) -> None:
    rows = [{"backend": "python_gate", "task_success": True, "abstained": False, "action_latency_ms": 15.0}]
    rows.extend(
        {"backend": "python_gate", "task_success": False, "abstained": True, "action_latency_ms": 0.0}
        for _ in range(20000)
    )
    _write_cul_outcomes(tmp_path, rows)

    result, alarms = org_vitals._check_cul_outcomes(tmp_path, tmp_path / ".ops", {"enabled": True})
    assert result["status"] == "ok"
    assert result["cul_live_success_count"] == 1
    assert result["cul_task_success_rate"] == 0.0
    assert result["cul_abstention_rate"] == 1.0
    assert alarms == []


# ---------------------------------------------------------------------------
# Bug 3: merge_train.resolve_jev_live_config & _run_behavioral_crosscheck
# ---------------------------------------------------------------------------


def test_resolve_jev_live_config_adapter_fallback_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    cfg_path = tmp_path / "missing_config.json"

    resolved = merge_train.resolve_jev_live_config(config_path=cfg_path)
    assert resolved["configured"] is True
    assert resolved["source"] == "jev_adapter"


def test_resolve_jev_live_config_adapter_fallback_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False)
    cfg_path = tmp_path / "missing_config.json"

    resolved = merge_train.resolve_jev_live_config(config_path=cfg_path)
    assert resolved["configured"] is False
    assert resolved["source"] == "none"


def test_resolve_jev_live_config_env_takes_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-env-key-placeholder")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    cfg_path = tmp_path / "missing_config.json"

    resolved = merge_train.resolve_jev_live_config(config_path=cfg_path)
    assert resolved["configured"] is True
    assert resolved["source"] == "env"


def test_run_behavioral_crosscheck_uses_jev_rank_when_adapter_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wt_root = tmp_path / "wt"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)

    calls: list[dict[str, Any]] = []

    def _fake_run_crosscheck(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        return {"verdict": "no_interaction_in_probes", "ranking_source": "jev_live"}

    monkeypatch.setattr(behavioral_crosscheck, "run_crosscheck", _fake_run_crosscheck)

    merge_train._run_behavioral_crosscheck(
        base="main",
        branches=["feat-a", "feat-b"],
        test_cmd="",
        crosscheck_cmd="echo ok",
        crosscheck_policy="gate_p0",
        repo_root=repo,
        worktree_root=wt_root,
        timeout=30,
    )
    assert len(calls) == 1
    assert calls[0].get("jev_rank") is True
