"""Standalone unit tests for `invoke_astra_portable --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import invoke_astra_portable


def test_summary_flag_missing_codex_compact_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = invoke_astra_portable.main(
        [
            "--codex-exe",
            str(tmp_path / "no_codex.exe"),
            "--cwd",
            str(tmp_path),
            "--prompt",
            "hi",
            "--summary",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 1
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["exit_code"] == 1
    assert data["error"] == "codex_not_found"
    assert "argv" not in data


def test_summary_flag_pass_decay_skip_compact_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output_path = tmp_path / "out.md"
    meta_json_path = tmp_path / "meta.json"
    rc = invoke_astra_portable.main(
        [
            "--codex-exe",
            str(tmp_path / "no_codex.exe"),
            "--cwd",
            str(tmp_path),
            "--effort",
            "auto",
            "--pass-index",
            "2",
            "--deterministic-green",
            "--prompt",
            "re-check",
            "--output",
            str(output_path),
            "--meta-json",
            str(meta_json_path),
            "--summary",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert " " not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert raw == json.dumps(data, separators=(",", ":"), sort_keys=True)
    assert data["skipped"] is True
    assert data["effort"] == "skip"
    assert "argv" not in data

    meta_data = json.loads(meta_json_path.read_text(encoding="utf-8"))
    assert "argv" in meta_data


def test_default_output_backward_compatible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = invoke_astra_portable.main(
        [
            "--codex-exe",
            str(tmp_path / "no_codex.exe"),
            "--cwd",
            str(tmp_path),
            "--prompt",
            "hi",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 1
    data = json.loads(captured.out)
    assert "argv" in data
