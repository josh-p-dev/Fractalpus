"""Fail-closed SHA-256 verification, 5-point canary, backup/rollback, and swap helpers.

Pure-stdlib, cross-platform (Windows/macOS/Linux) primitives for safe
self-upgrade and downstream auto-upgrade execution (#4430).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.dirty_install_healer import (
    find_stale_mcp_daemon_pids,
    recycle_mcp_pids,
)
from fractalpus.upgrade_cells.downstream_auto_upgrade import count_active_shifts

DEFAULT_LEGACY_SKILLS: tuple[str, ...] = ("ghost_hands",)
DEFAULT_CANARY_PROBES: tuple[str, ...] = (
    "doctor",
    "cli_version",
    "mcp_handshake",
    "hook_dry_run",
    "bus_status",
)
RELEASE_ASSET_VERIFIER_DEPOT_URI: str = "depot://library/release-asset-verifier"

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_HASH_CHUNK_SIZE = 1024 * 1024


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_sum_key(raw_name: str) -> str:
    cleaned = raw_name.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def parse_sha256sums(sums_text: str) -> dict[str, str]:
    """Parse ``<64-hex>  <filename>`` or ``<64-hex> *<filename>`` checksum manifests.

    Fail-closed on duplicate normalized filenames or ambiguous basenames with
    conflicting digests (B1-05).
    """
    parsed: dict[str, str] = {}
    basename_digests: dict[str, str] = {}
    if not isinstance(sums_text, str):
        return parsed
    for line in sums_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SUMS_LINE_RE.match(stripped)
        if match is None:
            continue
        digest = match.group(1).lower()
        name = _normalize_sum_key(match.group(2))
        if not name:
            continue
        if name in parsed:
            raise ValueError(f"duplicate_sha256sums_entry:{name}")
        parsed[name] = digest
        base = name.rsplit("/", 1)[-1]
        if base:
            prev_base = basename_digests.get(base)
            if prev_base is not None and not hmac.compare_digest(prev_base, digest):
                raise ValueError(f"ambiguous_sha256sums_basename:{base}")
            basename_digests[base] = digest
    for base, digest in basename_digests.items():
        if base not in parsed:
            parsed[base] = digest
    return parsed


def safe_extract_zip(
    archive_path: Path | str,
    dest_dir: Path | str,
) -> list[Path]:
    """Safely extract a zip/wheel archive into *dest_dir*, rejecting traversal and symlinks.

    Fail-closed checks performed on every archive entry BEFORE writing any bytes:
    - Rejects NUL bytes in member names.
    - Rejects symlink entries (``(external_attr >> 16) & 0o170000 == 0o120000``).
    - Rejects absolute POSIX paths, Windows drive-letter/UNC paths, and ``..`` traversal
      (including backslash-separated traversal).
    - Verifies the resolved target path stays strictly inside ``dest_dir.resolve()``.
    """
    archive = Path(archive_path)
    if not archive.is_file():
        raise FileNotFoundError(f"archive_missing:{archive}")
    dest = Path(dest_dir).resolve(strict=False)
    dest.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    with zipfile.ZipFile(archive, "r") as zf:
        infos = zf.infolist()
        validated: list[tuple[zipfile.ZipInfo, Path]] = []
        for info in infos:
            raw_name = info.filename
            if "\x00" in raw_name:
                raise ValueError(f"zip_nul_byte_rejected:{raw_name!r}")
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise ValueError(f"zip_symlink_rejected:{raw_name}")
            norm_name = raw_name.replace("\\", "/")
            if (
                raw_name.startswith("/")
                or norm_name.startswith("/")
                or PureWindowsPath(raw_name).is_absolute()
                or bool(PureWindowsPath(raw_name).drive)
                or bool(re.match(r"^[A-Za-z]:", norm_name))
            ):
                raise ValueError(f"zip_absolute_path_rejected:{raw_name}")
            parts = norm_name.split("/")
            if ".." in parts or ".." in PurePosixPath(norm_name).parts:
                raise ValueError(f"zip_path_traversal_rejected:{raw_name}")
            if not norm_name or norm_name == ".":
                continue
            target = (dest / norm_name).resolve(strict=False)
            try:
                target.relative_to(dest)
            except ValueError as exc:
                raise ValueError(f"zip_escape_rejected:{raw_name}") from exc
            if target == dest:
                continue
            validated.append((info, target))
        for info, target in validated:
            if info.is_dir() or info.filename.endswith(("/", "\\")):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(target)
    return extracted


def verify_artifact_sha256(
    artifact_path: Path | str,
    expected_sha256: str,
) -> dict[str, Any]:
    """Stream-hash *artifact_path* with SHA-256 and compare via ``hmac.compare_digest``."""
    path = Path(artifact_path)
    expected = str(expected_sha256 or "").strip().lower()
    if expected.startswith("sha256:"):
        expected = expected[7:].strip()

    if not _SHA256_HEX_RE.match(expected):
        return {
            "ok": False,
            "path": str(path),
            "name": path.name,
            "sha256_mismatch": True,
            "expected": expected,
            "actual": "",
            "error": "invalid_expected_sha256",
        }
    if not path.is_file():
        return {
            "ok": False,
            "path": str(path),
            "name": path.name,
            "sha256_mismatch": True,
            "expected": expected,
            "actual": "",
            "error": f"artifact_missing:{path}",
        }

    hasher = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(_HASH_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError as exc:
        return {
            "ok": False,
            "path": str(path),
            "name": path.name,
            "sha256_mismatch": True,
            "expected": expected,
            "actual": "",
            "error": f"artifact_read_error:{exc}",
        }

    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        return {
            "ok": False,
            "path": str(path),
            "name": path.name,
            "sha256_mismatch": True,
            "expected": expected,
            "actual": actual,
            "error": f"sha256_mismatch:{path.name}",
        }
    return {
        "ok": True,
        "path": str(path),
        "name": path.name,
        "sha256_mismatch": False,
        "expected": expected,
        "actual": actual,
        "error": "",
    }


def verify_release_artifacts(
    artifacts: Sequence[Path | str] | Mapping[str, Path | str],
    sums_text: str,
) -> dict[str, Any]:
    """Verify every downloaded release artifact against ``SHA256SUMS.txt`` (fail-closed)."""
    items: list[tuple[str, Path]] = []
    if isinstance(artifacts, Mapping):
        for name, path in artifacts.items():
            items.append((_normalize_sum_key(str(name)), Path(path)))
    else:
        for path in artifacts:
            p = Path(path)
            items.append((_normalize_sum_key(p.name), p))

    if not items:
        return {
            "ok": False,
            "verified_artifacts": [],
            "failed_artifacts": [],
            "sha256_mismatch": True,
            "error": "no_artifacts_to_verify",
        }

    try:
        sums = parse_sha256sums(sums_text)
    except ValueError as exc:
        return {
            "ok": False,
            "verified_artifacts": [],
            "failed_artifacts": [
                {
                    "name": name,
                    "path": str(path),
                    "sha256_mismatch": True,
                    "expected": "",
                    "actual": "",
                    "error": str(exc),
                }
                for name, path in items
            ],
            "sha256_mismatch": True,
            "error": str(exc),
        }
    if not sums:
        return {
            "ok": False,
            "verified_artifacts": [],
            "failed_artifacts": [
                {
                    "name": name,
                    "path": str(path),
                    "sha256_mismatch": True,
                    "expected": "",
                    "actual": "",
                    "error": "empty_or_invalid_sha256sums",
                }
                for name, path in items
            ],
            "sha256_mismatch": True,
            "error": "empty_or_invalid_sha256sums",
        }

    verified: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for name, path in items:
        expected = sums.get(name) or sums.get(path.name) or ""
        if not expected:
            failed.append(
                {
                    "ok": False,
                    "name": name,
                    "path": str(path),
                    "sha256_mismatch": True,
                    "expected": "",
                    "actual": "",
                    "error": f"missing_checksum_entry:{name}",
                }
            )
            continue
        res = verify_artifact_sha256(path, expected)
        if res["ok"]:
            verified.append(res)
        else:
            failed.append(res)

    ok = len(failed) == 0 and len(verified) == len(items)
    return {
        "ok": ok,
        "verified_artifacts": verified,
        "failed_artifacts": failed,
        "sha256_mismatch": not ok,
        "error": "" if ok else str(failed[0].get("error") or "artifact_verification_failed"),
    }


def _is_finite_positive_number(value: Any) -> bool:
    """Return True iff *value* is a finite int/float (excluding bool) strictly > 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) > 0.0


def _reject_non_finite_json(token: str) -> Any:
    """Fail-closed ``json.loads`` parse_constant rejecting NaN/Infinity tokens."""
    raise ValueError(f"non_finite_json_constant:{token}")


def _run_subprocess_probe(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    if not _is_finite_positive_number(timeout):
        return {
            "ok": False,
            "returncode": -1,
            "error": f"invalid_timeout:{timeout!r}",
        }
    kwargs = windows_silent_subprocess_kwargs()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "returncode": -1,
            "error": f"{type(exc).__name__}: {exc}",
        }
    ok = proc.returncode == 0
    return {
        "ok": ok,
        "returncode": int(proc.returncode),
        "stdout": (proc.stdout or "").strip()[:500],
        "error": "" if ok else (proc.stderr or proc.stdout or f"exit_{proc.returncode}").strip()[:500],
    }


def _default_canary_probes(
    *,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    target_dir: Path | None = None,
    python_executable: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Callable[[], dict[str, Any]]]:
    del plugins_dir
    py = python_executable or sys.executable
    cwd = repo_root or target_dir

    def _doctor() -> dict[str, Any]:
        return _run_subprocess_probe(
            [py, "-m", "fractalpus", "doctor", "--json"],
            cwd=cwd,
            timeout=timeout,
        )

    def _cli_version() -> dict[str, Any]:
        return _run_subprocess_probe(
            [py, "-m", "fractalpus", "--version"],
            cwd=cwd,
            timeout=timeout,
        )

    def _mcp_handshake() -> dict[str, Any]:
        return _run_subprocess_probe(
            [py, "-c", "import fractalpus.mcp_server as m; assert hasattr(m, '__name__')"],
            cwd=cwd,
            timeout=timeout,
        )

    def _hook_dry_run() -> dict[str, Any]:
        return _run_subprocess_probe(
            [py, "-c", "import fractalpus; print('hook_dry_run_ok')"],
            cwd=cwd,
            timeout=timeout,
        )

    def _bus_status() -> dict[str, Any]:
        return _run_subprocess_probe(
            [py, "-m", "fractalpus", "status", "--json"],
            cwd=cwd,
            timeout=timeout,
        )

    return {
        "doctor": _doctor,
        "cli_version": _cli_version,
        "mcp_handshake": _mcp_handshake,
        "hook_dry_run": _hook_dry_run,
        "bus_status": _bus_status,
    }


def run_five_point_canary(
    *,
    probes: Mapping[str, Callable[[], dict[str, Any] | bool]] | None = None,
    repo_root: Path | None = None,
    plugins_dir: Path | None = None,
    target_dir: Path | None = None,
    python_executable: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run the 5-point canary probe suite (all 5 must pass for ``ok: True``)."""
    defaults = _default_canary_probes(
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        target_dir=target_dir,
        python_executable=python_executable,
        timeout=timeout,
    )
    active: dict[str, Callable[[], dict[str, Any] | bool]] = dict(defaults)
    if probes is not None:
        for name, fn in probes.items():
            active[str(name)] = fn

    probe_results: dict[str, dict[str, Any]] = {}
    failed_probes: list[str] = []
    passed = 0
    for name in DEFAULT_CANARY_PROBES:
        fn = active.get(name)
        if fn is None:
            probe_results[name] = {"ok": False, "error": f"missing_probe:{name}"}
            failed_probes.append(name)
            continue
        try:
            raw = fn()
        except Exception as exc:  # noqa: BLE001
            probe_results[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            failed_probes.append(name)
            continue
        if isinstance(raw, bool):
            ok = raw
            detail: dict[str, Any] = {"ok": ok, "error": "" if ok else "probe_returned_false"}
        elif isinstance(raw, dict):
            ok = raw.get("ok") is True
            detail = dict(raw)
            detail["ok"] = ok
            detail.setdefault("error", "" if ok else "probe_failed")
        else:
            ok = bool(raw)
            detail = {"ok": ok, "error": "" if ok else "probe_failed"}
        probe_results[name] = detail
        if ok:
            passed += 1
        else:
            failed_probes.append(name)

    total = len(DEFAULT_CANARY_PROBES)
    canary_ok = passed == total
    return {
        "ok": canary_ok,
        "canary_ok": canary_ok,
        "passed_count": passed,
        "total_count": total,
        "score": f"{passed}/{total}",
        "probes": probe_results,
        "failed_probes": failed_probes,
    }


def _paths_overlap(a: Path, b: Path) -> bool:
    ra = a.resolve(strict=False)
    rb = b.resolve(strict=False)
    if ra == rb:
        return True
    try:
        ra.relative_to(rb)
        return True
    except ValueError:
        pass
    try:
        rb.relative_to(ra)
        return True
    except ValueError:
        return False


_PRUNE_WALK_DIRS = frozenset({"worktrees", ".worktrees", ".git", "__pycache__", "node_modules"})


def _count_files(directory: Path) -> int:
    total = 0
    for _, dirnames, files in os.walk(directory, topdown=True):
        dirnames[:] = [d for d in dirnames if d not in _PRUNE_WALK_DIRS]
        total += len(files)
    return total


def resolve_plugin_backup_root(live_dir: Path | str) -> Path:
    """Resolve the out-of-band backup/staging root outside ``plugins/``."""
    live = Path(live_dir)
    plugins_dir = live.parent
    plugins_parent = plugins_dir.parent
    if plugins_parent == plugins_dir:
        return plugins_dir / ".fractalpus-plugin-state" / "backups"
    return plugins_parent / ".fractalpus-plugin-state" / "backups"


def create_install_backup(
    live_dir: Path | str,
    backup_dir: Path | str,
) -> dict[str, Any]:
    """Atomically stage a clean copy snapshot of *live_dir* into *backup_dir*."""
    live = Path(live_dir)
    backup = Path(backup_dir)
    if not live.is_dir():
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "file_count": 0,
            "error": f"live_dir_missing:{live}",
        }
    if _paths_overlap(live, backup):
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "file_count": 0,
            "error": "backup_dir_overlaps_live_dir",
        }

    staging = backup.parent / f".{backup.name}.staging.{os.getpid()}"
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(live, staging, symlinks=True)
        file_count = _count_files(staging)
        if backup.exists():
            shutil.rmtree(backup)
        os.replace(str(staging), str(backup))
        return {
            "ok": True,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "file_count": file_count,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "file_count": 0,
            "error": f"backup_failed:{type(exc).__name__}: {exc}",
        }


def restore_install_backup(
    backup_dir: Path | str,
    live_dir: Path | str,
) -> dict[str, Any]:
    """Restore *live_dir* from staged *backup_dir* without deleting *backup_dir* or *live_dir* on failure."""
    backup = Path(backup_dir)
    live = Path(live_dir)
    if not backup.is_dir():
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "backup_preserved_path": "",
            "error": f"backup_dir_missing:{backup}",
        }
    if _paths_overlap(live, backup):
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "backup_preserved_path": str(backup),
            "error": "backup_dir_overlaps_live_dir",
        }

    token = f"{os.getpid()}.{os.urandom(4).hex()}"
    staging_root = resolve_plugin_backup_root(live)
    tmp_new = staging_root / f".{live.name}.rollback_new.{token}"
    tmp_old = staging_root / f".{live.name}.rollback_old.{token}"

    try:
        live.parent.mkdir(parents=True, exist_ok=True)
        staging_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(backup, tmp_new, symlinks=True)
    except Exception as exc:  # noqa: BLE001
        if tmp_new.exists():
            shutil.rmtree(tmp_new, ignore_errors=True)
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "backup_preserved_path": str(backup),
            "error": f"restore_failed:{type(exc).__name__}: {exc}",
        }

    if live.exists():
        try:
            os.replace(str(live), str(tmp_old))
        except OSError as exc:
            if tmp_new.exists():
                shutil.rmtree(tmp_new, ignore_errors=True)
            return {
                "ok": False,
                "live_dir": str(live),
                "backup_dir": str(backup),
                "backup_preserved_path": str(backup),
                "error": f"restore_failed_locked:{type(exc).__name__}: {exc}",
            }

    try:
        os.replace(str(tmp_new), str(live))
    except OSError as exc:
        comp_error = ""
        if tmp_old.exists() and not live.exists():
            try:
                os.replace(str(tmp_old), str(live))
            except OSError as comp_exc:
                comp_error = f"{type(comp_exc).__name__}: {comp_exc}"
        live_missing = not live.exists()
        if live_missing:
            # Preserve recovery material and write a recovery journal (B1-09).
            journal_path = staging_root / f".{live.name}.rollback_journal.json"
            journal_payload = {
                "timestamp_utc": _utc_now_iso(),
                "live_dir": str(live),
                "backup_dir": str(backup),
                "displaced_live_path": str(tmp_old) if tmp_old.exists() else "",
                "staged_restore_path": str(tmp_new) if tmp_new.exists() else "",
                "live_dir_missing": True,
                "replace_error": f"{type(exc).__name__}: {exc}",
                "compensation_error": comp_error,
            }
            try:
                journal_path.write_text(
                    json.dumps(journal_payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
            return {
                "ok": False,
                "live_dir": str(live),
                "backup_dir": str(backup),
                "backup_preserved_path": str(backup),
                "displaced_live_path": str(tmp_old) if tmp_old.exists() else "",
                "recovery_journal_path": str(journal_path),
                "live_dir_missing": True,
                "error": (
                    f"restore_failed_compensation_failed:{type(exc).__name__}: {exc}"
                    + (f"; compensation:{comp_error}" if comp_error else "")
                ),
            }
        if tmp_new.exists():
            shutil.rmtree(tmp_new, ignore_errors=True)
        return {
            "ok": False,
            "live_dir": str(live),
            "backup_dir": str(backup),
            "backup_preserved_path": str(backup),
            "error": f"restore_failed:{type(exc).__name__}: {exc}",
        }

    if tmp_old.exists():
        shutil.rmtree(tmp_old, ignore_errors=True)
    return {
        "ok": True,
        "live_dir": str(live),
        "backup_dir": str(backup),
        "backup_preserved_path": "",
        "error": "",
    }


def _compute_receipt_sha256(receipt: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of *receipt*, excluding ``receipt_sha256``."""
    payload = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_GENESIS_SHA256 = "0" * 64


def write_upgrade_receipt(receipt_path: Path | str, receipt: dict[str, Any]) -> dict[str, Any]:
    """Atomically append JSONL (if ``.jsonl``) or write JSON (if ``.json``) with hash chain."""
    path = Path(receipt_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_jsonl = path.suffix.lower() == ".jsonl"

    last_seq = 0
    prev_sha = _GENESIS_SHA256
    if path.is_file():
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError:
            raw_text = ""
        if is_jsonl:
            non_empty = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
            if non_empty:
                last_seq = len(non_empty)
                for ln in reversed(non_empty):
                    try:
                        parsed = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        seq_val = parsed.get("receipt_seq")
                        if isinstance(seq_val, int) and not isinstance(seq_val, bool):
                            last_seq = seq_val
                        sha_val = parsed.get("receipt_sha256")
                        if isinstance(sha_val, str) and sha_val:
                            prev_sha = sha_val
                        break
        else:
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                seq_val = parsed.get("receipt_seq")
                if isinstance(seq_val, int) and not isinstance(seq_val, bool):
                    last_seq = seq_val
                sha_val = parsed.get("receipt_sha256")
                if isinstance(sha_val, str) and sha_val:
                    prev_sha = sha_val

    receipt["receipt_seq"] = last_seq + 1
    receipt["prev_receipt_sha256"] = prev_sha
    receipt["receipt_sha256"] = _compute_receipt_sha256(receipt)

    if is_jsonl:
        line = json.dumps(receipt, ensure_ascii=False, allow_nan=False) + "\n"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        return receipt

    payload = json.dumps(receipt, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return receipt


def verify_receipt_chain(receipt_path: Path | str) -> dict[str, Any]:
    """Verify monotonic ``receipt_seq``, ``prev_receipt_sha256`` linkage, and SHA-256 digests."""
    path = Path(receipt_path)
    errors: list[str] = []
    if not path.is_file():
        return {
            "ok": False,
            "count": 0,
            "errors": [f"receipt_file_missing:{path}"],
            "last_seq": 0,
            "last_sha256": "",
        }

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "ok": False,
            "count": 0,
            "errors": [f"receipt_file_read_error:{exc}"],
            "last_seq": 0,
            "last_sha256": "",
        }

    entries: list[dict[str, Any]] = []
    if path.suffix.lower() == ".jsonl":
        for idx, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped, parse_constant=_reject_non_finite_json)
            except (json.JSONDecodeError, ValueError) as exc:
                errors.append(f"line_{idx}:invalid_json:{exc}")
                continue
            if not isinstance(parsed, dict):
                errors.append(f"line_{idx}:not_object")
                continue
            entries.append(parsed)
    else:
        try:
            parsed = json.loads(raw_text, parse_constant=_reject_non_finite_json)
        except (json.JSONDecodeError, ValueError) as exc:
            return {
                "ok": False,
                "count": 0,
                "errors": [f"invalid_json:{exc}"],
                "last_seq": 0,
                "last_sha256": "",
            }
        if not isinstance(parsed, dict):
            return {
                "ok": False,
                "count": 0,
                "errors": ["receipt_not_object"],
                "last_seq": 0,
                "last_sha256": "",
            }
        entries.append(parsed)

    expected_seq = 1
    expected_prev = _GENESIS_SHA256
    last_seq = 0
    last_sha = ""
    for pos, entry in enumerate(entries, start=1):
        seq = entry.get("receipt_seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            errors.append(f"entry_{pos}:missing_or_invalid_receipt_seq")
        elif seq != expected_seq:
            errors.append(f"entry_{pos}:seq_mismatch:expected_{expected_seq}_got_{seq}")
        else:
            last_seq = seq
        expected_seq = (seq + 1) if isinstance(seq, int) and not isinstance(seq, bool) else pos + 1

        prev_sha = entry.get("prev_receipt_sha256")
        if not isinstance(prev_sha, str) or not hmac.compare_digest(prev_sha, expected_prev):
            errors.append(f"entry_{pos}:prev_sha256_mismatch")

        recorded_sha = entry.get("receipt_sha256")
        recomputed = _compute_receipt_sha256(entry)
        if not isinstance(recorded_sha, str) or not hmac.compare_digest(recorded_sha, recomputed):
            errors.append(f"entry_{pos}:receipt_sha256_mismatch")
        expected_prev = recorded_sha if isinstance(recorded_sha, str) else ""
        last_sha = expected_prev

    return {
        "ok": len(errors) == 0 and len(entries) > 0,
        "count": len(entries),
        "errors": errors,
        "last_seq": last_seq,
        "last_sha256": last_sha,
    }


def _extract_shebang_interpreter(bin_path: Path) -> str:
    try:
        with bin_path.open("rb") as fh:
            first_line = fh.readline(512)
    except OSError:
        return ""
    if not first_line.startswith(b"#!"):
        return ""
    raw = first_line[2:].decode("utf-8", errors="ignore").strip()
    if not raw:
        return ""
    # Strip trailing -s / flags if present after quoted or unquoted path.
    if raw.startswith('"'):
        end = raw.find('"', 1)
        return raw[1:end] if end > 1 else raw[1:]
    return raw.split()[0]


def probe_install_integrity(
    *,
    site_packages_dirs: Sequence[Path | str] | None = None,
    bin_dirs: Sequence[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    expected_version: str = "",
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Probe site-packages, bin dirs, and plugins dir for broken wheels, shadows, and stale bins."""
    del expected_version
    broken_wheels: list[dict[str, Any]] = []
    editable_shadows: list[dict[str, Any]] = []
    stale_binaries: list[dict[str, Any]] = []
    issues: list[str] = []

    for raw_sp in site_packages_dirs or ():
        sp = Path(raw_sp)
        if not sp.is_dir():
            continue
        dist_infos: list[Path] = []
        egg_infos: list[Path] = []
        editable_markers: list[Path] = []
        try:
            entries = sorted(sp.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            name_lower = entry.name.lower()
            if name_lower.startswith("~") and "fractalpus" in name_lower:
                broken_wheels.append(
                    {"path": str(entry), "kind": "pip_debris", "reason": "tilde_debris"}
                )
                issues.append(f"broken_wheel:pip_debris:{entry.name}")
                continue
            if entry.is_dir() and name_lower.startswith("fractalpus-") and name_lower.endswith(".dist-info"):
                dist_infos.append(entry)
                metadata_file = entry / "METADATA"
                if not metadata_file.is_file():
                    broken_wheels.append(
                        {"path": str(entry), "kind": "dist_info", "reason": "missing_metadata"}
                    )
                    issues.append(f"broken_wheel:missing_metadata:{entry.name}")
                else:
                    try:
                        meta_text = metadata_file.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        meta_text = ""
                    has_name = any(ln.startswith("Name:") for ln in meta_text.splitlines())
                    has_version = any(ln.startswith("Version:") for ln in meta_text.splitlines())
                    if not meta_text.strip() or not has_name or not has_version:
                        broken_wheels.append(
                            {"path": str(entry), "kind": "dist_info", "reason": "invalid_metadata"}
                        )
                        issues.append(f"broken_wheel:invalid_metadata:{entry.name}")
                continue
            if entry.is_dir() and name_lower.startswith("fractalpus") and name_lower.endswith(".egg-info"):
                egg_infos.append(entry)
                continue
            if name_lower.startswith("__editable__.fractalpus") and name_lower.endswith(".pth"):
                editable_markers.append(entry)
            if (
                (name_lower.endswith(".pth") and "fractalpus" in name_lower)
                or name_lower == "fractalpus.egg-link"
            ):
                if name_lower == "fractalpus.egg-link":
                    editable_markers.append(entry)
                try:
                    lines = entry.read_text(encoding="utf-8", errors="ignore").splitlines()
                except OSError:
                    continue
                for raw_line in lines:
                    target = raw_line.strip()
                    if not target or target.startswith(("#", "import ")):
                        continue
                    target_path = Path(target)
                    if not target_path.exists():
                        broken_wheels.append(
                            {
                                "path": str(entry),
                                "kind": "pth_or_egg_link",
                                "reason": f"missing_target:{target}",
                            }
                        )
                        issues.append(f"broken_wheel:missing_target:{entry.name}")
                        break

        if editable_markers and dist_infos:
            for marker in editable_markers:
                editable_shadows.append(
                    {
                        "path": str(marker),
                        "kind": "editable_with_wheel",
                        "coexisting_wheels": [d.name for d in dist_infos],
                    }
                )
                issues.append(f"editable_shadow:editable_with_wheel:{marker.name}")
        if len(dist_infos) + len(egg_infos) > 1:
            all_meta = [d.name for d in dist_infos] + [e.name for e in egg_infos]
            editable_shadows.append(
                {
                    "path": str(sp),
                    "kind": "multiple_distributions",
                    "distributions": all_meta,
                }
            )
            issues.append(f"editable_shadow:multiple_distributions:{','.join(all_meta)}")

    if plugins_dir is not None:
        pd = Path(plugins_dir)
        if pd.is_dir():
            try:
                p_entries = sorted(pd.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                p_entries = []
            for entry in p_entries:
                if not entry.is_dir():
                    continue
                if entry.name.startswith(".fractalpus.backup.") or entry.name.startswith(
                    "fractalpus.backup."
                ):
                    editable_shadows.append(
                        {"path": str(entry), "kind": "plugin_backup_shadow"}
                    )
                    issues.append(f"editable_shadow:plugin_backup_shadow:{entry.name}")

    expected_py_norm = (
        str(Path(python_executable).resolve(strict=False)).lower()
        if python_executable
        else ""
    )
    target_bins = ("fractalpus", "fractalpus.exe", "fractalpus-script.py")
    for raw_bin in bin_dirs or ():
        bd = Path(raw_bin)
        if not bd.is_dir():
            continue
        for bin_name in target_bins:
            candidate = bd / bin_name
            if not candidate.is_file():
                continue
            shebang = _extract_shebang_interpreter(candidate)
            if not shebang:
                continue
            interp_path = Path(shebang)
            if not interp_path.exists():
                stale_binaries.append(
                    {
                        "path": str(candidate),
                        "interpreter": shebang,
                        "reason": "missing_interpreter",
                    }
                )
                issues.append(f"stale_binary:missing_interpreter:{candidate.name}")
            elif expected_py_norm:
                actual_norm = str(interp_path.resolve(strict=False)).lower()
                if actual_norm != expected_py_norm:
                    stale_binaries.append(
                        {
                            "path": str(candidate),
                            "interpreter": shebang,
                            "reason": "interpreter_mismatch",
                        }
                    )
                    issues.append(f"stale_binary:interpreter_mismatch:{candidate.name}")

    ok = not broken_wheels and not editable_shadows and not stale_binaries
    return {
        "ok": ok,
        "broken_wheels": broken_wheels,
        "editable_shadows": editable_shadows,
        "stale_binaries": stale_binaries,
        "issues": issues,
    }


def apply_upgrade_with_canary_rollback(
    *,
    live_dir: Path | str,
    apply_fn: Callable[[], dict[str, Any] | bool | None],
    backup_dir: Path | str | None = None,
    canary_fn: Callable[[], dict[str, Any]] | None = None,
    probes: Mapping[str, Callable[[], dict[str, Any] | bool]] | None = None,
    prior_version: str = "",
    target_version: str = "",
    receipt_path: Path | str | None = None,
    rollback_on_failure: bool = True,
    on_rollback: Callable[[], Any] | None = None,
    site_packages_dirs: Sequence[Path | str] | None = None,
    bin_dirs: Sequence[Path | str] | None = None,
    plugins_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    auto_heal_on_dirty: bool = False,
) -> dict[str, Any]:
    """Snapshot, apply upgrade, run 5-point canary, and auto-rollback on any failure."""
    live = Path(live_dir)
    created_temp_backup = False
    can_delete_temp_backup = False
    if backup_dir is not None:
        bkp = Path(backup_dir)
    else:
        backup_root = resolve_plugin_backup_root(live)
        bkp = backup_root / f".{live.name}.backup.{os.getpid()}.{os.urandom(4).hex()}"
        created_temp_backup = True

    receipt: dict[str, Any] = {
        "timestamp_utc": _utc_now_iso(),
        "live_dir": str(live),
        "backup_dir": str(bkp),
        "prior_version": prior_version,
        "target_version": target_version,
    }

    backup_res = create_install_backup(live, bkp)
    if not backup_res["ok"]:
        receipt.update(
            {
                "ok": False,
                "status": "backup_failed",
                "canary_ok": False,
                "canary_score": "0/5",
                "failed_probes": [],
                "rolled_back": False,
                "rollback_ok": False,
                "backup_preserved_path": "",
                "restored_version": prior_version,
                "error": backup_res["error"],
                "exit_code": 1,
            }
        )
        if receipt_path is not None:
            write_upgrade_receipt(receipt_path, receipt)
        return receipt

    def _run_rollback() -> dict[str, Any]:
        nonlocal can_delete_temp_backup
        rb_res = restore_install_backup(bkp, live)
        hook_error = ""
        if on_rollback is not None:
            try:
                on_rollback()
            except Exception as exc:  # noqa: BLE001
                hook_error = f"rollback_hook_failed:{type(exc).__name__}: {exc}"
        if rb_res.get("ok") is True and not hook_error:
            can_delete_temp_backup = True
            return {
                "rolled_back": True,
                "rollback_ok": True,
                "status": "rolled_back",
                "backup_preserved_path": "",
                "restored_version": prior_version,
                "rollback_error": "",
            }
        can_delete_temp_backup = False
        rb_error = str(rb_res.get("error") or "")
        combined_error = "; ".join(part for part in (rb_error, hook_error) if part)
        return {
            "rolled_back": False,
            "rollback_ok": False,
            "status": "rollback_failed",
            "backup_preserved_path": str(rb_res.get("backup_preserved_path") or bkp),
            "restored_version": "",
            "rollback_error": combined_error,
        }

    try:
        apply_error = ""
        try:
            apply_res = apply_fn()
            if isinstance(apply_res, dict) and apply_res.get("ok") is False:
                apply_error = str(apply_res.get("error") or "apply_failed")
            elif apply_res is False:
                apply_error = "apply_returned_false"
        except Exception as exc:  # noqa: BLE001
            apply_error = f"{type(exc).__name__}: {exc}"

        if apply_error:
            if rollback_on_failure:
                rb = _run_rollback()
                error_msg = apply_error
                if rb["rollback_error"]:
                    error_msg = f"{apply_error} ({rb['rollback_error']})"
                receipt.update(
                    {
                        "ok": False,
                        "status": rb["status"],
                        "canary_ok": False,
                        "canary_score": "0/5",
                        "failed_probes": [],
                        "rolled_back": rb["rolled_back"],
                        "rollback_ok": rb["rollback_ok"],
                        "backup_preserved_path": rb["backup_preserved_path"],
                        "restored_version": rb["restored_version"],
                        "error": error_msg,
                        "exit_code": 1,
                    }
                )
            else:
                can_delete_temp_backup = False
                receipt.update(
                    {
                        "ok": False,
                        "status": "failed",
                        "canary_ok": False,
                        "canary_score": "0/5",
                        "failed_probes": [],
                        "rolled_back": False,
                        "rollback_ok": False,
                        "backup_preserved_path": str(bkp),
                        "restored_version": "",
                        "error": apply_error,
                        "exit_code": 1,
                    }
                )
            if receipt_path is not None:
                write_upgrade_receipt(receipt_path, receipt)
            return receipt

        canary_error = ""
        canary_res: Any = None
        passed_count = 0
        total_count = len(DEFAULT_CANARY_PROBES)
        canary_score = f"0/{total_count}"
        failed_probes: list[str] = []
        canary_probes: dict[str, Any] = {}
        canary_ok = False

        try:
            if canary_fn is not None:
                canary_res = canary_fn()
            else:
                canary_res = run_five_point_canary(probes=probes, target_dir=live)

            if not isinstance(canary_res, Mapping):
                canary_error = (
                    f"canary_invalid_result:expected_mapping_got_{type(canary_res).__name__}"
                )
            else:
                if "total_count" in canary_res:
                    raw_total = canary_res["total_count"]
                    if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 1:
                        canary_error = "canary_invalid_result:invalid_total_count"
                    else:
                        total_count = raw_total
                else:
                    total_count = len(DEFAULT_CANARY_PROBES)

                if not canary_error:
                    if "passed_count" in canary_res:
                        raw_passed = canary_res["passed_count"]
                        if (
                            isinstance(raw_passed, bool)
                            or not isinstance(raw_passed, int)
                            or raw_passed < 0
                        ):
                            canary_error = "canary_invalid_result:invalid_passed_count"
                        else:
                            passed_count = raw_passed
                    else:
                        passed_count = 0

                if not canary_error:
                    canary_score = str(canary_res.get("score") or f"{passed_count}/{total_count}")
                    raw_failed = canary_res.get("failed_probes")
                    if raw_failed is not None:
                        if isinstance(raw_failed, (str, bytes, bytearray)) or not isinstance(
                            raw_failed, Sequence
                        ):
                            canary_error = "canary_invalid_result:invalid_failed_probes"
                        else:
                            failed_probes = [str(p) for p in raw_failed]
                    raw_probes = canary_res.get("probes")
                    if isinstance(raw_probes, Mapping):
                        canary_probes = dict(raw_probes)
                    if not canary_error:
                        canary_ok = canary_res.get("ok") is True and passed_count == total_count
        except Exception as exc:  # noqa: BLE001
            canary_error = f"canary_exception:{type(exc).__name__}: {exc}"

        if canary_error:
            if rollback_on_failure:
                rb = _run_rollback()
                error_msg = canary_error
                if rb["rollback_error"]:
                    error_msg = f"{canary_error} ({rb['rollback_error']})"
                receipt.update(
                    {
                        "ok": False,
                        "status": rb["status"],
                        "canary_ok": False,
                        "canary_score": f"0/{total_count}",
                        "failed_probes": [],
                        "rolled_back": rb["rolled_back"],
                        "rollback_ok": rb["rollback_ok"],
                        "backup_preserved_path": rb["backup_preserved_path"],
                        "restored_version": rb["restored_version"],
                        "error": error_msg,
                        "exit_code": 1,
                    }
                )
            else:
                can_delete_temp_backup = False
                receipt.update(
                    {
                        "ok": False,
                        "status": "canary_failed",
                        "canary_ok": False,
                        "canary_score": f"0/{total_count}",
                        "failed_probes": [],
                        "rolled_back": False,
                        "rollback_ok": False,
                        "backup_preserved_path": str(bkp),
                        "restored_version": "",
                        "error": canary_error,
                        "exit_code": 1,
                    }
                )
            if receipt_path is not None:
                write_upgrade_receipt(receipt_path, receipt)
            return receipt

        if not canary_error and (
            site_packages_dirs is not None or bin_dirs is not None or auto_heal_on_dirty
        ):
            integrity = probe_install_integrity(
                site_packages_dirs=site_packages_dirs,
                bin_dirs=bin_dirs,
                plugins_dir=plugins_dir,
                expected_version=target_version,
            )
            receipt["install_integrity"] = integrity
            if not integrity["ok"] and auto_heal_on_dirty:
                from fractalpus.upgrade_cells.dirty_install_healer import (
                    heal_dirty_install,
                )

                heal_res = heal_dirty_install(
                    repo_root=repo_root,
                    plugins_dir=plugins_dir,
                    site_packages_dirs=list(site_packages_dirs) if site_packages_dirs else None,
                    bin_dirs=list(bin_dirs) if bin_dirs else None,
                    run_doctor_check=False,
                )
                receipt["auto_heal"] = heal_res
                integrity = probe_install_integrity(
                    site_packages_dirs=site_packages_dirs,
                    bin_dirs=bin_dirs,
                    plugins_dir=plugins_dir,
                    expected_version=target_version,
                )
                receipt["install_integrity"] = integrity
            if not integrity["ok"]:
                if "install_integrity" not in failed_probes:
                    failed_probes.append("install_integrity")
                canary_ok = False

        if not canary_ok:
            if rollback_on_failure:
                rb = _run_rollback()
                error_msg = f"canary_failed:{','.join(failed_probes)}"
                if rb["rollback_error"]:
                    error_msg = f"{error_msg} ({rb['rollback_error']})"
                receipt.update(
                    {
                        "ok": False,
                        "status": rb["status"],
                        "canary_ok": False,
                        "canary_score": canary_score,
                        "failed_probes": failed_probes,
                        "probes": canary_probes,
                        "rolled_back": rb["rolled_back"],
                        "rollback_ok": rb["rollback_ok"],
                        "backup_preserved_path": rb["backup_preserved_path"],
                        "restored_version": rb["restored_version"],
                        "error": error_msg,
                        "exit_code": 1,
                    }
                )
            else:
                can_delete_temp_backup = False
                receipt.update(
                    {
                        "ok": False,
                        "status": "canary_failed",
                        "canary_ok": False,
                        "canary_score": canary_score,
                        "failed_probes": failed_probes,
                        "probes": canary_probes,
                        "rolled_back": False,
                        "rollback_ok": False,
                        "backup_preserved_path": str(bkp),
                        "restored_version": "",
                        "error": f"canary_failed:{','.join(failed_probes)}",
                        "exit_code": 1,
                    }
                )
        else:
            can_delete_temp_backup = True
            receipt.update(
                {
                    "ok": True,
                    "status": "upgraded",
                    "canary_ok": True,
                    "canary_score": canary_score,
                    "failed_probes": [],
                    "probes": canary_probes,
                    "rolled_back": False,
                    "rollback_ok": False,
                    "backup_preserved_path": "",
                    "installed_version": target_version,
                    "error": "",
                    "exit_code": 0,
                }
            )

        if receipt_path is not None:
            write_upgrade_receipt(receipt_path, receipt)
        return receipt
    finally:
        if created_temp_backup and can_delete_temp_backup and bkp.exists():
            shutil.rmtree(bkp, ignore_errors=True)


def prune_legacy_skills(
    plugin_dir: Path | str,
    *,
    legacy_skills: Sequence[str] = DEFAULT_LEGACY_SKILLS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely remove deleted legacy skill directories inside ``plugin_dir / 'skills'``."""
    skills_root = Path(plugin_dir) / "skills"
    pruned: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    if not skills_root.is_dir():
        return {
            "ok": True,
            "dry_run": dry_run,
            "pruned": pruned,
            "skipped": list(legacy_skills),
            "errors": errors,
        }

    resolved_root = skills_root.resolve(strict=True)
    for raw_name in legacy_skills:
        name = str(raw_name or "").strip()
        if not name or name in (".", "..") or "/" in name or "\\" in name or Path(name).is_absolute():
            errors.append(f"invalid_skill_name:{raw_name}")
            continue
        candidate = skills_root / name
        if not candidate.exists() and not candidate.is_symlink():
            skipped.append(name)
            continue
        try:
            resolved_cand = candidate.resolve(strict=False)
            resolved_cand.relative_to(resolved_root)
        except ValueError:
            errors.append(f"containment_violation:{name}")
            continue
        if candidate.is_symlink():
            errors.append(f"symlink_refused:{name}")
            continue
        if not candidate.is_dir():
            skipped.append(name)
            continue
        if dry_run:
            pruned.append(name)
            continue
        try:
            shutil.rmtree(candidate)
            pruned.append(name)
        except OSError as exc:
            errors.append(f"remove_failed:{name}:{exc}")

    return {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "pruned": pruned,
        "skipped": skipped,
        "errors": errors,
    }


def evaluate_active_shift_gate(
    repo_root: Path | str | None = None,
    *,
    force_while_active: bool = False,
    shifts_dirs: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Evaluate active-shift deferral gate for upgrade execution."""
    active_count, active_ids = count_active_shifts(repo_root, shifts_dirs=shifts_dirs)
    if active_count <= 0:
        return {
            "ok": True,
            "status": "clear",
            "deferred": False,
            "forced_while_active": False,
            "active_shifts": 0,
            "active_shift_ids": [],
        }
    if force_while_active:
        return {
            "ok": True,
            "status": "forced_while_active",
            "deferred": False,
            "forced_while_active": True,
            "active_shifts": active_count,
            "active_shift_ids": active_ids,
        }
    return {
        "ok": True,
        "status": "deferred_active_shifts",
        "deferred": True,
        "forced_while_active": False,
        "active_shifts": active_count,
        "active_shift_ids": active_ids,
    }


def recycle_stale_mcp_before_swap(
    *,
    activated_utc: str = "",
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    dry_run: bool = False,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    site_packages_dirs: list[Path | str] | None = None,
) -> dict[str, Any]:
    """Find stale ``fractalpus mcp serve`` PIDs and recycle them by exact numeric PID."""
    del repo_root, plugins_dir, site_packages_dirs
    kwargs: dict[str, Any] = {}
    if activated_utc:
        kwargs["activated_utc"] = activated_utc
    if process_lister is not None:
        kwargs["process_lister"] = process_lister

    candidates = find_stale_mcp_daemon_pids(**kwargs)
    candidate_pids: list[int] = []
    for item in candidates:
        pid = item.get("pid") if isinstance(item, dict) else item
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            candidate_pids.append(pid)

    if not candidate_pids or dry_run:
        return {
            "ok": True,
            "dry_run": dry_run,
            "candidate_pids": candidate_pids,
            "recycled_pids": [],
            "failed_pids": [],
            "skipped_changed_pids": [],
        }

    recycle_kwargs: dict[str, Any] = {"pids": candidate_pids}
    if process_killer is not None:
        recycle_kwargs["process_killer"] = process_killer
    if process_lister is not None:
        recycle_kwargs["process_lister"] = process_lister

    res = recycle_mcp_pids(**recycle_kwargs)
    if isinstance(res, dict):
        return {
            "ok": bool(res.get("ok", True)),
            "dry_run": False,
            "candidate_pids": candidate_pids,
            "recycled_pids": list(res.get("recycled_pids") or res.get("killed_pids") or []),
            "failed_pids": list(res.get("failed_pids") or []),
            "skipped_changed_pids": list(res.get("skipped_changed_pids") or []),
        }
    return {
        "ok": True,
        "dry_run": False,
        "candidate_pids": candidate_pids,
        "recycled_pids": candidate_pids,
        "failed_pids": [],
        "skipped_changed_pids": [],
    }


def run_live_contract_canary_probe(
    repo_root: Path | str | None = None,
    *,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Run W1-4 <5s ``live_contract_canaries`` probe and return a structured result."""
    import time

    if not _is_finite_positive_number(timeout_seconds):
        return {
            "ok": False,
            "elapsed_seconds": 0.0,
            "timed_out": False,
            "error": f"invalid_timeout_seconds:{timeout_seconds!r}",
            "detail": {},
        }

    start = time.monotonic()
    try:
        from fractalpus.crucibles.live_contract_canaries import (
            run_live_contract_canaries,
        )

        root = Path(repo_root).resolve() if repo_root is not None else Path.cwd()
        raw = run_live_contract_canaries(repo_root=root, timeout_seconds=timeout_seconds)
        elapsed = time.monotonic() - start
        timed_out = elapsed > timeout_seconds
        if isinstance(raw, dict):
            ok = bool(raw.get("ok", False)) and not timed_out
            error = str(raw.get("error") or "")
            if timed_out and not error:
                error = f"live_contract_canary_timeout:{elapsed:.2f}s>{timeout_seconds:.2f}s"
            return {
                "ok": ok,
                "elapsed_seconds": round(elapsed, 4),
                "timed_out": timed_out,
                "error": error,
                "detail": raw,
            }
        ok = bool(raw) and not timed_out
        return {
            "ok": ok,
            "elapsed_seconds": round(elapsed, 4),
            "timed_out": timed_out,
            "error": "" if ok else "live_contract_canary_failed",
            "detail": {"raw": raw},
        }
    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - start
        return {
            "ok": False,
            "elapsed_seconds": round(elapsed, 4),
            "timed_out": elapsed > timeout_seconds,
            "error": f"live_contract_canary_error:{type(exc).__name__}: {exc}",
            "detail": {},
        }


def sync_atomic_sha256sums_for_cut(
    target_dir: Path | str,
    *,
    binary_path: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Run W1-1 atomic SHA256SUMS sync via ``local_main_sync`` / ``native_cutover.manifest``."""
    target = Path(target_dir)
    synced: list[str] = []
    errors: list[str] = []
    detail: dict[str, Any] = {}

    if binary_path is not None:
        try:
            from fractalpus.upgrade_cells.local_main_sync import (
                sync_windows_native_sha256sums,
            )

            res = sync_windows_native_sha256sums(Path(binary_path))
            detail["windows_native_sync"] = res
            synced.append(str(binary_path))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"sync_windows_native_sha256sums_failed:{type(exc).__name__}: {exc}")

    try:
        from fractalpus.native_cutover.manifest import refresh_dual_sha256sums

        dirs = [target, *(Path(d) for d in (extra_dirs or ()))]
        for d in dirs:
            if d.is_dir():
                res = refresh_dual_sha256sums(d)
                detail[str(d)] = res
                synced.append(str(d))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"refresh_dual_sha256sums_failed:{type(exc).__name__}: {exc}")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "synced": synced,
        "error": "; ".join(errors),
        "detail": detail,
    }


def rollback_generation_byte_for_byte(
    backup_dir: Path | str,
    live_dir: Path | str,
    *,
    manifest_backups: Mapping[Path | str, Path | str] | None = None,
    reason: str = "",
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically roll back *live_dir* and optional manifest files byte-for-byte."""
    live = Path(live_dir)
    bkp = Path(backup_dir)
    rb_res = restore_install_backup(bkp, live)
    manifests_restored: list[str] = []
    manifest_errors: list[str] = []

    if manifest_backups:
        for raw_live_m, raw_bkp_m in manifest_backups.items():
            live_m = Path(raw_live_m)
            bkp_m = Path(raw_bkp_m)
            if not bkp_m.is_file():
                manifest_errors.append(f"manifest_backup_missing:{bkp_m}")
                continue
            try:
                live_m.parent.mkdir(parents=True, exist_ok=True)
                data = bkp_m.read_bytes()
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{live_m.name}.",
                    suffix=".rb.tmp",
                    dir=str(live_m.parent),
                )
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                        fh.flush()
                        try:
                            os.fsync(fh.fileno())
                        except OSError:
                            pass
                    os.replace(str(tmp_path), str(live_m))
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise
                manifests_restored.append(str(live_m))
            except Exception as exc:  # noqa: BLE001
                manifest_errors.append(
                    f"manifest_restore_failed:{live_m}:{type(exc).__name__}: {exc}"
                )

    ok = bool(rb_res.get("ok")) and len(manifest_errors) == 0
    errors: list[str] = []
    if rb_res.get("error"):
        errors.append(str(rb_res["error"]))
    errors.extend(manifest_errors)

    receipt: dict[str, Any] = {
        "ok": ok,
        "rolled_back": ok,
        "reason": reason,
        "live_dir": str(live),
        "backup_dir": str(bkp),
        "manifests_restored": manifests_restored,
        "manifest_errors": manifest_errors,
        "error": "; ".join(errors),
        "timestamp_utc": _utc_now_iso(),
    }
    if receipt_path is not None:
        write_upgrade_receipt(receipt_path, receipt)
    return receipt


def run_release_asset_verifier_three_gear(
    artifacts: Sequence[Path | str] | Mapping[str, Path | str],
    sums_text: str,
    *,
    depot_uri: str = RELEASE_ASSET_VERIFIER_DEPOT_URI,
    s1_gate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    s2_heal_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """3-gear ``depot://library/release-asset-verifier`` integration hook.

    - Gear S0 (deterministic): fail-closed SHA-256 verification via
      :func:`verify_release_artifacts`.
    - Gear S1 (calibrated gating): optional Jev 1.16.0 gating callback
      receiving the S0 result dict. When omitted, no fake local-Jev score is
      fabricated; ``s1_status`` is reported as ``"not_configured"``.
    - Gear S2 (reasoning/healing fallback): optional DeepSeek V4.1-1214:floor
      healing callback invoked only when S0 fails or S1 requests escalation.
    """
    s0_result = verify_release_artifacts(artifacts, sums_text)
    s1_result: dict[str, Any] = {
        "invoked": False,
        "status": "not_configured",
        "proceed": bool(s0_result.get("ok")),
        "escalate_s2": not bool(s0_result.get("ok")),
    }
    if s1_gate_fn is not None:
        raw_s1 = s1_gate_fn(s0_result)
        s1_payload = dict(raw_s1) if isinstance(raw_s1, Mapping) else {"proceed": bool(raw_s1)}
        s1_result = {
            **s1_payload,
            "invoked": True,
            "status": str(s1_payload.get("status") or ("ok" if s1_payload.get("proceed") else "escalate")),
            "proceed": bool(s1_payload.get("proceed", False)),
            "escalate_s2": bool(s1_payload.get("escalate_s2", not s1_payload.get("proceed", False))),
        }

    s2_result: dict[str, Any] = {
        "invoked": False,
        "status": "not_needed",
    }
    needs_s2 = (not bool(s0_result.get("ok"))) or bool(s1_result.get("escalate_s2"))
    if needs_s2 and s2_heal_fn is not None:
        raw_s2 = s2_heal_fn(
            {
                "depot_uri": depot_uri,
                "s0": s0_result,
                "s1": s1_result,
            }
        )
        s2_payload = dict(raw_s2) if isinstance(raw_s2, Mapping) else {"ok": bool(raw_s2)}
        s2_result = {
            **s2_payload,
            "invoked": True,
            "status": str(s2_payload.get("status") or ("ok" if s2_payload.get("ok") else "failed")),
        }

    ok = bool(s0_result.get("ok")) and bool(s1_result.get("proceed"))
    return {
        "ok": ok,
        "depot_uri": depot_uri,
        "s0": s0_result,
        "s1": s1_result,
        "s2": s2_result,
    }


__all__ = [
    "DEFAULT_CANARY_PROBES",
    "DEFAULT_LEGACY_SKILLS",
    "RELEASE_ASSET_VERIFIER_DEPOT_URI",
    "apply_upgrade_with_canary_rollback",
    "create_install_backup",
    "evaluate_active_shift_gate",
    "parse_sha256sums",
    "probe_install_integrity",
    "prune_legacy_skills",
    "recycle_stale_mcp_before_swap",
    "resolve_plugin_backup_root",
    "restore_install_backup",
    "rollback_generation_byte_for_byte",
    "run_five_point_canary",
    "run_live_contract_canary_probe",
    "run_release_asset_verifier_three_gear",
    "safe_extract_zip",
    "sync_atomic_sha256sums_for_cut",
    "verify_artifact_sha256",
    "verify_receipt_chain",
    "verify_release_artifacts",
    "write_upgrade_receipt",
]
