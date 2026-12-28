"""Regression & benchmark tests for bounded tail-seek SmartScript hunter scanning."""

from __future__ import annotations

import json
from pathlib import Path
import time

from fractalpus.smartscripts_hunter.hunter import (
    DEFAULT_MAX_BYTES_PER_FILE,
    DEFAULT_MAX_LINES_PER_FILE,
    DEFAULT_MAX_SCAN_SECONDS,
    _read_tail_lines,
    scan_repo,
)


def test_tail_seek_skips_old_prefix_and_completes_fast_on_large_jsonl(tmp_path: Path) -> None:
    repo = tmp_path / "large_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    # Build a ~10 MB JSONL file: old prefix has unique marker command, tail has recent command
    log_path = ops / "cognitive_traces.jsonl"
    padding = "x" * 180
    old_line = json.dumps({"repo_root": str(repo), "command": "cargo check oldprefix", "pad": padding}) + "\n"
    tail_line = json.dumps({"repo_root": str(repo), "command": "pytest -q recenttail", "pad": padding}) + "\n"

    old_line_bytes = old_line.encode("utf-8")
    tail_line_bytes = tail_line.encode("utf-8")
    old_target = 8 * 1024 * 1024  # ~8 MB old prefix
    tail_target = 3 * 1024 * 1024  # ~3 MB recent tail (> 2 MiB tail window)

    with log_path.open("wb") as fh:
        fh.write(old_line_bytes * (old_target // len(old_line_bytes)))
        fh.write(tail_line_bytes * (tail_target // len(tail_line_bytes)))

    assert log_path.stat().st_size >= 9 * 1024 * 1024

    t0 = time.monotonic()
    report = scan_repo(
        repo,
        max_git_commits=0,
        write_report=False,
        max_bytes_per_file=DEFAULT_MAX_BYTES_PER_FILE,
        max_lines_per_file=DEFAULT_MAX_LINES_PER_FILE,
        max_scan_seconds=DEFAULT_MAX_SCAN_SECONDS,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 2.0, f"Expected fast tail-seek scan (<2.0s), took {elapsed:.2f}s"
    assert report.files_scanned == 1
    assert report.files_truncated == 1
    assert report.budget_exceeded is False
    assert report.files_skipped_budget == 0

    keys = [c.pattern_key for c in report.clusters]
    assert "pytest-q-recenttail" in keys
    assert "cargo-check-oldprefix" not in keys

    # Determinism: repeated scan returns identical cluster list
    report_2 = scan_repo(
        repo,
        max_git_commits=0,
        write_report=False,
    )
    assert [c.to_dict() for c in report.clusters] == [c.to_dict() for c in report_2.clusters]


def test_read_tail_lines_discards_partial_first_line_and_caps_lines(tmp_path: Path) -> None:
    fp = tmp_path / "trace.jsonl"
    content = "".join(f'{{"idx": {i}, "command": "pytest test_{i}.py"}}\n' for i in range(100))
    fp.write_text(content, encoding="utf-8")

    # Byte-bounded seek lands mid-line: partial leading line must be discarded
    lines, truncated = _read_tail_lines(fp, max_bytes=250, max_lines=100)
    assert truncated is True
    assert lines
    for line in lines:
        obj = json.loads(line)
        assert isinstance(obj["idx"], int)

    # Line-bounded cap below max_bytes returns the most recent N lines
    max_lines = 5
    capped_lines, capped_trunc = _read_tail_lines(fp, max_bytes=1024 * 1024, max_lines=max_lines)
    assert capped_trunc is True
    assert len(capped_lines) <= max_lines
    assert [json.loads(line)["idx"] for line in capped_lines] == [95, 96, 97, 98, 99]


def test_deterministic_cluster_tie_breaking_and_budget_truncation(tmp_path: Path) -> None:
    repo = tmp_path / "tie_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    # Equal-frequency patterns in unsorted order should come out sorted by pattern_key
    (ops / "a.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"command": "ruff check zebra"}),
                json.dumps({"command": "cargo check alpha"}),
                json.dumps({"command": "pytest run middle"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = scan_repo(repo, max_git_commits=0, write_report=False)
    keys = [c.pattern_key for c in report.clusters]
    assert keys == sorted(keys)
    assert report.budget_exceeded is False
    assert report.files_skipped_budget == 0

    # Zero-second budget triggers graceful truncation metadata
    truncated_report = scan_repo(repo, max_git_commits=0, write_report=False, max_scan_seconds=0.0)
    assert truncated_report.budget_exceeded is True
    assert truncated_report.files_scanned == 0
    assert truncated_report.files_skipped_budget == 1
    assert truncated_report.to_dict()["budget_exceeded"] is True
