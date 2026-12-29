"""Behavioral & airgap tests for Gen-3 SmartScript Hunter and backcompat adapters."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import fractalpus.commands as fractalpus_commands
from fractalpus.smartscripts_hunter import (
    ToolEvent,
    compose_workflow_dag,
    evaluate_window,
    promote_smartscript,
    scan_repo,
    scrub_secrets,
    set_consent,
    synthesize_from_scan,
)
from fractalpus.smartscripts_hunter.compiler import HAS_SMARTSCRIPT_DEPOT


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(path), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True)
    (path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=str(path), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feat(core): initial repo"], cwd=str(path), check=True)


def test_compose_workflow_dag_and_backcompat_evaluate_window(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    events = [
        ToolEvent(
            tool="pytest",
            action="run_unit_suite",
            pattern_key="lint-and-test-slice",
            inputs={"target": f"tests/mod_{i}.py"},
            duration_ms=1200.0,
        )
        for i in range(3)
    ]
    decision = evaluate_window(events, repo_root=repo)
    assert decision.action == "compose_now"
    assert decision.gate_outcome == "act"
    assert decision.matched_tool_id is not None
    assert decision.composed is not None
    assert decision.composed["graduated"] is True

    direct = compose_workflow_dag(
        "verify-slice",
        [
            {"id": "step_a", "kind": "det", "action": "lint_check"},
            {"id": "step_b", "kind": "det", "action": "unit_check", "depends_on": ["step_a"]},
        ],
        repo_root=repo,
        graduate=True,
    )
    assert direct["ok"] is True
    assert direct["graduated"] is True
    expected_executor = "smartscript_depot.DagExecutor" if HAS_SMARTSCRIPT_DEPOT else "fractalpus_v2_fallback"
    expected_backend = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fractalpus_v2_fallback"
    assert direct["dry_run_receipt"]["executor"] == expected_executor
    assert direct["dry_run_receipt"]["backend"] == expected_backend


def test_hunter_airgap_repo_isolation_secret_scrub_and_tier2_airlock(
    tmp_path: Path, monkeypatch: object
) -> None:
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))  # type: ignore[attr-defined]

    repo = tmp_path / "target_repo"
    other_repo = tmp_path / "other_repo"
    _init_git_repo(repo)
    other_repo.mkdir()

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    claude_dir = repo / ".claude"
    claude_dir.mkdir(parents=True)
    codex_dir = repo / ".codex"
    codex_dir.mkdir(parents=True)

    fake_secret = "sk-" + "proj1234567890abcdefghijklmnop"
    (ops_dir / "trajectories.wal.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"repo_root": str(repo), "command": f"pytest -q tests/ --token {fake_secret}"}),
                json.dumps({"repo_root": str(repo), "command": "pytest -q tests/unit"}),
                json.dumps({"repo_root": str(other_repo), "command": "cargo test --workspace"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (claude_dir / "session.log").write_text("ruff check fractalpus/\nruff check tests/\n", encoding="utf-8")
    (codex_dir / "trace.jsonl").write_text(
        json.dumps({"cwd": str(repo), "command": "pytest -q tests/integration"}) + "\n",
        encoding="utf-8",
    )

    set_consent("repo_scoped_transcripts", mode="standing", repo_root=repo)
    report = scan_repo(repo)
    assert "python" in report.stacks
    assert report.records_skipped_other_repo == 1
    assert report.secrets_redacted >= 1
    assert "ops_wal" in report.harnesses_seen
    assert "claude_code" in report.harnesses_seen
    assert "codex_cli" in report.harnesses_seen

    scan_json = (repo / ".ops" / "smartscripts_hunter" / "latest_scan.json").read_text(encoding="utf-8")
    assert fake_secret not in scan_json
    assert "REDACTED" in scan_json

    synth = synthesize_from_scan(report, repo_root=repo, min_count=2, auto_graduate=True)
    assert len(synth) >= 1
    assert any(item["graduated"] for item in synth)

    # Tier 2 promotion into isolated directory
    first_id = next(item["pack_id"] for item in synth if item["graduated"])
    tier2_dir = tmp_path / "tier2_packs"
    promo = promote_smartscript(first_id, target_tier=2, repo_root=repo, tier2_dir=tier2_dir)
    assert promo["ok"] is True
    assert Path(promo["path"]).is_file()
    assert fake_secret not in Path(promo["path"]).read_text(encoding="utf-8")

    # Airgap check: .git/info/exclude keeps all hunter artifacts out of git
    exclude_text = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".ops/smartscripts_hunter/" in exclude_text
    assert ".ops/smartscripts/packs/" in exclude_text
    assert ".ops/smartscripts/registry.json" in exclude_text
    assert ".ops/smartscripts_consent.json" in exclude_text

    # Direct secret scrubber check
    fake_ghp = "ghp_" + "1234567890abcdefghijklmnop"
    scrubbed, count = scrub_secrets(f"Bearer {fake_secret} GITHUB_TOKEN={fake_ghp}")
    assert count >= 1
    assert fake_secret not in scrubbed


def test_dropin_cli_cell_still_discovers_without_import_error() -> None:
    fractalpus_commands.discover_commands()
    spec = fractalpus_commands.get_command_spec("hunt-smartscripts")
    assert spec is not None
    assert spec.name == "hunt-smartscripts"
