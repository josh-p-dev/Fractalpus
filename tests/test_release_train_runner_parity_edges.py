"""Behavioral edge-case tests for release_train runner and parity."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.release_train.parity import run_parity_check
from fractalpus.release_train.runner import verify_published_release_assets


def _write_fake_parity_script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_parity.py"
    script.write_text(body, encoding="utf-8")
    return script


def test_parity_check_fails_closed_on_malformed_json_with_zero_exit(tmp_path: Path) -> None:
    script = _write_fake_parity_script(tmp_path, "print('not-json')\n")
    res = run_parity_check(tmp_path, expected_version="v1.0.0", script_path=script)
    assert res.ok is False
    assert res.exit_code == 0
    assert res.status == "invalid_json"
    assert res.raw.get("error") == "invalid JSON output"


def test_parity_check_fails_closed_on_non_dict_json_with_zero_exit(tmp_path: Path) -> None:
    script = _write_fake_parity_script(tmp_path, "print('[]')\n")
    res = run_parity_check(tmp_path, expected_version="1.0.0", script_path=script)
    assert res.ok is False
    assert res.exit_code == 0
    assert res.status == "invalid_json"
    assert res.raw.get("error") == "expected JSON object"


def test_parity_check_passes_on_valid_dict_json_with_zero_exit(tmp_path: Path) -> None:
    payload = json.dumps({"status": "ok", "expected_version": "1.2.3", "mismatches": []})
    script = _write_fake_parity_script(tmp_path, f"print({payload!r})\n")
    res = run_parity_check(tmp_path, expected_version="v1.2.3", script_path=script)
    assert res.ok is True
    assert res.exit_code == 0
    assert res.status == "ok"
    assert res.expected_version == "1.2.3"


def test_verify_published_release_assets_rejects_boolean_size() -> None:
    res = verify_published_release_assets(
        "v1.0.0",
        assets=[
            {"name": "SHA256SUMS", "size": True},
            {"name": "pkg-1.0.0-py3-none-any.whl", "size": True},
        ],
        write_notification=False,
    )
    assert res["ok"] is False
    assert res["sha256_manifest_present"] is False
    assert res["verified_assets_count"] == 0
    assert "SHA256SUMS" in res["missing_requirements"]
    assert "*.whl" in res["missing_requirements"]


def test_verify_published_release_assets_accepts_valid_assets() -> None:
    res = verify_published_release_assets(
        "v1.0.0",
        assets=[
            {"name": "SHA256SUMS", "size": 128},
            {"name": "pkg-1.0.0-py3-none-any.whl", "size": 2048},
        ],
        write_notification=False,
    )
    assert res["ok"] is True
    assert res["sha256_manifest_present"] is True
    assert res["verified_assets_count"] == 2
    assert res["missing_requirements"] == []
