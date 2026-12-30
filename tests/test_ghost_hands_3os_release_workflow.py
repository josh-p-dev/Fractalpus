"""Behavioral tests for 3-OS Ghost Hands release workflow and binary installer."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus import downstream_transfer_gate as dtg
from fractalpus.downstream_transfer_gate import URL_HTTPS_SLSA_DEV_PROVENANCE_V1
from fractalpus.ghost_hands import binary_installer as bi

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_YML = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _make_tar_gz_bytes(
    entries: list[tuple[str, bytes, int, bytes]],
    *,
    linkname: str = "",
) -> bytes:
    """Build deterministic ``.tar.gz`` bytes from ``(name, payload, mode, type)`` tuples."""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz_fh,
        tarfile.open(fileobj=gz_fh, mode="w") as tf,
    ):
        for name, payload, mode, entry_type in entries:
            info = tarfile.TarInfo(name=name)
            info.mode = mode
            info.type = entry_type
            info.uid = 0
            info.gid = 0
            info.mtime = 0
            if entry_type in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                info.size = 0
                info.linkname = linkname
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries.items():
            zf.writestr(name, payload)
    return buf.getvalue()


def _load_release_jobs_blocks() -> tuple[str, list[str]]:
    text = RELEASE_YML.read_text(encoding="utf-8")
    assert "\t" not in text, "release.yml must not contain literal tab characters"
    jobs_block = dtg._extract_yaml_section(text.splitlines(), "jobs", expected_indent=0)
    assert jobs_block, "release.yml missing top-level jobs: section"
    return jobs_block, jobs_block.splitlines()


def _extract_step_block(job_block: str, step_name_substring: str) -> str:
    """Return the YAML block of the first step whose ``name:`` contains ``step_name_substring``."""
    lines = job_block.splitlines()
    for idx, line in enumerate(lines):
        if re.match(r"^\s{6}-\s+name:\s+", line) and step_name_substring in line:
            collected = [line]
            for sub in lines[idx + 1 :]:
                stripped = sub.lstrip(" ")
                if not stripped or stripped.startswith("#"):
                    collected.append(sub)
                    continue
                if len(sub) - len(stripped) <= 6 and stripped.startswith("-"):
                    break
                collected.append(sub)
            return "\n".join(collected)
    return ""


class TestReleaseWorkflow3OsGhostHands:
    """Validate release.yml builds, checksums, and provenance cover all 3 OS targets."""

    def test_workflow_defines_all_3_os_jobs_and_release_wiring(self) -> None:
        _jobs_block, jobs_lines = _load_release_jobs_blocks()

        for job_id, runner, artifact_name in (
            ("build-ghost-hands-windows", "windows-latest", "ghost-hands-windows-x86_64"),
            ("build-ghost-hands-macos", "macos-latest", "ghost-hands-macos-arm64"),
            ("build-ghost-hands-linux", "ubuntu-latest", "ghost-hands-linux-x86_64"),
        ):
            job_block = dtg._extract_yaml_section(jobs_lines, job_id, expected_indent=2)
            assert job_block, f"Missing job {job_id}"
            assert f"runs-on: {runner}" in job_block
            assert "actions/upload-artifact" in job_block
            assert f"name: {artifact_name}" in job_block
            assert '"status", "--json"' in job_block

        release_block = dtg._extract_yaml_section(jobs_lines, "release", expected_indent=2)
        assert release_block, "Missing job release"
        for req_job in (
            "build-ghost-hands-windows",
            "build-ghost-hands-macos",
            "build-ghost-hands-linux",
        ):
            assert dtg._needs_references_job(release_block, req_job), (
                f"jobs.release needs missing {req_job}"
            )

        for artifact_name in (
            "ghost-hands-windows-x86_64",
            "ghost-hands-macos-arm64",
            "ghost-hands-linux-x86_64",
        ):
            assert f"name: {artifact_name}" in release_block

        prov_step = _extract_step_block(release_block, "SHA256SUMS")
        assert prov_step, "Missing SHA256SUMS & SLSA provenance step in jobs.release"
        for asset in (
            "fractalpus-ghost-hands-windows-x86_64.zip",
            "ghost-hands-cli-windows-x86_64.exe",
            "ghost-handsd-windows-x86_64.exe",
            "fractalpus-ghost-hands-macos-arm64.tar.gz",
            "ghost-hands-cli-macos-arm64",
            "ghost-handsd-macos-arm64",
            "fractalpus-ghost-hands-linux-x86_64.tar.gz",
            "ghost-hands-cli-linux-x86_64",
            "ghost-handsd-linux-x86_64",
            "SHA256SUMS.txt",
            URL_HTTPS_SLSA_DEV_PROVENANCE_V1,
        ):
            assert asset in prov_step, f"Missing {asset} in provenance/checksums step"

        # Ensure Python sdist check does not mistakenly count Ghost Hands .tar.gz archives
        assert 'not p.name.startswith("fractalpus-ghost-hands-")' in prov_step

    def test_macos_and_linux_jobs_compile_with_os_live_features_and_reuse_verified_tarballs(
        self,
    ) -> None:
        _jobs_block, jobs_lines = _load_release_jobs_blocks()

        macos_block = dtg._extract_yaml_section(
            jobs_lines, "build-ghost-hands-macos", expected_indent=2
        )
        assert "--no-default-features --features macos_live" in macos_block
        assert "fractalpus-ghost-hands-macos-arm64.tar.gz" in macos_block
        assert "ghost-hands-cli-macos-arm64" in macos_block
        assert "ghost-handsd-macos-arm64" in macos_block
        assert "crates/fractalpus-ghost-hands/" in macos_block
        assert "SHA256SUMS.txt" in macos_block

        linux_block = dtg._extract_yaml_section(
            jobs_lines, "build-ghost-hands-linux", expected_indent=2
        )
        assert "--no-default-features --features linux_live" in linux_block
        assert "fractalpus-ghost-hands-linux-x86_64.tar.gz" in linux_block
        assert "ghost-hands-cli-linux-x86_64" in linux_block
        assert "ghost-handsd-linux-x86_64" in linux_block
        assert "crates/fractalpus-ghost-hands/" in linux_block
        assert "SHA256SUMS.txt" in linux_block

    def test_downstream_transfer_gate_passes_zero_exit(self) -> None:
        result = dtg.run_downstream_transfer_gate(repo_root=REPO_ROOT)
        assert result["ok"] is True, f"Transfer gate failed: {result}"
        assert result["failed_checks"] == 0
        assert result["passed_checks"] >= 5
        exit_code = dtg.main(["--repo-root", str(REPO_ROOT), "--json"])
        assert exit_code == 0


class TestBinaryInstaller3OsArchives:
    """Verify platform resolution, .tar.gz extraction, exec bits, and fail-closed security."""

    @pytest.mark.parametrize(
        ("sys_platform", "machine", "expected_asset", "expected_bins"),
        [
            (
                "win32",
                "AMD64",
                "fractalpus-ghost-hands-windows-x86_64.zip",
                ["ghost-hands-cli.exe", "ghost-handsd.exe"],
            ),
            (
                "darwin",
                "arm64",
                "fractalpus-ghost-hands-macos-arm64.tar.gz",
                ["ghost-hands-cli", "ghost-handsd"],
            ),
            (
                "darwin",
                "aarch64",
                "fractalpus-ghost-hands-macos-arm64.tar.gz",
                ["ghost-hands-cli", "ghost-handsd"],
            ),
            (
                "linux",
                "x86_64",
                "fractalpus-ghost-hands-linux-x86_64.tar.gz",
                ["ghost-hands-cli", "ghost-handsd"],
            ),
            (
                "linux",
                "amd64",
                "fractalpus-ghost-hands-linux-x86_64.tar.gz",
                ["ghost-hands-cli", "ghost-handsd"],
            ),
        ],
    )
    def test_resolve_platform_support_all_3_os(
        self,
        sys_platform: str,
        machine: str,
        expected_asset: str,
        expected_bins: list[str],
    ) -> None:
        resolved = bi.resolve_platform_support(sys_platform=sys_platform, machine=machine)
        assert resolved["supported"] is True
        assert resolved["asset_name"] == expected_asset
        assert resolved["binaries"] == expected_bins

    @pytest.mark.parametrize(
        ("sys_platform", "machine", "archive_name", "cli_alias", "daemon_alias"),
        [
            (
                "darwin",
                "arm64",
                "fractalpus-ghost-hands-macos-arm64.tar.gz",
                "ghost-hands-cli-macos-arm64",
                "ghost-handsd-macos-arm64",
            ),
            (
                "linux",
                "x86_64",
                "fractalpus-ghost-hands-linux-x86_64.tar.gz",
                "ghost-hands-cli-linux-x86_64",
                "ghost-handsd-linux-x86_64",
            ),
        ],
    )
    def test_install_tar_gz_verifies_sha256_and_sets_executable_bits(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        sys_platform: str,
        machine: str,
        archive_name: str,
        cli_alias: str,
        daemon_alias: str,
    ) -> None:
        chmod_calls: list[tuple[str, int]] = []
        real_chmod = os.chmod

        def tracking_chmod(path: Any, mode: int) -> None:
            chmod_calls.append((str(path), mode))
            real_chmod(path, mode)

        if os.name == "nt":

            class _PosixOsProxy:
                name = "posix"

                def chmod(self, path: Any, mode: int) -> None:
                    tracking_chmod(path, mode)

                def __getattr__(self, attr: str) -> Any:
                    return getattr(os, attr)

            monkeypatch.setattr(bi, "os", _PosixOsProxy())

        cli_bytes = f"#!/bin/sh\necho {cli_alias}\n".encode()
        daemon_bytes = f"#!/bin/sh\necho {daemon_alias}\n".encode()
        tar_bytes = _make_tar_gz_bytes(
            [
                ("ghost-hands-cli", cli_bytes, 0o755, tarfile.REGTYPE),
                ("ghost-handsd", daemon_bytes, 0o755, tarfile.REGTYPE),
            ]
        )
        tar_sha = _sha256_hex(tar_bytes)
        cli_sha = _sha256_hex(cli_bytes)
        daemon_sha = _sha256_hex(daemon_bytes)
        sums_bytes = (
            f"{tar_sha}  {archive_name}\n"
            f"{cli_sha}  {cli_alias}\n"
            f"{daemon_sha}  {daemon_alias}\n"
        ).encode()

        def fake_fetch(url: str) -> bytes:
            if url.endswith("/SHA256SUMS.txt"):
                return sums_bytes
            if url.endswith(f"/{archive_name}"):
                return tar_bytes
            raise AssertionError(f"Unexpected URL fetched: {url}")

        target = tmp_path / f"install_{sys_platform}_{machine}"
        result = bi.install_ghost_hands_binaries(
            version="v5.9.0",
            target_dir=target,
            fetcher=fake_fetch,
            sys_platform=sys_platform,
            machine=machine,
        )

        assert result["ok"] is True
        assert result["status"] == "installed"
        assert result["asset_name"] == archive_name
        assert result["verified_sha256"] is True
        assert (target / "ghost-hands-cli").read_bytes() == cli_bytes
        assert (target / "ghost-handsd").read_bytes() == daemon_bytes

        if sys.platform != "win32":
            assert (target / "ghost-hands-cli").stat().st_mode & stat.S_IXUSR
            assert (target / "ghost-handsd").stat().st_mode & stat.S_IXUSR
        else:
            assert len(chmod_calls) == 2
            assert all(mode == 0o755 for _p, mode in chmod_calls)

        receipt = json.loads((target / bi.RECEIPT_FILENAME).read_text(encoding="utf-8"))
        assert receipt["binaries"]["ghost-hands-cli"] == cli_sha
        assert receipt["binaries"]["ghost-handsd"] == daemon_sha

    def test_tar_gz_checksum_mismatch_and_missing_entry_fail_closed(
        self, tmp_path: Path
    ) -> None:
        tar_bytes = _make_tar_gz_bytes(
            [
                ("ghost-hands-cli", b"cli", 0o755, tarfile.REGTYPE),
                ("ghost-handsd", b"daemon", 0o755, tarfile.REGTYPE),
            ]
        )
        archive_name = "fractalpus-ghost-hands-linux-x86_64.tar.gz"

        # Mismatched digest
        mismatch_sums = f"{'0' * 64}  {archive_name}\n".encode()
        mismatch_dir = tmp_path / "mismatch"
        mismatch_dir.mkdir()
        with pytest.raises(bi.ChecksumVerificationError, match="SHA-256 mismatch"):
            bi.install_ghost_hands_binaries(
                version="v5.9.0",
                target_dir=mismatch_dir,
                fetcher=lambda u: mismatch_sums if u.endswith("/SHA256SUMS.txt") else tar_bytes,
                sys_platform="linux",
                machine="x86_64",
            )
        assert list(mismatch_dir.iterdir()) == []

        # Missing entry
        missing_sums = f"{'a' * 64}  unrelated-archive.tar.gz\n".encode()
        missing_dir = tmp_path / "missing"
        with pytest.raises(bi.ChecksumVerificationError, match="not found"):
            bi.install_ghost_hands_binaries(
                version="v5.9.0",
                target_dir=missing_dir,
                fetcher=lambda u: missing_sums if u.endswith("/SHA256SUMS.txt") else tar_bytes,
                sys_platform="linux",
                machine="x86_64",
            )
        assert not missing_dir.exists()

    @pytest.mark.parametrize(
        ("label", "entry_name", "entry_type", "linkname"),
        [
            ("dotdot", "../escape", tarfile.REGTYPE, ""),
            ("abs_posix", "/etc/escape", tarfile.REGTYPE, ""),
            ("subdir", "bin/ghost-hands-cli", tarfile.REGTYPE, ""),
            ("symlink", "ghost-hands-cli", tarfile.SYMTYPE, "/bin/sh"),
            ("hardlink", "ghost-hands-cli", tarfile.LNKTYPE, "ghost-handsd"),
        ],
    )
    def test_tar_gz_rejects_traversal_and_links(
        self,
        tmp_path: Path,
        label: str,
        entry_name: str,
        entry_type: bytes,
        linkname: str,
    ) -> None:
        bad_tar = _make_tar_gz_bytes(
            [(entry_name, b"evil", 0o755, entry_type)],
            linkname=linkname,
        )
        dest = tmp_path / f"bad_{label}"
        with pytest.raises(bi.UnsafeArchiveError):
            bi.safe_extract_tar_gz_binaries(bad_tar, dest)
        assert not dest.exists() or list(dest.iterdir()) == []
        assert not (tmp_path / "escape").exists()

    def test_windows_zip_install_remains_intact(self, tmp_path: Path) -> None:
        cli_bytes = b"MZ-cli"
        daemon_bytes = b"MZ-daemon"
        zip_bytes = _make_zip_bytes(
            {"ghost-hands-cli.exe": cli_bytes, "ghost-handsd.exe": daemon_bytes}
        )
        zip_sha = _sha256_hex(zip_bytes)
        sums_bytes = f"{zip_sha}  fractalpus-ghost-hands-windows-x86_64.zip\n".encode()
        dest = tmp_path / "win"
        result = bi.install_ghost_hands_binaries(
            version="v5.9.0",
            target_dir=dest,
            fetcher=lambda u: sums_bytes if u.endswith("/SHA256SUMS.txt") else zip_bytes,
            sys_platform="win32",
            machine="AMD64",
        )
        assert result["ok"] is True
        assert result["asset_name"] == "fractalpus-ghost-hands-windows-x86_64.zip"
        assert (dest / "ghost-hands-cli.exe").read_bytes() == cli_bytes
        assert (dest / "ghost-handsd.exe").read_bytes() == daemon_bytes

    def test_verify_release_binary_manifest_checks_all_3_os_assets(
        self, tmp_path: Path
    ) -> None:
        files = {
            "fractalpus-ghost-hands-windows-x86_64.zip": b"win-zip",
            "ghost-hands-cli-windows-x86_64.exe": b"win-cli",
            "ghost-handsd-windows-x86_64.exe": b"win-daemon",
            "fractalpus-ghost-hands-macos-arm64.tar.gz": b"mac-tar",
            "ghost-hands-cli-macos-arm64": b"mac-cli",
            "ghost-handsd-macos-arm64": b"mac-daemon",
            "fractalpus-ghost-hands-linux-x86_64.tar.gz": b"lin-tar",
            "ghost-hands-cli-linux-x86_64": b"lin-cli",
            "ghost-handsd-linux-x86_64": b"lin-daemon",
        }
        sum_lines: list[str] = []
        for name, data in sorted(files.items()):
            (tmp_path / name).write_bytes(data)
            sum_lines.append(f"{_sha256_hex(data)}  {name}\n")
        (tmp_path / "SHA256SUMS.txt").write_text("".join(sum_lines), encoding="utf-8")

        report = bi.verify_release_binary_manifest(tmp_path, required=True)
        assert report["ok"] is True
        assert report["verified_in_sha256sums"] is True
        reported_names = {entry["name"] for entry in report["assets"]}
        assert set(files).issubset(reported_names)

    def test_downstream_transfer_gate_binary_security_passes_on_linux_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bi.sys, "platform", "linux")
        monkeypatch.setattr(bi.platform, "machine", lambda: "x86_64")
        check = dtg._check_binary_installer_fail_closed_security(tmp_path)
        assert check["ok"] is True, f"Failed on simulated Linux host: {check}"
        assert check["evidence"]["sub_checks"]["valid_atomic_install"] is True
