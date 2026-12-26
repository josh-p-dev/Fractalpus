"""Behavioral wiring tests for ``octopus_bootstrap`` Day-0 awakening on init & upgrade."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus import cli, octopus_bootstrap


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "pyproject.toml").write_text("[project]\nname = \"demo\"\nversion = \"0.1.0\"\n", encoding="utf-8")
    (repo / "app.py").write_text("def greet() -> str:\n    return \"hi\"\n", encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_init_triggers_day0_awakening_and_writes_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo-init")

    rc = cli.main(["init", str(repo)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "[Day-0] awakened" in out

    report_path = repo / ".ops" / "day0_awakening.json"
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    stack_ids = {s.get("stack_id") for s in report.get("detected_stacks", [])}
    assert "python" in stack_ids
    assert report["awakening_report_path"] == ".ops/day0_awakening.json"

    ledger_events = _read_jsonl(repo / ".ops" / "capability_ledger.jsonl")
    assert any(ev.get("capability_id") == "day0_awakening" for ev in ledger_events)


def test_upgrade_triggers_day0_awakening_once_json_and_human(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo-upgrade")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    assert cli.main(["init", str(repo), "--no-smartscripts"]) == 0
    assert not (repo / ".ops" / "day0_awakening.json").exists()
    capsys.readouterr()

    real_awaken = octopus_bootstrap.awaken_repo_day0
    calls: list[Path] = []

    def _recording_awaken(repo_root: str | Path, **kwargs: object) -> object:
        calls.append(Path(repo_root).resolve())
        return real_awaken(repo_root, **kwargs)

    monkeypatch.setattr(octopus_bootstrap, "awaken_repo_day0", _recording_awaken)

    # --dry-run must NOT invoke Day-0 awakening
    rc_dry = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--dry-run",
    ])
    capsys.readouterr()
    assert rc_dry == 0
    assert calls == []
    assert not (repo / ".ops" / "day0_awakening.json").exists()

    # --json mode invokes Day-0 awakening exactly once and embeds result
    rc_json = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--json",
    ])
    json_out = capsys.readouterr().out
    assert rc_json == 0
    assert calls == [repo.resolve()]
    payload = json.loads(json_out)
    assert payload["day0_awakening"]["ok"] is True
    assert "python" in payload["day0_awakening"]["detected_stacks"]
    assert (repo / ".ops" / "day0_awakening.json").is_file()

    # Human mode also invokes Day-0 awakening once and prints summary line
    rc_human = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
    ])
    human_out = capsys.readouterr().out
    assert rc_human == 0
    assert len(calls) == 2
    assert "day0" in human_out.lower()
    assert "[awakened]" in human_out.lower()


def test_init_and_upgrade_fail_open_when_day0_awakening_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo-fail-open")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    def _boom(repo_root: str | Path, **_kwargs: object) -> object:
        raise OSError(f"read-only filesystem at {repo_root}")

    monkeypatch.setattr(octopus_bootstrap, "awaken_repo_day0", _boom)

    rc_init = cli.main(["init", str(repo)])
    init_captured = capsys.readouterr()
    assert rc_init == 0
    assert "Day-0 awakening skipped" in init_captured.err

    rc_upgrade = cli.main([
        "upgrade",
        "--repo", str(repo),
        "--plugins-dir", str(plugins_dir),
        "--json",
    ])
    upgrade_out = capsys.readouterr().out
    assert rc_upgrade == 0
    payload = json.loads(upgrade_out)
    assert payload["day0_awakening"]["ok"] is False
    assert "read-only filesystem" in payload["day0_awakening"]["warning"]
