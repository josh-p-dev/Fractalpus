"""Behavioral and adversarial tests for BH-19B ``fractalpus audit-repo`` CLI cell."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-B", "-m", "fractalpus.cli", *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _synthetic_windows_path() -> str:
    return "C" + ":\\" + "Us" + "ers" + "\\" + "alice" + "\\project\\secret.txt"


def _synthetic_macos_path() -> str:
    return "/" + "Us" + "ers" + "/" + "alice" + "/workspace/config.yaml"


def _synthetic_openai_key() -> str:
    return "sk" + "-proj-" + ("A" * 24)


def _seed_pqc_ready(repo: Path) -> None:
    (repo / "SHA384SUMS.txt").write_text("0" * 96 + "  README.md\n", encoding="utf-8")
    (repo / "SHA384SUMS.txt.sig.json").write_text(
        json.dumps({"version": "2", "alg": "slh-dsa-shake-256f", "signature_b64": "AAAA"}),
        encoding="utf-8",
    )


def test_audit_repo_self_registers_via_command_spec() -> None:
    from fractalpus.commands import discover_commands, get_command_spec

    discover_commands()
    spec = get_command_spec("audit-repo")
    assert spec is not None
    assert spec.name == "audit-repo"
    assert spec.group == "security"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_audit_repo_appears_in_cli_help() -> None:
    proc = _run_cli("--help", "--all")
    assert proc.returncode == 0, proc.stderr
    assert "audit-repo" in proc.stdout

    sub_help = _run_cli("audit-repo", "--help")
    assert sub_help.returncode == 0, sub_help.stderr
    assert "--strict" in sub_help.stdout
    assert "--json" in sub_help.stdout


def test_clean_repo_passes_with_json_contract(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Clean Repo\nAll paths relative.\n", encoding="utf-8")
    _seed_pqc_ready(tmp_path)

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)

    for key in ("ok", "repo_root", "elapsed_ms", "hygiene_findings", "pqc_checks", "summary"):
        assert key in payload

    assert payload["ok"] is True
    assert payload["hygiene_findings"] == []
    assert payload["elapsed_ms"] < 2000.0
    assert payload["summary"]["hygiene_count"] == 0
    assert payload["summary"]["pqc_warn_count"] == 0
    assert payload["summary"]["pqc_error_count"] == 0


def test_seeded_local_path_fails_with_exact_file_line_and_hint(tmp_path: Path) -> None:
    target = tmp_path / "docs" / "notes.md"
    target.parent.mkdir(parents=True)
    target.write_text(
        "line 1 ok\n"
        f"leaked win path: {_synthetic_windows_path()}\n"
        f"leaked mac path: {_synthetic_macos_path()}\n",
        encoding="utf-8",
    )

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False

    locations = {f["location"]: f for f in payload["hygiene_findings"]}
    assert "docs/notes.md:2" in locations
    assert locations["docs/notes.md:2"]["rule"] == "windows_user_path"
    assert locations["docs/notes.md:2"]["hint"]
    assert "docs/notes.md:3" in locations
    assert locations["docs/notes.md:3"]["rule"] == "macos_user_path"


def test_seeded_credential_pattern_is_caught_and_redacted(tmp_path: Path) -> None:
    raw_secret = _synthetic_openai_key()
    (tmp_path / "config.py").write_text(f"TOKEN = '{raw_secret}'\n", encoding="utf-8")

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)

    assert len(payload["hygiene_findings"]) == 1
    finding = payload["hygiene_findings"][0]
    assert finding["rule"] == "openai_api_key"
    assert finding["location"] == "config.py:1"
    assert finding["hint"]
    assert raw_secret not in proc.stdout


def test_oversized_blob_fails_without_decoding(tmp_path: Path) -> None:
    blob = tmp_path / "large.bin"
    blob.write_bytes(b"\xff\xfe\x00\x01" * 1024 * 300)  # ~1.2 MB binary

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--max-blob-mb", "1", "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    rules = [f["rule"] for f in payload["hygiene_findings"]]
    assert "oversized_blob" in rules
    oversized = next(f for f in payload["hygiene_findings"] if f["rule"] == "oversized_blob")
    assert oversized["location"] == "large.bin"
    assert oversized["hint"]


def test_binary_and_git_internals_skipped_cleanly(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(f"path = {_synthetic_windows_path()}\n", encoding="utf-8")
    (tmp_path / "image.dat").write_bytes(b"\x80\x81\x82\x00\xff\xfeinvalid")
    (tmp_path / "ok.txt").write_text("clean text\n", encoding="utf-8")

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--json")
    assert proc.returncode == 0, proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["hygiene_findings"] == []
    assert payload["summary"]["files_skipped_binary"] >= 1


def test_strict_escalates_pqc_warnings_to_exit_one(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("clean repo without checksum manifest\n", encoding="utf-8")

    normal = _run_cli("audit-repo", "--path", str(tmp_path), "--json")
    assert normal.returncode == 0
    normal_payload = json.loads(normal.stdout)
    assert normal_payload["ok"] is True
    assert normal_payload["summary"]["pqc_warn_count"] >= 1

    strict = _run_cli("audit-repo", "--path", str(tmp_path), "--strict", "--json")
    assert strict.returncode == 1
    strict_payload = json.loads(strict.stdout)
    assert strict_payload["ok"] is False
    assert strict_payload["strict"] is True


def test_deprecated_sig_envelope_triggers_pqc_warning(tmp_path: Path) -> None:
    (tmp_path / "SHA384SUMS.txt").write_text("0" * 96 + "  a.whl\n", encoding="utf-8")
    (tmp_path / "SHA384SUMS.txt.sig.json").write_text(
        json.dumps({"version": "2", "alg": "ed25519", "signature_b64": "AAAA"}),
        encoding="utf-8",
    )

    proc = _run_cli("audit-repo", "--path", str(tmp_path), "--strict", "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    sig_checks = [c for c in payload["pqc_checks"] if c["check"] == "signature_envelope"]
    assert sig_checks and sig_checks[0]["status"] == "warn"
    assert "ed25519" in sig_checks[0]["message"]


@pytest.mark.parametrize("bad_args", [("--path", "nonexistent_dir_bh19b_xyz"), ("--max-blob-mb", "0")])
def test_invalid_arguments_exit_two(tmp_path: Path, bad_args: tuple[str, ...]) -> None:
    proc = _run_cli("audit-repo", *bad_args, "--json")
    assert proc.returncode == 2
