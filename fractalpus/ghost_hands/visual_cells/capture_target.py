"""Loopback target validation, atomic writes, and trace serialization."""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fractalpus.ghost_hands.errors import BlockedOriginError
from fractalpus.ghost_hands.native_bridge import normalize_origin
from fractalpus.ghost_hands.trace_validator import serialize_trace_v1
from fractalpus.ghost_hands.visual_cells.capture_constants import (
    _EXPLICIT_SCHEME_RE,
    _WINDOWS_DRIVE_RE,
)


def _is_loopback_host(hostname: str) -> bool:
    """Return True strictly for localhost or loopback IP addresses."""
    host = hostname.lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_and_resolve_target(
    target: str,
    repo_root: str | Path | None = None,
) -> tuple[str, str, str, Path | None]:
    """Validate target strictly and return (navigate_url, app_origin, route_pattern, resolved_file)."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Visual QA target must be a non-empty string")

    raw_target = target.strip()
    lower_target = raw_target.lower()

    if lower_target.startswith(("http://", "https://")):
        parsed = urlsplit(raw_target)
        normalized_origin = normalize_origin(raw_target)
        hostname = parsed.hostname
        if not hostname or not _is_loopback_host(hostname):
            raise BlockedOriginError(
                f"Visual QA HTTP(S) target must use a strict loopback host (got {hostname!r})",
                details={"target": raw_target, "origin": normalized_origin, "hostname": hostname},
            )
        route_pattern = parsed.path or "/"
        return raw_target, normalized_origin, route_pattern, None

    if lower_target.startswith("file://"):
        parsed = urlsplit(raw_target)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raise BlockedOriginError(
                f"Visual QA file:// target must not reference a remote host ({parsed.netloc!r})",
                details={"target": raw_target, "netloc": parsed.netloc},
            )
        local_path = Path(urllib.request.url2pathname(parsed.path))
        resolved = local_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                errno.ENOENT,
                f"Visual QA target file not found: {resolved}",
                str(resolved),
            )
        return resolved.as_uri(), "file://local", resolved.name or "/", resolved

    if _EXPLICIT_SCHEME_RE.match(raw_target) and not _WINDOWS_DRIVE_RE.match(raw_target):
        scheme = raw_target.split(":", 1)[0].lower()
        raise BlockedOriginError(
            f"Unsupported URL scheme for Visual QA target: {scheme!r}",
            details={"target": raw_target, "scheme": scheme},
        )

    candidate = Path(raw_target).expanduser()
    if not candidate.is_file() and repo_root is not None and not candidate.is_absolute():
        repo_candidate = Path(repo_root) / raw_target
        if repo_candidate.is_file():
            candidate = repo_candidate
    if not candidate.is_file():
        raise FileNotFoundError(
            errno.ENOENT,
            f"Visual QA target file not found: {target}",
            str(candidate),
        )

    resolved = candidate.resolve()
    route_pattern = resolved.name or "/"
    if repo_root is not None:
        try:
            route_pattern = "/" + resolved.relative_to(Path(repo_root).resolve()).as_posix()
        except ValueError:
            pass
    return resolved.as_uri(), "file://local", route_pattern, resolved


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 LF text to *path* using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _slugify(value: str, default: str = "target", max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", value.lower()).strip("_-")
    if not slug:
        return default
    return slug[:max_len]


def _write_trace(
    trace_path: Path,
    *,
    target_label: str,
    ok: bool,
    start_ns: int,
) -> None:
    """Write a trace file atomically (canonical v1 NDJSON for .ndjson/.jsonl, JSON object otherwise)."""
    run_digest = hashlib.sha256(f"{target_label}:{start_ns}".encode()).hexdigest()[:10]
    run_slug = f"vqa_{run_digest}"
    target_slug = _slugify(target_label, default="page")
    t0 = max(0, start_ns // 1000)

    def _ev(
        seq: int,
        kind: str,
        *,
        ref: int | None = None,
        approval: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "v": 1,
            "run": run_slug,
            "seq": seq,
            "t_us": t0 + seq,
            "source": "sim",
            "agent": "visual_qa",
            "task": "visual_qa_audit",
            "seat": 0,
            "epoch": 0,
            "scene": 0,
            "target": target_slug,
            "branch": "main",
            "approval": approval,
            "kind": kind,
            "ref": ref,
            "reason": reason,
        }

    if ok:
        events = [
            _ev(0, "observe"),
            _ev(1, "approve", ref=0),
            _ev(2, "dispatch", ref=0, approval=1),
            _ev(3, "verify", ref=2),
        ]
    else:
        events = [
            _ev(0, "observe"),
            _ev(1, "block", ref=0, reason="visual_defect"),
        ]

    if trace_path.suffix.lower() in {".ndjson", ".jsonl"}:
        content = serialize_trace_v1(events)
    else:
        payload = {
            "v": 1,
            "run": run_slug,
            "ok": ok,
            "target": target_label,
            "events": events,
        }
        content = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    _atomic_write_text(trace_path, content)
