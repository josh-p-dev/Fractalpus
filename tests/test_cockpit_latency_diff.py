"""Pytest suite for scripts/cockpit_latency_diff.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "cockpit_latency_diff.py"


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _run_cli(
    baseline: Path | str,
    candidate: Path | str,
    *extra_args: str,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "--before",
        str(baseline),
        "--after",
        str(candidate),
        *extra_args,
    ]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_clean_dict_of_timings_exits_zero(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"render_ms": 10.0, "query_ms": 25.0})
    cand = _write_json(tmp_path / "cand.json", {"render_ms": 10.5, "query_ms": 24.0})

    res = _run_cli(base, cand, "--json")
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["summary"]["has_regression"] is False


def test_latency_regression_exceeding_max_ms(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"render_ms": 100.0})
    cand = _write_json(tmp_path / "cand.json", {"render_ms": 130.0})

    res = _run_cli(base, cand, "--max-regression-ms", "15", "--max-regression-pct", "50", "--json")
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert data["summary"]["has_regression"] is True
    assert any(p.get("status") == "regression" for p in data.get("latencies", []))


def test_latency_regression_exceeding_max_pct(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"paint_ms": 20.0})
    cand = _write_json(tmp_path / "cand.json", {"paint_ms": 30.0})

    res = _run_cli(base, cand, "--max-regression-ms", "50", "--max-regression-pct", "25", "--json")
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert data["summary"]["has_regression"] is True
    assert any(p.get("status") == "regression" for p in data.get("latencies", []))


def test_missing_removed_probe_exits_one(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"a": 10.0, "b": 20.0})
    cand = _write_json(tmp_path / "cand.json", {"a": 10.0})

    res = _run_cli(base, cand, "--json")
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert data["summary"]["has_regression"] is True
    assert any(
        p.get("name") == "b" and p.get("status") == "removed"
        for p in data.get("latencies", [])
    )


def test_list_of_samples_averaged_and_wrapper_probes_dict(tmp_path: Path) -> None:
    base = _write_json(
        tmp_path / "base.json",
        [
            {"name": "frame", "ms": 10.0},
            {"name": "frame", "ms": 20.0},
            {"name": "sync", "ms": 5.0},
        ],
    )
    cand = _write_json(
        tmp_path / "cand.json",
        {
            "probes": [
                {"name": "frame", "ms": 15.0},
                {"name": "sync", "ms": 5.0},
            ]
        },
    )

    res = _run_cli(base, cand, "--json")
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["summary"]["has_regression"] is False


@pytest.mark.parametrize(
    "hash_key",
    ["screenshot_sha256", "dom_hash", "svg_hash", "payload_sha256"],
)
def test_visual_diff_hash_statuses(tmp_path: Path, hash_key: str) -> None:
    base = _write_json(
        tmp_path / "base.json",
        {
            "probes": [
                {"name": "same", "ms": 10.0, hash_key: "aaa111"},
                {"name": "diff", "ms": 10.0, hash_key: "bbb222"},
                {"name": "gone", "ms": 10.0, hash_key: "ccc333"},
            ]
        },
    )
    cand = _write_json(
        tmp_path / "cand.json",
        {
            "probes": [
                {"name": "same", "ms": 10.0, hash_key: "aaa111"},
                {"name": "diff", "ms": 10.0, hash_key: "zzz999"},
                {"name": "new", "ms": 10.0, hash_key: "ddd444"},
            ]
        },
    )

    res = _run_cli(base, cand, "--json")
    data = json.loads(res.stdout)
    serialized = json.dumps(data)
    for expected in ("match", "changed", "added", "removed"):
        assert expected in serialized


def test_cli_json_and_out_file(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"p1": 12.0})
    cand = _write_json(tmp_path / "cand.json", {"p1": 12.0})
    out_file = tmp_path / "report.json"

    res = _run_cli(base, cand, "--json", "--out", str(out_file))
    assert res.returncode == 0, res.stderr
    assert out_file.exists()
    stdout_obj = json.loads(res.stdout)
    file_obj = json.loads(out_file.read_text(encoding="utf-8"))
    assert stdout_obj == file_obj


def test_default_markdown_output(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"alpha_probe": 10.0, "beta_probe": 20.0})
    cand = _write_json(tmp_path / "cand.json", {"alpha_probe": 10.5, "beta_probe": 19.5})

    res = _run_cli(base, cand)
    assert res.returncode == 0, res.stderr
    assert "alpha_probe" in res.stdout
    assert "beta_probe" in res.stdout
    assert "#" in res.stdout or "Summary" in res.stdout or "summary" in res.stdout.lower()


def test_invalid_input_exits_two(tmp_path: Path) -> None:
    valid = _write_json(tmp_path / "valid.json", {"a": 1.0})
    missing = tmp_path / "does_not_exist.json"
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    bad_root = _write_json(tmp_path / "int.json", 42)

    assert _run_cli(missing, valid).returncode == 2
    assert _run_cli(bad_json, valid).returncode == 2
    assert _run_cli(bad_root, valid).returncode == 2


def test_json_output_is_byte_deterministic(tmp_path: Path) -> None:
    base = _write_json(tmp_path / "base.json", {"z": 5.0, "a": 10.0})
    cand = _write_json(tmp_path / "cand.json", {"a": 10.2, "z": 5.1})

    res1 = _run_cli(base, cand, "--json")
    res2 = _run_cli(base, cand, "--json")
    assert res1.returncode == 0
    assert res1.stdout.encode("utf-8") == res2.stdout.encode("utf-8")
