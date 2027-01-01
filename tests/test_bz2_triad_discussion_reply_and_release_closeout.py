"""Tests for BZ-2 (#8304): triad discussion reply step & release_train closeout hook."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.subsystems import release_train

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_PATH = (
    REPO_ROOT
    / "smartscripts"
    / "packs"
    / "triad"
    / "triad-downstream-feedback-to-epics.smartscript.json"
)


def _init_git_repo(repo_dir: Path) -> str:
    """Create a tiny git repo with origin/main and one commit referencing Origin-Discussion."""
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: fix issue\n\nOrigin-Discussion: #8078\n"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", sha], cwd=repo_dir, check=True)
    return sha


def test_triad_pack_stamps_origin_discussion_and_has_reply_step() -> None:
    pack = json.loads(PACK_PATH.read_text(encoding="utf-8"))
    assert pack["schema_version"] == "smartscript.v2"

    input_names = [item["name"] for item in pack["input_schema"]]
    assert "discussion_number" in input_names
    disc_input = next(item for item in pack["input_schema"] if item["name"] == "discussion_number")
    assert disc_input["type"] == "integer"
    assert disc_input["required"] is False
    assert disc_input["default"] is None

    assert "discussion_number" in pack["ports"]["inputs"]
    assert "s0_reply_discussion" in pack["ports"]["outputs"]

    steps = pack["steps"]
    assert [step["step_index"] for step in steps] == list(range(len(steps)))

    by_id = {step["step_id"]: step for step in steps}
    assert {"s0_seed_epic", "s0_issue_link", "s0_reply_discussion"}.issubset(by_id)
    assert by_id["s0_reply_discussion"]["step_index"] > by_id["s0_seed_epic"]["step_index"]
    assert by_id["s0_reply_discussion"]["step_index"] > by_id["s0_issue_link"]["step_index"]
    assert by_id["s0_seed_epic"]["input_bindings"]["origin_discussion"] == (
        "Origin-Discussion: #{{inputs.discussion_number}}"
    )
    assert by_id["s0_issue_link"]["input_bindings"]["origin_discussion"] == (
        "Origin-Discussion: #{{inputs.discussion_number}}"
    )

    reply_step = by_id["s0_reply_discussion"]
    assert reply_step["tier"] == "S0"
    assert reply_step["guard_module"] == "fractalpus.feedback.discussion_reply_guard"
    assert "fractalpus reply-discussion" in reply_step["command"]
    assert "fractalpus-auto-comment:v1" in reply_step["marker_format"]
    assert "s0_airlock.verdict == 'pass'" in reply_step["run_when"]
    assert "discussion_number" in reply_step["run_when"]


def test_release_train_triggers_idempotent_discussion_closeout(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "release_train": {
                    "enabled": True,
                    "min_commits": 1,
                    "max_interval_minutes": 0,
                    "cooldown_minutes": 0,
                    "require_green_ci": False,
                }
            }
        ),
        encoding="utf-8",
    )

    calls: list[dict[str, Any]] = []

    def fake_closeout(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {
            "ok": True,
            "discussion_number": kwargs["discussion_number"],
            "release_tag": kwargs["release_tag"],
            "auto_closed": True,
        }

    first = release_train.run_release_train_tick(
        tmp_path,
        force=True,
        release_executor=lambda _root, _ver, _sha: {"ok": True, "publication_verified": True},
        organ_wiring_checker=lambda _root, **_kw: {"ok": True},
        discussion_numbers=(8078,),
        discussion_closeout_handler=fake_closeout,
    )
    assert first["ok"] is True
    assert first["action_taken"] == "release_cut"
    assert len(calls) == 1
    assert calls[0]["discussion_number"] == 8078
    assert calls[0]["release_tag"] == first["next_tag"]
    assert first["discussion_closeouts"][0]["ok"] is True
    assert first["discussion_closeouts"][0]["auto_closed"] is True
    assert f"{first['next_tag']}:8078" in first["closed_discussion_keys"]

    # Replay the same release tag: must not invoke handler a second time.
    second_receipts, _keys = release_train._close_discussions_for_release(
        repo_root=tmp_path,
        release_tag=first["next_tag"],
        commits=[],
        prev_state=first,
        discussion_numbers=(8078,),
        closeout_handler=fake_closeout,
    )
    assert len(calls) == 1
    assert second_receipts[0]["skipped"] is True
    assert second_receipts[0]["reason"] == "already_processed"
