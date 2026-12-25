"""Focused unit and CLI tests for rolling_ledger summary output."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "benchmarks" / "rolling_ledger.py"

sys.path.insert(0, str(REPO_ROOT))
from benchmarks import rolling_ledger  # noqa: E402


def _seed_ledger(tmp_path: Path) -> Path:
    ledger_path = tmp_path / "rolling_ledger.jsonl"
    ledger = rolling_ledger.RollingLedger(ledger_path=ledger_path, budget_tokens=500)
    ledger.append("decision", "Use compact JSON summary emitter", pinned=True)
    ledger.append("open_thread", "Check isolated mode import guard")
    ledger.append("receipt", "Verified window summary output")
    ledger.append("dead_end", "Old raw dumps path")
    return ledger_path


def test_window_summary_json_is_compact_and_valid(tmp_path: Path, capsys) -> None:
    ledger_path = _seed_ledger(tmp_path)
    rc = rolling_ledger.main(
        ["--ledger", str(ledger_path), "window", "--summary", "--json"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert ": " not in line
    assert ", " not in line

    payload = json.loads(line)
    expected_keys = {
        "active_count",
        "active_tokens",
        "budget_tokens",
        "pinned_count",
        "by_type",
        "graveyard_count",
    }
    assert expected_keys.issubset(payload.keys())
    assert payload["active_count"] == 3
    assert payload["pinned_count"] == 1
    assert payload["graveyard_count"] == 1
    assert payload["by_type"]["decision"] == 1
    assert payload["by_type"]["open_thread"] == 1
    assert payload["by_type"]["receipt"] == 1


def test_window_summary_text_preserves_format(tmp_path: Path, capsys) -> None:
    ledger_path = _seed_ledger(tmp_path)
    rc = rolling_ledger.main(["--ledger", str(ledger_path), "window", "--summary"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("active=3 tokens=")
    assert "pinned=1" in out
    assert "graveyard=1" in out
    assert "decision=1" in out
    assert "open_thread=1" in out
    assert "receipt=1" in out


def test_render_summary_text_preserves_format(tmp_path: Path, capsys) -> None:
    ledger_path = _seed_ledger(tmp_path)
    rc = rolling_ledger.main(["--ledger", str(ledger_path), "render", "--summary"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("active=3 tokens=")
    assert "pinned=1" in out
    assert "graveyard=1" in out
    assert "decision=1" in out
    assert "open_thread=1" in out
    assert "receipt=1" in out


def test_isolated_mode_help_and_window_summary_json(tmp_path: Path) -> None:
    ledger_path = _seed_ledger(tmp_path)

    help_proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr

    summary_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT_PATH),
            "--ledger",
            str(ledger_path),
            "window",
            "--summary",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert summary_proc.returncode == 0, summary_proc.stderr
    lines = summary_proc.stdout.splitlines()
    assert len(lines) == 1
    assert ": " not in lines[0]
    assert ", " not in lines[0]
    payload = json.loads(lines[0])
    assert payload["active_count"] == 3
    assert payload["graveyard_count"] == 1


def test_summary_consistent_after_concurrent_append_and_compact(
    tmp_path: Path, capsys
) -> None:
    ledger_path = tmp_path / "rolling_ledger.jsonl"
    ledger = rolling_ledger.RollingLedger(ledger_path=ledger_path, budget_tokens=10_000)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            for i in range(6):
                entry_type = "dead_end" if i % 2 == 0 else "receipt"
                ledger.append(entry_type, f"t{idx}-item{i}", auto_compact=True)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
    assert list(tmp_path.glob("*.tmp")) == []

    rc = rolling_ledger.main(
        ["--ledger", str(ledger_path), "window", "--summary", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["active_count"] == 12
    assert payload["graveyard_count"] == 12
    assert payload["by_type"]["receipt"] == 12
