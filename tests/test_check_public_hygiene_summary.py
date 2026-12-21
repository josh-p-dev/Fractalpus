from __future__ import annotations

import json
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import check_public_hygiene  # noqa: E402


def _make_clean_report(repo: Path) -> dict:
    return {
        "ok": True,
        "repo": str(repo),
        "files_scanned": 42,
        "parity": {
            "ok": True,
            "plugin_version": "1.2.3",
            "pyproject_version": "1.2.3",
            "version_match": True,
            "schema_version": "1.0",
            "config_schema_version": "1.0",
            "schema_version_match": True,
            "presets_checked": ["examples/preset-default.json"],
        },
        "doc_sync": {
            "checked": True,
            "ok": True,
            "cli_commands": ["status"],
            "pcp_roles": ["l0"],
            "skills": ["l0"],
            "docs_checked": ["README.md"],
            "pcp_levels": ["L0"],
        },
        "findings": [],
    }


def _make_fail_report(repo: Path) -> dict:
    report = _make_clean_report(repo)
    report["ok"] = False
    report["parity"]["ok"] = False
    report["parity"]["version_match"] = False
    report["findings"] = [
        {
            "kind": "hygiene",
            "rule": "rfc1918_ip",
            "path": "src/app.py",
            "line": 10,
            "column": 5,
            "match": "10." + "0.0.1",
            "message": "RFC1918 private IPv4 address detected.",
        },
        {
            "kind": "parity",
            "rule": "version_mismatch",
            "path": "plugin.json",
            "line": None,
            "column": None,
            "match": None,
            "message": "Version mismatch.",
        },
    ]
    return report


def test_json_summary_clean_pass(tmp_path: Path, monkeypatch, capsys) -> None:
    report = _make_clean_report(tmp_path)
    monkeypatch.setattr(check_public_hygiene, "scan_repo", lambda _repo: report)

    exit_code = check_public_hygiene.main(["--repo", str(tmp_path), "--json", "--summary"])
    captured = capsys.readouterr()

    assert exit_code == 0
    raw = captured.out.strip()
    assert len(raw.splitlines()) == 1
    assert len(raw.encode("utf-8")) < 2048

    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["files_scanned"] == 42
    assert payload["findings_count"] == 0
    assert payload["by_kind"] == {}
    assert payload["parity_ok"] is True
    assert payload["version_match"] is True
    assert payload["schema_version_match"] is True
    assert payload["doc_sync_checked"] is True
    assert payload["doc_sync_ok"] is True


def test_json_summary_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    report = _make_fail_report(tmp_path)
    monkeypatch.setattr(check_public_hygiene, "scan_repo", lambda _repo: report)

    exit_code = check_public_hygiene.main(["--repo", str(tmp_path), "--json", "--summary"])
    captured = capsys.readouterr()

    assert exit_code == 1
    raw = captured.out.strip()
    assert len(raw.splitlines()) == 1
    assert len(raw.encode("utf-8")) < 2048

    payload = json.loads(raw)
    assert payload["ok"] is False
    assert payload["findings_count"] == 2
    assert payload["by_kind"] == {"hygiene": 1, "parity": 1}
    assert payload["parity_ok"] is False
    assert payload["version_match"] is False


def test_plain_summary_text_output(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(check_public_hygiene, "scan_repo", lambda _repo: _make_clean_report(tmp_path))
    exit_code = check_public_hygiene.main(["--repo", str(tmp_path), "--summary"])
    out = capsys.readouterr().out.strip()
    assert exit_code == 0
    assert out == (
        "[check_public_hygiene] status=PASS files_scanned=42 "
        "findings=0 hygiene=0 parity=0 doc_sync=0 parity_ok=True doc_sync_ok=True"
    )

    monkeypatch.setattr(check_public_hygiene, "scan_repo", lambda _repo: _make_fail_report(tmp_path))
    exit_code = check_public_hygiene.main(["--repo", str(tmp_path), "--summary"])
    out = capsys.readouterr().out.strip()
    assert exit_code == 1
    assert out == (
        "[check_public_hygiene] status=FAIL files_scanned=42 "
        "findings=2 hygiene=1 parity=1 doc_sync=0 parity_ok=False doc_sync_ok=True"
    )


def test_default_output_unchanged(tmp_path: Path, monkeypatch, capsys) -> None:
    report = _make_clean_report(tmp_path)
    monkeypatch.setattr(check_public_hygiene, "scan_repo", lambda _repo: report)

    exit_code = check_public_hygiene.main(["--repo", str(tmp_path)])
    human_out = capsys.readouterr().out
    assert exit_code == 0
    assert "Public Hygiene & Parity Check: PASS" in human_out
    assert f"repo: {tmp_path}" in human_out
    assert "files_scanned: 42" in human_out
    assert "doc_sync: cli=1 roles=1 skills=1 docs=1 levels=1" in human_out

    exit_code = check_public_hygiene.main(["--repo", str(tmp_path), "--json"])
    json_out = capsys.readouterr().out
    assert exit_code == 0
    assert json.loads(json_out) == report
