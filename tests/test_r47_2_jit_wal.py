"""Physical WAL contention and I/O failure in the PostToolUse path."""

import json
import os
from pathlib import Path
import subprocess
import sys

from fractalpus.smartscripts.autonomic_jit_distiller import process_post_tool_use


_EVENT = {
    "tool_name": "bash",
    "tool_input": {"command": "git status --short"},
    "tool_response": {"exit_code": 0},
}


def test_busy_wal_skips_distillation_then_recovers(tmp_path: Path) -> None:
    wal = tmp_path / ".ops" / "trajectories.wal.jsonl"
    wal.parent.mkdir()
    wal.write_bytes(b"{}\n")
    with wal.open("r+b") as owner:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        # Keep the lock until the child exits. A blocking flock would time out.
        child = subprocess.run(
            [
                sys.executable, "-B", "-c",
                "import json, sys; "
                "from fractalpus.smartscripts.autonomic_jit_distiller import process_post_tool_use; "
                "print(json.dumps(process_post_tool_use(json.load(sys.stdin), repo_root=sys.argv[1])))",
                str(tmp_path),
            ],
            input=json.dumps(_EVENT),
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        result = json.loads(child.stdout)
        assert result["status"] == "skipped"
        assert result["reason"] == "wal_append_failed"
        assert result["compiled"] is False

    assert wal.read_bytes() == b"{}\n"
    assert process_post_tool_use(_EVENT, repo_root=tmp_path)["status"] == "recorded"
    assert json.loads(wal.read_bytes().splitlines()[1])["argv"] == ["git", "status", "--short"]


def test_unwritable_wal_skips_distillation(tmp_path: Path) -> None:
    (tmp_path / ".ops" / "trajectories.wal.jsonl").mkdir(parents=True)
    result = process_post_tool_use(_EVENT, repo_root=tmp_path)
    assert result["status"] == "skipped"
    assert result["reason"] == "wal_append_failed"
    assert result["compiled"] is False
    assert not (tmp_path / ".ops" / "smartscripts").exists()
