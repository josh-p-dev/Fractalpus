"""Tests for fractalpus.status_reader (status_view.v1)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import status_reader as sr

UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _make_repo(tmp_path: Path, *, with_mission: bool = True) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    if with_mission:
        (ops / "MISSION.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "title": "Test Mission",
                    "state": "active",
                    "objective": "Verify status reader",
                }
            ),
            encoding="utf-8",
        )
    return tmp_path


def test_happy_path_dad_invariants(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    (shifts / "shift_01.json").write_text(
        json.dumps(
            {
                "shift_id": "lane-a",
                "status": "done",
                "model": "gemini-helium-low",
                "cost_usd": 0.0,
                "ts_utc": "2026-12-24T20:00:00Z",
                "summary": "Finished lane with 12345678-1234-1234-1234-123456789abc and pcp_card {ok}",
            }
        ),
        encoding="utf-8",
    )
    view = sr.read_status(repo)
    assert view["schema_version"] == "status_view.v1"
    assert view["command"] == "fractalpus status"
    assert view["exit_code"] == 0
    assert view["cost"]["total_usd"] == 0.0

    out = sr.format_dad(view)
    lines = out.splitlines()
    assert len(lines) <= 15
    assert not UUID_RE.search(out)
    assert "{" not in out and "}" not in out
    assert "pcp_card" not in out
    assert "headRefOid" not in out
    assert "MAST" not in out
    assert "$0.00 (verified free)" in out


def test_missing_mission_exit_1_with_fix_hint(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_mission=False)
    view = sr.read_status(repo)
    assert view["exit_code"] == 1
    m_src = next(s for s in view["source_status"] if s["name"] == "MISSION.json")
    assert m_src["state"] == "missing"
    dad = sr.format_dad(view)
    assert "[STUCK]" in dad
    assert "Fix:" in dad


def test_missing_optional_sources_exit_0(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, with_mission=True)
    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    cur = next(s for s in view["source_status"] if s["name"] == "CURRENT.md")
    assert cur["state"] == "missing"
    assert view["cost"]["total_usd"] is None
    assert "unmeasured" in sr.format_dad(view)
    assert "$0.00" not in sr.format_dad(view)


def test_cost_semantics_null_zero_bool_nan_inf() -> None:
    assert sr._sanitize_cost(None) is None
    assert sr._sanitize_cost(0.0) == 0.0
    assert sr._sanitize_cost(0) == 0.0
    assert sr._sanitize_cost(True) is None
    assert sr._sanitize_cost(False) is None
    assert sr._sanitize_cost(float("nan")) is None
    assert sr._sanitize_cost(float("inf")) is None
    assert sr._sanitize_cost(float("-inf")) is None
    assert sr._sanitize_cost("1.25") == 1.25
    assert sr._sanitize_cost("not-a-number") is None


def test_schema_drift_and_timestamp_normalization(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    d = repo / ".ops" / "shifts" / "s1"
    d.mkdir(parents=True)
    (d / "DONE.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "status": "done",
                "timestamp_utc": "2026-12-24T19:00:00Z",
                "summary": "Legacy done card",
            }
        ),
        encoding="utf-8",
    )
    (d / "pcp_card.json").write_text(
        json.dumps(
            {
                "status": "working",
                "ts": "2026-12-24T18:00:00Z",
                "summary": "No model field",
            }
        ),
        encoding="utf-8",
    )
    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert any("legacy schema_version '1.0'" in w for w in view["schema_warnings"])
    assert any("missing model field" in w for w in view["schema_warnings"])
    # Verbose shows schema warnings; Dad-mode does not
    assert "Schema Warnings:" in sr.format_verbose(view)
    assert "schema_version" not in sr.format_dad(view)
    ts_values = {lane["timestamp"] for lane in view["lanes"]}
    assert "2026-12-24T19:00:00Z" in ts_values
    assert "2026-12-24T18:00:00Z" in ts_values


def test_corrupt_json_and_jsonl_exit_1(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    ops = repo / ".ops"
    (ops / "fractalpus.json").write_text("{bad json", encoding="utf-8")
    (ops / "routing_ledger.jsonl").write_text(
        '{"ts_utc":"2026-12-24T20:00:00Z","event":"route"}\n{broken\n',
        encoding="utf-8",
    )
    view = sr.read_status(repo)
    assert view["exit_code"] == 1
    cfg = next(s for s in view["source_status"] if s["name"] == "fractalpus.json")
    rl = next(s for s in view["source_status"] if s["name"] == "routing_ledger.jsonl")
    assert cfg["state"] == "corrupt"
    assert rl["state"] == "corrupt"
    assert rl["count"] == 1


def test_permission_error_retries_once_then_locked(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    ops = repo / ".ops"
    target = ops / "fractalpus.json"
    target.write_text('{"ok": true}', encoding="utf-8")

    real_open = Path.open
    calls = 0

    def flaky_open(self: Path, *args, **kwargs):
        nonlocal calls
        if self == target:
            calls += 1
            raise PermissionError("locked by another process")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", flaky_open):
        view = sr.read_status(repo)
    assert calls == 2
    assert view["exit_code"] == 1
    cfg = next(s for s in view["source_status"] if s["name"] == "fractalpus.json")
    assert cfg["state"] == "locked"


def test_sqlite_read_only_mode(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    db_path = repo / ".ops" / "budget_ledger.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE spend (id INTEGER PRIMARY KEY, cost_usd REAL)")
    conn.execute("INSERT INTO spend (cost_usd) VALUES (1.50), (0.25), (NULL)")
    conn.commit()
    conn.close()

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["cost"]["total_usd"] == pytest.approx(1.75)
    assert not (repo / ".ops" / "budget_ledger.db-wal").exists()
    assert not (repo / ".ops" / "budget_ledger.db-shm").exists()


def test_file_size_cap_2mib(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    big = repo / ".ops" / "board_audit_cache.json"
    big.write_bytes(b" " * (sr.MAX_FILE_BYTES + 10))
    view = sr.read_status(repo)
    assert view["exit_code"] == 1
    src = next(s for s in view["source_status"] if s["name"] == "board_audit_cache.json")
    assert src["state"] == "oversized"


def test_jsonl_tail_seek_20k_lines(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    log = repo / ".ops" / "routing_ledger.jsonl"
    with log.open("w", encoding="utf-8") as fh:
        for i in range(20_000):
            fh.write(
                f'{{"ts_utc":"2026-12-24T20:00:00Z","event":"step_{i}","summary":"line {i}"}}\n'
            )
    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    src = next(s for s in view["source_status"] if s["name"] == "routing_ledger.jsonl")
    assert src["state"] == "ok"
    assert len(view["recent_events"]) <= 20


def test_formatters_and_cli_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _make_repo(tmp_path)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    (shifts / "a.json").write_text(
        json.dumps({"shift_id": "a", "status": "working", "summary": "x" * 500}),
        encoding="utf-8",
    )
    assert sr.main(["--repo", str(repo), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == "status_view.v1"

    assert sr.main(["--repo", str(repo), "--tree"]) == 0
    assert "Mission:" in capsys.readouterr().out

    assert sr.main(["--repo", str(repo), "--swarm"]) == 0
    assert "SWARM |" in capsys.readouterr().out

    assert sr.main(["--repo", str(repo), "--verbose"]) == 0
    assert "Sources:" in capsys.readouterr().out

    assert sr.main(["--repo", str(repo), "--summary"]) == 0
    summary = capsys.readouterr().out
    assert len(summary.encode("utf-8")) <= sr.MAX_SUMMARY_BYTES

    # Non-TTY --watch degrades cleanly to single snapshot, interval < 0.5 clamped
    with patch("sys.stdout.isatty", return_value=False):
        assert sr.main(["--repo", str(repo), "--watch", "--interval", "0.1"]) == 0
    assert "[OK]" in capsys.readouterr().out


def test_symlink_loop_guard_uses_followlinks_false(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    seen_kwargs: list[bool] = []
    real_walk = os.walk

    def spy_walk(top, *args, **kwargs):
        seen_kwargs.append(kwargs.get("followlinks", False))
        return real_walk(top, *args, **kwargs)

    with patch("fractalpus.status_reader.os.walk", side_effect=spy_walk):
        sr.read_status(repo)
    assert seen_kwargs == [False]


def test_benchmark_100_shift_cards_under_300ms(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    for i in range(100):
        (shifts / f"shift_{i:03d}.json").write_text(
            json.dumps(
                {
                    "shift_id": f"lane-{i:03d}",
                    "status": "done" if i % 2 == 0 else "working",
                    "model": "gemini-helium-low",
                    "cost_usd": 0.01 * (i % 5),
                    "ts_utc": "2026-12-24T20:00:00Z",
                    "summary": f"Bench shift {i}",
                }
            ),
            encoding="utf-8",
        )
    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert view["progress"]["total"] == 100
    assert view["read_ms"] < 300.0, f"Cold read too slow: {view['read_ms']}ms"


def test_cli_dunder_getattr_does_not_eagerly_load_fractalpus_cli(tmp_path: Path) -> None:
    import fractalpus.cli as cli_mod

    with patch.object(
        cli_mod,
        "_get_cli_mod",
        side_effect=AssertionError("dunder getattr must not eagerly load fractalpus_cli"),
    ):
        with pytest.raises(AttributeError):
            getattr(cli_mod, "__path__")

    repo = _make_repo(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    probe = "\n".join(
        [
            "import sys",
            "import fractalpus.cli as c",
            "from fractalpus.cli import main",
            "assert c._cli_mod_cache is None, 'from-import eagerly loaded fractalpus_cli'",
            "try:",
            "    getattr(c, '__path__')",
            "except AttributeError:",
            "    pass",
            "else:",
            "    raise AssertionError('expected AttributeError for __path__')",
            "assert c._cli_mod_cache is None, 'dunder getattr eagerly loaded fractalpus_cli'",
            "rc = main(['status', '--repo', sys.argv[1]])",
            "assert rc == 0, f'unexpected rc={rc}'",
            "assert c._cli_mod_cache is None, 'status fast path eagerly loaded fractalpus_cli'",
        ]
    )
    res_probe = subprocess.run(
        [sys.executable, "-B", "-c", probe, str(repo)],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_probe.returncode == 0, f"stdout={res_probe.stdout}\nstderr={res_probe.stderr}"

    res_mod = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "status", "--repo", str(repo)],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_mod.returncode == 0, f"stdout={res_mod.stdout}\nstderr={res_mod.stderr}"


def test_read_status_skips_threadpool_below_threshold(tmp_path: Path) -> None:
    import concurrent.futures

    repo = _make_repo(tmp_path)
    shifts = repo / ".ops" / "shifts"
    shifts.mkdir(parents=True)
    count = 10
    assert count + len(sr.JSONL_STREAMS) < sr.THREADPOOL_MIN_FILES
    for i in range(count):
        (shifts / f"shift_{i:02d}.json").write_text(
            json.dumps(
                {
                    "shift_id": f"lane-{i:02d}",
                    "status": "done",
                    "model": "gemini-helium-low",
                    "cost_usd": 0.0,
                    "ts_utc": "2026-12-24T20:00:00Z",
                    "summary": f"Small repo shift {i}",
                }
            ),
            encoding="utf-8",
        )

    with patch.object(
        concurrent.futures,
        "ThreadPoolExecutor",
        side_effect=AssertionError("should not spawn threadpool below threshold"),
    ):
        view = sr.read_status(repo)

    assert view["exit_code"] == 0
    assert view["progress"]["total"] == count
