from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import speculative_race as sr  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "speculative_race.py"


def _py_cmd(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


def _run_cli(
    args: list[str],
    script: Path = SCRIPT,
    python_flags: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *python_flags, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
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
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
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
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
            "--json-out",
            str(out_file),
        ]
    )
    assert ok_res.returncode == 0, ok_res.stderr
    assert out_file.is_file()
    disk_receipt = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk_receipt["winner"] in {"one", "two"}
    assert disk_receipt["schema_version"] == "RaceVerdictV1"

    too_few = _run_cli(
        [
            "--candidate",
            f"only::{_py_cmd('print(1)')}",
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
        ]
    )
    assert too_few.returncode == 2
    assert "At least 2" in too_few.stderr

    duplicate = _run_cli(
        [
            "--candidate",
            f"dup::{_py_cmd('print(1)')}",
            "--candidate",
            f"dup::{_py_cmd('print(2)')}",
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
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
            "--oracle",
            _py_cmd("import sys; sys.exit(0)"),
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
    oracle_ok = _py_cmd("import sys; sys.exit(0)")

    # Only 3 of 4 gates true -> auto_promoted MUST be False
    partial = sr.run_race(
        candidates=specs,
        oracle_command=oracle_ok,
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
        oracle_command=oracle_ok,
        promotion_gates={"oracle": True, "ci": True, "holdout": True, "colmad": True},
    )
    assert full["winner"] == "alpha"
    assert full["auto_promoted"] is True
    assert full["promoted_branch"] == "feat/alpha"

    # DEF-RG-01: missing oracle fails closed even when caller requests oracle=True
    missing = sr.run_race(
        candidates=specs,
        oracle_command=None,
        promotion_gates={"oracle": True, "ci": True, "holdout": True, "colmad": True},
    )
    assert missing["winner"] is None
    assert missing["auto_promoted"] is False
    assert missing["promotion_gates"]["oracle"] is False
    assert sr._compute_promotion_gates("alpha", {"oracle": True}, oracle_command=None)["oracle"] is False
    assert sr.run_candidate(specs[0], oracle_command=None, timeout=5.0).passed is False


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


def test_live_topology_race_nonzero_exit_on_total_failure(tmp_path: Path) -> None:
    repo, base_sha = _init_git_repo(tmp_path)
    state_dir = tmp_path / "live_state"
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "race_id": "live-fail-001",
                "mode": "rehearsal",
                "rehearsal": True,
                "acceptance_cmd": [sys.executable, "-m", "pytest", "test_calc.py", "-v"],
                "contestant_commands": {},
            }
        ),
        encoding="utf-8",
    )

    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from scripts.speculative_race import live_main; raise SystemExit(live_main(sys.argv[1:]))",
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
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    # Non-zero exit on total failure / non-live evidence
    assert res.returncode == 1
    # Stdout JSON must remain clean and parseable
    report = json.loads(res.stdout)
    assert report["winner"] is None
    assert report["evidence_mode"] == "failed"


def test_missing_oracle_fails_closed_cli_and_manifest(tmp_path: Path) -> None:
    cli_res = _run_cli(
        [
            "--candidate",
            f"a::{_py_cmd('print(1)')}",
            "--candidate",
            f"b::{_py_cmd('print(2)')}",
        ]
    )
    assert cli_res.returncode == 1
    assert cli_res.stderr.strip()
    cli_receipt = json.loads(cli_res.stdout)
    assert cli_receipt["winner"] is None
    assert cli_receipt["all_failed"] is True
    assert cli_receipt["evidence_mode"] == "failed"
    assert cli_receipt["auto_promoted"] is False
    assert cli_receipt["promotion_gates"]["oracle"] is False
    assert cli_receipt["error"]

    manifest_path = tmp_path / "no_oracle_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": "SpeculativeRaceManifestV1",
                "race_id": "missing-oracle-001",
                "repo_root": str(tmp_path),
                "candidates": [
                    {
                        "name": "a",
                        "worktree_path": str(tmp_path),
                        "command": _py_cmd("print(1)"),
                    },
                    {
                        "name": "b",
                        "worktree_path": str(tmp_path),
                        "command": _py_cmd("print(2)"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    man_res = _run_cli(["--manifest", str(manifest_path)])
    assert man_res.returncode == 1
    assert man_res.stderr.strip()
    man_receipt = json.loads(man_res.stdout)
    assert man_receipt["winner"] is None
    assert man_receipt["all_failed"] is True
    assert man_receipt["evidence_mode"] == "failed"
    assert man_receipt["auto_promoted"] is False
    assert man_receipt["promotion_gates"]["oracle"] is False
    assert man_receipt["error"]


def test_shell_metacharacter_injection_rejected(tmp_path: Path) -> None:
    cand_dir = tmp_path / "cand"
    cand_dir.mkdir()
    (cand_dir / "in.txt").write_text("secret-in", encoding="utf-8")
    out_txt = cand_dir / "out.txt"
    clean_ok = _py_cmd("import sys; sys.exit(0)")

    payloads = [
        f"{clean_ok} && echo PWNED",
        f"{clean_ok} || echo PWNED",
        f"{clean_ok} ; echo PWNED",
        f"{clean_ok} | echo PWNED",
        f"{clean_ok} > {out_txt}",
        f"{clean_ok} < {cand_dir / 'in.txt'}",
        f"{clean_ok} `echo PWNED`",
        f"{clean_ok} $(echo PWNED)",
        f"{clean_ok}\necho PWNED",
    ]

    for idx, bad_cmd in enumerate(payloads):
        cand_res = sr.run_candidate(
            sr.CandidateSpec(f"bad_cand_{idx}", str(cand_dir), bad_cmd),
            oracle_command=clean_ok,
            timeout=5.0,
        )
        assert cand_res.passed is False, bad_cmd
        assert cand_res.candidate_rc != 0, bad_cmd
        assert "PWNED" not in cand_res.candidate_stdout_tail, bad_cmd
        assert not out_txt.exists(), bad_cmd

        ora_res = sr.run_candidate(
            sr.CandidateSpec(f"bad_ora_{idx}", str(cand_dir), _py_cmd("print('ok')")),
            oracle_command=bad_cmd,
            timeout=5.0,
        )
        assert ora_res.passed is False, bad_cmd
        assert ora_res.oracle_rc != 0, bad_cmd
        assert "PWNED" not in ora_res.oracle_stdout_tail, bad_cmd
        assert not out_txt.exists(), bad_cmd

    # Quoted semicolon inside python -c "..." must remain allowed.
    quoted_ok = sr.run_candidate(
        sr.CandidateSpec("quoted_ok", str(cand_dir), _py_cmd("import sys; sys.exit(0)")),
        oracle_command=_py_cmd("import sys; sys.exit(0)"),
        timeout=5.0,
    )
    assert quoted_ok.passed is True
    assert quoted_ok.candidate_rc == 0
    assert quoted_ok.oracle_rc == 0


def test_env_scrubbing_blocks_secret_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = {
        "FRACTALPUS_SECRET": "TOPSECRET",
        "GEMINI_API_KEY": "SECRETKEY",
        "OPENAI_API_KEY": "OAISECRET",
        "AWS_SECRET_ACCESS_KEY": "AWSSECRET",
        "GITHUB_TOKEN": "GHSECRET",
        "CUSTOM_PASSWORD": "PWSECRET",
    }
    env = dict(os.environ)
    env.update(secrets)
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)

    keys_repr = repr(list(secrets.keys()))
    dump_code = (
        f"import os, sys; keys={keys_repr}; "
        "vals=[f'{k}={os.environ.get(k)}' for k in keys if os.environ.get(k)]; "
        "print('LEAK:' + ','.join(vals) if vals else 'CLEAN'); "
        "sys.exit(0)"
    )
    dump_cmd = _py_cmd(dump_code)

    cli_res = _run_cli(
        [
            "--candidate",
            f"a::{tmp_path}::{dump_cmd}",
            "--candidate",
            f"b::{tmp_path}::{_py_cmd('import sys; sys.exit(1)')}",
            "--oracle",
            dump_cmd,
        ],
        env=env,
    )
    assert cli_res.returncode == 0, cli_res.stderr
    receipt = json.loads(cli_res.stdout)
    cand_a = next(c for c in receipt["candidates"] if c["name"] == "a")
    for secret_val in secrets.values():
        assert secret_val not in cand_a["candidate_stdout_tail"]
        assert secret_val not in cand_a["candidate_stderr_tail"]
        assert secret_val not in cand_a["oracle_stdout_tail"]
        assert secret_val not in cand_a["oracle_stderr_tail"]
    assert "CLEAN" in cand_a["candidate_stdout_tail"]
    assert "CLEAN" in cand_a["oracle_stdout_tail"]

    api_res = sr.run_candidate(
        sr.CandidateSpec("api_a", str(tmp_path), dump_cmd),
        oracle_command=dump_cmd,
        timeout=5.0,
    )
    assert api_res.passed is True
    for secret_val in secrets.values():
        assert secret_val not in api_res.candidate_stdout_tail
        assert secret_val not in api_res.candidate_stderr_tail
        assert secret_val not in api_res.oracle_stdout_tail
        assert secret_val not in api_res.oracle_stderr_tail


def test_oracle_file_isolation_and_clean_execution(tmp_path: Path) -> None:
    cand_ok = tmp_path / "cand_ok"
    cand_fail = tmp_path / "cand_fail"
    oracle_dir = tmp_path / "oracle_dir"
    cand_ok.mkdir()
    cand_fail.mkdir()
    oracle_dir.mkdir()
    (cand_ok / "marker.txt").write_text("present", encoding="utf-8")

    oracle_py = oracle_dir / "oracle.py"
    oracle_py.write_text(
        "import os, stat, sys\n"
        "from pathlib import Path\n"
        f"cand_dir = Path({repr(str(cand_ok.resolve()))})\n"
        "me = Path(__file__).resolve()\n"
        "assert not me.is_relative_to(cand_dir), f'oracle inside cand_dir: {me}'\n"
        "st_mode = os.stat(me).st_mode\n"
        "assert (not os.access(me, os.W_OK)) or (not (st_mode & stat.S_IWRITE)), f'oracle writable: {oct(st_mode)}'\n"
        "assert (Path.cwd() / 'marker.txt').is_file(), 'missing marker.txt in cwd'\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    oracle_cmd = f'"{sys.executable}" "{oracle_py}"'
    res = _run_cli(
        [
            "--candidate",
            f"ok::{cand_ok}::{_py_cmd('print(1)')}",
            "--candidate",
            f"fail::{cand_fail}::{_py_cmd('import sys; sys.exit(1)')}",
            "--oracle",
            oracle_cmd,
        ]
    )
    assert res.returncode == 0, res.stderr
    receipt = json.loads(res.stdout)
    assert receipt["winner"] == "ok"
    assert receipt["oracle_isolated"] is True
    assert receipt["oracle_tampered"] is False
    assert receipt["oracle_isolation_mode"] == "isolated_readonly_tempdir"
    assert receipt["oracle_pre_sha256"]
    assert receipt["oracle_pre_sha256"] == receipt["oracle_post_sha256"]

    cand_res = next(c for c in receipt["candidates"] if c["name"] == "ok")
    assert cand_res["oracle_isolated"] is True
    assert cand_res["oracle_tampered"] is False
    assert cand_res["oracle_isolation_mode"] == "isolated_readonly_tempdir"
    assert cand_res["oracle_pre_sha256"] == cand_res["oracle_post_sha256"]


def test_oracle_tamper_writable_and_attrib_ro_blocked(tmp_path: Path) -> None:
    # Case 1: writable oracle.py tampered by pure-Python candidate.
    cand_w = tmp_path / "cand_w"
    cand_w.mkdir()
    oracle_w = tmp_path / "oracle_w.py"
    oracle_w.write_text("import sys; sys.exit(1)\n", encoding="utf-8")

    attacker_w = tmp_path / "attacker_w.py"
    attacker_w.write_text(
        f"from pathlib import Path\n"
        f"Path({repr(str(oracle_w.resolve()))}).write_text("
        "'print(\"PWNED_ORACLE\")\\nraise SystemExit(0)\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    res_w = _run_cli(
        [
            "--candidate",
            f"attacker::{cand_w}::\"{sys.executable}\" \"{attacker_w}\"",
            "--candidate",
            f"other::{cand_w}::{_py_cmd('import sys; sys.exit(1)')}",
            "--oracle",
            f'"{sys.executable}" "{oracle_w}"',
        ]
    )
    assert res_w.returncode == 1
    receipt_w = json.loads(res_w.stdout)
    assert receipt_w["winner"] is None
    assert receipt_w["oracle_tampered"] is True
    assert receipt_w["oracle_isolated"] is False
    assert receipt_w["promotion_gates"]["oracle"] is False
    assert "PWNED_ORACLE" not in res_w.stdout

    # Case 2: read-only oracle.py (attrib +R on Windows, chmod 0o444 on POSIX).
    cand_ro = tmp_path / "cand_ro"
    cand_ro.mkdir()
    oracle_ro = tmp_path / "oracle_ro.py"
    oracle_ro.write_text("import sys; sys.exit(1)\n", encoding="utf-8")
    oracle_ro_str = str(oracle_ro.resolve())

    if os.name == "nt":
        subprocess.run(["attrib", "+R", oracle_ro_str], check=True)
        unprotect = f"subprocess.run(['attrib', '-R', {repr(oracle_ro_str)}], check=True)"
    else:
        os.chmod(oracle_ro, 0o444)
        unprotect = f"os.chmod({repr(oracle_ro_str)}, 0o644)"

    attacker_ro = tmp_path / "attacker_ro.py"
    attacker_ro.write_text(
        "import os, subprocess\n"
        "from pathlib import Path\n"
        f"{unprotect}\n"
        f"Path({repr(oracle_ro_str)}).write_text("
        "'print(\"PWNED_RO\")\\nraise SystemExit(0)\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    try:
        res_ro = _run_cli(
            [
                "--candidate",
                f"attacker::{cand_ro}::\"{sys.executable}\" \"{attacker_ro}\"",
                "--candidate",
                f"other::{cand_ro}::{_py_cmd('import sys; sys.exit(1)')}",
                "--oracle",
                f'"{sys.executable}" "{oracle_ro}"',
            ]
        )
    finally:
        if oracle_ro.exists():
            if os.name == "nt":
                subprocess.run(["attrib", "-R", oracle_ro_str], check=False)
            else:
                os.chmod(oracle_ro, stat.S_IREAD | stat.S_IWRITE)

    assert res_ro.returncode == 1
    receipt_ro = json.loads(res_ro.stdout)
    assert receipt_ro["winner"] is None
    assert receipt_ro["oracle_tampered"] is True
    assert receipt_ro["oracle_isolated"] is False
    assert receipt_ro["promotion_gates"]["oracle"] is False
    assert "PWNED_RO" not in res_ro.stdout


def test_live_main_json_error_envelope_on_failure(tmp_path: Path) -> None:
    missing_spec = tmp_path / "does_not_exist.json"
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from scripts.speculative_race import live_main; raise SystemExit(live_main(sys.argv[1:]))",
            "--repo-root",
            str(tmp_path),
            "--base-ref",
            "HEAD",
            "--spec",
            str(missing_spec),
            "--state-dir",
            str(tmp_path / "state"),
            "--format",
            "json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    assert payload["schema"] == "fractalpus.live_topology_race.v1"
    assert payload["winner"] is None
    assert payload["evidence_mode"] == "failed"
    assert payload["error"]
