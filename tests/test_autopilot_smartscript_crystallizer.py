"""Behavioral tests for the Autopilot SmartScript Crystallizer Subsystem (Issue #4826)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems import discover_autopilot_subsystems
from fractalpus.autopilot.subsystems import smartscript_crystallizer as sc


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _setup_repo_with_motifs_and_chain(
    repo_root: Path,
    *,
    auto_activate: bool | None = True,
    top_level_auto_activate: bool | None = None,
    federation_opt_in: bool = False,
) -> None:
    ops = repo_root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    cfg: dict[str, Any] = {}
    smartscripts_cfg: dict[str, Any] = {}
    if auto_activate is not None:
        smartscripts_cfg["auto_activate"] = auto_activate
    if federation_opt_in:
        smartscripts_cfg["federation_opt_in"] = True
    if smartscripts_cfg:
        cfg["smartscripts"] = smartscripts_cfg
    if top_level_auto_activate is not None:
        cfg["smartscripts_auto_activate"] = top_level_auto_activate
    _write_json(ops / "fractalpus.json", cfg)

    wal_rows = [
        {
            "event_type": "tool_call",
            "session_id": "sess-1",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2026-12-30T01:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-1",
            "skill_id": "skill_A",
            "command": "skill_A",
            "exit_code": 0,
            "ts": "2026-12-30T01:00:01Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-1",
            "skill_id": "skill_B",
            "command": "skill_B",
            "exit_code": 0,
            "ts": "2026-12-30T01:00:02Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-2",
            "command": "git status --short",
            "exit_code": 0,
            "ts": "2026-12-30T02:00:00Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-2",
            "skill_id": "skill_A",
            "command": "skill_A",
            "exit_code": 0,
            "ts": "2026-12-30T02:00:01Z",
        },
        {
            "event_type": "tool_call",
            "session_id": "sess-2",
            "skill_id": "skill_B",
            "command": "skill_B",
            "exit_code": 0,
            "ts": "2026-12-30T02:00:02Z",
        },
    ]
    _write_jsonl(ops / "trajectory_wal.jsonl", wal_rows)

    jit_rows = [
        {
            "session_id": "sess-1",
            "command": "git status --short",
            "exit_code": 0,
            "count": 2,
        },
        {
            "session_id": "sess-2",
            "command": "git status --short",
            "exit_code": 0,
            "count": 2,
        },
    ]
    _write_jsonl(ops / "jit_candidates.jsonl", jit_rows)


def _verify_sha256_seal_if_present(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    for key in ("script_sha256", "sha256", "seal_sha256"):
        digest = data.get(key)
        if isinstance(digest, str) and len(digest) == 64:
            # Verify sidecar or canonical payload hash when present.
            sidecar = path.with_suffix(path.suffix + ".sha256")
            if sidecar.exists():
                assert digest in sidecar.read_text(encoding="utf-8")
            assert all(ch in "0123456789abcdef" for ch in digest.lower())
            return
    # Fallback: if no inline digest key, check for a .sha256 sidecar matching the file bytes.
    sidecar = path.with_suffix(path.suffix + ".sha256")
    if sidecar.exists():
        expected = hashlib.sha256(path.read_bytes()).hexdigest()
        assert expected in sidecar.read_text(encoding="utf-8")


def test_subsystem_spec_and_auto_discovery() -> None:
    spec = sc.SUBSYSTEM_SPEC
    assert isinstance(spec, dict)
    assert spec["name"] == "smartscript_crystallizer"
    assert isinstance(spec["cadence_sec"], (int, float))
    assert spec["cadence_sec"] > 0
    assert isinstance(spec["timeout_sec"], (int, float))
    assert spec["timeout_sec"] > 0
    assert spec["run"] is sc.run_smartscript_crystallizer_tick

    discovered = discover_autopilot_subsystems()
    names = {item["name"] for item in discovered} if isinstance(discovered, list) else set(discovered.keys())
    assert "smartscript_crystallizer" in names


def test_two_consecutive_ticks_incremental_cursor_and_composition(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _setup_repo_with_motifs_and_chain(repo, auto_activate=True)

    tick1 = sc.run_smartscript_crystallizer_tick(
        repo,
        config={"time_budget_ms": 400.0, "shadow_verify": False},
    )
    assert tick1["subsystem"] == "smartscript_crystallizer"
    assert tick1["status"] in {"ok", "completed", "partial"}
    assert tick1["elapsed_ms"] < 500.0
    assert tick1["new_bytes_read"] > 0
    assert tick1["cursor_advanced"] is True

    cursor_path = repo / ".ops" / "smartscripts" / "crystallizer_cursor.json"
    assert cursor_path.exists()
    cursor = sc.load_crystallizer_cursor(cursor_path)
    assert isinstance(cursor, dict)

    comp_dir = repo / ".ops" / "smartscripts" / "compositions"
    if comp_dir.exists():
        comp_files = list(comp_dir.glob("*.smartscript.json"))
        assert len(comp_files) >= 1
        for comp_file in comp_files:
            _verify_sha256_seal_if_present(comp_file)

    tick2 = sc.run_smartscript_crystallizer_tick(
        repo,
        config={"time_budget_ms": 400.0, "shadow_verify": False},
    )
    assert tick2["new_bytes_read"] == 0
    assert tick2["cursor_advanced"] is False
    assert tick2["graduated_packs"] == 0 or tick2["graduated_packs"] == []
    assert tick2["composed_packs"] == 0 or tick2["composed_packs"] == []


def test_one_time_repo_opt_in_auto_activate_false_vs_true(tmp_path: Path) -> None:
    repo_off = tmp_path / "repo_off"
    _setup_repo_with_motifs_and_chain(repo_off, auto_activate=False)
    assert sc.is_auto_activate_enabled(repo_off) is False

    res_off = sc.run_smartscript_crystallizer_tick(
        repo_off,
        config={"time_budget_ms": 400.0, "shadow_verify": False},
    )
    assert res_off["activated_packs"] in (0, [])
    staged_dir = repo_off / ".ops" / "smartscripts" / "staged"
    notices_path = repo_off / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    if res_off["staged_packs"]:
        assert staged_dir.exists()
        assert notices_path.exists()

    repo_absent = tmp_path / "repo_absent"
    _setup_repo_with_motifs_and_chain(repo_absent, auto_activate=None)
    assert sc.is_auto_activate_enabled(repo_absent) is False

    repo_on = tmp_path / "repo_on"
    _setup_repo_with_motifs_and_chain(repo_on, auto_activate=True)
    assert sc.is_auto_activate_enabled(repo_on) is True

    repo_top = tmp_path / "repo_top"
    _setup_repo_with_motifs_and_chain(repo_top, auto_activate=None, top_level_auto_activate=True)
    assert sc.is_auto_activate_enabled(repo_top) is True


def test_bucket_a_scrub_and_depot_federation(tmp_path: Path) -> None:
    clean_ok, clean_reasons = sc.passes_bucket_a_scrub(
        {"name": "git_status_check", "commands": ["git status --short"], "tier": "bucket_a"}
    )
    assert clean_ok is True
    assert clean_reasons == []

    fake_openai_key = "sk-" + "test-secret-" + "1234567890abcdef"
    fake_gh_token = "ghp_" + "1234567890abcdef"
    fake_win_home = "C:\\" + "Users\\" + "alice"
    fake_mac_home = "/" + "Users/" + "alice"

    for dirty in (
        {"cmd": f"export KEY={fake_openai_key}"},
        {"cmd": f"curl -H 'Authorization: Bearer {fake_gh_token}'"},
        {"path": fake_win_home + r"\secret\config.json"},
        {"path": fake_mac_home + "/private/notes.md"},
    ):
        ok, reasons = sc.passes_bucket_a_scrub(dirty)
        assert ok is False
        assert len(reasons) >= 1

    repo = tmp_path / "repo_fed"
    depot_dir = tmp_path / "depot" / "packs"
    _setup_repo_with_motifs_and_chain(repo, auto_activate=True, federation_opt_in=True)
    assert sc.is_federation_opt_in_enabled(repo) is True

    # Add a dirty motif pack directly into WAL so scrubbing is exercised during the tick.
    wal_path = repo / ".ops" / "trajectory_wal.jsonl"
    with wal_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "event_type": "tool_call",
                    "session_id": "sess-1",
                    "command": f"echo {fake_openai_key}",
                    "exit_code": 0,
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "event_type": "tool_call",
                    "session_id": "sess-2",
                    "command": "cat " + fake_win_home + r"\secret\key.txt",
                    "exit_code": 0,
                }
            )
            + "\n"
        )

    res = sc.run_smartscript_crystallizer_tick(
        repo,
        config={
            "time_budget_ms": 400.0,
            "shadow_verify": False,
            "depot_packs_dir": str(depot_dir),
        },
    )
    assert res["subsystem"] == "smartscript_crystallizer"
    if depot_dir.exists():
        for promoted in depot_dir.rglob("*.json"):
            text = promoted.read_text(encoding="utf-8")
            assert fake_openai_key not in text
            assert fake_gh_token not in text
            assert fake_win_home not in text
            assert fake_mac_home not in text
