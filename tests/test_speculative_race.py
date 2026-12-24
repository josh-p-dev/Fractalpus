from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import warnings

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import speculative_race as sr  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "speculative_race.py"
SHIM_SCRIPT = REPO_ROOT / "scripts" / "live_topology_race.py"


def _py_cmd(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


def _run_cli(
    args: list[str],
    script: Path = SCRIPT,
    python_flags: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *python_flags, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(repo, "add", "calc.py", "test_calc.py")
    _git(repo, "commit", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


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
    assert receipt["schema_version"] == "RaceVerdictV1"
    assert receipt["evidence_mode"] == "live"
    assert receipt["auto_promoted"] is False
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
    assert receipt["schema_version"] == "RaceVerdictV1"
    assert receipt["evidence_mode"] == "failed"
    assert receipt["auto_promoted"] is False
    assert receipt["promotion_gates"]["oracle"] is False


def test_timeout_marks_timed_out_and_not_passed() -> None:
    res = _run_cli(
        [
            "--candidate",
            f"hang::{_py_cmd('import time; time.sleep(10.0)')}",
            "--candidate",
            f"ok::{_py_cmd('print(1)')}",
            "--timeout",
            "3.0",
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
    assert disk_receipt["schema_version"] == "RaceVerdictV1"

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


def test_parse_candidate_spec_pytest_node_id_and_cwd(tmp_path: Path) -> None:
    spec = sr.parse_candidate_spec("name::pytest tests/foo.py::test_bar")
    assert spec.name == "name"
    assert spec.cwd == str(Path.cwd().resolve())
    assert spec.command == "pytest tests/foo.py::test_bar"

    cand_dir = tmp_path / "wt"
    cand_dir.mkdir()
    spec_with_cwd = sr.parse_candidate_spec(f"name::{cand_dir}::pytest tests/foo.py::test_bar")
    assert spec_with_cwd.name == "name"
    assert spec_with_cwd.cwd == str(cand_dir.resolve())
    assert spec_with_cwd.command == "pytest tests/foo.py::test_bar"

    with pytest.raises(ValueError, match="cwd does not exist"):
        sr.parse_candidate_spec("name::/definitely/missing/dir_xyz::echo hi")


def test_cancel_on_first_pass_kills_slow_loser_promptly() -> None:
    t0 = time.monotonic()
    res = _run_cli(
        [
            "--candidate",
            f"fast::{_py_cmd('import time; time.sleep(0.05); print(1)')}",
            "--candidate",
            f"slow::{_py_cmd('import time; time.sleep(15.0); print(2)')}",
            "--cancel-on-first-pass",
            "--timeout",
            "20.0",
        ]
    )
    elapsed = time.monotonic() - t0

    assert res.returncode == 0, res.stderr
    assert elapsed < 8.0, f"Expected prompt cancellation, took {elapsed:.2f}s"
    receipt = json.loads(res.stdout)
    assert receipt["winner"] == "fast"
    assert len(receipt["cancelled_losers"]) == 1
    loser = receipt["cancelled_losers"][0]
    assert loser["name"] == "slow"
    assert isinstance(loser["pid"], int) and loser["pid"] > 0
    assert "fast" in loser["reason"]


def test_distinguishing_input_tie_breaker_selects_correct_candidate(tmp_path: Path) -> None:
    # Both candidates pass the weak oracle, but only 'correct' handles the S* check.
    dir_wrong = tmp_path / "wrong"
    dir_right = tmp_path / "right"
    dir_wrong.mkdir()
    dir_right.mkdir()
    (dir_wrong / "impl.py").write_text("VALUE = 41\n", encoding="utf-8")
    (dir_right / "impl.py").write_text("VALUE = 42\n", encoding="utf-8")

    # 'wrong' finishes slightly faster than 'right' so without S* tie-breaker it would win.
    receipt = sr.run_race(
        candidates=[
            sr.CandidateSpec("wrong", str(dir_wrong), _py_cmd("print('wrong')")),
            sr.CandidateSpec("right", str(dir_right), _py_cmd("import time; time.sleep(0.1); print('right')")),
        ],
        oracle_command=_py_cmd("import impl; assert isinstance(impl.VALUE, int)"),
        distinguishing_inputs=[
            _py_cmd("import impl, sys; sys.exit(0 if impl.VALUE == 42 else 1)"),
        ],
    )

    assert receipt["winner"] == "right"
    tb = receipt["tie_breaker"]
    assert tb is not None
    assert tb["triggered"] is True
    assert tb["divergent"] is True
    assert tb["selected_winner"] == "right"
    assert tb["decisive_command"] is not None
    assert len(tb["checks"]) == 1
    assert tb["checks"][0]["separated"] is True


def test_four_gate_promotion_logic(tmp_path: Path) -> None:
    specs = [
        sr.CandidateSpec("alpha", str(tmp_path), _py_cmd("print('a')"), branch="feat/alpha"),
        sr.CandidateSpec("beta", str(tmp_path), _py_cmd("import sys; sys.exit(1)"), branch="feat/beta"),
    ]

    # Only 3 of 4 gates true -> auto_promoted MUST be False
    partial = sr.run_race(
        candidates=specs,
        oracle_command=None,
        promotion_gates={"oracle": True, "ci": True, "holdout": True, "colmad": False},
    )
    assert partial["winner"] == "alpha"
    assert partial["auto_promoted"] is False
    assert partial["promoted_branch"] is None
    assert partial["promotion_gates"] == {
        "oracle": True,
        "ci": True,
        "holdout": True,
        "colmad": False,
    }

    # All 4 gates true -> auto_promoted True and promoted_branch set
    full = sr.run_race(
        candidates=specs,
        oracle_command=None,
        promotion_gates={"oracle": True, "ci": True, "holdout": True, "colmad": True},
    )
    assert full["winner"] == "alpha"
    assert full["auto_promoted"] is True
    assert full["promoted_branch"] == "feat/alpha"


def test_manifest_race_with_managed_worktrees_and_json_out(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    wt_fast = tmp_path / "wt_fast"
    wt_slow = tmp_path / "wt_slow"
    out_json = tmp_path / "verdict.json"

    manifest = {
        "schema_version": "SpeculativeRaceManifestV1",
        "race_id": "manifest-001",
        "repo_root": str(repo),
        "base_ref": base_sha,
        "oracle_command": _py_cmd("import sys; sys.exit(0)"),
        "cancel_on_first_pass": True,
        "timeout": 20.0,
        "promotion_gates": {"oracle": True, "ci": True, "holdout": True, "colmad": True},
        "json_out": str(out_json),
        "candidates": [
            {
                "name": "fast_wt",
                "worktree_path": str(wt_fast),
                "branch": "race/manifest-001/fast",
                "managed_worktree": True,
                "command": _py_cmd("import time; time.sleep(0.05); print('fast')"),
            },
            {
                "name": "slow_wt",
                "worktree_path": str(wt_slow),
                "branch": "race/manifest-001/slow",
                "managed_worktree": True,
                "command": _py_cmd("import time; time.sleep(15.0); print('slow')"),
            },
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    res = _run_cli(["--manifest", str(manifest_path)])
    assert res.returncode == 0, res.stderr
    assert out_json.is_file()
    receipt = json.loads(out_json.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == "RaceVerdictV1"
    assert receipt["race_id"] == "manifest-001"
    assert receipt["winner"] == "fast_wt"
    assert receipt["auto_promoted"] is True
    assert receipt["promoted_branch"] == "race/manifest-001/fast"
    assert str(wt_slow.resolve()) in receipt["cleaned_worktrees"]
    assert not wt_slow.exists()


def test_live_topology_race_shim_deprecation_and_nonzero_exit(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    state_dir = tmp_path / "shim_state"
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "race_id": "shim-fail-001",
                "mode": "rehearsal",
                "rehearsal": True,
                "acceptance_cmd": [sys.executable, "-m", "pytest", "test_calc.py", "-v"],
                "contestant_commands": {},
            }
        ),
        encoding="utf-8",
    )

    res = _run_cli(
        [
            "--repo-root",
            str(repo),
            "--base-ref",
            base_sha,
            "--spec",
            str(spec_path),
            "--state-dir",
            str(state_dir),
            "--format",
            "json",
        ],
        script=SHIM_SCRIPT,
        python_flags=("-W", "default"),
    )
    # Non-zero exit on total failure / non-live evidence
    assert res.returncode == 1
    assert "DeprecationWarning" in res.stderr
    # Stdout JSON must remain clean and parseable
    report = json.loads(res.stdout)
    assert report["winner"] is None
    assert report["evidence_mode"] == "failed"

    # Also verify module-level DeprecationWarning on reload/import
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        import importlib
        import scripts.live_topology_race as ltr_mod

        importlib.reload(ltr_mod)
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
