"""SHA-256-verified Python bridge for native Bucket-A public-hygiene scanning.

Attempts ``<fractalpus-native> hygiene-scan`` only when the binary exists,
passes SHA-256 verification via :func:`verify_binary_sha256`, and supports the
``hygiene-scan`` subcommand. Fails closed to a pure-Python stdlib Bucket-A
public-hygiene scan on any verification, availability, execution, or parse
failure.

Zero invented concurrency caps. Zero literal host paths or secret tokens.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.blood_path import locate_fractalpus_native
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    SHA256SUMS_FILENAME,
    UNIFIED_MANIFEST_FILENAME,
    verify_binary_sha256,
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
    }
)

_UNKNOWN_SUBCOMMAND_MARKERS: tuple[str, ...] = (
    "unknown subcommand",
    "unrecognized subcommand",
    "unknown command",
    "unrecognized command",
    "invalid choice",
    "not a valid subcommand",
    "unsupported subcommand",
    "no such subcommand",
)

# Conservative batch budget below Windows CreateProcessW (32,767 chars) command-line limit.
_NATIVE_ARG_BUDGET_CHARS = 24_000


def _batch_file_args(paths: list[Path], base_cmd_len: int) -> list[list[str]]:
    """Split file paths into OS-safe command-line batches for native scan invocation."""
    batches: list[list[str]] = []
    current: list[str] = []
    current_len = base_cmd_len
    for path in paths:
        arg = str(path)
        added_len = len(arg) + 3  # account for space + optional quoting
        if current and current_len + added_len > _NATIVE_ARG_BUDGET_CHARS:
            batches.append(current)
            current = []
            current_len = base_cmd_len
        current.append(arg)
        current_len += added_len
    if current:
        batches.append(current)
    return batches


def _build_hygiene_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """Build Bucket-A hygiene regexes dynamically to avoid self-matching literals."""
    win_users_bs = r"[A-Za-z]:" + r"\\" + "Users" + r"\\" + r"[^\s\"'\\/:*?<>|]+"
    win_users_fs = r"[A-Za-z]:" + "/" + "Users" + "/" + r"[^\s\"'\\/:*?<>|]+"
    win_docs_bs = (
        r"[A-Za-z]:" + r"\\" + "Documents and Settings" + r"\\" + r"[^\s\"'\\/:*?<>|]+"
    )
    mac_users = (
        r"(?<![A-Za-z0-9._-])"
        + "/"
        + "Users"
        + "/"
        + r"[A-Za-z0-9._-]+"
        + "/"
    )
    linux_home = (
        r"(?<![A-Za-z0-9._-])"
        + "/"
        + "home"
        + "/"
        + r"[A-Za-z0-9._-]+"
        + "/"
    )
    gh_pat = (
        r"\b(?:"
        + "gh"
        + "p_|"
        + "gh"
        + "o_|"
        + "gh"
        + "u_|"
        + "gh"
        + "s_|"
        + "github_"
        + "pat_"
        + r")[A-Za-z0-9_]{20,}\b"
    )
    sk_token = r"\b" + "s" + "k-" + r"(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"
    aws_key = r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"
    slack_token = r"\b" + "xo" + "x[bp]-" + r"[0-9A-Za-z-]{10,}\b"
    google_key = r"\b" + "AI" + "za" + r"[0-9A-Za-z_-]{35}\b"
    private_key = (
        "-----BEGIN " + r"(?:RSA |EC |DSA |OPENSSH |PGP )?" + "PRIVATE KEY-----"
    )
    return (
        ("host_path_windows_users", re.compile(win_users_bs)),
        ("host_path_windows_users", re.compile(win_users_fs)),
        ("host_path_windows_docs", re.compile(win_docs_bs)),
        ("host_path_macos_users", re.compile(mac_users)),
        ("host_path_linux_home", re.compile(linux_home)),
        ("secret_github_token", re.compile(gh_pat)),
        ("secret_api_key", re.compile(sk_token)),
        ("secret_aws_access_key", re.compile(aws_key)),
        ("secret_slack_token", re.compile(slack_token)),
        ("secret_google_api_key", re.compile(google_key)),
        ("secret_private_key_header", re.compile(private_key)),
    )


_HYGIENE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = _build_hygiene_patterns()
_COMBINED_HYGIENE_RE: re.Pattern[str] = re.compile(
    "|".join(f"(?:{pattern.pattern})" for _, pattern in _HYGIENE_PATTERNS)
)


def _iter_scan_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if not target.is_dir():
        return []
    files: list[Path] = []
    for root, dirs, filenames in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        root_path = Path(root)
        for name in sorted(filenames):
            files.append(root_path / name)
    return files


def _is_probably_binary(data: bytes) -> bool:
    sample = data[:4096]
    return b"\x00" in sample


def _redact_match(value: str) -> str:
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:4] + "..." + value[-4:]


def scan_public_hygiene_python(target: Path | str) -> tuple[int, list[dict[str, Any]]]:
    """Pure-Python Bucket-A public-hygiene scan over a file or directory."""
    root = Path(target)
    files = _iter_scan_files(root)
    scanned_count = 0
    findings: list[dict[str, Any]] = []

    for fpath in files:
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if _is_probably_binary(raw):
            continue
        scanned_count += 1
        text = raw.decode("utf-8", errors="ignore")
        rel = (
            fpath.name
            if root.is_file()
            else str(fpath.relative_to(root)).replace("\\", "/")
        )
        if not text or _COMBINED_HYGIENE_RE.search(text) is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_id, pattern in _HYGIENE_PATTERNS:
                match = pattern.search(line)
                if match is not None:
                    findings.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "rule": rule_id,
                            "preview": _redact_match(match.group(0)),
                        }
                    )
    return scanned_count, findings


def _discover_verification_files(
    binary_path: Path,
    *,
    manifest_path: Path | str | None = None,
    sha256sums_path: Path | str | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    parent = binary_path.parent
    primary_sums: Path | None = None
    fallback_sums: Path | None = None
    resolved_manifest: Path | None = Path(manifest_path) if manifest_path is not None else None

    if sha256sums_path is not None:
        primary_sums = Path(sha256sums_path)
    else:
        cand_main = parent / MAIN_RELEASE_SHA256SUMS_FILENAME
        cand_prefixed = parent / SHA256SUMS_FILENAME
        if cand_main.is_file():
            primary_sums = cand_main
        if cand_prefixed.is_file():
            if primary_sums is None:
                primary_sums = cand_prefixed
            else:
                fallback_sums = cand_prefixed

    if resolved_manifest is None:
        for name in (UNIFIED_MANIFEST_FILENAME, MANIFEST_FILENAME):
            cand = parent / name
            if cand.is_file():
                resolved_manifest = cand
                break

    return primary_sums, fallback_sums, resolved_manifest


def _is_subcommand_unsupported(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    if any(marker in combined for marker in _UNKNOWN_SUBCOMMAND_MARKERS):
        return True
    return "hygiene-scan" in combined and ("unknown" in combined or "unrecognized" in combined)


def _parse_native_payload(raw_stdout: str) -> tuple[int, list[dict[str, Any]]] | None:
    text = (raw_stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    raw_findings = parsed.get("findings")
    if not isinstance(raw_findings, list):
        return None
    raw_scanned = parsed.get("scanned_count", 0)
    if isinstance(raw_scanned, bool) or not isinstance(raw_scanned, int) or raw_scanned < 0:
        return None
    findings: list[dict[str, Any]] = []
    for item in raw_findings:
        if isinstance(item, Mapping):
            findings.append(dict(item))
        else:
            findings.append({"detail": str(item)})
    return raw_scanned, findings


def run_native_hygiene_scan(
    path: Path | str,
    *,
    expected_sha256: str | None = None,
    manifest_path: Path | str | None = None,
    sha256sums_path: Path | str | None = None,
    binary_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Run Bucket-A public-hygiene scan via SHA-256-verified native binary or Python fallback."""
    t0 = time.perf_counter()
    target = Path(path)

    def _elapsed_ms() -> float:
        return round((time.perf_counter() - t0) * 1000.0, 3)

    if not target.exists():
        return {
            "ok": False,
            "used_native": False,
            "latency_ms": _elapsed_ms(),
            "binary_sha256": None,
            "fallback_reason": "target_missing",
            "scanned_count": 0,
            "findings": [],
        }

    located: Path | None
    if binary_path is not None:
        cand = Path(binary_path)
        located = cand if cand.is_file() else None
    else:
        located = locate_fractalpus_native(env=env, repo_root=repo_root)

    binary_sha256: str | None = None
    fallback_reason: str | None = None

    if located is None:
        fallback_reason = "binary_absent"
    else:
        primary_sums, fallback_sums, resolved_manifest = _discover_verification_files(
            located,
            manifest_path=manifest_path,
            sha256sums_path=sha256sums_path,
        )
        verification = verify_binary_sha256(
            located,
            expected_sha256=expected_sha256,
            sha256sums_path=primary_sums,
            fallback_sha256sums_path=fallback_sums,
            manifest_path=resolved_manifest,
            auto_repair_stale_sums=False,
        )
        binary_sha256 = verification.actual_sha256
        if not verification.verified:
            fallback_reason = str(verification.reason or "sha256_verification_failed")
        else:
            scan_files = _iter_scan_files(target)
            if not scan_files:
                return {
                    "ok": True,
                    "used_native": True,
                    "latency_ms": _elapsed_ms(),
                    "binary_sha256": binary_sha256,
                    "fallback_reason": None,
                    "scanned_count": 0,
                    "findings": [],
                }
            base_cmd = [str(located), "hygiene-scan", "scan", "--json"]
            base_len = sum(len(part) + 3 for part in base_cmd)
            batches = _batch_file_args(scan_files, base_len)
            total_scanned = 0
            all_findings: list[dict[str, Any]] = []
            for batch in batches:
                cmd = [*base_cmd, *batch]
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=timeout_seconds,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    fallback_reason = "native_timeout"
                    break
                except OSError as exc:
                    fallback_reason = f"native_exec_error:{type(exc).__name__}"
                    break
                if proc.returncode in (0, 1):
                    parsed = _parse_native_payload(proc.stdout or "")
                    if parsed is not None:
                        batch_scanned, batch_findings = parsed
                        total_scanned += batch_scanned
                        all_findings.extend(batch_findings)
                        continue
                    if proc.returncode == 0:
                        fallback_reason = "native_invalid_json"
                        break
                if _is_subcommand_unsupported(proc.stderr or "", proc.stdout or ""):
                    fallback_reason = "native_subcommand_unsupported"
                else:
                    fallback_reason = f"native_exit_{proc.returncode}"
                break
            else:
                return {
                    "ok": len(all_findings) == 0,
                    "used_native": True,
                    "latency_ms": _elapsed_ms(),
                    "binary_sha256": binary_sha256,
                    "fallback_reason": None,
                    "scanned_count": total_scanned,
                    "findings": all_findings,
                }

    scanned_count, findings = scan_public_hygiene_python(target)
    return {
        "ok": len(findings) == 0,
        "used_native": False,
        "latency_ms": _elapsed_ms(),
        "binary_sha256": binary_sha256,
        "fallback_reason": fallback_reason,
        "scanned_count": scanned_count,
        "findings": findings,
    }


__all__ = [
    "run_native_hygiene_scan",
    "scan_public_hygiene_python",
]
