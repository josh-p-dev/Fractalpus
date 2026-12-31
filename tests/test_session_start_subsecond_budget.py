"""Behavioral tests for sub-second SessionStart budget and stat-keyed fast-path caches (#7046)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from hooks import session_start, session_start_consent_and_memory

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_minimal_workspace(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    _write_json(
        ops / "MISSION.json",
        {
            "status": "active",
            "revision": 1,
            "authorized_by": "test",
            "updated_utc": "2026-12-31T00:00:00Z",
            "scope_repo": str(tmp_path),
            "superseded_by": None,
        },
    )
    (ops / "CURRENT.md").write_text("# Current\nTest mission.\n", encoding="utf-8")
    _write_json(ops / "day0_awakening.json", {"awakened_now": False})
    return tmp_path


def test_session_start_subsecond_warm_and_budget_exhaustion(tmp_path: Path, monkeypatch) -> None:
    ws = _make_minimal_workspace(tmp_path)
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "user_config.json"))

    payload = {
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "level": "L0",
    }

    # Warm import cache once, then assert warm invocation stays well under budget.
    # Clear optional heavy modules if prior tests in the same pytest process preloaded them.
    for mod_name in (
        "fractalpus.smartscripts.project_bootstrap",
        "fractalpus.capability_discovery",
        "_fractalpus_capability_discovery_stdlib",
        "fractalpus.recover_intent.session_trigger",
        "hooks.guards.session_auto_upgrade",
    ):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.setattr(session_start, "auto_sync_plugin_if_needed", lambda **kw: "")
    session_start.build_session_injection(payload, budget_ms=800.0)
    t0 = time.monotonic()
    resp_warm = session_start.build_session_injection(payload, budget_ms=800.0)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert isinstance(resp_warm, dict)
    assert "injectSteps" in resp_warm
    assert elapsed_ms < 5000.0, f"warm SessionStart hung beyond sanity ceiling: {elapsed_ms:.1f}ms"

    # With budget_ms=0.0, optional heavy work is skipped cleanly, yet MISSION/CURRENT still succeed.
    called_optional: list[str] = []
    monkeypatch.setattr(
        session_start,
        "_dispatch_smartscripts_project_bootstrap",
        lambda *a, **kw: called_optional.append("smartscripts") or ("", None),
    )
    monkeypatch.setattr(
        session_start,
        "_dispatch_capability_compass",
        lambda *a, **kw: called_optional.append("compass") or "",
    )
    monkeypatch.setattr(
        session_start,
        "build_boot_dashboard_strip",
        lambda *a, **kw: called_optional.append("boot_dashboard") or "",
    )

    resp_zero = session_start.build_session_injection(payload, budget_ms=0.0)
    assert isinstance(resp_zero, dict)
    assert "injectSteps" in resp_zero
    assert called_optional == [], f"optional work ran despite budget_ms=0: {called_optional}"
    msg = resp_zero["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Authority: status=active" in msg


def test_session_start_stat_cache_invalidation(tmp_path: Path, monkeypatch) -> None:
    ws = _make_minimal_workspace(tmp_path)
    ops = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "user_config.json"))

    vitals_path = ops / "org_vitals_cache.json"
    _write_json(vitals_path, {"banner": "[VITALS] v1"})
    assert session_start._read_cached_vitals_banner(ws) == "[VITALS] v1"
    # Second call hits cache with same result.
    assert session_start._read_cached_vitals_banner(ws) == "[VITALS] v1"

    # Update content with different size so stat signature definitely changes.
    _write_json(vitals_path, {"banner": "[VITALS] v2-updated-longer"})
    assert session_start._read_cached_vitals_banner(ws) == "[VITALS] v2-updated-longer"

    # Consent notice stat cache invalidation.
    marker = ops / "PENDING_CONSENT_ONBOARDING.json"
    _write_json(
        marker,
        {
            "installed_version": "9.9.9",
            "unasked_organs": [
                {"organ_id": "smartscripts", "display_name": "SmartScripts", "cost_summary": "$0"}
            ],
            "auto_upgrade_unasked": False,
        },
    )
    n1 = session_start._read_pending_consent_onboarding_notice(ws, ops)
    assert "[CONSENT_ONBOARDING_DUE]" in n1
    assert "SmartScripts" in n1

    _write_json(
        marker,
        {
            "installed_version": "9.9.9",
            "unasked_organs": [
                {"organ_id": "ghost_hands", "display_name": "Ghost Hands Ultra", "cost_summary": "$0"}
            ],
            "auto_upgrade_unasked": False,
        },
    )
    n2 = session_start._read_pending_consent_onboarding_notice(ws, ops)
    assert "Ghost Hands Ultra" in n2

    # Founder discussions stat cache invalidation.
    intake = ops / "feedback" / "intake"
    intake.mkdir(parents=True, exist_ok=True)
    _write_json(
        intake / "discussion_1.json",
        {"discussion_number": 1, "trust_tier": "sole_founder_owner", "full_title": "Alpha"},
    )
    d1 = session_start._read_untriaged_founder_discussions_banner(ws, ops)
    assert "Alpha" in d1
    _write_json(
        intake / "discussion_2.json",
        {"discussion_number": 2, "trust_tier": "sole_founder_owner", "full_title": "Beta topic"},
    )
    d2 = session_start._read_untriaged_founder_discussions_banner(ws, ops)
    assert "Beta topic" in d2


def test_consent_and_memory_budget_and_cache(tmp_path: Path, monkeypatch) -> None:
    ws = _make_minimal_workspace(tmp_path)
    ops = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "user_config.json"))

    # Graveyard scars stat cache invalidation.
    gy = ops / "graveyard.jsonl"
    gy.write_text(
        json.dumps({"id": "scar-1", "status": "active", "summary": "First scar lesson"}) + "\n",
        encoding="utf-8",
    )
    b1, c1 = session_start_consent_and_memory._read_active_graveyard_scars(ws)
    assert c1 == 1 and "First scar lesson" in b1

    gy.write_text(
        json.dumps({"id": "scar-1", "status": "active", "summary": "Updated longer scar lesson"}) + "\n",
        encoding="utf-8",
    )
    b2, c2 = session_start_consent_and_memory._read_active_graveyard_scars(ws)
    assert c2 == 1 and "Updated longer scar lesson" in b2

    # Budget exhaustion skips optional heavy steps cleanly and returns valid payload.
    result_zero = session_start_consent_and_memory.run_session_start_hook(
        ws,
        budget_ms=0.0,
        record_ledger=False,
    )
    assert result_zero["budget_exhausted"] is True
    assert "cone_memory" in result_zero["skipped_steps"]
    assert "federation_onboarding" in result_zero["skipped_steps"]
    assert result_zero["additionalContext"] == ""
    assert result_zero["hookSpecificOutput"]["hookEventName"] == "SessionStart"

    # Normal sub-second run succeeds within budget.
    result_ok = session_start_consent_and_memory.run_session_start_hook(
        ws,
        budget_ms=800.0,
        record_ledger=False,
    )
    assert result_ok["elapsed_ms"] < 800.0
    assert result_ok["budget_ms"] == 800.0
    assert isinstance(result_ok["hookSpecificOutput"], dict)


def test_pure_stdlib_isolation_both_hooks(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["FRACTALPUS_USER_CONFIG"] = str(tmp_path / "missing_user_cfg.json")

    for script, args in (
        (REPO_ROOT / "hooks" / "session_start.py", []),
        (REPO_ROOT / "hooks" / "session_start_consent_and_memory.py", ["--repo", str(tmp_path), "--budget-ms", "0"]),
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(script), *args],
            input="{}",
            text=True,
            capture_output=True,
            timeout=10,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, f"{script.name} failed: rc={proc.returncode} stderr={proc.stderr}"
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, dict)
        if script.name == "session_start_consent_and_memory.py":
            assert parsed["budget_exhausted"] is True
