"""Unit tests for oss_shield_check --summary emitter adoption."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "oss_shield_check.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("oss_shield_check_test_mod", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


oss_shield_check = _load_module()
_EXPECTED_KEYS = {
    "verdict",
    "requires_maintainer_signoff",
    "requires_security_audit",
    "finding_count",
    "sensitive_path_count",
}


def test_summary_flag_emits_expected_keys_and_compact_line(tmp_path: Path, capsys) -> None:
    sample = tmp_path / "README.md"
    sample.write_text("# clean\n", encoding="utf-8")

    rc = oss_shield_check.main(["--repo", str(tmp_path), "--paths", "README.md", "--summary"])
    captured = capsys.readouterr()

    assert rc == 0
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) < 2048

    payload = json.loads(lines[0])
    assert set(payload.keys()) == _EXPECTED_KEYS
    assert payload["verdict"] == "ALLOW"
    assert payload["requires_maintainer_signoff"] is False
    assert payload["requires_security_audit"] is False
    assert payload["finding_count"] == 0
    assert payload["sensitive_path_count"] == 0


def test_summary_reuses_emit_summary(tmp_path: Path, monkeypatch) -> None:
    sample = tmp_path / "note.txt"
    sample.write_text("hello\n", encoding="utf-8")

    calls: list[dict[str, object]] = []

    def fake_emit(payload: dict[str, object], **kwargs: object) -> str:
        calls.append(payload)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)

    monkeypatch.setattr(oss_shield_check, "emit_summary", fake_emit)

    rc = oss_shield_check.main(["--repo", str(tmp_path), "--paths", "note.txt", "--summary"])
    assert rc == 0
    assert len(calls) == 1
    assert set(calls[0].keys()) == _EXPECTED_KEYS


def test_isolated_mode_summary_execution(tmp_path: Path) -> None:
    sample = tmp_path / "clean.txt"
    sample.write_text("ok\n", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(_SCRIPT_PATH),
            "--repo",
            str(tmp_path),
            "--paths",
            "clean.txt",
            "--summary",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload.keys()) == _EXPECTED_KEYS
    assert payload["verdict"] == "ALLOW"
