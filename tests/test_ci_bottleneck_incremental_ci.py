"""Behavioral tests for CI bottleneck sensor and incremental CI determinism."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from fractalpus import ci_bottleneck_sensor as sensor
from fractalpus import incremental_ci


class TestCiBottleneckSensor:
    def test_static_step_over_budget(self) -> None:
        payload = {
            "jobs": [
                {
                    "name": "quality",
                    "duration_s": 80,
                    "steps": [
                        {"name": "Run ruff lint", "duration_s": 45},
                        {"name": "Checkout", "duration_s": 5},
                    ],
                }
            ]
        }
        result = sensor.analyze_workflow_run_jobs(payload, static_step_budget_s=30.0)
        assert result["ok"] is False
        assert any(f["kind"] == "static_step_over_budget" for f in result["findings"])

    def test_dominant_step(self) -> None:
        payload = {
            "jobs": [
                {
                    "name": "pytest (Linux)",
                    "duration_s": 250,
                    "steps": [
                        {"name": "Run test suite", "duration_s": 200},
                        {"name": "Setup python", "duration_s": 50},
                    ],
                }
            ]
        }
        result = sensor.analyze_workflow_run_jobs(payload)
        assert result["ok"] is False
        assert any(f["kind"] == "dominant_step" for f in result["findings"])

    def test_cross_os_matrix_skew(self) -> None:
        payload = {
            "jobs": [
                {
                    "name": "test (Linux)",
                    "duration_s": 20,
                    "steps": [{"name": "Run tests (Linux)", "duration_s": 10}],
                },
                {
                    "name": "test (Windows)",
                    "duration_s": 70,
                    "steps": [{"name": "Run tests (Windows)", "duration_s": 60}],
                },
            ]
        }
        result = sensor.analyze_workflow_run_jobs(payload)
        assert result["ok"] is False
        assert any(f["kind"] == "cross_os_matrix_skew" for f in result["findings"])

    def test_malformed_payload_fails_closed(self) -> None:
        for bad in (None, "bad", 42, {"not_jobs": []}, {"jobs": "not-a-list"}, {"jobs": ["bad"]}):
            result = sensor.analyze_workflow_run_jobs(bad)  # type: ignore[arg-type]
            assert result["ok"] is False
            assert result["classification"] == "malformed_payload"

    def test_missing_or_invalid_timing_fails_closed(self) -> None:
        payload = {
            "jobs": [
                {
                    "name": "ci",
                    "steps": [
                        {"name": "Broken step", "started_at": "not-a-date", "completed_at": "bad"},
                        {"name": "Negative step", "duration_s": -5},
                    ],
                }
            ]
        }
        result = sensor.analyze_workflow_run_jobs(payload)
        assert result["ok"] is False
        assert result["classification"] == "invalid_timing"

    def test_scan_pr_exception_fails_closed(self) -> None:
        def boom(_repo: str, _pr: int) -> list[dict]:
            raise RuntimeError("network down")

        result = sensor.scan_pr_ci_bottlenecks(
            "josh-p-dev/Fractalpus",
            123,
            auto_file_issue=False,
            jobs_fetcher=boom,
        )
        assert result["ok"] is False
        assert result["classification"] == "scan_error"
        assert "fail_closed:RuntimeError" in result["error"]

    def test_record_metafriction_events_dedup_and_redacts_paths(self, tmp_path: Path) -> None:
        sample_user_path = "/Users" + "/alice"
        finding = {
            "kind": "static_step_over_budget",
            "fingerprint": "abc123def4567890",
            "summary": f"Failed at {sample_user_path}/secret/repo/file.py",
        }
        first = sensor.record_metafriction_events([finding], tmp_path, pr_number=1, repo="owner/repo")
        second = sensor.record_metafriction_events([finding], tmp_path, pr_number=1, repo="owner/repo")
        assert first["written"] == 1
        assert second["written"] == 0
        assert second["skipped_duplicates"] == 1
        content = (tmp_path / "metafriction_events.jsonl").read_text(encoding="utf-8")
        assert sample_user_path not in content
        assert "<REDACTED_PATH>" in content


class TestIncrementalCi:
    def _make_repo(self, tmp_path: Path) -> Path:
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (tmp_path / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
        (tmp_path / "pkg" / "b.py").write_text("from pkg import a\n", encoding="utf-8")
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_a.py").write_text("from pkg import a\n", encoding="utf-8")
        (tmp_path / "tests" / "test_b.py").write_text("from pkg import b\n", encoding="utf-8")
        return tmp_path

    def test_deterministic_ordering_on_shuffled_changed_files(self, tmp_path: Path) -> None:
        repo = self._make_repo(tmp_path)
        res1 = incremental_ci.select_affected_tests(
            repo,
            ["pkg/b.py", "pkg/a.py"],
            extra_scan_dirs=("pkg",),
            use_cache=False,
        )
        res2 = incremental_ci.select_affected_tests(
            repo,
            ["pkg/a.py", "pkg/b.py"],
            extra_scan_dirs=("pkg",),
            use_cache=False,
        )
        assert res1["selected_tests"] == res2["selected_tests"]
        reason_keys = list(res1["selection_reasons"])
        assert reason_keys == sorted(reason_keys)
        assert res1["selection_reasons"] == res2["selection_reasons"]
        for reasons in res1["selection_reasons"].values():
            assert reasons == sorted(set(reasons))

    def test_ast_parse_error_fails_closed_to_full_suite(self, tmp_path: Path) -> None:
        repo = self._make_repo(tmp_path)
        (repo / "pkg" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
        res = incremental_ci.select_affected_tests(
            repo,
            ["pkg/a.py"],
            extra_scan_dirs=("pkg",),
            use_cache=False,
        )
        assert res["fallback_full_suite"] is True
        assert str(res["fail_closed_reason"]).startswith("ast_parse_error:")

    def test_wildcard_import_fails_closed(self, tmp_path: Path) -> None:
        repo = self._make_repo(tmp_path)
        (repo / "pkg" / "wild.py").write_text("from pkg.a import *\n", encoding="utf-8")
        res = incremental_ci.select_affected_tests(
            repo,
            ["pkg/wild.py"],
            extra_scan_dirs=("pkg",),
            use_cache=False,
        )
        assert res["fallback_full_suite"] is True
        assert "wildcard_import" in str(res["fail_closed_reason"])

    def test_corrupt_cache_recovers_safely(self, tmp_path: Path) -> None:
        repo = self._make_repo(tmp_path)
        cache_dir = repo / ".ops" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "ci_graph.json").write_text("{corrupt json", encoding="utf-8")
        res = incremental_ci.select_affected_tests(
            repo,
            ["pkg/a.py"],
            extra_scan_dirs=("pkg",),
            use_cache=True,
        )
        assert res["cache_hit"] is False
        assert "tests/test_a.py" in res["selected_tests"]
        # Rebuilt cache must be valid sorted JSON
        rebuilt = json.loads((cache_dir / "ci_graph.json").read_text(encoding="utf-8"))
        assert isinstance(rebuilt["graph"], dict)

    def test_discover_changed_files_checked_error_fails_closed(self, tmp_path: Path) -> None:
        fake_proc = MagicMock(returncode=128, stdout="", stderr="fatal: bad revision")
        with patch("fractalpus.incremental_ci.subprocess.run", return_value=fake_proc) as mock_run:
            changed, err = incremental_ci.discover_changed_files_checked(tmp_path, base_ref="origin/nope")
        assert err is not None
        assert "git_diff_error" in err
        assert changed == []
        assert mock_run.called
