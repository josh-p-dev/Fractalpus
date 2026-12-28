"""Behavioral tests for Surface C1: Python SessionStart V16 alignment & level-aware boot."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_PATH = REPO_ROOT / "hooks" / "session_start.py"
PCP_CELL_PATH = REPO_ROOT / "hooks" / "session_start_cells" / "pcp_hydration_cell.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def session_start_mod():
    return _load_module("hooks._test_v16_session_start", SESSION_START_PATH)


@pytest.fixture()
def pcp_cell_mod():
    return _load_module("hooks.session_start_cells._test_v16_pcp_cell", PCP_CELL_PATH)


def _extract_msg(response: dict[str, Any]) -> str:
    steps = response.get("injectSteps") or []
    if not steps:
        return ""
    return str((steps[0].get("systemMessage") or {}).get("systemMessage") or "")


def _make_fixture_workspace(
    tmp_path: Path,
    *,
    board_cache_age_sec: float | None = 7200.0,
    with_autopilot: bool = True,
) -> Path:
    ws = tmp_path / "ws"
    ops = ws / ".ops"
    ops.mkdir(parents=True)
    # Mark day0 awakened so we don't trigger day0 side effects
    (ops / "day0_awakening.json").write_text(json.dumps({"awakened": True}), encoding="utf-8")
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "revision": 42,
                "authorized_by": "test",
                "updated_utc": "2026-12-28T00:00:00Z",
                "scope_repo": str(ws),
            }
        ),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text("# Current\nActive wave details.\n", encoding="utf-8")
    if board_cache_age_sec is not None:
        (ops / "board_audit_cache.json").write_text(
            json.dumps(
                {
                    "schema": "board_audit_cache.v1",
                    "stale_in_progress": 2,
                    "starved_mega_epics": 1,
                    "total_findings": 3,
                    "generated_at_epoch": time.time() - board_cache_age_sec,
                }
            ),
            encoding="utf-8",
        )
    if with_autopilot:
        (ops / "autopilot_daemon.json").write_text(
            json.dumps(
                {
                    "status": "running",
                    "pid": 12345,
                    "mode": "heartbeat",
                    "wave_id": "v16",
                }
            ),
            encoding="utf-8",
        )
    return ws


class TestV16WordingAndReflex:
    def test_autonomic_reflex_uses_4_tier(self, pcp_cell_mod):
        reflex = pcp_cell_mod._AUTONOMIC_REFLEX
        assert "L0->L1->L2->L3->/swarm" in reflex
        assert "L0->L1->L2->worker" not in reflex

    @pytest.mark.parametrize("level", ["L0", "L1"])
    def test_coordinator_session_start_has_4_tier_mandate(self, session_start_mod, tmp_path, level):
        ws = _make_fixture_workspace(tmp_path)
        resp = session_start_mod.build_session_injection(
            {"cwd": str(ws), "workspacePaths": [str(ws)], "level": level}
        )
        msg = _extract_msg(resp)
        assert "L0 -> L1 -> L2 -> Mode A L3 -> /swarm" in msg
        assert "L0 -> L1 -> L2 -> worker" not in msg
        assert "L2 workers via" not in msg
        assert "L0->L1->L2->worker" not in msg


class TestBoardAuditDigest:
    def test_returns_empty_for_none_or_zero_counts(self, pcp_cell_mod):
        assert pcp_cell_mod.format_board_audit_digest(None) == ""
        assert pcp_cell_mod.format_board_audit_digest({}) == ""
        assert (
            pcp_cell_mod.format_board_audit_digest(
                {"stale_in_progress": 0, "starved_mega_epics": 0, "total_findings": 0}
            )
            == ""
        )

    def test_fresh_cache_has_age_and_no_stale_marker(self, pcp_cell_mod):
        now = 1_800_000_000.0
        out = pcp_cell_mod.format_board_audit_digest(
            {
                "stale_in_progress": 2,
                "starved_mega_epics": 1,
                "total_findings": 3,
                "generated_at_epoch": now - 720.0,
            },
            now_epoch=now,
        )
        assert "[BOARD DRIFT]" in out
        assert "stale_in_progress=2" in out
        assert "starved_mega_epics=1" in out
        assert "total=3" in out
        assert "age=12m" in out
        assert "[STALE]" not in out

    def test_stale_cache_has_age_and_stale_marker(self, pcp_cell_mod):
        now = 1_800_000_000.0
        out = pcp_cell_mod.format_board_audit_digest(
            {
                "stale_in_progress": 1,
                "starved_mega_epics": 2,
                "total_findings": 3,
                "generated_at_epoch": now - 7200.0,
            },
            now_epoch=now,
        )
        assert "[BOARD DRIFT]" in out
        assert "age=2h" in out
        assert "[STALE]" in out

    def test_iso_timestamp_and_missing_timestamp(self, pcp_cell_mod):
        out_iso = pcp_cell_mod.format_board_audit_digest(
            {
                "stale_in_progress": 1,
                "starved_mega_epics": 0,
                "total_findings": 1,
                "generated_at": "2026-12-28T00:00:00Z",
            },
            now_epoch=1798416000.0 + 30.0,
        )
        assert "[BOARD DRIFT]" in out_iso
        assert "age=<1m" in out_iso
        assert "[STALE]" not in out_iso

        out_no_ts = pcp_cell_mod.format_board_audit_digest(
            {"stale_in_progress": 1, "starved_mega_epics": 0, "total_findings": 1}
        )
        assert out_no_ts == (
            "[BOARD DRIFT] stale_in_progress=1 starved_mega_epics=0 total=1 "
            "(run: python scripts/org_vitals.py --check-board)"
        )


class TestResolveCallerLevel:
    def test_payload_fields_and_normalization(self, session_start_mod, monkeypatch):
        for k in ("FRACTALPUS_LEVEL", "FRACTALPUS_CALLER_LEVEL", "PCP_LEVEL"):
            monkeypatch.delenv(k, raising=False)
        assert session_start_mod.resolve_caller_level({"level": "l1"}) == "L1"
        assert session_start_mod.resolve_caller_level({"caller_level": "L2"}) == "L2"
        assert session_start_mod.resolve_caller_level({"shift_card": {"level": "l3"}}) == "L3"
        assert session_start_mod.resolve_caller_level({"level": "subagent"}) == "worker"
        assert session_start_mod.resolve_caller_level({"level": "leaf"}) == "worker"
        assert session_start_mod.resolve_caller_level({}) == "L0"

    def test_env_pcp_card_and_shift_file(self, session_start_mod, monkeypatch, tmp_path):
        for k in ("FRACTALPUS_LEVEL", "FRACTALPUS_CALLER_LEVEL", "PCP_LEVEL"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("FRACTALPUS_LEVEL", "l2")
        assert session_start_mod.resolve_caller_level({}) == "L2"

        monkeypatch.delenv("FRACTALPUS_LEVEL")
        art = tmp_path / "art"
        art.mkdir()
        (art / "pcp_card.json").write_text(json.dumps({"level": "L3"}), encoding="utf-8")
        assert session_start_mod.resolve_caller_level({}, artifact_dir=str(art)) == "L3"

        ws = tmp_path / "ws"
        shifts = ws / ".ops" / "shifts"
        shifts.mkdir(parents=True)
        (shifts / "abc-123.json").write_text(json.dumps({"level": "worker"}), encoding="utf-8")
        assert session_start_mod.resolve_caller_level({}, ws_root=ws, cid="abc-123") == "worker"


class TestLevelAwareOutputAndPerf:
    def test_coordinator_includes_board_drift_and_autopilot(self, session_start_mod, tmp_path):
        ws = _make_fixture_workspace(tmp_path, board_cache_age_sec=7200.0, with_autopilot=True)
        for level in ("L0", "L1"):
            msg = _extract_msg(
                session_start_mod.build_session_injection(
                    {"cwd": str(ws), "workspacePaths": [str(ws)], "level": level}
                )
            )
            assert f"level={level}" in msg
            assert "[BOARD DRIFT]" in msg
            assert "[STALE]" in msg
            assert "[AUTOPILOT]" in msg

    @pytest.mark.parametrize("level", ["L2", "L3", "worker"])
    def test_non_coordinator_is_slim_and_omits_coordinator_blocks(
        self, session_start_mod, tmp_path, level
    ):
        ws = _make_fixture_workspace(tmp_path, board_cache_age_sec=7200.0, with_autopilot=True)
        l0_msg = _extract_msg(
            session_start_mod.build_session_injection(
                {"cwd": str(ws), "workspacePaths": [str(ws)], "level": "L0"}
            )
        )
        sub_msg = _extract_msg(
            session_start_mod.build_session_injection(
                {"cwd": str(ws), "workspacePaths": [str(ws)], "level": level}
            )
        )
        assert f"level={level}" in sub_msg
        assert f"Topology Mandate ({level}):" in sub_msg
        assert "[STRATEGIC PORTFOLIO" not in sub_msg
        assert "Peer-Swarm Co-Ownership Mandate" not in sub_msg
        assert "GitHub Board Mandate" not in sub_msg
        assert "Research-First & RSI Mandate" not in sub_msg
        assert "[BOARD DRIFT]" not in sub_msg
        assert len(sub_msg) < len(l0_msg) * 0.60

    def test_in_process_latency_under_200ms(self, session_start_mod, tmp_path):
        ws = _make_fixture_workspace(tmp_path, board_cache_age_sec=60.0, with_autopilot=True)
        # Warm import cache once
        session_start_mod.build_session_injection(
            {"cwd": str(ws), "workspacePaths": [str(ws)], "level": "L0"}
        )
        for level in ("L0", "L3"):
            t0 = time.perf_counter()
            session_start_mod.build_session_injection(
                {"cwd": str(ws), "workspacePaths": [str(ws)], "level": level}
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert elapsed_ms < 200.0, f"{level} took {elapsed_ms:.1f}ms (>=200ms)"

    def test_pure_stdlib_isolation_subprocess(self, tmp_path):
        ws = _make_fixture_workspace(tmp_path, board_cache_age_sec=60.0, with_autopilot=True)
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(SESSION_START_PATH)],
            cwd=str(REPO_ROOT),
            input=json.dumps({"cwd": str(ws), "workspacePaths": [str(ws)]}).encode("utf-8"),
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}"
        parsed = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        assert isinstance(parsed, dict)
        assert "injectSteps" in parsed
