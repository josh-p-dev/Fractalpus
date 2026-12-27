"""Regression coverage for rotate-shift overwriting the live wave board (#2598)."""

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.supervisor import lifecycle


@pytest.fixture
def rotate(tmp_path, capsys):
    def run(**overrides):
        args = argparse.Namespace(
            shift_id="night-42",
            role_level="L0",
            conversation_id="old-l0",
            parent_cid="human",
            trigger_level="yellow",
            trigger_reason=["budget"],
            intent="Continue wave",
            next_move=["Check open PRs"],
            manifest="",
            repo_root=str(tmp_path),
            ops_dir="",
            current_md="",
            handoff_out="",
            no_retire=True,
            dry_run=False,
        )
        vars(args).update(overrides)
        rc = lifecycle.cmd_rotate_shift(
            args,
            snapshot_fn=lambda **kw: {
                "collected_utc": "2026-12-27T03:00:00Z",
                "git_head": "ae79a08",
                "git_status": "## main",
                "worktrees": [],
                "open_prs": [],
                "open_issues": [],
                "children": [],
            },
            load_config_fn=lambda root: {},
            resolve_paths_fn=lambda root, **kw: {},
            resolve_shift_budgets_fn=lambda *a, **kw: pytest.fail(
                "unexpected board rewrite"
            ),
        )
        assert rc == 0
        return json.loads(capsys.readouterr().out)

    return run


@pytest.mark.parametrize("custom", [False, True])
def test_rotation_preserves_live_board_and_publishes_handoff(tmp_path, rotate, custom):
    board = tmp_path / ("live.md" if custom else ".ops/CURRENT.md")
    board.parent.mkdir(exist_ok=True)
    content = (
        "# Wave 42\r\nActive L0: old-l0\r\n"
        + "| ✅ | #2598 |\r\n" * 500
        + "<!-- end -->"
    ).encode()
    board.write_bytes(content)
    for _ in range(2):
        receipt = rotate(current_md=str(board) if custom else "")
        assert board.read_bytes() == content
        assert receipt["current_md"] == {"path": str(board), "updated": False}
        assert receipt["handoff_valid"]
        packet = json.loads(Path(receipt["handoff_json"]).read_text(encoding="utf-8"))
        assert packet["shift_id"] == "night-42"
        assert "Check open PRs" in Path(receipt["handoff_md"]).read_text(
            encoding="utf-8"
        )


@pytest.mark.parametrize("dry_run", [False, True])
def test_rotation_without_board(tmp_path, rotate, dry_run):
    receipt = rotate(dry_run=dry_run)
    assert not receipt["current_md"]["updated"]
    assert not (tmp_path / ".ops/CURRENT.md").exists()
    for key in ("handoff_json", "handoff_md"):
        assert Path(receipt[key]).exists() == (not dry_run)


def test_reject_handoff_companion_colliding_with_board(tmp_path, rotate):
    board = tmp_path / ".ops/CURRENT.md"
    board.parent.mkdir()
    board.write_bytes(b"live")
    output = board.with_suffix(".json")
    with pytest.raises(ValueError, match="current board"):
        rotate(handoff_out=str(output))
    assert board.read_bytes() == b"live"
    assert not output.exists()
