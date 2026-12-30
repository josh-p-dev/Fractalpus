"""Behavioral tests for Issue #4958: End-User Zero-Touch Proof Pack & CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands.end_user_proof_cmd import COMMAND_SPEC
from fractalpus.commands.end_user_proof_cmd import main as end_user_proof_main
from fractalpus.release_train.end_user_proof_pack import (
    compute_report_signature,
    render_markdown_report,
    run_end_user_proof_pack,
    scan_for_source_tree_leakage,
    verify_end_user_proof_report,
)


def _make_fake_runner(
    *,
    stdout_override: dict[str, str] | None = None,
    returncode_override: dict[str, int] | None = None,
):
    """Return an injectable runner that initializes a real sterile git repo when asked."""
    stdout_map = stdout_override or {}
    rc_map = returncode_override or {}

    def _runner(
        argv: list[str],
        cwd: str | Path | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        cmd_key = " ".join(str(x) for x in argv)
        if list(argv[:2]) == ["git", "init"]:
            return subprocess.run(
                argv,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        rc = 0
        out = "ok"
        err = ""
        for needle, val in stdout_map.items():
            if needle in cmd_key:
                out = val
                break
        for needle, val in rc_map.items():
            if needle in cmd_key:
                rc = val
                break
        return subprocess.CompletedProcess(
            args=argv,
            returncode=rc,
            stdout=out,
            stderr=err,
        )

    return _runner


def test_full_proof_pack_run_sterile_git_repo(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    runner = _make_fake_runner(
        stdout_override={
            "fractalpus --version": "fractalpus 0.9.0",
            "fractalpus doctor": "doctor ok",
            "fractalpus status": "status ok",
            "smartscript-depot": "smartscript-depot 0.4.0",
            "fractalpus-native": "fractalpus-native 0.1.0",
        }
    )

    report = run_end_user_proof_pack(
        output_dir=out_dir,
        probe_only=False,
        runner=runner,
    )

    assert report.overall_passed is True
    assert report.leakage_findings == []

    json_path = Path(report.json_report_path)
    md_path = Path(report.markdown_report_path)
    assert json_path.exists()
    assert json_path.stat().st_size > 0
    assert md_path.exists()
    assert md_path.stat().st_size > 0

    ok, reason = verify_end_user_proof_report(json_path)
    assert ok is True
    assert reason == "ok"

    assert len(report.commands) > 0
    for receipt in report.commands:
        assert isinstance(receipt.argv, list) and len(receipt.argv) > 0
        assert isinstance(receipt.cwd, str) and len(receipt.cwd) > 0
        assert isinstance(receipt.returncode, int)
        assert isinstance(receipt.duration_ms, (int, float))
        assert receipt.duration_ms >= 0
        assert len(receipt.sha256) == 64
        assert receipt.sha256 == receipt.sha256.lower()
        int(receipt.sha256, 16)

    md_text = render_markdown_report(report.to_dict())
    assert report.signature_sha256 in md_text


def test_verify_report_fail_closed(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    report = run_end_user_proof_pack(
        output_dir=out_dir,
        probe_only=True,
        runner=_make_fake_runner(),
    )
    valid_path = Path(report.json_report_path)
    valid_data: dict[str, Any] = json.loads(valid_path.read_text(encoding="utf-8"))

    # Sanity check: valid signature verifies.
    assert verify_end_user_proof_report(valid_data) == (True, "ok")
    assert compute_report_signature(valid_data) == valid_data["signature_sha256"]

    # Tampered field.
    tampered = dict(valid_data)
    tampered["overall_passed"] = not valid_data["overall_passed"]
    ok, _ = verify_end_user_proof_report(tampered)
    assert ok is False

    # Missing signature_sha256.
    missing = dict(valid_data)
    missing.pop("signature_sha256", None)
    assert verify_end_user_proof_report(missing)[0] is False

    # Bad signature formats: empty, wrong length, uppercase, non-hex 64-char.
    for bad_sig in ("", "abc123", valid_data["signature_sha256"].upper(), "g" * 64):
        bad = dict(valid_data)
        bad["signature_sha256"] = bad_sig
        assert verify_end_user_proof_report(bad)[0] is False

    # Nonexistent file path.
    assert verify_end_user_proof_report(tmp_path / "does_not_exist.json")[0] is False

    # Malformed JSON file.
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    assert verify_end_user_proof_report(malformed)[0] is False


def test_source_tree_leakage_guard_and_allowed_prefix(tmp_path: Path) -> None:
    allowed_dir = str(tmp_path / "sterile_env")
    clean_findings = scan_for_source_tree_leakage(
        {"probe": f"running inside {allowed_dir}"},
        allowed_prefixes=[allowed_dir],
    )
    assert clean_findings == []

    repo_leak = scan_for_source_tree_leakage(
        {"artifact": "leaked path " + "D:\\" + "Fractalpus\\secret.txt"},
    )
    assert len(repo_leak) > 0

    user_leak = scan_for_source_tree_leakage(
        {"artifact": "leaked path " + "C:\\" + "Users\\" + "alice\\secret\\config.json"},
    )
    assert len(user_leak) > 0

    # End-to-end via run_end_user_proof_pack: leakage must fail closed.
    out_dir = tmp_path / "out"
    leaking_runner = _make_fake_runner(
        stdout_override={
            "fractalpus --version": "fractalpus from " + "D:\\" + "Fractalpus",
        }
    )
    report = run_end_user_proof_pack(
        output_dir=out_dir,
        probe_only=False,
        runner=leaking_runner,
    )
    assert report.overall_passed is False
    assert len(report.leakage_findings) > 0


def test_cli_discovery_and_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert COMMAND_SPEC.name == "end-user-proof"
    discovered = discover_commands()
    if isinstance(discovered, dict):
        assert "end-user-proof" in discovered
    else:
        assert any(spec.name == "end-user-proof" for spec in discovered)

    out_dir = tmp_path / "cli_out"
    rc = end_user_proof_main(["--probe-only", "--json", "--output-dir", str(out_dir)])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    assert "signature_sha256" in payload
    assert rc in (0, 1)

    report_path = Path(payload["json_report_path"])
    assert report_path.exists()

    # Valid report verification exits 0 with ok: True.
    rc_ok = end_user_proof_main(["--verify-report", str(report_path), "--json"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["ok"] is True

    # Tampered report verification exits 1 with ok: False.
    tampered_path = tmp_path / "tampered.json"
    tampered_data = json.loads(report_path.read_text(encoding="utf-8"))
    tampered_data["overall_passed"] = not tampered_data["overall_passed"]
    tampered_path.write_text(json.dumps(tampered_data), encoding="utf-8")

    rc_bad = end_user_proof_main(["--verify-report", str(tampered_path), "--json"])
    out_bad = json.loads(capsys.readouterr().out)
    assert rc_bad == 1
    assert out_bad["ok"] is False
