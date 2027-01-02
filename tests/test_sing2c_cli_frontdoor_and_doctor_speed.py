"""Behavioral tests for SING-2C (#9720): CLI frontdoor speed, start --repo/--dry-run, concurrent doctor."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli, cli_fastpath
from fractalpus.commands import doctor_cmd, start_cmd


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n", encoding="utf-8")
    return repo


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_cli_version_and_help_fastpath_inproc_and_exit_zero() -> None:
    for argv, expected in (
        (["--version"], "fractalpus "),
        (["-V"], "fractalpus "),
        (["--help"], "usage: fractalpus"),
        (["-h"], "usage: fractalpus"),
    ):
        buf = io.StringIO()
        t0 = time.perf_counter()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(argv)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert rc == 0
        assert expected in buf.getvalue()
        assert elapsed_ms < 150.0, f"{argv} took {elapsed_ms:.2f}ms (expected <150ms)"


def test_cli_inline_version_skips_cli_fastpath_when_unloaded() -> None:
    code = (
        "import sys; "
        "from fractalpus import cli; "
        "rc = cli.main(['--version']); "
        "assert rc == 0; "
        "assert 'fractalpus.cli_fastpath' not in sys.modules, "
        "'inline --version should not import cli_fastpath'"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stdout.strip().startswith("fractalpus ")


def test_cli_version_honors_cli_fastpath_monkeypatch_when_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[list[str]] = []

    def _fake_fast(argv: list[str]) -> int:
        called.append(list(argv))
        return 7

    monkeypatch.setattr(cli_fastpath, "try_fast_version_or_help", _fake_fast)
    assert cli.main(["--version"]) == 7
    assert called == [["--version"]]


def test_start_repo_and_repo_root_dry_run_behave_identically_zero_writes(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    before = _snapshot_tree(repo)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    start_cmd.register_parser(sub)

    payloads: list[dict[str, Any]] = []
    for flag in ("--repo", "--repo-root"):
        args = parser.parse_args(
            ["start", flag, str(repo), "--dry-run", "--non-interactive", "--skip-demo", "--json"]
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = start_cmd.cmd_start(args)
        assert rc == 0
        data = json.loads(buf.getvalue())
        assert data["ok"] is True
        assert data["dry_run"] is True
        assert data["offline"] is True
        assert data["cost_usd"] == 0
        assert data["network_calls"] == 0
        assert data["config"]["status"] == "dry_run"
        assert data["config"]["created"] is False
        data.pop("elapsed_ms", None)
        payloads.append(data)

    assert payloads[0] == payloads[1]
    assert _snapshot_tree(repo) == before


def test_doctor_probes_run_concurrently_with_deterministic_order() -> None:
    barrier = threading.Barrier(3, timeout=2.0)

    def _make_probe(name: str, delay_s: float) -> Any:
        def _probe() -> str:
            barrier.wait()
            time.sleep(delay_s)
            return name

        return _probe

    probes = [
        ("slow_first", _make_probe("slow_first", 0.12)),
        ("fast_second", _make_probe("fast_second", 0.01)),
        ("mid_third", _make_probe("mid_third", 0.05)),
    ]

    t0 = time.perf_counter()
    results, errors, timings = doctor_cmd._run_doctor_probes_concurrent(
        probes,
        sequential=False,
        timeout_s=5.0,
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0

    assert errors == {}
    assert list(results) == ["slow_first", "fast_second", "mid_third"]
    assert list(timings) == ["slow_first", "fast_second", "mid_third"]
    assert results == {
        "slow_first": "slow_first",
        "fast_second": "fast_second",
        "mid_third": "mid_third",
    }
    seq_sum_ms = sum(timings.values())
    assert wall_ms < seq_sum_ms, f"expected overlap: wall={wall_ms:.1f}ms sum={seq_sum_ms:.1f}ms"


def test_doctor_probes_sequential_and_timeout_handling() -> None:
    order: list[str] = []

    def _p1() -> int:
        order.append("p1")
        return 1

    def _p2() -> int:
        order.append("p2")
        return 2

    res, errs, _timings = doctor_cmd._run_doctor_probes_concurrent(
        [("p1", _p1), ("p2", _p2)],
        sequential=True,
    )
    assert errs == {}
    assert order == ["p1", "p2"]
    assert res == {"p1": 1, "p2": 2}

    def _hung() -> str:
        time.sleep(1.5)
        return "late"

    res_to, errs_to, _timings_to = doctor_cmd._run_doctor_probes_concurrent(
        [("fast", lambda: "ok"), ("hung", _hung)],
        sequential=False,
        timeout_s=0.1,
    )
    assert res_to == {"fast": "ok"}
    assert "hung" not in res_to
    assert errs_to == {}


def test_doctor_cmd_has_no_invented_concurrency_caps() -> None:
    source = Path(doctor_cmd.__file__).read_text(encoding="utf-8")
    banned = re.compile(r"\b(HARD_CAP_\w+|MAX_WORKERS|MAX_TABS|clamp_\w+_concurrency)\b")
    assert banned.search(source) is None
