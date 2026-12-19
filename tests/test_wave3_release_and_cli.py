"""Wave 3 E2E tests for release/packaging (#39) and `fractalpus metrics` CLI (#40)."""
from __future__ import annotations

# === Issue #40: fractalpus metrics CLI E2E ===

import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_METRICS_REPO_ROOT = Path(__file__).resolve().parent.parent
_METRICS_CLI_SCRIPT = _METRICS_REPO_ROOT / "scripts" / "fractalpus_cli.py"
_GENERATED_UTC_RE = re.compile(r"(\*\*Generated \(UTC\):\*\* `)[^`]+(`)")


def _metrics_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_metrics_cli(
    args: list[str],
    *,
    cwd: Path | None = None,
    use_module: bool = False,
) -> subprocess.CompletedProcess[str]:
    if use_module:
        cmd = [sys.executable, "-B", "-m", "scripts.fractalpus_cli", "metrics", *args]
    else:
        cmd = [sys.executable, "-B", str(_METRICS_CLI_SCRIPT), "metrics", *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd or _METRICS_REPO_ROOT),
        env=_metrics_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _make_synthetic_ops_dir(base: Path) -> Path:
    ops = base / "ops_synthetic"
    ops.mkdir(parents=True, exist_ok=True)
    _write_json_file(
        ops / "MANIFEST_WAVE1.json",
        {
            "project_id": "proj-metrics-e2e",
            "conversations": [
                {
                    "slot": "l2_build_a",
                    "conversation_id": "cid-w1-a",
                    "effective_model_arg": "gemini-helium-high",
                    "launch_utc": "2026-12-19T01:00:00Z",
                    "output_dir": str(ops / "wave1" / "l2_build_a"),
                    "pcp_level": "L2",
                    "pcp_role": "builder",
                },
                {
                    "slot": "l2_build_b",
                    "conversation_id": "cid-w1-b",
                    "effective_model_arg": "gemini-helium-medium",
                    "launch_utc": "2026-12-19T01:01:00Z",
                    "output_dir": str(ops / "wave1" / "l2_build_b"),
                    "pcp_level": "L2",
                    "pcp_role": "verifier",
                },
            ],
        },
    )
    _write_json_file(
        ops / "wave1" / "l2_build_a" / "DONE.json",
        {
            "slot": "l2_build_a",
            "status": "completed",
            "conversation_id": "cid-w1-a",
            "completed_utc": "2026-12-19T01:05:00Z",
            "issues": [40],
        },
    )
    _write_json_file(
        ops / "wave1" / "l2_build_b" / "DONE.json",
        {
            "slot": "l2_build_b",
            "status": "completed",
            "conversation_id": "cid-w1-b",
            "completed_utc": "2026-12-19T01:06:00Z",
        },
    )
    return ops


def _normalize_generated_ts(markdown: str) -> str:
    return _GENERATED_UTC_RE.sub(r"\1<TS>\2", markdown)


class TestFractalpusMetricsCLI:
    """Issue #40: E2E coverage for `fractalpus metrics`."""

    def test_metrics_json_synthetic_fixture(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json"])
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["conversations_total"] == 2
        assert data["overall"]["completed_done_count"] == 2
        assert "wave1" in data["waves"]
        assert data["waves"]["wave1"]["conversations_total"] == 2
        assert data["waves"]["wave1"]["completed_done_count"] == 2
        assert data["waves"]["wave1"]["wall_clock_seconds"] == 360.0

    def test_metrics_module_invocation_json(self, tmp_path: Path) -> None:
        """Exercises `from scripts import rsi_metrics` package-import path."""
        ops = _make_synthetic_ops_dir(tmp_path)
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json"], use_module=True)
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["completed_done_count"] == 2

    def test_metrics_markdown_and_default_match(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)
        proc_md = _run_metrics_cli(["--ops-dir", str(ops), "--markdown"])
        proc_default = _run_metrics_cli(["--ops-dir", str(ops)])

        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_default.returncode == 0, proc_default.stderr
        assert proc_md.stdout.startswith("# Fractalpus RSI Telemetry Report")
        assert "| `wave1` | 2 | 2 |" in proc_md.stdout
        assert _normalize_generated_ts(proc_default.stdout) == _normalize_generated_ts(proc_md.stdout)

    def test_metrics_empty_ops_dir(self, tmp_path: Path) -> None:
        empty_ops = tmp_path / "ops_empty"
        empty_ops.mkdir()

        proc_json = _run_metrics_cli(["--ops-dir", str(empty_ops), "--json"])
        assert proc_json.returncode == 0, proc_json.stderr
        data = json.loads(proc_json.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["conversations_total"] == 0
        assert data["overall"]["completed_done_count"] == 0
        assert data["waves"] == {}

        proc_md = _run_metrics_cli(["--ops-dir", str(empty_ops), "--markdown"])
        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_md.stdout.startswith("# Fractalpus RSI Telemetry Report")
        assert "no wave directories detected" in proc_md.stdout

    def test_metrics_nonexistent_ops_dir(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist"
        proc = _run_metrics_cli(["--ops-dir", str(missing), "--json"])
        assert proc.returncode == 2
        assert proc.stderr.strip() != ""
        assert "does not exist" in proc.stderr

    def test_metrics_unconfigured_cwd(self, tmp_path: Path) -> None:
        isolated = tmp_path / "unconfigured_repo"
        isolated.mkdir()
        proc = _run_metrics_cli([], cwd=isolated)
        assert proc.returncode == 2
        assert proc.stderr.strip() != ""
        assert "--ops-dir is required" in proc.stderr

    def test_metrics_mutually_exclusive_flags(self, tmp_path: Path) -> None:
        ops = tmp_path / "ops"
        ops.mkdir()
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json", "--markdown"])
        assert proc.returncode == 2
        assert "not allowed with argument" in proc.stderr

    def test_metrics_missing_module_clean_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import fractalpus_cli

        monkeypatch.setattr(fractalpus_cli, "_try_load_rsi_metrics_module", lambda: None)
        ops = tmp_path / "ops"
        ops.mkdir()

        rc_text = fractalpus_cli.main(["metrics", "--ops-dir", str(ops)])
        captured_text = capsys.readouterr()
        assert rc_text == 1
        assert "rsi_metrics" in captured_text.err
        assert captured_text.out == ""

        rc_json = fractalpus_cli.main(["metrics", "--ops-dir", str(ops), "--json"])
        captured_json = capsys.readouterr()
        assert rc_json == 1
        err_payload = json.loads(captured_json.out)
        assert "error" in err_payload
        assert "rsi_metrics" in err_payload["error"]

    def test_metrics_module_without_main_clean_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import fractalpus_cli

        monkeypatch.setattr(
            fractalpus_cli,
            "_try_load_rsi_metrics_module",
            lambda: types.SimpleNamespace(),
        )
        ops = tmp_path / "ops"
        ops.mkdir()

        rc_text = fractalpus_cli.main(["metrics", "--ops-dir", str(ops)])
        captured_text = capsys.readouterr()
        assert rc_text == 1
        assert "rsi_metrics" in captured_text.err

        rc_json = fractalpus_cli.main(["metrics", "--ops-dir", str(ops), "--json"])
        captured_json = capsys.readouterr()
        assert rc_json == 1
        assert "error" in json.loads(captured_json.out)

    def test_metrics_out_writes_file(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)

        out_json = tmp_path / "reports" / "telemetry.json"
        proc_json = _run_metrics_cli(["--ops-dir", str(ops), "--json", "--out", str(out_json)])
        assert proc_json.returncode == 0, proc_json.stderr
        assert proc_json.stdout == ""
        assert out_json.is_file()
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
        assert parsed["schema_version"] == "1.0"
        assert parsed["waves"]["wave1"]["completed_done_count"] == 2

        out_md = tmp_path / "reports" / "telemetry.md"
        proc_md = _run_metrics_cli(["--ops-dir", str(ops), "--markdown", "--out", str(out_md)])
        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_md.stdout == ""
        assert out_md.is_file()
        content = out_md.read_text(encoding="utf-8")
        assert content.startswith("# Fractalpus RSI Telemetry Report")
        assert "| `wave1` | 2 | 2 |" in content
