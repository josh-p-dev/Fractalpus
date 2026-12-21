from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "speculative_race.py"


def _py_cmd(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_fastest_passing_candidate_wins(tmp_path: Path) -> None:
    fast = tmp_path / "fast"
    slow = tmp_path / "slow"
    fast.mkdir()
    slow.mkdir()

    res = _run_cli(
        [
            "--candidate",
            f"slow::{slow}::{_py_cmd('import time; time.sleep(0.25); print(1)')}",
            "--candidate",
            f"fast::{fast}::{_py_cmd('import time; time.sleep(0.02); print(2)')}",
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
        ]
    )

    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["winner"] == "fast"
    assert receipt["all_failed"] is False
    assert len(receipt["candidates"]) == 2
    assert all(c["passed"] is True for c in receipt["candidates"])


def test_faster_failing_candidate_or_oracle_loses_to_slower_passing(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_c = tmp_path / "c"
    for d in (dir_a, dir_b, dir_c):
        d.mkdir()
    (dir_c / "marker.txt").write_text("ok", encoding="utf-8")

    res = _run_cli(
        [
            "--candidate",
            f"fast_cand_fail::{dir_a}::{_py_cmd('import sys; sys.exit(1)')}",
            "--candidate",
            f"fast_oracle_fail::{dir_b}::{_py_cmd('print(0)')}",
            "--candidate",
            f"slow_pass::{dir_c}::{_py_cmd('import time; time.sleep(0.15); print(1)')}",
            "--oracle",
            _py_cmd("import os, sys; sys.exit(0 if os.path.exists('marker.txt') else 1)"),
        ]
    )

    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["winner"] == "slow_pass"
    by_name = {c["name"]: c for c in receipt["candidates"]}
    assert by_name["fast_cand_fail"]["passed"] is False
    assert by_name["fast_cand_fail"]["oracle_rc"] is None
    assert by_name["fast_oracle_fail"]["passed"] is False
    assert by_name["fast_oracle_fail"]["candidate_rc"] == 0
    assert by_name["fast_oracle_fail"]["oracle_rc"] == 1
    assert by_name["slow_pass"]["passed"] is True


def test_all_candidates_failing_returns_exit_1_and_no_winner() -> None:
    res = _run_cli(
        [
            "--candidate",
            f"a::{_py_cmd('import sys; sys.exit(2)')}",
            "--candidate",
            f"b::{_py_cmd('import sys; sys.exit(3)')}",
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
        ]
    )

    assert res.returncode == 1
    receipt = json.loads(res.stdout)
    assert receipt["winner"] is None
    assert receipt["all_failed"] is True


def test_timeout_marks_timed_out_and_not_passed() -> None:
    res = _run_cli(
        [
            "--candidate",
            f"hang::{_py_cmd('import time; time.sleep(3.0)')}",
            "--candidate",
            f"ok::{_py_cmd('print(1)')}",
            "--timeout",
            "0.6",
        ]
    )

    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["winner"] == "ok"
    by_name = {c["name"]: c for c in receipt["candidates"]}
    assert by_name["hang"]["candidate_timed_out"] is True
    assert by_name["hang"]["passed"] is False
    assert by_name["ok"]["candidate_timed_out"] is False
    assert by_name["ok"]["passed"] is True


def test_json_out_and_invalid_args(tmp_path: Path) -> None:
    out_file = tmp_path / "receipts" / "race.json"
    ok_res = _run_cli(
        [
            "--candidate",
            f"one::{_py_cmd('print(1)')}",
            "--candidate",
            f"two::{_py_cmd('print(2)')}",
            "--json-out",
            str(out_file),
        ]
    )
    assert ok_res.returncode == 0, ok_res.stderr
    assert out_file.is_file()
    disk_receipt = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk_receipt["winner"] in {"one", "two"}

    too_few = _run_cli(["--candidate", f"only::{_py_cmd('print(1)')}"])
    assert too_few.returncode == 2
    assert "At least 2" in too_few.stderr

    duplicate = _run_cli(
        [
            "--candidate",
            f"dup::{_py_cmd('print(1)')}",
            "--candidate",
            f"dup::{_py_cmd('print(2)')}",
        ]
    )
    assert duplicate.returncode == 2
    assert "Duplicate candidate name" in duplicate.stderr
