"""Fail-closed installer and manifest verifier for Ghost Hands prebuilt binaries.

Pure Python 3.10+ standard library module. Downloads prebuilt release binaries
from allowlisted GitHub HTTPS endpoints only (zero ``cargo`` or Rust toolchain
required), verifies SHA-256 checksums before opening archives, rejects unsafe
archive entries and zip bombs, and commits installations atomically via sibling
temp files, executable ``chmod 0o755`` on POSIX, and ``os.replace``.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import io
import ipaddress
import json
import os
import platform
import re
import ssl
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
WINDOWS_BUNDLE_ASSET = "fractalpus-ghost-hands-windows-x86_64.zip"
LEGACY_WINDOWS_BUNDLE_ASSET = "fractalpus-ghost_hands-windows-x86_64.zip"
LINUX_BUNDLE_ASSET = "fractalpus-ghost-hands-linux-x86_64.tar.gz"
MACOS_ARM64_BUNDLE_ASSET = "fractalpus-ghost-hands-macos-arm64.tar.gz"
MACOS_X86_64_BUNDLE_ASSET = "fractalpus-ghost-hands-macos-x86_64.tar.gz"
WINDOWS_STANDALONE_ASSETS: tuple[str, ...] = (
    "ghost-hands-cli-windows-x86_64.exe",
    "ghost-handsd-windows-x86_64.exe",
)
LINUX_STANDALONE_ASSETS: tuple[str, ...] = (
    "ghost-hands-cli-linux-x86_64",
    "ghost-handsd-linux-x86_64",
)
MACOS_ARM64_STANDALONE_ASSETS: tuple[str, ...] = (
    "ghost-hands-cli-macos-arm64",
    "ghost-handsd-macos-arm64",
)
LEGACY_WINDOWS_STANDALONE_ASSETS: tuple[str, ...] = (
    "ghost_hands_cli-windows-x86_64.exe",
    "daemon-windows-x86_64.exe",
)
CHECKSUMS_ASSET = "SHA256SUMS.txt"
EXPECTED_WINDOWS_BINARIES: tuple[str, ...] = ("ghost-hands-cli.exe", "ghost-handsd.exe")
EXPECTED_POSIX_BINARIES: tuple[str, ...] = ("ghost-hands-cli", "ghost-handsd")
BINARY_CHECKSUM_ALIASES: dict[str, tuple[str, ...]] = {
    "ghost-hands-cli.exe": (
        "ghost-hands-cli.exe",
        "ghost-hands-cli-windows-x86_64.exe",
        "ghost_hands_cli.exe",
        "ghost_hands_cli-windows-x86_64.exe",
    ),
    "ghost-handsd.exe": (
        "ghost-handsd.exe",
        "ghost-handsd-windows-x86_64.exe",
        "ghost-hands-daemon.exe",
        "daemon-windows-x86_64.exe",
    ),
    "ghost-hands-cli": (
        "ghost-hands-cli",
        "ghost-hands-cli-linux-x86_64",
        "ghost-hands-cli-macos-arm64",
        "ghost-hands-cli-macos-x86_64",
        "ghost_hands_cli",
    ),
    "ghost-handsd": (
        "ghost-handsd",
        "ghost-handsd-linux-x86_64",
        "ghost-handsd-macos-arm64",
        "ghost-handsd-macos-x86_64",
        "daemon",
    ),
}
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)

RECEIPT_FILENAME = "install_receipt.json"
_MAX_REDIRECTS = 5
_CHUNK_SIZE = 65536
_UNIX_FILE_TYPE_MASK = 0o170000
_UNIX_REGULAR_FILE = 0o100000
_UNIX_SYMLINK = 0o120000
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256SUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+\*?(.+)$")
_SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class BinaryInstallerError(RuntimeError):
    """Base error raised for binary installer failures."""


class UnsafeDownloadURLError(BinaryInstallerError):
    """Raised when a download or redirect URL fails strict allowlist checks."""


class ChecksumVerificationError(BinaryInstallerError):
    """Raised when checksum parsing or SHA-256 verification fails."""


class UnsafeArchiveError(BinaryInstallerError):
    """Raised when a release archive is malformed or contains unsafe entries."""


def _has_control_or_whitespace(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value)


def validate_download_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
) -> str:
    """Validate that ``url`` is an HTTPS URL targeting an allowlisted host."""
    if not isinstance(url, str) or not url:
        raise UnsafeDownloadURLError("Download URL must be a non-empty string.")
    if _has_control_or_whitespace(url):
        raise UnsafeDownloadURLError(
            "Download URL must not contain whitespace or control characters."
        )
    if "\\" in url:
        raise UnsafeDownloadURLError("Download URL must not contain backslashes.")

    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise UnsafeDownloadURLError(
            f"Download URL must use https scheme, got {parsed.scheme!r}."
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UnsafeDownloadURLError("Download URL must not contain userinfo.")

    host = parsed.hostname
    if not host:
        raise UnsafeDownloadURLError("Download URL must include a hostname.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeDownloadURLError(f"Download URL has invalid port: {exc}") from exc
    if port not in (None, 443):
        raise UnsafeDownloadURLError(
            f"Download URL must use default HTTPS port 443, got {port}."
        )

    lowered_host = host.lower()
    try:
        ipaddress.ip_address(lowered_host)
    except ValueError:
        pass
    else:
        raise UnsafeDownloadURLError(
            f"Download URL must not use an IP literal host: {host!r}."
        )

    normalized_allowed = {h.lower() for h in allowed_hosts}
    if lowered_host not in normalized_allowed:
        raise UnsafeDownloadURLError(
            f"Download host {lowered_host!r} is not in the allowlist."
        )
    return url


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce URL allowlisting and depth limits on every HTTP redirect."""

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
        max_redirects: int = _MAX_REDIRECTS,
    ) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._max_redirects = max_redirects

    def _validate_redirect(
        self,
        req: urllib.request.Request,
        headers: Any,
        newurl: str,
    ) -> str:
        raw_location = None
        if headers is not None and hasattr(headers, "get"):
            raw_location = headers.get("Location") or headers.get("location")
        candidate = raw_location if isinstance(raw_location, str) and raw_location else newurl
        resolved = urllib.parse.urljoin(req.full_url, candidate)
        return validate_download_url(resolved, allowed_hosts=self._allowed_hosts)

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        count = int(getattr(req, "_fractalpus_redirect_count", 0)) + 1
        if count > self._max_redirects:
            raise UnsafeDownloadURLError(
                f"Exceeded maximum redirect depth of {self._max_redirects}."
            )
        safe_url = self._validate_redirect(req, headers, newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, safe_url)
        if new_req is not None:
            new_req._fractalpus_redirect_count = count
        return new_req


def _build_safe_https_opener(
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
    max_redirects: int = _MAX_REDIRECTS,
) -> urllib.request.OpenerDirector:
    """Construct an opener that supports only HTTPS and allowlisted redirects."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    opener.add_handler(
        _AllowlistedRedirectHandler(
            allowed_hosts=allowed_hosts,
            max_redirects=max_redirects,
        )
    )
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


def _default_fetch(
    url: str,
    *,
    timeout: float,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
) -> bytes:
    safe_url = validate_download_url(url, allowed_hosts=allowed_hosts)
    opener = _build_safe_https_opener(allowed_hosts=allowed_hosts)
    request = urllib.request.Request(
        safe_url,
        headers={"User-Agent": "fractalpus-binary-installer/1.0"},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    except UnsafeDownloadURLError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
        raise BinaryInstallerError(f"Failed to download {safe_url}: {exc}") from exc


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` content into ``{filename: lowercase_sha256}``."""
    if not isinstance(text, str):
        raise ChecksumVerificationError("SHA256SUMS content must be a string.")

    entries: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SHA256SUM_LINE_RE.match(raw_line.rstrip("\r\n"))
        if match is None:
            raise ChecksumVerificationError(
                f"Malformed SHA256SUMS line {line_no}: {raw_line!r}"
            )
        digest = match.group(1).lower()
        filename = match.group(2)
        if not filename or not filename.strip():
            raise ChecksumVerificationError(
                f"Empty filename in SHA256SUMS line {line_no}."
            )
        if filename in entries and entries[filename] != digest:
            raise ChecksumVerificationError(
                f"Conflicting duplicate checksum entry for {filename!r}."
            )
        entries[filename] = digest
    return entries


def verify_sha256_bytes(data: bytes, expected_hex: str) -> tuple[bool, str]:
    """Verify ``data`` against a 64-character hex SHA-256 digest."""
    if not isinstance(expected_hex, str):
        raise ChecksumVerificationError("Expected SHA-256 digest must be a string.")
    cleaned = expected_hex.strip()
    if _HEX64_RE.fullmatch(cleaned) is None:
        raise ChecksumVerificationError(
            f"Expected SHA-256 digest must be 64 hex characters, got {expected_hex!r}."
        )
    actual_hex = hashlib.sha256(data).hexdigest().lower()
    matched = hmac.compare_digest(actual_hex, cleaned.lower())
    return matched, actual_hex


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def default_install_dir(
    *,
    os_name: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the default per-user directory for installed Ghost Hands binaries."""
    effective_os = (os_name or os.name).lower()
    effective_env = env if env is not None else os.environ
    effective_home = Path(home) if home is not None else Path.home()

    if effective_os in {"nt", "win32", "windows"}:
        local_appdata = effective_env.get("LOCALAPPDATA", "")
        if local_appdata:
            return Path(local_appdata) / "fractalpus" / "bin"
        return effective_home / "AppData" / "Local" / "fractalpus" / "bin"

    xdg_data_home = effective_env.get("XDG_DATA_HOME", "")
    if xdg_data_home and PurePosixPath(xdg_data_home).is_absolute():
        return Path(xdg_data_home) / "fractalpus" / "bin"
    return effective_home / ".local" / "share" / "fractalpus" / "bin"


def resolve_platform_support(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> dict[str, Any]:
    """Check whether prebuilt Ghost Hands binaries are supported on this platform."""
    plat = (sys_platform if sys_platform is not None else sys.platform).lower()
    arch = (machine if machine is not None else platform.machine()).lower()

    if plat.startswith("win") and arch in {"amd64", "x86_64", "x64"}:
        return {
            "supported": True,
            "status": "supported",
            "platform": plat,
            "machine": arch,
            "asset_name": WINDOWS_BUNDLE_ASSET,
            "binaries": list(EXPECTED_WINDOWS_BINARIES),
            "reason": None,
        }

    if plat.startswith("linux") and arch in {"amd64", "x86_64", "x64"}:
        return {
            "supported": True,
            "status": "supported",
            "platform": plat,
            "machine": arch,
            "asset_name": LINUX_BUNDLE_ASSET,
            "binaries": list(EXPECTED_POSIX_BINARIES),
            "reason": None,
        }

    if plat == "darwin" and arch in {"arm64", "aarch64"}:
        return {
            "supported": True,
            "status": "supported",
            "platform": plat,
            "machine": arch,
            "asset_name": MACOS_ARM64_BUNDLE_ASSET,
            "binaries": list(EXPECTED_POSIX_BINARIES),
            "reason": None,
        }

    if plat == "darwin" and arch in {"amd64", "x86_64", "x64"}:
        return {
            "supported": True,
            "status": "supported",
            "platform": plat,
            "machine": arch,
            "asset_name": MACOS_X86_64_BUNDLE_ASSET,
            "binaries": list(EXPECTED_POSIX_BINARIES),
            "reason": None,
        }

    return {
        "supported": False,
        "status": "unsupported_platform",
        "platform": plat,
        "machine": arch,
        "asset_name": None,
        "binaries": [],
        "reason": (
            f"No prebuilt Ghost Hands release archive is available for "
            f"{plat}/{arch}."
        ),
        "fallback_hint": (
            "Install on a supported prebuilt release target "
            "(windows/x86_64, linux/x86_64, darwin/arm64, or darwin/x86_64) "
            "or attach a SHA-256-verified release archive for this platform."
        ),
    }


def normalize_release_tag(version: str) -> str:
    """Validate and normalize a strict SemVer release tag (``vX.Y.Z``)."""
    if not isinstance(version, str) or not version:
        raise ValueError("Release version must be a non-empty string.")
    if _has_control_or_whitespace(version):
        raise ValueError(f"Release version must not contain whitespace: {version!r}")
    clean = version.removeprefix("v")
    if _SEMVER_RE.fullmatch(clean) is None:
        raise ValueError(
            f"Release version must be strict SemVer (X.Y.Z or vX.Y.Z), got {version!r}."
        )
    return f"v{clean}"


def _validate_repo(repo: str) -> str:
    if (
        not isinstance(repo, str)
        or not repo
        or _has_control_or_whitespace(repo)
        or ".." in repo
        or _REPO_RE.fullmatch(repo) is None
    ):
        raise ValueError(f"Invalid GitHub repository identifier: {repo!r}")
    return repo


def _validate_asset_name(asset_name: str) -> str:
    if (
        not isinstance(asset_name, str)
        or not asset_name
        or _has_control_or_whitespace(asset_name)
        or "/" in asset_name
        or "\\" in asset_name
        or ".." in asset_name
    ):
        raise ValueError(f"Invalid release asset name: {asset_name!r}")
    return asset_name


def resolve_release_asset_urls(
    version: str | None = None,
    *,
    repo: str = DEFAULT_GITHUB_REPO,
    asset_name: str = WINDOWS_BUNDLE_ASSET,
    checksums_asset: str = CHECKSUMS_ASSET,
    fetcher: Callable[[str], bytes] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Resolve and validate release download and checksum URLs."""
    validated_repo = _validate_repo(repo)
    validated_asset = _validate_asset_name(asset_name)
    validated_checksums_asset = _validate_asset_name(checksums_asset)

    if version is None or (isinstance(version, str) and version.strip().lower() == "latest"):
        latest_url = validate_download_url(
            f"https://api.github.com/repos/{validated_repo}/releases/latest"
        )
        fetch_fn = fetcher if fetcher is not None else lambda u: _default_fetch(u, timeout=timeout)
        raw_payload = fetch_fn(latest_url)
        try:
            payload = json.loads(raw_payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BinaryInstallerError(
                f"Failed to parse latest release metadata JSON: {exc}"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("tag_name"), str):
            raise BinaryInstallerError(
                "Latest release metadata is missing a valid string 'tag_name'."
            )
        tag = normalize_release_tag(payload["tag_name"])
    else:
        tag = normalize_release_tag(version)

    asset_url = validate_download_url(
        f"https://github.com/{validated_repo}/releases/download/{tag}/{validated_asset}"
    )
    checksums_url = validate_download_url(
        f"https://github.com/{validated_repo}/releases/download/{tag}/{validated_checksums_asset}"
    )
    return {
        "repo": validated_repo,
        "tag": tag,
        "version": tag.lstrip("v"),
        "asset_name": validated_asset,
        "asset_url": asset_url,
        "checksums_url": checksums_url,
    }


def _validate_archive_members(
    zf: zipfile.ZipFile,
    *,
    expected_names: Sequence[str],
    max_uncompressed_bytes: int,
) -> list[zipfile.ZipInfo]:
    expected_set = set(expected_names)
    seen: set[str] = set()
    declared_total = 0
    selected: list[zipfile.ZipInfo] = []

    for info in zf.infolist():
        name = info.filename
        if not name:
            raise UnsafeArchiveError("Archive contains an empty member name.")
        if "\x00" in name:
            raise UnsafeArchiveError(f"Archive member contains NUL byte: {name!r}")
        if info.is_dir():
            raise UnsafeArchiveError(f"Archive must not contain directories: {name!r}")
        if name.startswith(("/", "\\")):
            raise UnsafeArchiveError(f"Archive member uses an absolute path: {name!r}")
        if ":" in name:
            raise UnsafeArchiveError(f"Archive member contains a drive/colon prefix: {name!r}")
        if "/" in name or "\\" in name:
            raise UnsafeArchiveError(f"Archive member must be at archive root: {name!r}")
        if name == ".." or ".." in name.split("/"):
            raise UnsafeArchiveError(f"Archive member contains traversal segment: {name!r}")
        if name in seen:
            raise UnsafeArchiveError(f"Archive contains duplicate member: {name!r}")

        unix_mode = (info.external_attr >> 16) & _UNIX_FILE_TYPE_MASK
        if unix_mode == _UNIX_SYMLINK:
            raise UnsafeArchiveError(f"Archive member is a symlink: {name!r}")
        if unix_mode not in (0, _UNIX_REGULAR_FILE):
            raise UnsafeArchiveError(
                f"Archive member has non-regular Unix file mode {oct(unix_mode)}: {name!r}"
            )

        if name not in expected_set:
            raise UnsafeArchiveError(f"Archive contains unexpected member: {name!r}")

        if info.file_size < 0:
            raise UnsafeArchiveError(f"Archive member has negative size: {name!r}")
        declared_total += info.file_size
        if declared_total > max_uncompressed_bytes:
            raise UnsafeArchiveError(
                f"Archive uncompressed size exceeds limit ({max_uncompressed_bytes} bytes)."
            )

        seen.add(name)
        selected.append(info)

    missing = [name for name in expected_names if name not in seen]
    if missing:
        raise UnsafeArchiveError(f"Archive is missing expected binaries: {missing}")

    return selected


def _fsync_dir_best_effort(directory: Path) -> None:
    """Best-effort fsync of a parent directory on platforms that support it."""
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _resolve_expected_binary_hashes(
    sums: Mapping[str, str],
    expected_names: Sequence[str],
) -> dict[str, str]:
    """Extract per-binary SHA-256 digests from ``SHA256SUMS.txt`` entries."""
    resolved: dict[str, str] = {}
    for name in expected_names:
        aliases = BINARY_CHECKSUM_ALIASES.get(name, (name,))
        matched_digests: list[tuple[str, str]] = []
        for alias in aliases:
            digest = sums.get(alias)
            if digest is not None:
                cleaned = digest.strip().lower()
                if _HEX64_RE.fullmatch(cleaned) is None:
                    raise ChecksumVerificationError(
                        f"Expected SHA-256 digest for {alias!r} must be 64 hex characters, got {digest!r}."
                    )
                matched_digests.append((alias, cleaned))
        if not matched_digests:
            continue
        first_alias, first_digest = matched_digests[0]
        for alias, digest in matched_digests[1:]:
            if not hmac.compare_digest(first_digest, digest):
                raise ChecksumVerificationError(
                    f"Conflicting SHA-256 entries for {name} in {CHECKSUMS_ASSET}: "
                    f"{first_alias}={first_digest} vs {alias}={digest}."
                )
        resolved[name] = first_digest
    return resolved


def safe_extract_gzip_binary(
    gz_path: Path | str,
    dest_path: Path | str,
    *,
    max_uncompressed_bytes: int = 128 * 1024 * 1024,
    chmod_executable: bool = True,
) -> Path:
    """Decompress a single gzipped binary atomically with a strict size cap."""
    if max_uncompressed_bytes <= 0:
        raise UnsafeArchiveError(
            f"max_uncompressed_bytes must be positive, got {max_uncompressed_bytes}."
        )

    gz = Path(gz_path)
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".tmp",
        dir=str(dest.parent),
    )
    tmp_path = Path(tmp_name)
    total_written = 0
    try:
        try:
            with os.fdopen(fd, "wb") as out_handle:
                with gzip.open(gz, "rb") as in_handle:
                    while True:
                        chunk = in_handle.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_uncompressed_bytes:
                            raise UnsafeArchiveError(
                                f"Gzip uncompressed size exceeds limit ({max_uncompressed_bytes} bytes)."
                            )
                        out_handle.write(chunk)
                out_handle.flush()
                os.fsync(out_handle.fileno())
        except UnsafeArchiveError:
            raise
        except (gzip.BadGzipFile, EOFError, zlib.error, OSError) as exc:
            raise UnsafeArchiveError(f"Invalid gzip archive {gz}: {exc}") from exc

        if chmod_executable and os.name != "nt":
            os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, dest)
        _fsync_dir_best_effort(dest.parent)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return dest


def _validate_tar_members(
    tf: tarfile.TarFile,
    *,
    expected_names: Sequence[str],
    max_uncompressed_bytes: int,
) -> list[tarfile.TarInfo]:
    expected_set = set(expected_names)
    seen: set[str] = set()
    declared_total = 0
    selected: list[tarfile.TarInfo] = []

    for info in tf.getmembers():
        name = info.name
        if not name:
            raise UnsafeArchiveError("Archive contains an empty member name.")
        if "\x00" in name:
            raise UnsafeArchiveError(f"Archive member contains NUL byte: {name!r}")
        if info.isdir():
            raise UnsafeArchiveError(f"Archive must not contain directories: {name!r}")
        if name.startswith(("/", "\\")):
            raise UnsafeArchiveError(f"Archive member uses an absolute path: {name!r}")
        if ":" in name:
            raise UnsafeArchiveError(f"Archive member contains a drive/colon prefix: {name!r}")
        if "/" in name or "\\" in name:
            raise UnsafeArchiveError(f"Archive member must be at archive root: {name!r}")
        if name == ".." or ".." in name.split("/"):
            raise UnsafeArchiveError(f"Archive member contains traversal segment: {name!r}")
        if name in seen:
            raise UnsafeArchiveError(f"Archive contains duplicate member: {name!r}")
        if info.issym():
            raise UnsafeArchiveError(f"Archive member is a symlink: {name!r}")
        if info.islnk():
            raise UnsafeArchiveError(f"Archive member is a hardlink: {name!r}")
        if not info.isreg():
            raise UnsafeArchiveError(
                f"Archive member has non-regular tar type {info.type!r}: {name!r}"
            )
        if name not in expected_set:
            raise UnsafeArchiveError(f"Archive contains unexpected member: {name!r}")
        if info.size < 0:
            raise UnsafeArchiveError(f"Archive member has negative size: {name!r}")
        declared_total += info.size
        if declared_total > max_uncompressed_bytes:
            raise UnsafeArchiveError(
                f"Archive uncompressed size exceeds limit ({max_uncompressed_bytes} bytes)."
            )
        seen.add(name)
        selected.append(info)

    missing = [name for name in expected_names if name not in seen]
    if missing:
        raise UnsafeArchiveError(f"Archive is missing expected binaries: {missing}")

    return selected


def safe_extract_tar_gz_binaries(
    tar_bytes: bytes,
    target_dir: Path,
    *,
    expected_names: Sequence[str] = EXPECTED_POSIX_BINARIES,
    expected_hashes: Mapping[str, str] | None = None,
    max_uncompressed_bytes: int = 256 * 1024 * 1024,
    chmod_executable: bool = True,
) -> list[Path]:
    """Validate and atomically extract expected binaries from ``tar_bytes`` (``.tar.gz``)."""
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            return _extract_validated_tar_members(
                tf,
                target_dir,
                expected_names=expected_names,
                expected_hashes=expected_hashes,
                max_uncompressed_bytes=max_uncompressed_bytes,
                chmod_executable=chmod_executable,
            )
    except (tarfile.TarError, EOFError, zlib.error, OSError, ValueError) as exc:
        raise UnsafeArchiveError(f"Invalid tar.gz archive: {exc}") from exc


def _extract_validated_tar_members(
    tf: tarfile.TarFile,
    target_dir: Path,
    *,
    expected_names: Sequence[str],
    expected_hashes: Mapping[str, str] | None,
    max_uncompressed_bytes: int,
    chmod_executable: bool,
) -> list[Path]:
    members = _validate_tar_members(
        tf,
        expected_names=expected_names,
        max_uncompressed_bytes=max_uncompressed_bytes,
    )
    dest = Path(target_dir)
    dest.mkdir(parents=True, exist_ok=True)

    temp_triples: list[tuple[Path, Path, str]] = []
    actual_total = 0
    try:
        for info in members:
            in_handle = tf.extractfile(info)
            if in_handle is None:
                raise UnsafeArchiveError(
                    f"Archive member is unreadable as a regular file: {info.name!r}"
                )
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{info.name}.",
                suffix=".tmp",
                dir=str(dest),
            )
            tmp_path = Path(tmp_name)
            hasher = hashlib.sha256()
            try:
                with os.fdopen(fd, "wb") as out_handle, in_handle:
                    while True:
                        chunk = in_handle.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > max_uncompressed_bytes:
                            raise UnsafeArchiveError(
                                f"Actual extracted size exceeds limit ({max_uncompressed_bytes} bytes)."
                            )
                        hasher.update(chunk)
                        out_handle.write(chunk)
                    out_handle.flush()
                    os.fsync(out_handle.fileno())
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            temp_triples.append((tmp_path, dest / info.name, hasher.hexdigest().lower()))

        if expected_hashes:
            for _tmp_path, final_path, extracted_hex in temp_triples:
                expected_hex = expected_hashes.get(final_path.name)
                if expected_hex is None:
                    continue
                cleaned = expected_hex.strip().lower()
                if _HEX64_RE.fullmatch(cleaned) is None:
                    raise ChecksumVerificationError(
                        f"Expected SHA-256 digest for {final_path.name!r} must be 64 hex characters, "
                        f"got {expected_hex!r}."
                    )
                if not hmac.compare_digest(extracted_hex, cleaned):
                    raise ChecksumVerificationError(
                        f"SHA-256 mismatch for extracted binary {final_path.name}: "
                        f"expected {cleaned}, got {extracted_hex}."
                    )

        for tmp_path, final_path, _extracted_hex in temp_triples:
            if chmod_executable and os.name != "nt":
                os.chmod(tmp_path, 0o755)
            os.replace(tmp_path, final_path)
        _fsync_dir_best_effort(dest)
        temp_triples.clear()
    finally:
        for tmp_path, _final_path, _extracted_hex in temp_triples:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return [dest / name for name in expected_names]


def safe_extract_binaries(
    zip_bytes: bytes,
    target_dir: Path,
    *,
    expected_names: Sequence[str] = EXPECTED_WINDOWS_BINARIES,
    expected_hashes: Mapping[str, str] | None = None,
    max_uncompressed_bytes: int = 256 * 1024 * 1024,
    chmod_executable: bool = True,
    archive_name: str | None = None,
) -> list[Path]:
    """Validate and atomically extract expected binaries from ``.zip`` or ``.tar.gz`` bytes."""
    lower_name = (archive_name or "").lower()
    if lower_name.endswith((".tar.gz", ".tgz")) or (
        not lower_name and zip_bytes.startswith(b"\x1f\x8b")
    ):
        return safe_extract_tar_gz_binaries(
            zip_bytes,
            target_dir,
            expected_names=expected_names,
            expected_hashes=expected_hashes,
            max_uncompressed_bytes=max_uncompressed_bytes,
            chmod_executable=chmod_executable,
        )
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise UnsafeArchiveError(f"Invalid zip archive: {exc}") from exc

    with zf:
        members = _validate_archive_members(
            zf,
            expected_names=expected_names,
            max_uncompressed_bytes=max_uncompressed_bytes,
        )
        dest = Path(target_dir)
        dest.mkdir(parents=True, exist_ok=True)

        temp_triples: list[tuple[Path, Path, str]] = []
        actual_total = 0
        try:
            for info in members:
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{info.filename}.",
                    suffix=".tmp",
                    dir=str(dest),
                )
                tmp_path = Path(tmp_name)
                hasher = hashlib.sha256()
                try:
                    with os.fdopen(fd, "wb") as out_handle, zf.open(info, "r") as in_handle:
                        while True:
                            chunk = in_handle.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            actual_total += len(chunk)
                            if actual_total > max_uncompressed_bytes:
                                raise UnsafeArchiveError(
                                    f"Actual extracted size exceeds limit ({max_uncompressed_bytes} bytes)."
                                )
                            hasher.update(chunk)
                            out_handle.write(chunk)
                        out_handle.flush()
                        os.fsync(out_handle.fileno())
                except Exception:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                temp_triples.append((tmp_path, dest / info.filename, hasher.hexdigest().lower()))

            if expected_hashes:
                for _tmp_path, final_path, extracted_hex in temp_triples:
                    expected_hex = expected_hashes.get(final_path.name)
                    if expected_hex is None:
                        continue
                    cleaned = expected_hex.strip().lower()
                    if _HEX64_RE.fullmatch(cleaned) is None:
                        raise ChecksumVerificationError(
                            f"Expected SHA-256 digest for {final_path.name!r} must be 64 hex characters, "
                            f"got {expected_hex!r}."
                        )
                    if not hmac.compare_digest(extracted_hex, cleaned):
                        raise ChecksumVerificationError(
                            f"SHA-256 mismatch for extracted binary {final_path.name}: "
                            f"expected {cleaned}, got {extracted_hex}."
                        )

            for tmp_path, final_path, _extracted_hex in temp_triples:
                if chmod_executable and os.name != "nt":
                    os.chmod(tmp_path, 0o755)
                os.replace(tmp_path, final_path)
            _fsync_dir_best_effort(dest)
            temp_triples.clear()
        finally:
            for tmp_path, _final_path, _extracted_hex in temp_triples:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    return [dest / name for name in expected_names]


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _fsync_dir_best_effort(path.parent)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _emit_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except ImportError:
        return None
    organ_id = "fractalpus.ghost_hands.binary_installer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def verify_installed_binaries(
    target_dir: Path | str | None = None,
    *,
    expected_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Inspect installed binaries and cross-check ``install_receipt.json``."""
    dest = Path(target_dir).resolve() if target_dir is not None else default_install_dir()
    if expected_names is None:
        support = resolve_platform_support()
        effective_expected: tuple[str, ...] = tuple(
            support["binaries"] if support["supported"] else EXPECTED_WINDOWS_BINARIES
        )
    else:
        effective_expected = tuple(expected_names)
    present: list[str] = []
    missing: list[str] = []
    hashes: dict[str, str] = {}

    for name in effective_expected:
        candidate = dest / name
        if candidate.is_file():
            present.append(name)
            hashes[name] = _sha256_file(candidate)
        else:
            missing.append(name)

    receipt: dict[str, Any] | None = None
    receipt_path = dest / RECEIPT_FILENAME
    if receipt_path.is_file():
        try:
            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                receipt = loaded
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            receipt = None

    ok = len(missing) == 0
    if ok and receipt is not None and isinstance(receipt.get("binaries"), dict):
        recorded_binaries = receipt["binaries"]
        for name in effective_expected:
            recorded_hash = recorded_binaries.get(name)
            if not isinstance(recorded_hash, str) or _HEX64_RE.fullmatch(recorded_hash.strip()) is None:
                ok = False
                break
            if not hmac.compare_digest(hashes[name], recorded_hash.strip().lower()):
                ok = False
                break

    _emit_decision_effect(
        action="verify_installed_binaries",
        consumer_id="ghost_hands.binary_verify_consumer",
        activation_mechanism="fractalpus/ghost_hands/binary_installer.py:verify_installed_binaries",
        before="unverified",
        after=f"ok={ok}:present={len(present)}:missing={len(missing)}",
        receipt_id=f"bin_verify:{len(present)}:{len(missing)}",
        effective=bool(ok),
    )

    return {
        "ok": ok,
        "install_dir": str(dest),
        "present": present,
        "missing": missing,
        "hashes": hashes,
        "receipt": receipt,
    }


def install_ghost_hands_binaries(
    *,
    version: str | None = None,
    target_dir: Path | str | None = None,
    repo: str = DEFAULT_GITHUB_REPO,
    checksums_asset: str = CHECKSUMS_ASSET,
    dry_run: bool = False,
    force: bool = False,
    fetcher: Callable[[str], bytes] | None = None,
    sys_platform: str | None = None,
    machine: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download, verify, and atomically install prebuilt Ghost Hands binaries."""
    support = resolve_platform_support(sys_platform=sys_platform, machine=machine)
    if not support["supported"]:
        _emit_decision_effect(
            action="install_ghost_hands_binaries",
            consumer_id="ghost_hands.binary_install_consumer",
            activation_mechanism="fractalpus/ghost_hands/binary_installer.py:install_ghost_hands_binaries",
            before="uninstalled",
            after="unsupported_platform",
            receipt_id=f"gh_install:{support['platform']}:{support['machine']}:unsupported",
            effective=False,
            provenance="live_execution",
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "supported": False,
            "status": "unsupported_platform",
            "platform": support["platform"],
            "machine": support["machine"],
            "reason": support["reason"],
            "fallback_hint": support["fallback_hint"],
        }

    expected_binaries = tuple(support["binaries"])
    asset_name = str(support["asset_name"])
    dest = Path(target_dir).resolve() if target_dir is not None else default_install_dir()
    validated_checksums_asset = _validate_asset_name(checksums_asset)
    resolved = resolve_release_asset_urls(
        version=version,
        repo=repo,
        asset_name=asset_name,
        checksums_asset=validated_checksums_asset,
        fetcher=fetcher,
        timeout=timeout,
    )

    if dry_run:
        _emit_decision_effect(
            action="install_ghost_hands_binaries",
            consumer_id="ghost_hands.binary_install_consumer",
            activation_mechanism="fractalpus/ghost_hands/binary_installer.py:install_ghost_hands_binaries",
            before="uninstalled",
            after=f"dry_run:{resolved['tag']}",
            receipt_id=f"gh_install_dry:{resolved['tag']}",
            effective=False,
            provenance="dry_run",
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "supported": True,
            "status": "dry_run",
            "dry_run": True,
            "repo": resolved["repo"],
            "tag": resolved["tag"],
            "version": resolved["version"],
            "asset_name": resolved["asset_name"],
            "asset_url": resolved["asset_url"],
            "checksums_url": resolved["checksums_url"],
            "install_dir": str(dest),
            "expected_binaries": list(expected_binaries),
        }

    if not force:
        existing = verify_installed_binaries(dest, expected_names=expected_binaries)
        receipt = existing.get("receipt")
        if (
            existing["ok"]
            and isinstance(receipt, dict)
            and receipt.get("tag") == resolved["tag"]
            and receipt.get("repo") == resolved["repo"]
        ):
            return_already = {
                "schema_version": SCHEMA_VERSION,
                "ok": True,
                "supported": True,
                "status": "already_installed",
                "dry_run": False,
                "repo": resolved["repo"],
                "tag": resolved["tag"],
                "version": resolved["version"],
                "asset_name": resolved["asset_name"],
                "sha256": receipt.get("asset_sha256"),
                "verified_sha256": True,
                "install_dir": str(dest),
                "installed_files": [str(dest / name) for name in expected_binaries],
                "receipt_path": str(dest / RECEIPT_FILENAME),
            }
            _emit_decision_effect(
                action="install_ghost_hands_binaries",
                consumer_id="ghost_hands.binary_install_consumer",
                activation_mechanism="fractalpus/ghost_hands/binary_installer.py:install_ghost_hands_binaries",
                before="present",
                after=f"already_installed:{resolved['tag']}",
                receipt_id=f"gh_install:{resolved['tag']}",
                effective=True,
                provenance="live_execution",
            )
            return return_already

    checksums_url = validate_download_url(resolved["checksums_url"])
    asset_url = validate_download_url(resolved["asset_url"])
    fetch_fn = fetcher if fetcher is not None else lambda u: _default_fetch(u, timeout=timeout)

    raw_checksums = fetch_fn(checksums_url)
    try:
        checksums_text = raw_checksums.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ChecksumVerificationError(
            f"{validated_checksums_asset} is not valid UTF-8: {exc}"
        ) from exc

    sums = parse_sha256sums(checksums_text)
    expected_hex = sums.get(resolved["asset_name"])
    if expected_hex is None:
        raise ChecksumVerificationError(
            f"Asset {resolved['asset_name']!r} not found in {validated_checksums_asset}."
        )

    zip_bytes = fetch_fn(asset_url)
    matched, actual_hex = verify_sha256_bytes(zip_bytes, expected_hex)
    if not matched:
        raise ChecksumVerificationError(
            f"SHA-256 mismatch for {resolved['asset_name']}: "
            f"expected {expected_hex}, got {actual_hex}."
        )

    expected_binary_hashes = _resolve_expected_binary_hashes(
        sums,
        expected_binaries,
    )
    installed_paths = safe_extract_binaries(
        zip_bytes,
        dest,
        expected_names=expected_binaries,
        expected_hashes=expected_binary_hashes,
        chmod_executable=True,
        archive_name=resolved["asset_name"],
    )
    binary_hashes = {path.name: _sha256_file(path) for path in installed_paths}
    for name, expected_bin_hex in expected_binary_hashes.items():
        actual_bin_hex = binary_hashes.get(name, "")
        if not hmac.compare_digest(actual_bin_hex, expected_bin_hex):
            raise ChecksumVerificationError(
                f"Post-install SHA-256 mismatch for {name}: "
                f"expected {expected_bin_hex}, got {actual_bin_hex}."
            )
    receipt_path = dest / RECEIPT_FILENAME
    receipt_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo": resolved["repo"],
        "tag": resolved["tag"],
        "version": resolved["version"],
        "asset_name": resolved["asset_name"],
        "asset_sha256": actual_hex,
        "binaries": binary_hashes,
        "installed_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_json_atomic(receipt_path, receipt_payload)

    _emit_decision_effect(
        action="install_ghost_hands_binaries",
        consumer_id="ghost_hands.binary_install_consumer",
        activation_mechanism="fractalpus/ghost_hands/binary_installer.py:install_ghost_hands_binaries",
        before="uninstalled",
        after=f"installed:{resolved['tag']}",
        receipt_id=f"gh_install:{resolved['tag']}:{actual_hex[:12]}",
        effective=True,
        provenance="live_execution",
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "supported": True,
        "status": "installed",
        "dry_run": False,
        "repo": resolved["repo"],
        "tag": resolved["tag"],
        "version": resolved["version"],
        "asset_name": resolved["asset_name"],
        "sha256": actual_hex,
        "verified_sha256": True,
        "install_dir": str(dest),
        "installed_files": [str(path) for path in installed_paths],
        "receipt_path": str(receipt_path),
    }


def verify_release_binary_manifest(
    dist_dir: Path | str,
    *,
    required: bool = False,
) -> dict[str, Any]:
    """Inspect a release directory for Ghost Hands binary assets and verify checksums."""
    directory = Path(dist_dir)
    preferred_assets = (
        WINDOWS_BUNDLE_ASSET,
        *WINDOWS_STANDALONE_ASSETS,
        MACOS_ARM64_BUNDLE_ASSET,
        *MACOS_ARM64_STANDALONE_ASSETS,
        LINUX_BUNDLE_ASSET,
        *LINUX_STANDALONE_ASSETS,
    )
    legacy_assets = (LEGACY_WINDOWS_BUNDLE_ASSET, *LEGACY_WINDOWS_STANDALONE_ASSETS)
    candidate_assets = (*preferred_assets, *legacy_assets)
    assets: list[dict[str, Any]] = []
    errors: list[str] = []

    for asset_name in candidate_assets:
        candidate = directory / asset_name
        if candidate.is_file():
            assets.append(
                {
                    "name": asset_name,
                    "sha256": _sha256_file(candidate),
                    "size_bytes": candidate.stat().st_size,
                }
            )

    if required and not (
        (directory / WINDOWS_BUNDLE_ASSET).is_file()
        or (directory / LEGACY_WINDOWS_BUNDLE_ASSET).is_file()
    ):
        errors.append(f"Required release binary bundle missing: {WINDOWS_BUNDLE_ASSET}")

    verified_in_sha256sums = False
    sums_path = directory / CHECKSUMS_ASSET
    if sums_path.is_file():
        try:
            sums = parse_sha256sums(sums_path.read_text(encoding="utf-8"))
        except (ChecksumVerificationError, OSError, UnicodeDecodeError) as exc:
            errors.append(f"Failed to parse {CHECKSUMS_ASSET}: {exc}")
        else:
            all_verified = len(assets) > 0
            for entry in assets:
                name = entry["name"]
                expected_hex = sums.get(name)
                if expected_hex is None:
                    errors.append(f"Asset {name} is missing from {CHECKSUMS_ASSET}.")
                    all_verified = False
                elif not hmac.compare_digest(entry["sha256"], expected_hex):
                    errors.append(
                        f"SHA-256 mismatch for {name} in {CHECKSUMS_ASSET}: "
                        f"expected {expected_hex}, got {entry['sha256']}."
                    )
                    all_verified = False
            verified_in_sha256sums = all_verified

    _emit_decision_effect(
        action="verify_release_binary_manifest",
        consumer_id="ghost_hands.binary_manifest_consumer",
        activation_mechanism="fractalpus/ghost_hands/binary_installer.py:verify_release_binary_manifest",
        before="unverified_manifest",
        after=f"ok={len(errors) == 0}:assets={len(assets)}:verified={verified_in_sha256sums}",
        receipt_id=f"manifest_verify:{len(assets)}:{int(verified_in_sha256sums)}",
        effective=bool(len(errors) == 0 and len(assets) > 0),
    )

    return {
        "ok": len(errors) == 0,
        "present": len(assets) > 0,
        "assets": assets,
        "verified_in_sha256sums": verified_in_sha256sums,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.ghost_hands.binary_installer",
        description=(
            "Install or inspect SHA-256-verified prebuilt Ghost Hands release "
            "binaries (ghost-hands-cli and ghost-handsd) with zero cargo required."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--install",
        action="store_true",
        help="Download, SHA-256-verify, and install prebuilt Ghost Hands release binaries.",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Inspect installed Ghost Hands binaries and receipt integrity.",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Release version tag (e.g. v3.4.0) or 'latest'.",
    )
    parser.add_argument(
        "--target-dir",
        default=None,
        help="Override destination directory for binaries.",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_GITHUB_REPO,
        help=f"GitHub repository (default: {DEFAULT_GITHUB_REPO}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve URLs and target directory without downloading or writing files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and reinstall even if matching version is already installed.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python -m fractalpus.ghost_hands.binary_installer``."""
    args = _build_parser().parse_args(argv)
    try:
        if args.install:
            result = install_ghost_hands_binaries(
                version=args.version,
                target_dir=args.target_dir,
                repo=args.repo,
                dry_run=args.dry_run,
                force=args.force,
            )
        else:
            result = verify_installed_binaries(target_dir=args.target_dir)
    except (BinaryInstallerError, ValueError) as exc:
        error_payload = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(error_payload, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif args.install:
        print(f"status={result['status']} install_dir={result.get('install_dir', '')}")
    else:
        print(
            f"ok={result['ok']} install_dir={result['install_dir']} "
            f"present={','.join(result['present'])} missing={','.join(result['missing'])}"
        )
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
