"""Offline unit & regression tests for Mega-Epic strategic continuity hooks.

Covers both:
  - hooks/session_start.py (SessionStart hook CLI/JSON contract)
  - hooks/pcp_recovery_hook.py (PreInvocation PCP recovery hook CLI/JSON contract)

All tests run strictly offline against isolated tmp_path repos with a stubbed
`gh` executable on PATH (never touching the live network).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_HOOK = REPO_ROOT / "hooks" / "session_start.py"
PCP_RECOVERY_HOOK = REPO_ROOT / "hooks" / "pcp_recovery_hook.py"

MATURITY_LADDER = (
    "PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> "
    "INTEGRATION_VERIFIED -> LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT"
)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_stub_gh_dir(tmp_path: Path, exit_code: int = 1, stdout: str = "", stderr: str = "offline") -> Path:
    """Create a directory containing a stub `gh` CLI that never hits the network."""
    bin_dir = tmp_path / "_stub_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = bin_dir / "gh.cmd"
        lines = ["@echo off"]
        if stdout:
            lines.append(f"echo {stdout}")
        if stderr:
            lines.append(f"echo {stderr} 1>&2")
        lines.append(f"exit /b {exit_code}")
        script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    else:
        script = bin_dir / "gh"
        lines = ["#!/bin/sh"]
        if stdout:
            lines.append(f"printf '%s\\n' {stdout!r}")
        if stderr:
            lines.append(f"printf '%s\\n' {stderr!r} >&2")
        lines.append(f"exit {exit_code}")
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        script.chmod(0o755)
    return bin_dir


def _offline_env(tmp_path: Path, *, gh_exit_code: int = 1) -> dict[str, str]:
    bin_dir = _make_stub_gh_dir(tmp_path, exit_code=gh_exit_code)
    env = os.environ.copy()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["NO_COLOR"] = "1"
    return env


def _init_repo(
    tmp_path: Path,
    *,
    github_repo: str | None = "owner/repo",
    current_md: str = "# Live State\nAll good.\n",
    cache_obj: dict[str, Any] | str | None = None,
) -> Path:
    ws = tmp_path / "repo"
    ops = ws / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    mission = {
        "schema": "mission.v1",
        "status": "active",
        "scope_repo": os.path.realpath(str(ws)),
        "superseded_by": None,
        "goal": "Test strategic continuity hooks",
    }
    (ops / "MISSION.json").write_text(json.dumps(mission), encoding="utf-8")

    cfg: dict[str, Any] = {}
    if github_repo is not None:
        cfg["github"] = {"repo": github_repo}
    (ops / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")

    (ops / "CURRENT.md").write_text(current_md, encoding="utf-8")

    if cache_obj is not None:
        cache_path = ops / "mega_epics_cache.json"
        if isinstance(cache_obj, str):
            cache_path.write_text(cache_obj, encoding="utf-8")
        else:
            cache_path.write_text(json.dumps(cache_obj, indent=2), encoding="utf-8")

    return ws


def _run_hook(hook_path: Path, payload: dict[str, Any], *, cwd: Path, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, str(hook_path)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(cwd),
        env=env,
        timeout=15,
        check=False,
    )
    data: dict[str, Any] = {}
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc, data


def _extract_system_message(result: dict[str, Any]) -> str:
    steps = result.get("injectSteps") or []
    if not steps:
        return ""
    return str(steps[0].get("systemMessage", {}).get("systemMessage", ""))


def _make_pcp_payload(tmp_path: Path, ws: Path, *, cid: str = "conv-continuity-1") -> dict[str, Any]:
    art_dir = tmp_path / "artifacts" / cid
    logs_dir = art_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    transcript = logs_dir / "transcript.jsonl"
    cp_line = json.dumps(
        {
            "step_index": 5,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "content": "Context compacted.",
        }
    )
    transcript.write_text(cp_line + "\n", encoding="utf-8")
    return {
        "conversationId": cid,
        "cwd": str(ws),
        "workspacePaths": [str(ws)],
        "artifactDirectoryPath": str(art_dir),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 6,
    }


def _extract_section(text: str, start_marker: str, end_markers: tuple[str, ...] = ()) -> str:
    idx = text.find(start_marker)
    if idx == -1:
        return ""
    tail = text[idx:]
    end = len(tail)
    for marker in end_markers:
        m_idx = tail.find(marker, len(start_marker))
        if m_idx != -1 and m_idx < end:
            end = m_idx
    return tail[:end].rstrip()


def _sample_cache(
    *,
    fetched_at: str | None = None,
    repo: str = "owner/repo",
    active_children: int = 1,
    extra_epics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if fetched_at is None:
        fetched_at = _iso_utc(datetime.now(timezone.utc) - timedelta(minutes=5))
    epics = [
        {
            "number": 317,
            "title": "Mega-Epic D: Strategic Continuity & RSI",
            "updatedAt": fetched_at,
            "labels": ["type:mega-epic", "maturity:implemented"],
            "maturity": "IMPLEMENTED",
            "active_children": active_children,
        }
    ]
    if extra_epics:
        epics.extend(extra_epics)
    return {
        "schema": "mega_epic_portfolio.v1",
        "fetched_at": fetched_at,
        "repo": repo,
        "mega_epics": epics,
    }


# ---------------------------------------------------------------------------
# SessionStart hook tests
# ---------------------------------------------------------------------------


def test_session_start_fresh_cache_survives_current_md_clamp(tmp_path: Path) -> None:
    huge_current = "# Huge Live State\n" + ("X" * 6200)
    cache = _sample_cache(
        extra_epics=[
            {
                "number": 318,
                "title": "Mega-Epic E: Autonomous Verification",
                "updatedAt": _iso_utc(datetime.now(timezone.utc) - timedelta(minutes=10)),
                "labels": ["type:mega-epic", "maturity:unit_verified"],
                "maturity": "UNIT_VERIFIED",
                "active_children": 2,
            }
        ]
    )
    ws = _init_repo(tmp_path, github_repo="owner/repo", current_md=huge_current, cache_obj=cache)
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(SESSION_START_HOOK, {"cwd": str(ws)}, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]" in msg
    assert "#317" in msg or "317" in msg
    assert "Mega-Epic D: Strategic Continuity & RSI" in msg
    assert "#318" in msg or "318" in msg
    assert "Mega-Epic E: Autonomous Verification" in msg
    assert MATURITY_LADDER in msg

    digest = _extract_section(
        msg,
        "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]",
        end_markers=("\n\n#", "\n# Huge Live State", "\n---"),
    )
    assert len(digest) <= 1200, f"Strategic portfolio digest exceeded 1200 chars: {len(digest)}"


def test_session_start_stale_cache_emits_warning_without_crashing(tmp_path: Path) -> None:
    stale_ts = _iso_utc(datetime.now(timezone.utc) - timedelta(hours=3))
    cache = _sample_cache(fetched_at=stale_ts, active_children=0)
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=cache)
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(SESSION_START_HOOK, {"cwd": str(ws)}, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "PORTFOLIO_CACHE_STALE" in msg
    assert "[STARVATION ALARM]" in msg


def test_session_start_starved_mega_epic_emits_starvation_alarm(tmp_path: Path) -> None:
    cache = _sample_cache(active_children=0)
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=cache)
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(SESSION_START_HOOK, {"cwd": str(ws)}, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "[STARVATION ALARM]" in msg
    assert "317" in msg


@pytest.mark.parametrize("github_repo", ["", None])
def test_session_start_external_day1_repo_has_zero_false_alarms(tmp_path: Path, github_repo: str | None) -> None:
    ws = _init_repo(tmp_path, github_repo=github_repo, cache_obj=None)
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(SESSION_START_HOOK, {"cwd": str(ws)}, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "[STRATEGIC PORTFOLIO" not in msg
    assert "[STARVATION ALARM]" not in msg
    assert "PORTFOLIO_CACHE_STALE" not in msg


# ---------------------------------------------------------------------------
# PCP recovery hook tests
# ---------------------------------------------------------------------------


def test_pcp_recovery_injects_strategic_portfolio_anchor_bounded(tmp_path: Path) -> None:
    cache = _sample_cache(
        active_children=0,
        extra_epics=[
            {
                "number": 319,
                "title": "Mega-Epic F: Telemetry & Cost Guardrails",
                "updatedAt": _iso_utc(datetime.now(timezone.utc) - timedelta(minutes=8)),
                "labels": ["type:mega-epic", "maturity:live_verified"],
                "maturity": "LIVE_VERIFIED",
                "active_children": 2,
            }
        ],
    )
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=cache)
    payload = _make_pcp_payload(tmp_path, ws, cid="conv-pcp-valid")
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(PCP_RECOVERY_HOOK, payload, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "[STRATEGIC PORTFOLIO ANCHOR]" in msg
    assert "317" in msg
    assert "Mega-Epic D: Strategic Continuity & RSI" in msg
    assert "IMPLEMENTED" in msg
    assert "319" in msg
    assert "Mega-Epic F: Telemetry & Cost Guardrails" in msg
    assert "LIVE_VERIFIED" in msg
    assert "STARV" in msg.upper()

    anchor = _extract_section(
        msg,
        "[STRATEGIC PORTFOLIO ANCHOR]",
        end_markers=("## Anchored Compaction Trail", "## [SHIFT_ROTATION_TRIGGER]"),
    )
    assert len(anchor) <= 800, f"PCP strategic portfolio anchor exceeded 800 chars: {len(anchor)}"

    trail_idx = msg.find("## Anchored Compaction Trail")
    if trail_idx != -1:
        assert msg.find("[STRATEGIC PORTFOLIO ANCHOR]") < trail_idx


def test_pcp_recovery_missing_cache_is_silent_noop(tmp_path: Path) -> None:
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=None)
    payload = _make_pcp_payload(tmp_path, ws, cid="conv-pcp-missing")
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(PCP_RECOVERY_HOOK, payload, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert "[STRATEGIC PORTFOLIO ANCHOR]" not in msg


def test_pcp_recovery_corrupt_cache_fails_open_with_warning(tmp_path: Path) -> None:
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj="{not valid json!!!")
    payload = _make_pcp_payload(tmp_path, ws, cid="conv-pcp-corrupt")
    env = _offline_env(tmp_path, gh_exit_code=1)

    proc, result = _run_hook(PCP_RECOVERY_HOOK, payload, cwd=ws, env=env)
    assert proc.returncode == 0
    msg = _extract_system_message(result)

    assert msg != ""
    assert any(tok in msg.upper() for tok in ("WARN", "CORRUPT", "MALFORMED", "INVALID", "PORTFOLIO"))


# ---------------------------------------------------------------------------
# Pass-1 Sniper regression tests (priority pins, repo guard, label objects,
# malformed cache rejection, & offline refresh mock assertion)
# ---------------------------------------------------------------------------


def _import_hook_module(name: str, path: Path) -> Any:
    import importlib.util

    helper_path = REPO_ROOT / "scripts" / "_sibling_loader.py"
    helper_mod = sys.modules.get("_sibling_loader")
    if helper_mod is None:
        helper_spec = importlib.util.spec_from_file_location("_sibling_loader", helper_path)
        assert helper_spec is not None and helper_spec.loader is not None
        helper_mod = importlib.util.module_from_spec(helper_spec)
        sys.modules["_sibling_loader"] = helper_mod
        helper_spec.loader.exec_module(helper_mod)
    return helper_mod.load_sibling_module(path.stem, base_dir=path.parent, cache_name=name)


def test_pcp_append_preserves_priority_shift_pins_at_8192_budget() -> None:
    pcp_mod = _import_hook_module("pcp_recovery_hook_pins_test", PCP_RECOVERY_HOOK)
    pins = "## Dynamic Mid-Shift Pins (Highest-Priority Breadcrumbs)\n1. Keep PR #326 green.\n2. Do not drop pins."
    filler = "A" * 7800
    base = f"[HEADER]\n\n{filler}\n\n{pins}"
    trail = "[STRATEGIC PORTFOLIO ANCHOR]\n- #317 Mega-Epic D (IMPLEMENTED) [STARVATION ALARM]"

    out = pcp_mod._append_compaction_trail(base, trail, 8192)
    assert len(out) <= 8192
    assert "Keep PR #326 green." in out
    assert "Do not drop pins." in out
    assert "[STRATEGIC PORTFOLIO ANCHOR]" in out
    assert out.find("## Dynamic Mid-Shift Pins") < out.find("[STRATEGIC PORTFOLIO ANCHOR]")


def test_pcp_recovery_rejects_mismatched_repo_cache(tmp_path: Path) -> None:
    pcp_mod = _import_hook_module("pcp_recovery_hook_repo_test", PCP_RECOVERY_HOOK)
    cache = _sample_cache(repo="other/repo", active_children=0)
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=cache)

    assert pcp_mod.format_strategic_portfolio_anchor(ws) == ""


def test_pcp_recovery_normalizes_github_dict_label_objects(tmp_path: Path) -> None:
    pcp_mod = _import_hook_module("pcp_recovery_hook_labels_test", PCP_RECOVERY_HOOK)
    now_iso = _iso_utc(datetime.now(timezone.utc) - timedelta(minutes=2))
    cache = {
        "schema": "mega_epic_portfolio.v1",
        "fetched_at": now_iso,
        "repo": "owner/repo",
        "mega_epics": [
            {
                "number": 412,
                "title": "Dict Label Epic",
                "updatedAt": now_iso,
                "labels": [{"name": "status:starved"}, {"name": "maturity:adopted"}],
            }
        ],
    }
    ws = _init_repo(tmp_path, github_repo="owner/repo", cache_obj=cache)

    anchor = pcp_mod.format_strategic_portfolio_anchor(ws)
    assert "#412" in anchor
    assert "ADOPTED" in anchor
    assert "[STARVATION ALARM]" in anchor


def test_session_start_rejects_malformed_mega_epics_dict_and_calls_refresh_mock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ss_mod = _import_hook_module("session_start_malformed_test", SESSION_START_HOOK)
    now_iso = _iso_utc(datetime.now(timezone.utc) - timedelta(minutes=2))
    ws = _init_repo(
        tmp_path,
        github_repo="owner/repo",
        cache_obj={
            "schema": "mega_epic_portfolio.v1",
            "fetched_at": now_iso,
            "repo": "owner/repo",
            "mega_epics": {},
        },
    )
    cache_path = ws / ".ops" / "mega_epics_cache.json"
    assert ss_mod._read_portfolio_cache(cache_path, "owner/repo") is None

    calls: list[str] = []

    def _fake_refresh(gh_repo: str, *, timeout: float = 2.5) -> dict[str, Any] | None:
        _ = timeout
        calls.append(gh_repo)
        return None

    monkeypatch.setattr(ss_mod, "_refresh_mega_epics_from_gh", _fake_refresh)
    digest = ss_mod.build_strategic_portfolio_digest(ws)
    assert calls == ["owner/repo"]
    assert "(none open)" not in digest
