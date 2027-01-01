"""Behavioral tests for CI3 package manager manifest publisher and release workflow."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "publish_package_managers.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

REQUIRED_ARTIFACTS = (
    "fractalpus-native-macos-arm64",
    "fractalpus-native-linux-x86_64",
    "fractalpus-native-windows-x86_64.exe",
)


def _synthetic_digests() -> dict[str, str]:
    return {
        name: hashlib.sha256(f"synthetic-ci3-artifact:{name}".encode()).hexdigest()
        for name in REQUIRED_ARTIFACTS
    }


def _write_checksums(path: Path, entries: list[tuple[str, str]]) -> Path:
    lines = [f"{digest}  {name}" for digest, name in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _run_publisher(
    checksums_path: Path,
    out_dir: Path,
    *,
    version: str = "5.22.0",
    dry_run: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-B",
        str(SCRIPT_PATH),
        "--version",
        version,
        "--checksums",
        str(checksums_path),
        "--out-dir",
        str(out_dir),
    ]
    if dry_run:
        cmd.append("--dry-run")
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_generates_deterministic_manifests_for_all_channels(tmp_path: Path) -> None:
    digests = _synthetic_digests()
    checksums = _write_checksums(
        tmp_path / "SHA256SUMS.txt",
        [(digests[name], name) for name in REQUIRED_ARTIFACTS],
    )
    out_dir = tmp_path / "out"
    version = "5.22.0"

    result = _run_publisher(checksums, out_dir, version=version, dry_run=True)
    assert result.returncode == 0, result.stderr

    # Homebrew formula
    formula_path = out_dir / "homebrew" / "fractalpus.rb"
    assert formula_path.is_file()
    formula = formula_path.read_text(encoding="utf-8")
    assert "class Fractalpus < Formula" in formula
    assert version in formula
    for name in ("fractalpus-native-macos-arm64", "fractalpus-native-linux-x86_64"):
        assert f"/releases/download/v{version}/{name}" in formula
        assert digests[name] in formula

    # WinGet manifests
    winget_dir = out_dir / "winget"
    version_manifest_path = winget_dir / "Fractalpus.Fractalpus.yaml"
    installer_manifest_path = winget_dir / "Fractalpus.Fractalpus.installer.yaml"
    locale_manifest_path = winget_dir / "Fractalpus.Fractalpus.locale.en-US.yaml"
    assert version_manifest_path.is_file()
    assert installer_manifest_path.is_file()
    assert locale_manifest_path.is_file()

    version_manifest = version_manifest_path.read_text(encoding="utf-8")
    installer_manifest = installer_manifest_path.read_text(encoding="utf-8")
    locale_manifest = locale_manifest_path.read_text(encoding="utf-8")
    assert f"PackageVersion: {version}" in version_manifest
    assert f"PackageVersion: {version}" in locale_manifest
    win_name = "fractalpus-native-windows-x86_64.exe"
    assert f"InstallerSha256: {digests[win_name].upper()}" in installer_manifest
    assert re.search(
        rf"InstallerUrl:\s*\S*/releases/download/v{re.escape(version)}/{re.escape(win_name)}",
        installer_manifest,
    )

    # Scoop manifest
    scoop_path = out_dir / "scoop" / "fractalpus.json"
    assert scoop_path.is_file()
    scoop = json.loads(scoop_path.read_text(encoding="utf-8"))
    assert scoop["version"] == version
    bit64 = scoop["architecture"]["64bit"]
    assert bit64["hash"] == digests[win_name]
    assert f"/releases/download/v{version}/{win_name}" in bit64["url"]

    # Publish summary
    summary_path = out_dir / "publish_summary.json"
    assert summary_path.is_file()
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["version"] == version
    assert summary["dry_run"] is True
    assert isinstance(summary["manifests"], list)
    assert len(summary["manifests"]) >= 5
    assert summary["artifacts"] == digests


def test_fails_closed_on_tampered_checksum(tmp_path: Path) -> None:
    digests = _synthetic_digests()
    entries = [(digests[name], name) for name in REQUIRED_ARTIFACTS]
    entries[0] = ("abc123", REQUIRED_ARTIFACTS[0])
    checksums = _write_checksums(tmp_path / "SHA256SUMS.txt", entries)

    result = _run_publisher(checksums, tmp_path / "out")
    assert result.returncode != 0
    assert result.stderr.strip() != ""


def test_fails_closed_on_missing_required_artifact(tmp_path: Path) -> None:
    digests = _synthetic_digests()
    entries = [
        (digests[name], name)
        for name in REQUIRED_ARTIFACTS
        if name != "fractalpus-native-windows-x86_64.exe"
    ]
    checksums = _write_checksums(tmp_path / "SHA256SUMS.txt", entries)

    result = _run_publisher(checksums, tmp_path / "out")
    assert result.returncode != 0
    assert result.stderr.strip() != ""


def test_fails_closed_on_duplicate_filename(tmp_path: Path) -> None:
    digests = _synthetic_digests()
    entries = [(digests[name], name) for name in REQUIRED_ARTIFACTS]
    entries.append((digests["fractalpus-native-linux-x86_64"], "fractalpus-native-linux-x86_64"))
    checksums = _write_checksums(tmp_path / "SHA256SUMS.txt", entries)

    result = _run_publisher(checksums, tmp_path / "out")
    assert result.returncode != 0
    assert result.stderr.strip() != ""


def _extract_job_block(workflow_text: str, job_name: str) -> str:
    match = re.search(
        rf"^  {re.escape(job_name)}:\s*\n(.*?)(?=^  [a-zA-Z0-9_-]+:\s*\n|\Z)",
        workflow_text,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"Missing job block: {job_name}"
    return match.group(1)


def test_release_workflow_configures_oidc_and_package_managers() -> None:
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "PYPI_API_TOKEN" not in workflow_text
    assert "scripts/publish_package_managers.py" in workflow_text

    assert re.search(r"^  release:\s*$", workflow_text, re.MULTILINE) is not None

    pypi_block = _extract_job_block(workflow_text, "publish-pypi")
    assert re.search(r"^\s+needs:\s*\[?\s*release\b", pypi_block, re.MULTILINE) is not None
    assert re.search(r"^\s+id-token:\s*write\b", pypi_block, re.MULTILINE) is not None

    for job_name in ("publish-homebrew", "publish-winget", "publish-scoop"):
        job_block = _extract_job_block(workflow_text, job_name)
        assert re.search(r"^\s+needs:\s*\[?\s*release\b", job_block, re.MULTILINE) is not None
