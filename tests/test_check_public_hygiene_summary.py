"""Standalone tests for --summary compact output flag in scripts/check_public_hygiene.py."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "check_public_hygiene.py"


def _write_clean_repo(root: Path) -> None:
    (root / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    schema = {
        "type": "object",
        "properties": {
            "schema_version": {"type": "string", "default": "1.0"},
        },
        "required": ["schema_version"],
    }
    (root / "fractalpus.config.schema.json").write_text(
        json.dumps(schema),
        encoding="utf-8",
    )
    (root / "fractalpus.config.json").write_text(
        json.dumps({"schema_version": "1.0"}),
        encoding="utf-8",
    )
    examples = root / "examples"
    examples.mkdir()
    (examples / "preset-default.json").write_text(
        json.dumps({"schema_version": "1.0"}),
        encoding="utf-8",
    )


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_help_lists_summary_flag() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0
    assert "--summary" in proc.stdout


def test_summary_text_clean_repo(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    proc = _run_cli("--repo", str(tmp_path), "--summary")
    assert proc.returncode == 0
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("[check_public_hygiene] status=PASS ")
    assert "findings=0" in line
    assert "hygiene=0" in line
    assert "parity=0" in line
    assert "doc_sync=0" in line
    assert "parity_ok=True" in line
    assert str(tmp_path) not in line


def test_summary_text_dirty_repo(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    fake_token = "ghp_" + "a" * 24
    (tmp_path / "leak.txt").write_text(f"token={fake_token}\n", encoding="utf-8")
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "2.0.0"}),
        encoding="utf-8",
    )
    proc = _run_cli("--repo", str(tmp_path), "--summary")
    assert proc.returncode == 1
    lines = proc.stdout.strip().splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("[check_public_hygiene] status=FAIL ")
    assert "findings=2" in line
    assert "hygiene=1" in line
    assert "parity=1" in line
    assert "parity_ok=False" in line
    assert fake_token not in line


def test_summary_json_clean_and_dirty(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    clean_proc = _run_cli("--repo", str(tmp_path), "--json", "--summary")
    assert clean_proc.returncode == 0
    clean_lines = clean_proc.stdout.strip().splitlines()
    assert len(clean_lines) == 1
    clean_data = json.loads(clean_lines[0])
    assert clean_data["ok"] is True
    assert clean_data["findings_count"] == 0
    assert clean_data["by_kind"] == {}
    assert clean_data["parity_ok"] is True
    assert clean_data["version_match"] is True
    assert clean_data["schema_version_match"] is True
    assert clean_data["doc_sync_checked"] is False
    assert clean_data["doc_sync_ok"] is True

    fake_token = "ghp_" + "b" * 24
    (tmp_path / "leak.txt").write_text(f"token={fake_token}\n", encoding="utf-8")
    dirty_proc = _run_cli("--repo", str(tmp_path), "--json", "--summary")
    assert dirty_proc.returncode == 1
    dirty_lines = dirty_proc.stdout.strip().splitlines()
    assert len(dirty_lines) == 1
    dirty_data = json.loads(dirty_lines[0])
    assert dirty_data["ok"] is False
    assert dirty_data["findings_count"] == 1
    assert dirty_data["by_kind"] == {"hygiene": 1}


def test_default_output_unchanged(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    proc = _run_cli("--repo", str(tmp_path))
    assert proc.returncode == 0
    assert "Public Hygiene & Parity Check: PASS" in proc.stdout
    assert "files_scanned:" in proc.stdout
