from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_PATH = REPO_ROOT / "scripts" / "fractalpus_cli.py"


def _run_init(target: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-B", str(CLI_PATH), "init", str(target), "--auto", *extra_args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_init_auto_no_remote_omits_dangling_schema_and_placeholder_repo(tmp_path: Path) -> None:
    repo = tmp_path / "cold-repo-trial"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)

    proc = _run_init(repo)
    assert proc.returncode == 0, f"init --auto failed: {proc.stderr}\n{proc.stdout}"

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    schema_ref = cfg.get("$schema")
    if isinstance(schema_ref, str) and schema_ref.strip() and not schema_ref.startswith(("http://", "https://")):
        assert (repo / ".ops" / schema_ref).is_file(), f"dangling $schema ref: {schema_ref}"

    mission = json.loads((repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    assert mission["repo"] == "", f"expected empty repo sentinel, got {mission['repo']!r}"
    assert "owner/" not in mission["repo"]
    assert mission["scope_repo"] == "."
    assert "no git remote" in proc.stdout.lower()
    assert "no git remote" not in proc.stderr.lower()


def test_init_auto_explicit_github_repo_sets_mission_repo(tmp_path: Path) -> None:
    repo = tmp_path / "explicit-repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)

    proc = _run_init(repo, "--github-repo", "acme/widget")
    assert proc.returncode == 0, f"init --auto failed: {proc.stderr}\n{proc.stdout}"

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert "$schema" not in cfg

    mission = json.loads((repo / ".ops" / "MISSION.json").read_text(encoding="utf-8"))
    assert mission["repo"] == "acme/widget"
    assert mission["scope_repo"] == "."
