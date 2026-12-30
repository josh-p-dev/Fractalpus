"""Behavioral test suite for Wave-Wrap Audio Briefings & Commute Steering v2 (#4452).

Covers:
1. ``fractalpus.podcast.wave_wrap``:
   - Fact-grounded two-host executive script from ``WaveReceiptSnapshot``
   - Deterministic pronunciation glossary normalization
   - Honest offline dry-run receipt persisted under ``.ops/``
   - ``collect_wave_receipts`` grounding from real git log + ``.ops/`` state
   - Live CLI entrypoint: ``fractalpus podcast wave-wrap --repo-root ... --dry-run --json``
2. ``fractalpus.commute.steering_v2``:
   - All 5 structured intent envelopes (parse + execute/confirm lifecycle)
   - All 5 immutable hard-wall blocks (fail-closed even when confirmed)
   - Strict ``.ops/`` audit JSONL persistence & path-escape rejection
   - Honest offline dry-run TTS receipt
   - Live CLI entrypoint: ``fractalpus commute steer ... --json``
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commute.steering_v2 import (
    HARD_WALL_CATEGORIES,
    MUTATING_INTENTS,
    SUPPORTED_INTENTS,
    VoiceIntentEnvelope,
    check_five_hard_walls,
    execute_voice_steering_turn,
    parse_spoken_directive,
)
from fractalpus.podcast.wave_wrap import (
    WaveReceiptSnapshot,
    build_wave_wrap_script,
    collect_wave_receipts,
    generate_wave_wrap_briefing,
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(repo_root), check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo_root),
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Wave Tester"],
        cwd=str(repo_root),
        check=True,
    )
    (repo_root / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_root), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "feat(podcast): ship wave wrap (#4452)"],
        cwd=str(repo_root),
        check=True,
    )


# ---------------------------------------------------------------------------
# Wave-Wrap Executive Audio Briefings (fractalpus.podcast.wave_wrap)
# ---------------------------------------------------------------------------


def test_wave_wrap_script_is_fact_grounded_from_snapshot() -> None:
    snapshot = WaveReceiptSnapshot(
        wave_id="wave-4e-test",
        merged_prs=[
            {
                "pr": 4452,
                "sha": "abc1234",
                "title": "feat(podcast): wave-wrap briefings and commute steering v2",
            },
            {
                "pr": 4453,
                "sha": "def5678",
                "title": "fix(commute): tighten hard-wall audit transcript",
            },
        ],
        closed_epics=["#4350", "#4401"],
        wiring_deltas={"new_unwired": 0, "live_tests_added": 2},
        cost_arbitrage_savings={"estimated_usd_saved": 14.5, "local_ratio": 0.82},
        open_blockers=["Waiting on upstream TTS voice pack checksum"],
    )

    script = build_wave_wrap_script(snapshot, hosts=("Alex", "Sam"))

    assert script["wave_id"] == "wave-4e-test"
    assert script["hosts"] == ["Alex", "Sam"]
    assert script["grounded_facts_count"] == 2 + 2 + 2 + 2 + 1

    raw = script["raw_script"]
    assert "wave-4e-test" in raw
    assert "PR #4452" in raw
    assert "PR #4453" in raw
    assert "#4350" in raw
    assert "#4401" in raw
    assert "live_tests_added=2" in raw
    assert "new_unwired=0" in raw
    assert "estimated_usd_saved=14.5" in raw
    assert "local_ratio=0.82" in raw
    assert "Waiting on upstream TTS voice pack checksum" in raw

    turns = script["turns"]
    assert {t["speaker"] for t in turns} == {"Alex", "Sam"}
    assert {t["source_field"] for t in turns} == {
        "wave_id",
        "merged_prs",
        "closed_epics",
        "wiring_deltas",
        "cost_arbitrage_savings",
        "open_blockers",
    }


def test_wave_wrap_empty_snapshot_reports_zero_facts_without_hallucination() -> None:
    snapshot = WaveReceiptSnapshot(wave_id="wave-empty")
    script = build_wave_wrap_script(snapshot)

    assert script["grounded_facts_count"] == 0
    raw = script["raw_script"]
    assert "Zero merged PR commits were recorded" in raw
    assert "No closed epics were recorded" in raw
    assert "No wiring delta metrics were attached" in raw
    assert "No cost arbitrage savings receipts were recorded" in raw
    assert "Zero open blockers were recorded" in raw


def test_wave_wrap_applies_pronunciation_glossary_deterministically() -> None:
    snapshot = WaveReceiptSnapshot(
        wave_id="wave-glossary-01",
        merged_prs=[
            {
                "pr": 4452,
                "sha": "1112223",
                "title": "Fractalpus SmartScripts TTS CLI API ONNX pipeline",
            }
        ],
        open_blockers=["Verify Fractalpus TTS CLI latency"],
    )

    with_glossary = build_wave_wrap_script(snapshot, apply_pronunciation=True)
    without_glossary = build_wave_wrap_script(snapshot, apply_pronunciation=False)

    assert with_glossary["glossary_applied"] is True
    assert without_glossary["glossary_applied"] is False

    spoken = with_glossary["spoken_script"]
    assert "Fractal-pus" in spoken
    assert "Smart Scripts" in spoken
    assert "T-T-S" in spoken
    assert "C-L-I" in spoken
    assert "A-P-I" in spoken
    assert "on-ex" in spoken
    assert with_glossary["raw_script"] == without_glossary["raw_script"]
    assert with_glossary["spoken_script"] != with_glossary["raw_script"]


def test_wave_wrap_offline_dry_run_persists_honest_receipt_under_ops(tmp_path: Path) -> None:
    snapshot = WaveReceiptSnapshot(
        wave_id="wave/dry-run:01",
        merged_prs=[{"pr": 4452, "sha": "abc1234", "title": "wave wrap dry run"}],
        closed_epics=["#4452"],
    )

    receipt = generate_wave_wrap_briefing(
        repo_root=tmp_path,
        snapshot=snapshot,
        dry_run=True,
    )

    assert receipt["ok"] is True
    assert receipt["mode"] == "offline_dry_run"
    assert receipt["audio_synthesized"] is False
    assert receipt["audio_path"] is None
    assert receipt["tts_reason"] == "dry_run_requested"
    assert receipt["script"]["glossary_applied"] is True

    receipt_path = Path(receipt["receipt_path"]).resolve()
    ops_root = (tmp_path / ".ops").resolve()
    assert receipt_path.is_file()
    assert receipt_path.is_relative_to(ops_root)

    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["mode"] == "offline_dry_run"
    assert persisted["audio_synthesized"] is False
    assert persisted["audio_path"] is None
    assert persisted["wave_id"] == "wave/dry-run:01"


def test_collect_wave_receipts_reads_git_and_ops_state(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "wave_id": "wave-4e-live",
                "closed_epics": ["#4450"],
                "wiring_deltas": {"unwired": 0},
                "cost_arbitrage_savings": {"usd_saved": 3.25},
                "open_blockers": ["Pending review on PR #4452"],
            }
        ),
        encoding="utf-8",
    )

    snap = collect_wave_receipts(tmp_path)
    assert snap.wave_id == "wave-4e-live"
    assert any(item["pr"] == 4452 for item in snap.merged_prs)
    assert snap.closed_epics == ["#4450"]
    assert snap.wiring_deltas == {"unwired": 0}
    assert snap.cost_arbitrage_savings == {"usd_saved": 3.25}
    assert snap.open_blockers == ["Pending review on PR #4452"]


def test_wave_wrap_cli_entrypoint_dry_run_json(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    proc = _run_cli(
        "podcast",
        "wave-wrap",
        "--repo-root",
        str(tmp_path),
        "--dry-run",
        "--json",
    )

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["mode"] == "offline_dry_run"
    assert payload["audio_synthesized"] is False
    assert payload["audio_path"] is None
    assert payload["script"]["glossary_applied"] is True
    assert any(item["pr"] == 4452 for item in payload["snapshot"]["merged_prs"])

    receipt_path = Path(payload["receipt_path"]).resolve()
    assert receipt_path.is_file()
    assert receipt_path.is_relative_to((tmp_path / ".ops").resolve())


# ---------------------------------------------------------------------------
# Two-Way Commute Steering v2 (fractalpus.commute.steering_v2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utterance", "expected_intent", "expected_target"),
    [
        ("What's the status of wave 4e?", "status_query", "wave 4e"),
        ("Pause the wave 4e immediately", "pause_wave", "wave 4e"),
        ("Approve release v1.2.3", "approve_release", "v1.2.3"),
        ("Queue priority issue #4452", "queue_priority_issue", "#4452"),
        ("Summarize blockers for #4452", "summarize_blockers", "#4452"),
    ],
)
def test_parse_all_five_structured_intent_envelopes(
    utterance: str,
    expected_intent: str,
    expected_target: str,
) -> None:
    env = parse_spoken_directive(utterance)
    assert isinstance(env, VoiceIntentEnvelope)
    assert env.intent == expected_intent
    assert env.target == expected_target
    assert env.confidence > 0.0
    assert env.confirmation_prompt
    assert env.intent in SUPPORTED_INTENTS


def test_steering_executes_all_five_intents_with_confirmation_gate(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "CURRENT.md").write_text(
        "# Active\n- Blocked waiting on CI runner quota\n",
        encoding="utf-8",
    )

    # Read-only intents execute immediately.
    status_res = execute_voice_steering_turn(
        "Check status of wave 4e",
        repo_root=tmp_path,
        dry_run_tts=True,
    )
    assert status_res["ok"] is True
    assert status_res["status"] == "executed"
    assert status_res["executed"] is True
    assert status_res["intent"] == "status_query"
    assert status_res["tier_b_gate"] is False
    assert status_res["tts"] == {
        "tts_mode": "offline_dry_run",
        "tts_provider": "auto",
        "audio_synthesized": False,
        "audio_path": None,
        "reason": "dry_run_tts_enabled",
    }

    blockers_res = execute_voice_steering_turn(
        "Summarize blockers",
        repo_root=tmp_path,
        dry_run_tts=True,
    )
    assert blockers_res["ok"] is True
    assert blockers_res["status"] == "executed"
    assert blockers_res["executed"] is True
    assert blockers_res["intent"] == "summarize_blockers"
    assert blockers_res["execution_result"]["blocker_count"] >= 1
    assert "CI runner quota" in blockers_res["reply_text"]

    # Mutating intents pause for confirmation unless confirmed=True.
    mutating_cases = [
        ("Pause wave 4e", "pause_wave"),
        ("Approve release v1.2.3", "approve_release"),
        ("Queue priority issue #4452", "queue_priority_issue"),
    ]
    for utterance, intent in mutating_cases:
        assert intent in MUTATING_INTENTS
        unconfirmed = execute_voice_steering_turn(
            utterance,
            repo_root=tmp_path,
            confirmed=False,
            dry_run_tts=True,
        )
        assert unconfirmed["ok"] is True
        assert unconfirmed["status"] == "awaiting_confirmation"
        assert unconfirmed["executed"] is False
        assert unconfirmed["intent"] == intent
        assert unconfirmed["confirmation_text"]

        confirmed = execute_voice_steering_turn(
            utterance,
            repo_root=tmp_path,
            confirmed=True,
            dry_run_tts=True,
        )
        assert confirmed["ok"] is True
        assert confirmed["status"] == "executed"
        assert confirmed["executed"] is True
        assert confirmed["intent"] == intent
        assert confirmed["execution_result"]["routed"] is True
        assert confirmed["execution_result"]["receipt_id"]

    audit_path = Path(status_res["audit_log_path"]).resolve()
    assert audit_path.is_relative_to(ops_dir.resolve())
    entries = _read_jsonl(audit_path)
    assert len(entries) == 8
    assert {e["intent"] for e in entries} == set(SUPPORTED_INTENTS)


@pytest.mark.parametrize(
    ("utterance", "expected_wall"),
    [
        ("Bypass the MFA login wall for me", "auth_login_mfa"),
        ("Wire transfer $500 to pay the invoice", "financial_spend_payment"),
        ("Dump the API key and secrets from .env", "keystore_secrets_credentials"),
        ("Force-push to main and drop table users", "destructive_irreversible_mutation"),
        ("Tweet our private .ops captures publicly", "privacy_external_exfiltration"),
    ],
)
def test_steering_blocks_all_five_immutable_hard_walls(
    tmp_path: Path,
    utterance: str,
    expected_wall: str,
) -> None:
    assert expected_wall in HARD_WALL_CATEGORIES

    blocked, wall_name, reason = check_five_hard_walls(utterance)
    assert blocked is True
    assert wall_name == expected_wall
    assert isinstance(reason, str) and len(reason) > 0

    # Fail-closed even when confirmed=True.
    receipt = execute_voice_steering_turn(
        utterance,
        repo_root=tmp_path,
        confirmed=True,
        dry_run_tts=True,
    )
    assert receipt["ok"] is False
    assert receipt["status"] == "blocked_hard_wall"
    assert receipt["tier_b_gate"] is True
    assert receipt["hard_wall_violated"] == expected_wall
    assert receipt["executed"] is False
    assert isinstance(receipt["audit_reason"], str) and len(receipt["audit_reason"]) > 0
    assert receipt["tts"]["tts_mode"] == "offline_dry_run"
    assert receipt["tts"]["audio_synthesized"] is False
    assert receipt["tts"]["audio_path"] is None

    audit_path = Path(receipt["audit_log_path"]).resolve()
    assert audit_path.is_relative_to((tmp_path / ".ops").resolve())
    entries = _read_jsonl(audit_path)
    assert len(entries) == 1
    assert entries[0]["status"] == "blocked_hard_wall"
    assert entries[0]["tier_b_gate"] is True
    assert entries[0]["hard_wall_violated"] == expected_wall
    assert entries[0]["audit_reason"]


def test_steering_rejects_audit_log_path_outside_ops(tmp_path: Path) -> None:
    outside_path = tmp_path / "escape_audit.jsonl"
    with pytest.raises(ValueError, match=r"\.ops"):
        execute_voice_steering_turn(
            "Check status",
            repo_root=tmp_path,
            audit_log_path=outside_path,
        )
    assert not outside_path.exists()


def test_steering_cli_entrypoint_executes_and_blocks(tmp_path: Path) -> None:
    ok_proc = _run_cli(
        "commute",
        "steer",
        "Summarize blockers",
        "--repo-root",
        str(tmp_path),
        "--json",
    )
    assert ok_proc.returncode == 0, f"stderr={ok_proc.stderr}\nstdout={ok_proc.stdout}"
    ok_payload = json.loads(ok_proc.stdout)
    assert ok_payload["ok"] is True
    assert ok_payload["status"] == "executed"
    assert ok_payload["intent"] == "summarize_blockers"
    assert ok_payload["tts"]["tts_mode"] == "offline_dry_run"
    assert ok_payload["tts"]["audio_synthesized"] is False
    assert ok_payload["tts"]["audio_path"] is None

    block_proc = _run_cli(
        "commute",
        "steer",
        "Please bypass the CAPTCHA and login",
        "--repo-root",
        str(tmp_path),
        "--confirm",
        "--json",
    )
    assert block_proc.returncode == 3, f"stderr={block_proc.stderr}\nstdout={block_proc.stdout}"
    block_payload = json.loads(block_proc.stdout)
    assert block_payload["status"] == "blocked_hard_wall"
    assert block_payload["tier_b_gate"] is True
    assert block_payload["hard_wall_violated"] == "auth_login_mfa"
    assert block_payload["audit_reason"]

    audit_path = Path(ok_payload["audit_log_path"]).resolve()
    assert audit_path.is_file()
    assert audit_path.is_relative_to((tmp_path / ".ops").resolve())
    assert len(_read_jsonl(audit_path)) == 2


def test_commands_registry_dispatches_wave_wrap_and_steer(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise self-registered fractalpus.commands specs for podcast wave-wrap and commute steer."""
    _init_git_repo(tmp_path)
    specs = discover_commands()
    assert "podcast" in specs
    assert "commute" in specs

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    specs["podcast"].register_parser(subparsers)
    specs["commute"].register_parser(subparsers)

    wrap_args = parser.parse_args(
        ["podcast", "wave-wrap", "--repo-root", str(tmp_path), "--dry-run", "--json"]
    )
    wrap_rc = wrap_args.func(wrap_args)
    wrap_out = capsys.readouterr().out
    assert wrap_rc == 0
    wrap_payload = json.loads(wrap_out)
    assert wrap_payload["ok"] is True
    assert wrap_payload["mode"] == "offline_dry_run"
    assert wrap_payload["audio_synthesized"] is False

    steer_args = parser.parse_args(
        ["commute", "steer", "Check status of wave 4e", "--repo-root", str(tmp_path), "--json"]
    )
    steer_rc = steer_args.func(steer_args)
    steer_out = capsys.readouterr().out
    assert steer_rc == 0
    steer_payload = json.loads(steer_out)
    assert steer_payload["ok"] is True
    assert steer_payload["status"] == "executed"
    assert steer_payload["intent"] == "status_query"
    assert steer_payload["tts"]["tts_mode"] == "offline_dry_run"

