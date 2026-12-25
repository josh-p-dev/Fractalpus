"""Standalone unit tests for `config_loader --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import config_loader


def test_summary_text_single_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = config_loader.main(["--cwd", str(tmp_path), "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    line = lines[0]
    for key in (
        "gear=",
        "github_repo=",
        "l0_model=",
        "l1_model=",
        "l2_model=",
        "l3_model=",
        "layers=",
        "model_lock_active=",
        "overrides_count=",
        "worker_model=",
    ):
        assert key in line


def test_summary_json_compact_sorted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = config_loader.main(["--cwd", str(tmp_path), "--summary", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert set(data.keys()) == {
        "gear",
        "github_repo",
        "l0_model",
        "l1_model",
        "l2_model",
        "l3_model",
        "layers",
        "model_lock_active",
        "overrides_count",
        "worker_model",
    }
    assert isinstance(data["overrides_count"], int)


def test_summary_with_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "github": {"repo": "example/fractalpus"},
                "gear_state": {"active_gear": "cruise"},
                "models": {"l0": "custom-l0", "worker": "custom-worker"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_MODEL_L1", "env-l1")

    rc = config_loader.main(["--cwd", str(tmp_path), "--summary", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["github_repo"] == "example/fractalpus"
    assert data["gear"] == "cruise"
    assert data["l0_model"] == "custom-l0"
    assert data["l1_model"] == "env-l1"
    assert data["worker_model"] == "custom-worker"
    assert "env" in data["layers"].split(",")
    assert "repo" in data["layers"].split(",")
    assert data["overrides_count"] >= 4


def test_show_overrides_and_help_backward_compatible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc_help = config_loader.main([])
    out_help = capsys.readouterr().out
    assert rc_help == 0
    assert "usage: config_loader" in out_help

    rc_ov = config_loader.main(["--cwd", str(tmp_path), "--show-overrides"])
    out_ov = capsys.readouterr().out
    assert rc_ov == 0
    assert (
        "No config overrides active" in out_ov
        or "Active config overrides" in out_ov
    )


def test_main_summary_delegates_to_emit_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _fake_emit_summary(*args: object, **kwargs: object) -> int:
        calls.append((args, kwargs))
        return 0

    monkeypatch.setattr(config_loader, "emit_summary", _fake_emit_summary)

    rc = config_loader.main(["--cwd", str(tmp_path), "--summary", "--json"])
    assert rc == 0
    assert len(calls) == 1


def test_summary_json_isolated_mode_subprocess(tmp_path: Path) -> None:
    script = _REPO_ROOT / "scripts" / "config_loader.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(script), "--cwd", str(tmp_path), "--summary", "--json"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert set(data.keys()) == {
        "gear",
        "github_repo",
        "l0_model",
        "l1_model",
        "l2_model",
        "l3_model",
        "layers",
        "model_lock_active",
        "overrides_count",
        "worker_model",
    }
    assert isinstance(data["overrides_count"], int)


def test_fallback_defaults_adaptive_topology_parity() -> None:
    cfg = json.loads((_REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    expected = {"sniper_max_files": 10, "direct_l1_cos_ops": True}
    assert config_loader._FALLBACK_DEFAULTS["adaptive_topology"] == expected
    assert config_loader._FALLBACK_DEFAULTS["adaptive_topology"] == cfg["adaptive_topology"]
