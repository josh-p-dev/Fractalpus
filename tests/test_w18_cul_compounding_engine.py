"""Retained CLI validation tests for Wave 18-J Epic B-4 (#495)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import fractalpus_cli


def _parse_json_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON stdout, got empty output (stderr={captured.err!r})"
    return json.loads(captured.out)


@pytest.mark.parametrize("bad_tasks", ["not-valid-json", "{}", "[1, 2]"])
def test_cli_cul_pool_invalid_tasks_exits_one(
    bad_tasks: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "pool_bad.db"
    rc = fractalpus_cli.main(
        [
            "cul",
            "pool",
            "--workers",
            "2",
            "--tasks",
            bad_tasks,
            "--db",
            str(db_path),
            "--json",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert (captured.out + captured.err).strip()


def test_cli_cul_visual_qa_blocks_remote_origin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "blocked.db"
    rc = fractalpus_cli.main(
        [
            "cul",
            "visual-qa",
            "--target",
            "https://example.com/",
            "--db",
            str(db_path),
            "--json",
        ]
    )
    assert rc == 1
    payload = _parse_json_stdout(capsys)
    assert payload.get("ok") is False
