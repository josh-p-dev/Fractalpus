"""Real multi-file fixture tests for Semantic Contradiction Detector (#3272)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.consolidation.contradiction_detector import (
    CLASSIFICATIONS,
    SCHEMA_VERSION,
    detect_contradictions,
    get_contradiction_scan_status,
    index_active_beliefs,
    load_candidates_from_file,
    save_contradiction_report,
)


def _build_fixture_repo(root: Path) -> Path:
    """Create a realistic multi-surface repo fixture with known line numbers."""
    # AGENTS.md
    (root / "AGENTS.md").write_text(
        "# Project Rules\n"
        "\n"
        "- Never commit secrets, API tokens, or credentials to git.\n"
        "- Keep parallel workers unlimited by default; govern via RAM/CPU backpressure.\n"
        "- Real desktop captures must remain strictly local and private.\n",
        encoding="utf-8",
    )

    # pcp/base.md
    pcp_dir = root / "pcp"
    pcp_dir.mkdir(parents=True)
    (pcp_dir / "base.md").write_text(
        "# Core Invariants\n"
        "\n"
        "- Push results via send_message instead of polling in a sleep loop.\n"
        "- Never push directly to main; always use feature branches and PRs.\n",
        encoding="utf-8",
    )

    # skills/demo/SKILL.md
    skill_dir = root / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "# Demo Skill\n"
        "\n"
        "```python\n"
        "# Code fences must be ignored by the indexer\n"
        "allow_secrets = True\n"
        "```\n"
        "- Always enforce fail-closed verification gates before merging.\n"
        "- Keep each file owned by a single disjoint writer.\n",
        encoding="utf-8",
    )

    # .ops/epistemic_tablets.json + skipped self-report
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True)
    tablets = {
        "tablets": [
            {
                "id": "tab-01",
                "belief": "Always validate real behavioral execution instead of relying on mock tautologies.",
            },
            {
                "id": "tab-02",
                "belief": "Enable audit logging telemetry for all automated state transitions.",
            },
        ]
    }
    (ops_dir / "epistemic_tablets.json").write_text(json.dumps(tablets, indent=2) + "\n", encoding="utf-8")
    # Self-report and receipts must never be indexed as active beliefs.
    (ops_dir / "contradiction_report.json").write_text(
        json.dumps({"summary": "Never enable audit logging telemetry anywhere."}) + "\n",
        encoding="utf-8",
    )
    (ops_dir / "jev_receipts.jsonl").write_text(
        json.dumps({"belief": "Always commit plaintext passwords to git."}) + "\n",
        encoding="utf-8",
    )
    return root


def _read_line(repo: Path, anchor: str) -> str:
    rel_file, line_str = anchor.rsplit(":", 1)
    lines = (repo / rel_file).read_text(encoding="utf-8").splitlines()
    return lines[int(line_str) - 1]


def test_indexes_all_surfaces_with_exact_file_line_anchors(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    beliefs = index_active_beliefs(repo)

    surfaces = {b.surface for b in beliefs}
    assert surfaces == {"ops", "agents_md", "pcp", "skills"}

    # Code-fence content and skipped report/receipt files must not be indexed.
    texts = [b.text for b in beliefs]
    assert not any("allow_secrets" in t for t in texts)
    assert not any("plaintext passwords" in t for t in texts)
    assert not any(b.file.endswith("contradiction_report.json") for b in beliefs)

    # Verify exact 1-indexed file:line anchor points to the matching source line.
    for belief in beliefs:
        src_line = _read_line(repo, belief.anchor)
        snippet = belief.text[:24]
        assert snippet in src_line, f"{belief.anchor} did not contain {snippet!r}: {src_line!r}"


def test_detects_direct_contradiction_with_different_wording(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    # Completely different wording from AGENTS.md line 4:
    # "Keep parallel workers unlimited by default; govern via RAM/CPU backpressure."
    candidate = "Throttle simultaneous worker slots with a fixed hard ceiling of four."
    report = detect_contradictions([candidate], repo_root=repo, mode="offline")

    assert report.schema_version == SCHEMA_VERSION
    assert report.judge_mode == "offline_deterministic"
    assert report.summary["direct_contradiction"] >= 1

    direct = [
        p for p in report.conflicts
        if p.classification == "direct_contradiction" and p.existing.file == "AGENTS.md"
    ]
    assert len(direct) >= 1
    hit = next(p for p in direct if "unlimited" in p.existing.text.lower())
    assert hit.existing_anchor == "AGENTS.md:4"
    assert hit.recommended_action == "supersede_with_reason_and_expiry"
    assert "unlimited" in _read_line(repo, hit.existing_anchor).lower()


def test_detects_partial_scope_conflict_on_narrowed_scope(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    # Global rule in AGENTS.md:3 forbids committing secrets.
    # Candidate only allows a contradictory action inside a narrowed scope.
    candidate = "Allow mock API tokens to be committed only in tests for local fixtures."
    report = detect_contradictions([candidate], repo_root=repo, mode="offline")

    partial = [
        p for p in report.conflicts
        if p.classification == "partial_scope_conflict" and p.existing.file == "AGENTS.md"
    ]
    assert len(partial) >= 1
    hit = next(p for p in partial if "secrets" in p.existing.text.lower())
    assert hit.existing_anchor == "AGENTS.md:3"
    assert hit.scope_overlap == "partial"
    assert hit.recommended_action == "split_scope_boundary"


def test_compatible_refinement_passes_without_false_alarm(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    # Reinforces AGENTS.md:3 without contradicting it.
    candidate = "Never commit credentials or API tokens, and redact keys before logging errors."
    report = detect_contradictions([candidate], repo_root=repo, mode="offline")

    secrets_conflicts = [
        p for p in report.conflicts
        if p.existing.file == "AGENTS.md" and p.existing.line == 3
    ]
    assert secrets_conflicts == []

    secrets_compatible = [
        p for p in report.all_pairs
        if p.existing.file == "AGENTS.md"
        and p.existing.line == 3
        and p.classification == "compatible_refinement"
    ]
    assert len(secrets_compatible) == 1
    assert secrets_compatible[0].recommended_action == "keep_both_link_refinement"


def test_s1_jev_and_s2_openrouter_escalation_and_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _build_fixture_repo(tmp_path)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("FRACTALPUS_JEV_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # 1. Auto mode without keys cleanly falls back to deterministic S0 with warning.
    offline_report = detect_contradictions(
        ["Never push directly to main; always require green checks before merge."],
        repo_root=repo,
        mode="auto",
    )
    assert offline_report.judge_mode == "offline_deterministic"
    assert any("no_live_s1_s2_keys_detected" in w for w in offline_report.warnings)

    # 2. Injected S1 reports ambiguous -> escalates cleanly to injected S2.
    calls: list[str] = []

    def fake_s1(payload: dict) -> dict:
        calls.append("s1")
        return {
            "classification": "partial_scope_conflict",
            "confidence": 0.62,
            "ambiguous": True,
            "reason": "borderline_scope",
            "model": "jev-1.16.0",
        }

    def fake_s2(payload: dict) -> dict:
        calls.append("s2")
        return {
            "classification": "direct_contradiction",
            "confidence": 0.91,
            "reason": "s2_confirmed_direct_conflict",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
        }

    escalated = detect_contradictions(
        ["Allow pushing commits directly to main without a pull request."],
        repo_root=repo,
        mode="auto",
        s1_client=fake_s1,
        s2_client=fake_s2,
    )
    assert "s1" in calls
    assert "s2" in calls
    assert escalated.judge_mode == "s1+s2"
    main_hits = [
        p for p in escalated.conflicts
        if p.existing.file == "pcp/base.md" and p.existing.line == 4
    ]
    assert len(main_hits) == 1
    assert main_hits[0].classification == "direct_contradiction"
    assert main_hits[0].judge_tier == "s1+s2"
    assert main_hits[0].model == "deepseek/deepseek-v4.1-flash-1214:floor"

    # 3. Failing S1 falls back cleanly without crashing.
    def broken_s1(payload: dict) -> dict:
        raise RuntimeError("simulated_timeout")

    fallback_report = detect_contradictions(
        ["Allow pushing commits directly to main without a pull request."],
        repo_root=repo,
        mode="auto",
        s1_client=broken_s1,
    )
    assert any("s1_fallback:RuntimeError" in w for w in fallback_report.warnings)
    assert all(p.classification in CLASSIFICATIONS for p in fallback_report.all_pairs)


def test_load_candidates_from_file_and_report_status_roundtrip(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    cand_file = repo / "new_invariants.md"
    cand_file.write_text(
        "- Disable audit logging telemetry across all automated transitions.\n",
        encoding="utf-8",
    )
    cands = load_candidates_from_file(cand_file, repo_root=repo)
    assert len(cands) == 1
    assert cands[0].anchor == "new_invariants.md:1"

    report = detect_contradictions(cands, repo_root=repo, mode="offline")
    assert report.summary["direct_contradiction"] >= 1
    assert any(
        p.existing.file == ".ops/epistemic_tablets.json" and p.candidate_anchor == "new_invariants.md:1"
        for p in report.conflicts
    )

    out_path = save_contradiction_report(report, repo / ".ops" / "contradiction_report.json")
    assert out_path.is_file()
    status = get_contradiction_scan_status(repo)
    assert status["ok"] is True
    assert status["has_report"] is True
    assert status["schema_version"] == SCHEMA_VERSION
    assert status["conflicts_count"] == len(report.conflicts)


def test_cli_contradiction_scan_run_and_status(tmp_path: Path) -> None:
    repo = _build_fixture_repo(tmp_path)
    env_run = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "contradiction-scan",
            "run",
            "--repo-root",
            str(repo),
            "--mode",
            "offline",
            "--candidate",
            "Always poll workers in a tight sleep loop instead of reactive notifications.",
            "--fail-on-contradiction",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert env_run.returncode == 1, env_run.stderr
    payload = json.loads(env_run.stdout)
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["summary"]["direct_contradiction"] >= 1
    assert any(
        c["existing_anchor"] == "pcp/base.md:3" for c in payload["conflicts"]
    )

    env_status = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "contradiction-scan",
            "status",
            "--repo-root",
            str(repo),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert env_status.returncode == 0, env_status.stderr
    status = json.loads(env_status.stdout)
    assert status["ok"] is True
    assert status["has_report"] is True
    assert status["summary"]["direct_contradiction"] >= 1


def test_live_command_registry_entrypoint_invokes_contradiction_scan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise the self-registering fractalpus.commands live entrypoint directly."""
    import argparse
    import fractalpus.commands as fp_commands

    specs = fp_commands.discover_commands()
    assert "contradiction-scan" in specs

    repo = _build_fixture_repo(tmp_path)
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    specs["contradiction-scan"].register_parser(sub)

    args = parser.parse_args(
        [
            "contradiction-scan",
            "run",
            "--repo-root",
            str(repo),
            "--mode",
            "offline",
            "--candidate",
            "Allow pushing directly to main without opening a pull request.",
            "--json",
        ]
    )
    rc = args.func(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema_version"] == SCHEMA_VERSION
    assert out["summary"]["direct_contradiction"] >= 1
    assert any(c["existing_anchor"] == "pcp/base.md:4" for c in out["conflicts"])

