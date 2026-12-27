"""Regression coverage for rotate-shift overwriting the live wave board (#2598)."""

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.supervisor import lifecycle


@pytest.fixture
def rotate(tmp_path, capsys):
    def run(*, current_state_path="", close_wave=False, **overrides):
        args = argparse.Namespace(
            wave="night-42",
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
        command = lifecycle.cmd_close_wave if close_wave else lifecycle.cmd_rotate_shift
        rc = command(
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
            resolve_paths_fn=lambda root, **kw: {"current_state_path": current_state_path},
            resolve_shift_budgets_fn=lambda *a, **kw: {} if close_wave else pytest.fail(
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


@pytest.mark.parametrize(
    ("configured", "override", "target"),
    [
        ("live.md", "other.md", "live.md"),
        ("live.md", "other.md", "other.md"),
        ("live.md", "other.md", ".ops/CURRENT.md"),
        ("live.json", "other.md", "live.json"),
        ("live.md", "other.json", "other.json"),
    ],
)
def test_reject_handoff_colliding_with_any_board(tmp_path, rotate, configured, override, target):
    board = tmp_path / target
    board.parent.mkdir(exist_ok=True)
    board.write_bytes(b"live")
    output = board.with_suffix(".json")
    with pytest.raises(ValueError, match="current board"):
        rotate(
            current_state_path=configured,
            current_md=str(tmp_path / override),
            handoff_out=str(output),
        )
    assert board.read_bytes() == b"live"
    for path in (output, output.with_suffix(".md")):
        if path != board:
            assert not path.exists()


def test_close_wave_updates_configured_board(tmp_path, rotate, monkeypatch):
    monkeypatch.setenv("FRACTALPUS_DISABLE_AUTO_WT_GC", "1")
    board = tmp_path / "live.md"
    board.write_text("old board", encoding="utf-8")
    receipt = rotate(close_wave=True, current_state_path="live.md")
    assert receipt["current_md"]["updated"] is True
    assert "`close-wave` (`night-42`)" in board.read_text(encoding="utf-8")
