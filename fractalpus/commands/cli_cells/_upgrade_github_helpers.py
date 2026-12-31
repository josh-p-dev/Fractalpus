"""GitHub release, ref-resolution, and pip-install helpers for Fractalpus upgrade."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _is_windows,
    find_plugin_root,
)
from fractalpus.upgrade_cells.canary_rollback import (
    parse_sha256sums,
    verify_artifact_sha256,
)

_DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_WIN_EXE_LOCK_HINT = (
    "Run 'python -m fractalpus upgrade --from-github ...' on Windows "
    "to avoid locking fractalpus.exe."
)
_PIP_RESOLVED_COMMIT_RE = re.compile(r"Resolved\s+\S+\s+to\s+commit\s+([0-9a-fA-F]{40})")
_WHEEL_ASSET_RE = re.compile(r"^fractalpus-[^-]+-py3-none-any\.whl$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LATEST_RELEASE_API_URL = "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest"


def _format_win_pip_lock_hint(detail: str) -> str:
    """Return an actionable hint if pip failed on Windows due to a locked fractalpus.exe."""
    if not _cli_attr("_is_windows", _is_windows)():
        return ""
    low = (detail or "").lower()
    is_lock = (
        "winerror 32" in low
        or "being used by another process" in low
        or "access is denied" in low
        or "winerror 5" in low
    )
    if is_lock and ("fractalpus.exe" in low or "winerror 32" in low):
        return _WIN_EXE_LOCK_HINT
    return ""


def _resolve_github_ref(repo_slug: str, ref: str, *, timeout: int = 10) -> dict[str, Any]:
    """Resolve a GitHub branch, tag, or commit SHA via GitHub API with git ls-remote fallback."""
    import urllib.error
    import urllib.parse
    import urllib.request

    urllib_mod = _cli_attr("urllib", None)
    url_req = getattr(urllib_mod, "request", urllib.request)
    url_parse = getattr(urllib_mod, "parse", urllib.parse)
    url_err = getattr(urllib_mod, "error", urllib.error)
    subproc = _cli_attr("subprocess", subprocess)

    repo_clean = repo_slug.strip()
    ref_clean = ref.strip()
    if not repo_clean or not ref_clean:
        return {
            "ok": False,
            "error": "repo_slug and ref must be non-empty",
            "repo": repo_clean,
            "ref": ref_clean,
            "commit_sha": None,
        }

    api_error = ""
    api_url = f"https://api.github.com/repos/{repo_clean}/commits/{url_parse.quote(ref_clean, safe='')}"
    req = url_req.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "fractalpus-cli",
        },
    )
    try:
        with url_req.urlopen(req, timeout=timeout) as resp:
            raw_body = resp.read().decode("utf-8")
        data = json.loads(raw_body)
        sha = str(data.get("sha") or "").strip() if isinstance(data, dict) else ""
        if _SHA_HEX_RE.match(sha):
            return {
                "ok": True,
                "repo": repo_clean,
                "ref": ref_clean,
                "commit_sha": sha.lower(),
                "source": "github_api",
            }
        api_error = "GitHub API response missing valid 40-char commit sha"
    except (url_err.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        api_error = str(exc)

    try:
        proc = subproc.run(
            ["git", "ls-remote", f"https://github.com/{repo_clean}.git", ref_clean],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "error": f"github_api: {api_error}; git_ls_remote: {exc}",
            "repo": repo_clean,
            "ref": ref_clean,
            "commit_sha": None,
        }

    if proc.returncode == 0:
        parsed_rows: list[tuple[str, str]] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and _SHA_HEX_RE.match(parts[0]):
                parsed_rows.append((parts[0].lower(), parts[1]))
        if parsed_rows:
            preferred = (
                f"refs/tags/{ref_clean}^{{}}",
                f"refs/heads/{ref_clean}",
                f"refs/tags/{ref_clean}",
                ref_clean,
            )
            chosen_sha = parsed_rows[0][0]
            for target_ref in preferred:
                for row_sha, row_ref in parsed_rows:
                    if row_ref == target_ref:
                        chosen_sha = row_sha
                        break
                else:
                    continue
                break
            return {
                "ok": True,
                "repo": repo_clean,
                "ref": ref_clean,
                "commit_sha": chosen_sha,
                "source": "git_ls_remote",
            }
        ls_detail = f"no matching ref {ref_clean!r}"
    else:
        ls_detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"

    return {
        "ok": False,
        "error": f"github_api: {api_error}; git_ls_remote: {ls_detail}",
        "repo": repo_clean,
        "ref": ref_clean,
        "commit_sha": None,
    }


def _extract_resolved_commit_sha(pip_detail: str) -> str | None:
    """Extract the 40-char commit SHA resolved by pip for a git+https install, if present."""
    matches = _PIP_RESOLVED_COMMIT_RE.findall(pip_detail or "")
    if not matches:
        return None
    return matches[-1].lower()


class _LockedTempDir:
    """Temporary directory wrapper that restores write bits before cleanup on Windows."""

    def __init__(self, prefix: str = "fractalpus-whl-") -> None:
        self.name: str = tempfile.mkdtemp(prefix=prefix)

    def cleanup(self) -> None:
        if not self.name or not os.path.exists(self.name):
            return
        for root, dirs, files in os.walk(self.name, topdown=False):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    os.chmod(fpath, 0o666)
                except OSError:
                    pass
            for dname in dirs:
                dpath = os.path.join(root, dname)
                try:
                    os.chmod(dpath, 0o777)
                except OSError:
                    pass
        try:
            os.chmod(self.name, 0o777)
        except OSError:
            pass
        shutil.rmtree(self.name, ignore_errors=True)

    def __enter__(self) -> _LockedTempDir:  # noqa: PYI034
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.cleanup()


def _pip_install_from_github(
    package_spec: str,
    *,
    force_reinstall: bool = False,
    expected_sha256: str = "",
    require_hashes_file: str | Path | None = None,
) -> tuple[bool, str]:
    """Install/upgrade Fractalpus from a GitHub VCS spec or verified wheel using the active Python."""
    subproc = _cli_attr("subprocess", subprocess)
    if expected_sha256 and package_spec and Path(package_spec).is_file():
        check = verify_artifact_sha256(package_spec, expected_sha256)
        if not check.get("ok"):
            return False, f"wheel_toctou_integrity_failed: {check['error']}"

    cmd = [sys.executable, "-m", "pip", "install", "--upgrade"]
    use_hashes_file = require_hashes_file is not None and Path(require_hashes_file).is_file()
    if force_reinstall:
        cmd.append("--force-reinstall")
        if not use_hashes_file:
            cmd.append("--no-deps")
    if use_hashes_file:
        cmd.extend(["--require-hashes", "--no-deps", "-r", str(require_hashes_file)])
    else:
        cmd.append(package_spec)
    try:
        proc = subproc.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    detail = f"{proc.stdout}\n{proc.stderr}".strip()
    return proc.returncode == 0, detail


def _resolve_verified_release_wheel_spec(
    repo_slug: str,
    ref: str,
    *,
    dry_run: bool = False,
    timeout: int = 15,
    allow_unverified_source: bool = False,
) -> dict[str, Any]:
    """Resolve a GitHub release tag to a SHA256-verified wheel spec (fail-closed by default)."""
    import urllib.error
    import urllib.parse
    import urllib.request

    urllib_mod = _cli_attr("urllib", None)
    url_req = getattr(urllib_mod, "request", urllib.request)
    url_parse = getattr(urllib_mod, "parse", urllib.parse)
    url_err = getattr(urllib_mod, "error", urllib.error)

    fallback: dict[str, Any] = {
        "ok": True,
        "package_spec": f"fractalpus @ git+https://github.com/{repo_slug}.git@{ref}",
        "verified_wheel_path": "",
        "wheel_sha256": "",
        "wheel_sha256_verified": False,
        "require_hashes_file": "",
        "install_source": "git+https",
        "unverified_source_allowed": True,
        "temp_dir": None,
    }

    def _fail(
        error: str,
        *,
        sha256_mismatch: bool = False,
        package_spec: str = "",
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": False,
            "package_spec": package_spec,
            "verified_wheel_path": "",
            "wheel_sha256": "",
            "wheel_sha256_verified": False,
            "require_hashes_file": "",
            "install_source": "release_wheel",
            "temp_dir": None,
            "error": error,
        }
        if sha256_mismatch:
            result["sha256_mismatch"] = True
        return result

    if not ref or ref in {"main", "master"} or _SHA_HEX_RE.match(ref):
        return fallback if allow_unverified_source else _fail("sha256_verification_failed:unverified_git_ref")

    api_url = (
        f"https://api.github.com/repos/{repo_slug}/releases/tags/"
        f"{url_parse.quote(ref, safe='')}"
    )
    req = url_req.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "fractalpus-cli",
        },
    )
    try:
        with url_req.urlopen(req, timeout=timeout) as resp:
            release_data = json.loads(resp.read().decode("utf-8"))
    except (url_err.URLError, url_err.HTTPError, TimeoutError, OSError, ValueError):
        return fallback if allow_unverified_source else _fail("sha256_verification_failed:release_metadata_unavailable")

    if not isinstance(release_data, dict):
        return fallback if allow_unverified_source else _fail("sha256_verification_failed:release_metadata_unavailable")
    assets = release_data.get("assets")
    if not isinstance(assets, list):
        return fallback if allow_unverified_source else _fail("sha256_verification_failed:release_metadata_unavailable")

    wheel_name = ""
    wheel_url = ""
    sums_url = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        if not wheel_url and _WHEEL_ASSET_RE.match(name):
            wheel_name = name
            wheel_url = url
        elif not sums_url and name == "SHA256SUMS.txt":
            sums_url = url

    if not wheel_url:
        return fallback if allow_unverified_source else _fail("sha256_verification_failed:wheel_asset_missing")
    if not sums_url:
        return fallback if allow_unverified_source else _fail("checksum_manifest_missing")

    try:
        sums_req = url_req.Request(sums_url, headers={"User-Agent": "fractalpus-cli"})
        with url_req.urlopen(sums_req, timeout=timeout) as resp:
            sums_text = resp.read().decode("utf-8")
    except (url_err.URLError, url_err.HTTPError, TimeoutError, OSError, ValueError) as exc:
        return fallback if allow_unverified_source else _fail(f"checksum_manifest_download_failed:{exc}")

    if not any(line.strip() and not line.strip().startswith("#") for line in sums_text.splitlines()):
        return fallback if allow_unverified_source else _fail("checksum_manifest_empty")

    try:
        parsed_sums = parse_sha256sums(sums_text)
    except ValueError as exc:
        return fallback if allow_unverified_source else _fail(
            f"checksum_manifest_invalid:{exc}",
            sha256_mismatch=True,
        )
    expected = parsed_sums.get(wheel_name, "").lower()
    if not expected or not _SHA256_HEX_RE.match(expected):
        return fallback if allow_unverified_source else _fail(f"checksum_entry_missing_or_malformed:{wheel_name}")

    if dry_run:
        return {
            "ok": True,
            "package_spec": wheel_url,
            "verified_wheel_path": "",
            "wheel_sha256": expected,
            "wheel_sha256_verified": False,
            "require_hashes_file": "",
            "install_source": "release_wheel",
            "temp_dir": None,
        }

    tmp_dir = _LockedTempDir(prefix="fractalpus-whl-")
    try:
        try:
            whl_req = url_req.Request(wheel_url, headers={"User-Agent": "fractalpus-cli"})
            with url_req.urlopen(whl_req, timeout=timeout) as resp:
                wheel_bytes = resp.read()
        except (url_err.URLError, url_err.HTTPError, TimeoutError, OSError, ValueError) as exc:
            tmp_dir.cleanup()
            return fallback if allow_unverified_source else _fail(
                f"wheel_download_failed:{exc}",
                package_spec=wheel_url,
            )

        excl_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        whl_path = Path(tmp_dir.name) / wheel_name
        whl_fd = os.open(str(whl_path), excl_flags, 0o600)
        with os.fdopen(whl_fd, "wb") as fh:
            fh.write(wheel_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(whl_path, 0o444)
        except OSError:
            pass

        check = verify_artifact_sha256(whl_path, expected)
        if not check.get("ok"):
            tmp_dir.cleanup()
            return _fail(
                f"checksum_mismatch:{wheel_name}",
                sha256_mismatch=True,
                package_spec=wheel_url,
            )
        actual = str(check["actual"]).lower()

        req_path = Path(tmp_dir.name) / "requirements-verified.txt"
        req_line = f"fractalpus @ {whl_path.resolve().as_uri()} --hash=sha256:{actual}\n"
        req_fd = os.open(str(req_path), excl_flags, 0o600)
        with os.fdopen(req_fd, "wb") as fh:
            fh.write(req_line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(req_path, 0o444)
        except OSError:
            pass
    except BaseException:
        tmp_dir.cleanup()
        raise

    return {
        "ok": True,
        "package_spec": str(whl_path),
        "verified_wheel_path": str(whl_path),
        "wheel_sha256": actual,
        "wheel_sha256_verified": True,
        "require_hashes_file": str(req_path),
        "install_source": "release_wheel",
        "temp_dir": tmp_dir,
    }


def verify_all_release_assets_sha256(
    release_data: dict[str, Any],
    *,
    timeout: int = 15,
) -> dict[str, Any]:
    """Verify wheel, native Blood binary, and Ghost Hands zip assets against SHA256SUMS.txt."""
    import urllib.error
    import urllib.request

    hashlib_mod = _cli_attr("hashlib", hashlib)
    hmac_mod = _cli_attr("hmac", hmac)
    urllib_mod = _cli_attr("urllib", None)
    url_req = getattr(urllib_mod, "request", urllib.request)
    url_err = getattr(urllib_mod, "error", urllib.error)

    assets = release_data.get("assets") if isinstance(release_data, dict) else None
    if not isinstance(assets, list) or not assets:
        return {
            "ok": False,
            "verified_assets": [],
            "failed_assets": [],
            "sha256_mismatch": False,
            "error": "release metadata contains no assets",
        }

    sums_url = ""
    target_assets: list[tuple[str, str]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        if name == "SHA256SUMS.txt":
            sums_url = url
        elif (
            _WHEEL_ASSET_RE.match(name)
            or name.startswith("fractalpus-native")
            or (name.endswith(".zip") and "ghost" in name.lower())
        ):
            target_assets.append((name, url))

    if not sums_url:
        return {
            "ok": False,
            "verified_assets": [],
            "failed_assets": [n for n, _ in target_assets],
            "sha256_mismatch": False,
            "error": "SHA256SUMS.txt asset missing from release",
        }
    if not target_assets:
        return {
            "ok": False,
            "verified_assets": [],
            "failed_assets": [],
            "sha256_mismatch": False,
            "error": "no verifiable release assets (wheel/native/ghost-hands zip) found",
        }

    try:
        sums_req = url_req.Request(sums_url, headers={"User-Agent": "fractalpus-cli"})
        with url_req.urlopen(sums_req, timeout=timeout) as resp:
            sums_text = resp.read().decode("utf-8")
    except (url_err.URLError, url_err.HTTPError, TimeoutError, OSError, ValueError) as exc:
        return {
            "ok": False,
            "verified_assets": [],
            "failed_assets": [n for n, _ in target_assets],
            "sha256_mismatch": False,
            "error": f"failed to download SHA256SUMS.txt: {exc}",
        }

    try:
        from fractalpus.upgrade_cells.canary_rollback import parse_sha256sums

        expected_map = parse_sha256sums(sums_text)
    except ValueError as exc:
        return {
            "ok": False,
            "verified_assets": [],
            "failed_assets": [
                {
                    "name": "SHA256SUMS.txt",
                    "sha256_mismatch": True,
                    "error": str(exc),
                }
            ],
            "sha256_mismatch": True,
            "error": f"invalid SHA256SUMS.txt: {exc}",
        }
    except ImportError:
        expected_map = {}
        for line in sums_text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and _SHA256_HEX_RE.match(parts[0]):
                key = parts[1].lstrip("*")
                if key in expected_map:
                    return {
                        "ok": False,
                        "verified_assets": [],
                        "failed_assets": [
                            {
                                "name": "SHA256SUMS.txt",
                                "sha256_mismatch": True,
                                "error": f"duplicate_sha256sums_entry:{key}",
                            }
                        ],
                        "sha256_mismatch": True,
                        "error": f"invalid SHA256SUMS.txt: duplicate_sha256sums_entry:{key}",
                    }
                expected_map[key] = parts[0].lower()

    verified_assets: list[str] = []
    failed_assets: list[dict[str, Any]] = []
    mismatch = False
    for name, url in target_assets:
        expected = expected_map.get(name, "")
        if not expected:
            failed_assets.append({"name": name, "error": f"missing SHA256 entry for {name}"})
            continue
        try:
            asset_req = url_req.Request(url, headers={"User-Agent": "fractalpus-cli"})
            with url_req.urlopen(asset_req, timeout=timeout) as resp:
                data = resp.read()
        except (url_err.URLError, url_err.HTTPError, TimeoutError, OSError, ValueError) as exc:
            failed_assets.append({"name": name, "error": f"download failed: {exc}"})
            continue
        actual = hashlib_mod.sha256(data).hexdigest().lower()
        if not hmac_mod.compare_digest(actual, expected):
            mismatch = True
            failed_assets.append({
                "name": name,
                "sha256_mismatch": True,
                "expected": expected,
                "actual": actual,
                "error": f"SHA256 mismatch for {name}",
            })
            continue
        verified_assets.append(name)

    return {
        "ok": not failed_assets and bool(verified_assets),
        "verified_assets": verified_assets,
        "failed_assets": failed_assets,
        "sha256_mismatch": mismatch,
        "error": "" if not failed_assets else f"{len(failed_assets)} asset(s) failed SHA256 verification",
    }


def _fetch_latest_github_release(api_url: str = _LATEST_RELEASE_API_URL, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch latest GitHub release metadata (mockable for offline tests)."""
    import urllib.request

    urllib_mod = _cli_attr("urllib", None)
    url_req = getattr(urllib_mod, "request", urllib.request)
    req = url_req.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "fractalpus-cli"},
    )
    with url_req.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_semver_tuple(version_str: str) -> tuple[int, ...]:
    cleaned = str(version_str or "").strip().lstrip("vV")
    parts: list[int] = []
    for seg in cleaned.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        if digits:
            parts.append(int(digits))
        else:
            break
    return tuple(parts)


def normalize_release_version(version_or_ref: str) -> str:
    """Return a clean semver string (no leading ``v``) if valid, else ``''``."""
    cleaned = str(version_or_ref or "").strip().lstrip("vV")
    if not cleaned:
        return ""
    if not _parse_semver_tuple(cleaned):
        return ""
    if not all(seg.isdigit() for seg in cleaned.split(".")):
        return ""
    return cleaned


def _is_auto_upgrade_hook_enabled() -> bool:
    hooks_json = _cli_attr("find_plugin_root", find_plugin_root)() / "hooks" / "hooks.json"
    if not hooks_json.is_file():
        return False
    try:
        return "auto_upgrade" in hooks_json.read_text(encoding="utf-8")
    except OSError:
        return False


def _stamp_installed_hooks_json_python(
    hooks_json_path: Path | str,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Reuse ``local_self_upgrade.stamp_installed_hooks_json_python`` for installed plugin copies."""
    from fractalpus.local_self_upgrade import stamp_installed_hooks_json_python

    return stamp_installed_hooks_json_python(hooks_json_path, python_exe=python_exe)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_DEFAULT_GITHUB_REPO",
    "_SHA_HEX_RE",
    "_WIN_EXE_LOCK_HINT",
    "_PIP_RESOLVED_COMMIT_RE",
    "_WHEEL_ASSET_RE",
    "_SHA256_HEX_RE",
    "_LATEST_RELEASE_API_URL",
    "_format_win_pip_lock_hint",
    "_resolve_github_ref",
    "_extract_resolved_commit_sha",
    "_pip_install_from_github",
    "_resolve_verified_release_wheel_spec",
    "verify_all_release_assets_sha256",
    "_fetch_latest_github_release",
    "_parse_semver_tuple",
    "normalize_release_version",
    "_is_auto_upgrade_hook_enabled",
    "_stamp_installed_hooks_json_python",
)
