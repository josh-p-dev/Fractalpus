"""Live pruning requires an unambiguous retirement for this wave and checkout."""

import json
from pathlib import Path
import subprocess

from fractalpus.consolidation.sleep_engine import run_post_wave_consolidation


def test_clean_merged_siblings_need_explicit_wave_retirement(tmp_path: Path) -> None:
    repo = tmp_path / "Repo A"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], text=True, check=True, capture_output=True
        ).stdout

    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "base")
    ops = tmp_path / "ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True)
    siblings = ["unrelated", "other-wave", "active", "reassigned", "reused"]
    for name in [*siblings, "retired"]:
        path = tmp_path / name
        git("worktree", "add", "-b", name, str(path), "HEAD")
        if name == "unrelated":
            continue
        card = {
            "wave_id": "other" if name == "other-wave" else "closing",
            "workspace_root": str(path),
            "branch": "old-branch" if name == "reused" else name,
            "retired": name != "active",
            "active": name == "active",
            "status": "active" if name == "active" else "retired",
        }
        (shifts / f"{name}.json").write_text(json.dumps(card), encoding="utf-8")
        if name == "reassigned":
            card.update(wave_id="next", retired=False, active=True, status="active")
            (shifts / "new-owner.json").write_text(json.dumps(card), encoding="utf-8")

    receipt = run_post_wave_consolidation(
        repo, ops_dir=ops, wave_id="closing", blood_bin=tmp_path / "no-blood"
    )
    stage = receipt["stages"]["worktree_and_blood_prune"]
    assert stage["status"] == "ok", stage
    assert [Path(path) for path in stage["pruned_worktrees"]] == [tmp_path / "retired"]
    assert not (tmp_path / "retired").exists()
    registered = git("worktree", "list", "--porcelain").splitlines()
    for name in siblings:
        assert (tmp_path / name / ".git").is_file()
        assert f"branch refs/heads/{name}" in registered
