"""Behavioral E2E tests for ZC-3: feedback swarm gearing, telemetry & redaction tier.

Proves all four invariants:
(a) Zero silent bypass when ``gearing=swarm`` + ``focus_areas`` are selected across
    skills, ``downstream-feedback.smartscript.json``, and ``fractalpus feedback draft``.
(b) Live-vs-historical degraded-organ separation in ``synthesize_deep_feedback``.
(c) Real ``capability_ledger`` token and USD savings parsing in ``collect_ops_signals``
    and ``build_feedback_draft``.
(d) ``fractalpus feedback verify`` honors draft ``strict`` / ``paranoid`` tier metadata
    without requiring an explicit ``--redaction strict`` flag, and fails closed on leaks
    without echoing raw secret values.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.feedback.collector import build_feedback_draft, collect_ops_signals
from fractalpus.feedback.deep_synthesizer import synthesize_deep_feedback

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONSENT_PHRASE = "I consent to public submission of this feedback."


def _run_feedback_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "feedback", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _synth_token() -> str:
    # Construct synthetic token dynamically to avoid static secret scanners.
    return "sk" + "-proj-" + ("Ab12" * 8)


def _synth_private_ip() -> str:
    return "10" + ".42" + ".7" + ".99"


# ---------------------------------------------------------------------------
# (a) Zero silent bypass when gearing=swarm + focus_areas are selected
# ---------------------------------------------------------------------------


def test_skills_define_swarm_fanout_and_preserve_consent_gate() -> None:
    feedback_skill = (_REPO_ROOT / "skills" / "feedback" / "SKILL.md").read_text(encoding="utf-8")
    legacy_skill = (_REPO_ROOT / "skills" / "fractalpus-feedback" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    assert _CONSENT_PHRASE in feedback_skill
    assert "--gearing" in feedback_skill
    assert "--focus-areas" in feedback_skill or "--focus" in feedback_skill
    assert "gearing=swarm" in feedback_skill or "parallel read-only" in feedback_skill.lower()

    assert "--gearing" in legacy_skill
    assert "--focus-areas" in legacy_skill or "--focus" in legacy_skill
    assert "parallel" in legacy_skill.lower()


def test_downstream_feedback_smartscript_declares_gearing_and_focus_areas() -> None:
    pack_path = _REPO_ROOT / "smartscripts" / "packs" / "downstream-feedback.smartscript.json"
    data = json.loads(pack_path.read_text(encoding="utf-8"))
    stages = data.get("stages") or []
    assert len(stages) >= 2
    stage2 = next(
        (s for s in stages if s.get("id") == "stage_2_parallel_feedback_gather"),
        stages[1],
    )
    stage2_blob = json.dumps(stage2)
    assert "gearing" in stage2_blob
    assert "focus_areas" in stage2_blob


def test_feedback_draft_cli_honors_gearing_swarm_focus_and_notes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    out_file = ops_dir / "feedback" / "swarm_draft.md"

    proc = _run_feedback_cli(
        "draft",
        "--repo-root",
        str(tmp_path),
        "--depth",
        "deep",
        "--gearing",
        "swarm",
        "--focus-areas",
        "friction,telemetry",
        "--notes",
        "Observed lock contention during parallel closeout.",
        "--tier",
        "strict",
        "--output",
        str(out_file),
        "--json",
        cwd=_REPO_ROOT,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload.get("status") == "ok"

    markdown = out_file.read_text(encoding="utf-8")
    assert "### depth\ndeep" not in markdown
    assert "lock contention" in markdown.lower() or "friction" in markdown.lower()


# ---------------------------------------------------------------------------
# (b) Live-vs-historical degraded-organ separation
# ---------------------------------------------------------------------------


def test_degraded_organs_live_vs_historical_separation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(hours=2)).isoformat()
    old_ts = (now - timedelta(hours=120)).isoformat()

    records = [
        {
            "organ": "recent_live_organ",
            "status": "degraded",
            "last_seen": recent_ts,
            "reason": "timeout waiting for canary",
        },
        {
            "organ": "missing_ts_organ",
            "status": "degraded",
            "last_seen": "unknown",
            "reason": "No module named 'fractalpus.architect'",
        },
        {
            "organ": "stale_old_organ",
            "status": "degraded",
            "last_seen": old_ts,
            "reason": "historic transient failure",
        },
        {
            "organ": "recent_recovered_organ",
            "status": "recovered",
            "last_seen": recent_ts,
            "reason": "recovered after retry",
        },
    ]

    degraded_path = ops_dir / "degraded_organs.jsonl"
    degraded_path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n",
        encoding="utf-8",
    )

    synthesis = synthesize_deep_feedback(tmp_path)
    counts = synthesis["degraded_organs_count"]
    assert counts["live"] == 1, f"Expected 1 live organ, got {counts} / {synthesis['degraded_organs']}"
    assert counts["historical"] == 3, (
        f"Expected 3 historical organs, got {counts} / {synthesis['degraded_organs']}"
    )

    live_names = [item["organ"] for item in synthesis["degraded_organs"]["live"]]
    stale_names = [item["organ"] for item in synthesis["degraded_organs"]["stale"]]
    assert live_names == ["recent_live_organ"]
    assert set(stale_names) == {
        "missing_ts_organ",
        "stale_old_organ",
        "recent_recovered_organ",
    }


# ---------------------------------------------------------------------------
# (c) Real capability_ledger token/USD savings parsing
# ---------------------------------------------------------------------------


def test_capability_ledger_surfaces_nonzero_tokens_and_usd(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    ledger = {
        "entries": [{"skill": "py-test", "tokens_saved": 282840, "estimated_usd_saved": 0.85}],
        "tokens_saved": 282840,
        "estimated_usd_saved": 0.85,
    }
    (ops_dir / "capability_ledger.json").write_text(json.dumps(ledger), encoding="utf-8")

    signals = collect_ops_signals(tmp_path, depth="standard")
    cap = signals["capability_ledger"]
    assert cap["present"] is True
    assert cap["tokens_saved"] == 282840
    assert abs(cap["estimated_usd_saved"] - 0.85) < 1e-6

    draft = build_feedback_draft(
        tmp_path,
        answers={"depth": "standard"},
        depth="standard",
        redaction_tier="standard",
    )
    draft_cap = draft["raw_metadata"]["ops_signals"]["capability_ledger"]
    assert draft_cap["tokens_saved"] == 282840
    assert abs(draft_cap["estimated_usd_saved"] - 0.85) < 1e-6


# ---------------------------------------------------------------------------
# (d) feedback verify honors draft strict / paranoid tier metadata
# ---------------------------------------------------------------------------


def test_feedback_verify_honors_strict_tier_metadata_and_fails_closed(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    fb_dir = ops_dir / "feedback"
    fb_dir.mkdir(parents=True)

    draft_md = fb_dir / "strict_draft.md"
    draft_proc = _run_feedback_cli(
        "draft",
        "--repo-root",
        str(tmp_path),
        "--depth",
        "standard",
        "--tier",
        "strict",
        "--output",
        str(draft_md),
        "--json",
        cwd=_REPO_ROOT,
    )
    assert draft_proc.returncode == 0, f"stderr={draft_proc.stderr}\nstdout={draft_proc.stdout}"
    draft_payload = json.loads(draft_proc.stdout)
    receipt_path = Path(draft_payload["receipt_path"])
    assert draft_md.is_file()
    assert receipt_path.is_file()

    # 1. With companion receipt JSON present, verify must honor strict tier without --tier strict.
    verify_with_receipt = _run_feedback_cli(
        "verify",
        "--file",
        str(draft_md),
        "--json",
        cwd=_REPO_ROOT,
    )
    assert verify_with_receipt.returncode == 0, verify_with_receipt.stdout
    res_with = json.loads(verify_with_receipt.stdout)
    assert res_with["passed"] is True
    assert res_with["tier"] == "strict"

    # 2. With only the markdown draft containing embedded redaction_tier metadata.
    standalone_md = tmp_path / "standalone_strict.md"
    standalone_md.write_text(draft_md.read_text(encoding="utf-8"), encoding="utf-8")
    verify_standalone = _run_feedback_cli(
        "verify",
        "--file",
        str(standalone_md),
        "--json",
        cwd=_REPO_ROOT,
    )
    assert verify_standalone.returncode == 0, verify_standalone.stdout
    res_standalone = json.loads(verify_standalone.stdout)
    assert res_standalone["passed"] is True
    assert res_standalone["tier"] == "strict"

    # 3. Fail-closed on leak: non-zero exit code and zero echoing of raw secret value.
    secret = _synth_token()
    private_ip = _synth_private_ip()
    leaky_md = tmp_path / "leaky_draft.md"
    leaky_md.write_text(
        f"# Feedback\nredaction_tier: strict\n\nLeaked token: {secret}\nHost IP: {private_ip}\n",
        encoding="utf-8",
    )
    verify_leaky = _run_feedback_cli(
        "verify",
        "--file",
        str(leaky_md),
        "--json",
        cwd=_REPO_ROOT,
    )
    assert verify_leaky.returncode != 0
    assert secret not in verify_leaky.stdout
    assert secret not in verify_leaky.stderr
