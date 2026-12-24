"""Unit tests for scripts/prior_art_consult.py (zero real network calls)."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import graveyard_graph as pac  # noqa: E402


def test_graveyard_matching_and_corrupt_line(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / "graveyard.jsonl"
    gy.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "scar-1",
                        "signature": "retry-backoff",
                        "hypothesis": "Exponential backoff prevents 429 storms",
                        "do_instead": "Add jitter",
                        "trust_tier": "receipt_verified",
                    }
                ),
                "{not valid json",
                "",
                json.dumps(
                    {
                        "id": "scar-2",
                        "signature": "unrelated-topic",
                        "hypothesis": "Something else entirely",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = pac.consult_prior_art(
        ["Backoff,429"],
        repo_root=tmp_path,
        graveyard_path=gy,
    )
    assert report["keywords"] == ["429", "backoff"]
    gy_matches = report["matches"]["graveyard"]
    assert len(gy_matches) == 1
    assert gy_matches[0]["id"] == "scar-1"
    assert gy_matches[0]["matched_keywords"] == ["429", "backoff"]
    assert report["matches"]["issues"] == []
    assert report["matches"]["prs"] == []
    assert len(report["warnings"]) == 1
    assert "corrupt JSONL line 2" in report["warnings"][0]


def test_graveyard_missing_file_graceful(tmp_path: pathlib.Path) -> None:
    missing = tmp_path / "does-not-exist.jsonl"
    report = pac.consult_prior_art(
        ["cache"],
        repo_root=tmp_path,
        graveyard_path=missing,
    )
    assert report["matches"]["graveyard"] == []
    assert report["warnings"] == []


def test_injected_gh_runner_filters_issues_and_prs(tmp_path: pathlib.Path) -> None:
    calls: list[list[str]] = []

    def fake_gh(args: list[str], *, timeout: int = 30, cwd: pathlib.Path | None = None):
        calls.append(args)
        if args[0] == "issue":
            payload = [
                {
                    "number": 101,
                    "title": "Fix graveyard consult ranking",
                    "state": "OPEN",
                    "labels": [{"name": "enhancement"}],
                    "url": "https://example.invalid/issues/101",
                },
                {
                    "number": 102,
                    "title": "Unrelated UI tweak",
                    "state": "CLOSED",
                    "labels": [{"name": "ui"}],
                    "url": "https://example.invalid/issues/102",
                },
            ]
            return 0, json.dumps(payload), ""
        payload = [
            {
                "number": 201,
                "title": "Add prior art consult helper",
                "state": "MERGED",
                "url": "https://example.invalid/pull/201",
            },
            {
                "number": 202,
                "title": "Bump typo in README",
                "state": "MERGED",
                "url": "https://example.invalid/pull/202",
            },
        ]
        return 0, json.dumps(payload), ""

    report = pac.consult_prior_art(
        ["consult"],
        repo_root=tmp_path,
        gh_runner=fake_gh,
        limit=25,
    )
    assert len(calls) == 2
    assert calls[0][:3] == ["issue", "list", "--state"]
    assert calls[1][:3] == ["pr", "list", "--state"]
    assert [m["number"] for m in report["matches"]["issues"]] == [101]
    assert report["matches"]["issues"][0]["labels"] == ["enhancement"]
    assert [m["number"] for m in report["matches"]["prs"]] == [201]
    assert report["warnings"] == []


def test_gh_runner_failure_and_timeout_record_warnings(tmp_path: pathlib.Path) -> None:
    def failing_gh(args: list[str], *, timeout: int = 30, cwd: pathlib.Path | None = None):
        if args[0] == "issue":
            return 1, "", "HTTP 403 rate limited"
        raise subprocess.TimeoutExpired(cmd=["gh", *args], timeout=timeout)

    report = pac.consult_prior_art(
        ["timeout"],
        repo_root=tmp_path,
        gh_runner=failing_gh,
    )
    assert report["matches"]["issues"] == []
    assert report["matches"]["prs"] == []
    assert len(report["warnings"]) == 2
    assert "returned 1" in report["warnings"][0]
    assert "timed out" in report["warnings"][1]


def test_cli_main_emits_valid_json(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gy = tmp_path / "graveyard.jsonl"
    gy.write_text(
        json.dumps({"id": "scar-cli", "signature": "prior-art-search"}) + "\n",
        encoding="utf-8",
    )
    exit_code = pac.consult_main(
        [
            "--keywords",
            "prior-art",
            "--keywords",
            "SEARCH",
            "--repo-root",
            str(tmp_path),
            "--graveyard-path",
            str(gy),
            "--json",
        ]
    )
    assert exit_code == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["keywords"] == ["prior-art", "search"]
    assert len(data["matches"]["graveyard"]) == 1
    assert data["matches"]["graveyard"][0]["id"] == "scar-cli"
    assert data["warnings"] == []
