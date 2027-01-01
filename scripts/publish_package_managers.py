#!/usr/bin/env python3
"""Generate deterministic Homebrew, WinGet, and Scoop manifests from SHA256SUMS.txt."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DEFAULT_REPO = "josh-p-dev/Fractalpus"
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
CHECKSUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})  (\S+)$")

ARTIFACT_MACOS_ARM64 = "fractalpus-native-macos-arm64"
ARTIFACT_LINUX_X86_64 = "fractalpus-native-linux-x86_64"
ARTIFACT_WINDOWS_X86_64 = "fractalpus-native-windows-x86_64.exe"
REQUIRED_ARTIFACTS = (
    ARTIFACT_MACOS_ARM64,
    ARTIFACT_LINUX_X86_64,
    ARTIFACT_WINDOWS_X86_64,
)

DESCRIPTION = "Local-first multi-agent orchestration runtime and CLI."
LICENSE = "MIT"
PUBLISHER = "Fractalpus"
PACKAGE_IDENTIFIER = "Fractalpus.Fractalpus"
WINGET_MANIFEST_VERSION = "1.6.0"


def fail(message: str) -> None:
    """Print an error message to stderr and exit non-zero."""
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def normalize_version(raw_version: str) -> str:
    """Strip a single leading 'v' and validate semver format."""
    version = raw_version.removeprefix("v")
    if not SEMVER_RE.fullmatch(version):
        fail(f"invalid semver version: {raw_version!r}")
    return version


def parse_checksums(checksums_path: Path) -> dict[str, str]:
    """Parse SHA256SUMS.txt strictly and return lowercase filename -> sha256."""
    if not checksums_path.is_file():
        fail(f"checksums file not found: {checksums_path}")

    checksums: dict[str, str] = {}
    content = checksums_path.read_text(encoding="utf-8")
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        match = CHECKSUM_LINE_RE.fullmatch(line)
        if not match:
            fail(
                f"malformed checksum line {line_no} in {checksums_path}: "
                f"expected '<64-hex-sha256>  <filename>'"
            )
        digest, filename = match.group(1).lower(), match.group(2)
        if filename in checksums:
            fail(f"duplicate checksum entry for artifact {filename!r} at line {line_no}")
        checksums[filename] = digest

    missing = [name for name in REQUIRED_ARTIFACTS if name not in checksums]
    if missing:
        fail(f"missing required artifacts in {checksums_path}: {', '.join(missing)}")

    return {name: checksums[name] for name in REQUIRED_ARTIFACTS}


def render_homebrew(version: str, repo: str, base_url: str, artifacts: dict[str, str]) -> str:
    """Render deterministic Homebrew formula."""
    homepage = f"https://github.com/{repo}"
    macos_url = f"{base_url}/{ARTIFACT_MACOS_ARM64}"
    linux_url = f"{base_url}/{ARTIFACT_LINUX_X86_64}"
    return (
        "class Fractalpus < Formula\n"
        f'  desc "{DESCRIPTION}"\n'
        f'  homepage "{homepage}"\n'
        f'  version "{version}"\n'
        f'  license "{LICENSE}"\n'
        "\n"
        "  on_macos do\n"
        f'    url "{macos_url}"\n'
        f'    sha256 "{artifacts[ARTIFACT_MACOS_ARM64]}"\n'
        "  end\n"
        "\n"
        "  on_linux do\n"
        f'    url "{linux_url}"\n'
        f'    sha256 "{artifacts[ARTIFACT_LINUX_X86_64]}"\n'
        "  end\n"
        "\n"
        "  def install\n"
        "    if OS.mac?\n"
        f'      bin.install "{ARTIFACT_MACOS_ARM64}" => "fractalpus"\n'
        "    else\n"
        f'      bin.install "{ARTIFACT_LINUX_X86_64}" => "fractalpus"\n'
        "    end\n"
        "  end\n"
        "\n"
        "  test do\n"
        '    system "#{bin}/fractalpus", "--version"\n'
        "  end\n"
        "end\n"
    )


def render_winget_version(version: str) -> str:
    """Render deterministic WinGet version manifest."""
    return (
        f"PackageIdentifier: {PACKAGE_IDENTIFIER}\n"
        f"PackageVersion: {version}\n"
        "DefaultLocale: en-US\n"
        "ManifestType: version\n"
        f"ManifestVersion: {WINGET_MANIFEST_VERSION}\n"
    )


def render_winget_installer(version: str, base_url: str, artifacts: dict[str, str]) -> str:
    """Render deterministic WinGet installer manifest."""
    win_url = f"{base_url}/{ARTIFACT_WINDOWS_X86_64}"
    win_sha256 = artifacts[ARTIFACT_WINDOWS_X86_64].upper()
    return (
        f"PackageIdentifier: {PACKAGE_IDENTIFIER}\n"
        f"PackageVersion: {version}\n"
        "Installers:\n"
        "  - Architecture: x64\n"
        "    InstallerType: portable\n"
        f"    InstallerUrl: {win_url}\n"
        f"    InstallerSha256: {win_sha256}\n"
        "ManifestType: installer\n"
        f"ManifestVersion: {WINGET_MANIFEST_VERSION}\n"
    )


def render_winget_locale(version: str, repo: str) -> str:
    """Render deterministic WinGet defaultLocale manifest."""
    homepage = f"https://github.com/{repo}"
    return (
        f"PackageIdentifier: {PACKAGE_IDENTIFIER}\n"
        f"PackageVersion: {version}\n"
        "PackageLocale: en-US\n"
        f"Publisher: {PUBLISHER}\n"
        "PackageName: Fractalpus\n"
        f"License: {LICENSE}\n"
        f"ShortDescription: {DESCRIPTION}\n"
        f"PackageUrl: {homepage}\n"
        "ManifestType: defaultLocale\n"
        f"ManifestVersion: {WINGET_MANIFEST_VERSION}\n"
    )


def render_scoop(version: str, repo: str, base_url: str, artifacts: dict[str, str]) -> str:
    """Render deterministic Scoop bucket manifest JSON."""
    homepage = f"https://github.com/{repo}"
    win_url = f"{base_url}/{ARTIFACT_WINDOWS_X86_64}"
    manifest = {
        "version": version,
        "homepage": homepage,
        "description": DESCRIPTION,
        "license": LICENSE,
        "architecture": {
            "64bit": {
                "url": win_url,
                "hash": artifacts[ARTIFACT_WINDOWS_X86_64],
            }
        },
        "bin": [[ARTIFACT_WINDOWS_X86_64, "fractalpus"]],
        "checkver": {
            "github": homepage,
        },
        "autoupdate": {
            "architecture": {
                "64bit": {
                    "url": (
                        f"https://github.com/{repo}/releases/download/"
                        f"v$version/{ARTIFACT_WINDOWS_X86_64}"
                    ),
                }
            }
        },
    }
    return json.dumps(manifest, indent=2) + "\n"


def write_utf8_lf(path: Path, content: str) -> None:
    """Write UTF-8 text with LF newlines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Generate deterministic Homebrew, WinGet, and Scoop manifests from SHA256SUMS.txt."
    )
    parser.add_argument(
        "--version",
        required=True,
        help="Release semver version (leading 'v' is stripped).",
    )
    parser.add_argument(
        "--checksums",
        required=True,
        type=Path,
        help="Path to SHA256SUMS.txt.",
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        type=Path,
        help="Output directory for generated manifests.",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"GitHub repository in owner/name format (default: {DEFAULT_REPO}).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Base download URL (default: https://github.com/<repo>/releases/download/v<version>).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Record dry_run=true in publish_summary.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    version = normalize_version(args.version)
    repo = args.repo.strip("/")
    base_url = (
        args.base_url.rstrip("/")
        if args.base_url
        else f"https://github.com/{repo}/releases/download/v{version}"
    )
    artifacts = parse_checksums(args.checksums)

    files: dict[str, str] = {
        "homebrew/fractalpus.rb": render_homebrew(version, repo, base_url, artifacts),
        f"winget/{PACKAGE_IDENTIFIER}.yaml": render_winget_version(version),
        f"winget/{PACKAGE_IDENTIFIER}.installer.yaml": render_winget_installer(
            version, base_url, artifacts
        ),
        f"winget/{PACKAGE_IDENTIFIER}.locale.en-US.yaml": render_winget_locale(version, repo),
        "scoop/fractalpus.json": render_scoop(version, repo, base_url, artifacts),
    }

    summary = {
        "version": version,
        "repo": repo,
        "base_url": base_url,
        "dry_run": bool(args.dry_run),
        "manifests": list(files.keys()),
        "artifacts": artifacts,
    }
    files["publish_summary.json"] = json.dumps(summary, indent=2) + "\n"

    for rel_path, content in files.items():
        write_utf8_lf(args.out_dir / rel_path, content)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
