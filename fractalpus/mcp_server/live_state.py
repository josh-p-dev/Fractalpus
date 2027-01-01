"""Atomic MCP upgrade-epoch and live-manifest state helpers.

Pure-stdlib, zero external dependencies. Used by ``fractalpus.local_self_upgrade``
and MCP lifecycle tooling to stamp a non-null monotonic ``observed_upgrade_epoch``
and SHA-256 digest into ``.ops/upgrade_epoch.json`` and ``.ops/mcp_server_live.json``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UPGRADE_EPOCH_NAME = "upgrade_epoch.json"
MCP_LIVE_MANIFEST_NAME = "mcp_server_live.json"
_NO_WINDOW_FLAGS: int = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest().lower()


def compute_sha256_file(path: Path | str | None) -> str:
    """Return lowercase hex SHA-256 digest of ``path``, or ``''`` if missing/unreadable."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    target = Path(raw)
    try:
        if not target.is_file():
            return ""
        hasher = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest().lower()
    except OSError:
        return ""


def resolve_head_commit_sha(repo_root: Path | str) -> str:
    """Resolve current git HEAD commit SHA cleanly without popping a console window."""
    root = Path(repo_root).expanduser().resolve()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5.0,
            shell=False,
            creationflags=_NO_WINDOW_FLAGS,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bytes:
    """Atomically write JSON with fsync + os.replace and return exact written bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(raw)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return raw


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_upgrade_epoch(repo_root: Path | str) -> dict[str, Any] | None:
    """Read ``.ops/upgrade_epoch.json`` if present and valid."""
    root = Path(repo_root).expanduser().resolve()
    return _read_json_dict(root / ".ops" / UPGRADE_EPOCH_NAME)


def read_mcp_server_live(repo_root: Path | str) -> dict[str, Any] | None:
    """Read ``.ops/mcp_server_live.json`` if present and valid."""
    root = Path(repo_root).expanduser().resolve()
    return _read_json_dict(root / ".ops" / MCP_LIVE_MANIFEST_NAME)


def _extract_epoch_int(existing: dict[str, Any] | None) -> int | None:
    if isinstance(existing, dict):
        for key in ("upgrade_epoch", "epoch"):
            cand = existing.get(key)
            if isinstance(cand, int) and not isinstance(cand, bool) and cand >= 0:
                return cand
            if isinstance(cand, str) and cand.strip().isdigit():
                return int(cand.strip())
    return None


def _next_monotonic_epoch(existing: dict[str, Any] | None, requested: int | None) -> int:
    prev_val = _extract_epoch_int(existing)
    if requested is not None and not isinstance(requested, bool) and int(requested) > 0:
        req_int = int(requested)
        if prev_val is not None and req_int < prev_val:
            raise ValueError(
                f"Monotonic epoch regression rejected: requested={req_int} < current={prev_val}"
            )
        return req_int
    return (prev_val + 1) if prev_val is not None else 1


def _matches_artifact_identity(
    existing: dict[str, Any] | None,
    *,
    commit_sha: str,
    native_binary_sha256: str,
    wheel_sha256: str,
) -> bool:
    if not isinstance(existing, dict):
        return False
    prev_epoch = _extract_epoch_int(existing)
    if prev_epoch is None or prev_epoch <= 0:
        return False
    norm_commit = str(commit_sha or "").strip()
    norm_native = str(native_binary_sha256 or "").strip().lower()
    norm_wheel = str(wheel_sha256 or "").strip().lower()
    if not (norm_commit or norm_native or norm_wheel):
        return False
    if norm_commit and str(existing.get("commit_sha") or "").strip() != norm_commit:
        return False
    if norm_native and str(existing.get("native_binary_sha256") or "").strip().lower() != norm_native:
        return False
    return not (norm_wheel and str(existing.get("wheel_sha256") or "").strip().lower() != norm_wheel)


def _resolve_package_version(repo_root: Path) -> str:
    """Resolve current Fractalpus package version from pyproject.toml or package metadata."""
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            raw_text = pyproject.read_text(encoding="utf-8")
            try:
                import tomllib

                parsed = tomllib.loads(raw_text)
                proj = parsed.get("project")
                if isinstance(proj, dict):
                    ver = str(proj.get("version") or "").strip()
                    if ver:
                        return ver
            except (ImportError, ValueError, TypeError):
                pass
            match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', raw_text)
            if match:
                return match.group(1).strip()
        except OSError:
            pass
    try:
        import fractalpus

        return str(getattr(fractalpus, "__version__", "") or "").strip()
    except ImportError:
        return ""


def _compute_epoch_payload_sha256(payload: dict[str, Any]) -> str:
    """Compute deterministic non-circular SHA-256 over epoch payload excluding upgrade_epoch_sha256."""
    filtered = {k: v for k, v in payload.items() if k != "upgrade_epoch_sha256"}
    canonical = (json.dumps(filtered, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return compute_sha256_bytes(canonical)


def _extract_prior_generation_digest(existing: dict[str, Any] | None) -> str | None:
    if not isinstance(existing, dict):
        return None
    claimed = str(existing.get("upgrade_epoch_sha256") or "").strip().lower()
    if claimed:
        return claimed
    if _extract_epoch_int(existing) is not None:
        return _compute_epoch_payload_sha256(existing)
    return None


def stamp_upgrade_epoch(
    repo_root: Path | str,
    *,
    version: str,
    commit_sha: str = "",
    native_binary_sha256: str = "",
    wheel_sha256: str = "",
    epoch: int | None = None,
    expected_epoch: int | None = None,
    skip_if_unchanged: bool = False,
    pending_generation: bool = False,
    source: str = "local_self_upgrade",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically bump and persist ``.ops/upgrade_epoch.json`` with monotonic CAS epoch & SHA-256."""
    root = Path(repo_root).expanduser().resolve()
    epoch_path = root / ".ops" / UPGRADE_EPOCH_NAME
    existing = _read_json_dict(epoch_path)
    current_epoch = _extract_epoch_int(existing)

    if expected_epoch is not None and not isinstance(expected_epoch, bool):
        expected_int = int(expected_epoch)
        actual_int = current_epoch if current_epoch is not None else 0
        if actual_int != expected_int:
            raise RuntimeError(
                f"Upgrade epoch CAS mismatch: expected_epoch={expected_int}, actual_epoch={actual_int}"
            )

    resolved_sha = str(commit_sha or "").strip() or resolve_head_commit_sha(root)
    norm_native = str(native_binary_sha256 or "").strip().lower()
    norm_wheel = str(wheel_sha256 or "").strip().lower()

    if skip_if_unchanged and _matches_artifact_identity(
        existing,
        commit_sha=resolved_sha,
        native_binary_sha256=norm_native,
        wheel_sha256=norm_wheel,
    ):
        existing_digest = (
            str(existing.get("upgrade_epoch_sha256") or "").strip().lower()
            or _compute_epoch_payload_sha256(existing)
        )
        existing_prior = str(existing.get("prior_generation_digest") or "").strip().lower() or None
        return {
            "path": str(epoch_path),
            "upgrade_epoch": int(current_epoch or 0),
            "upgrade_epoch_sha256": existing_digest,
            "prior_generation_digest": existing_prior,
            "commit_sha": str(existing.get("commit_sha") or resolved_sha),
            "native_binary_sha256": existing.get("native_binary_sha256"),
            "wheel_sha256": existing.get("wheel_sha256"),
            "version": str(existing.get("version") or version or "").strip(),
            "updated_utc": str(existing.get("updated_utc") or ""),
            "skipped_unchanged": True,
        }

    next_epoch = _next_monotonic_epoch(existing, epoch)
    prior_digest = _extract_prior_generation_digest(existing)

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "upgrade_epoch": next_epoch,
        "version": str(version or "").strip(),
        "commit_sha": resolved_sha,
        "native_binary_sha256": norm_native or None,
        "wheel_sha256": norm_wheel or None,
        "prior_generation_digest": prior_digest,
        "generation_state": "pending" if pending_generation else "active",
        "pending_generation": next_epoch if pending_generation else None,
        "source": str(source or "local_self_upgrade").strip() or "local_self_upgrade",
        "updated_utc": _utc_now_iso(),
    }
    if extra:
        for key, value in extra.items():
            if key not in payload:
                payload[key] = value

    digest = _compute_epoch_payload_sha256(payload)
    payload["upgrade_epoch_sha256"] = digest
    _atomic_write_json(epoch_path, payload)
    return {
        "path": str(epoch_path),
        "upgrade_epoch": next_epoch,
        "upgrade_epoch_sha256": digest,
        "prior_generation_digest": prior_digest,
        "commit_sha": resolved_sha,
        "native_binary_sha256": payload["native_binary_sha256"],
        "wheel_sha256": payload["wheel_sha256"],
        "version": payload["version"],
        "updated_utc": payload["updated_utc"],
        "skipped_unchanged": False,
    }


def stamp_mcp_server_live_epoch(
    repo_root: Path | str,
    *,
    observed_upgrade_epoch: int | str,
    observed_upgrade_epoch_sha256: str,
    prior_generation_digest: str = "",
    commit_sha: str = "",
    native_binary_sha256: str = "",
    wheel_sha256: str = "",
    version: str = "",
    mark_reload_required: bool = False,
    caller_role: str = "serving_process",
) -> dict[str, Any]:
    """Atomically stamp non-null ``observed_upgrade_epoch`` + SHA-256 onto ``.ops/mcp_server_live.json``.

    When ``caller_role == "upgrader"``, the caller may ONLY publish ``pending_generation`` /
    ``target_generation`` with ``reload_required=True`` and CANNOT stamp serving-PID active
    acknowledgement (``upgrade_epoch``, ``loaded_generation``, or ``serving_pid``).
    """
    root = Path(repo_root).expanduser().resolve()
    manifest_path = root / ".ops" / MCP_LIVE_MANIFEST_NAME
    existing = _read_json_dict(manifest_path) or {
        "schema_version": "1.0",
        "server_name": "fractalpus",
        "pid": os.getpid(),
        "repo_root": str(root),
        "tool_count": 0,
        "tools": [],
    }

    digest = str(observed_upgrade_epoch_sha256 or "").strip().lower()
    prior_digest = str(prior_generation_digest or "").strip().lower()
    is_upgrader = str(caller_role or "").strip().lower() == "upgrader"
    effective_reload_required = True if is_upgrader else bool(mark_reload_required)

    if is_upgrader:
        existing["pending_generation"] = observed_upgrade_epoch
        existing["target_generation"] = observed_upgrade_epoch
        existing["pending_upgrade_epoch_sha256"] = digest or None
        existing["generation_state"] = "pending"
    else:
        existing["observed_upgrade_epoch"] = observed_upgrade_epoch
        existing["observed_upgrade_epoch_sha256"] = digest or None
        if not effective_reload_required:
            existing["upgrade_epoch"] = observed_upgrade_epoch
            existing["upgrade_epoch_sha256"] = digest or None
            existing["loaded_generation"] = observed_upgrade_epoch
            existing["generation_state"] = "active"
            existing["pending_generation"] = None
    if prior_digest:
        existing["prior_generation_digest"] = prior_digest
    elif "prior_generation_digest" not in existing:
        existing["prior_generation_digest"] = None
    existing["reload_required"] = effective_reload_required
    if commit_sha:
        existing["commit_sha"] = str(commit_sha).strip()
    if native_binary_sha256:
        existing["native_binary_sha256"] = str(native_binary_sha256).strip().lower()
    if wheel_sha256:
        existing["wheel_sha256"] = str(wheel_sha256).strip().lower()
    if version:
        existing["version"] = str(version).strip()
    existing["updated_utc"] = _utc_now_iso()

    _atomic_write_json(manifest_path, existing)
    return existing


def ack_serving_process_generation(
    repo_root: Path | str,
    *,
    loaded_generation: int | str,
    loaded_generation_sha256: str,
    prior_generation_digest: str = "",
    commit_sha: str = "",
    native_binary_sha256: str = "",
    wheel_sha256: str = "",
    version: str = "",
    serving_pid: int | None = None,
) -> dict[str, Any]:
    """Acknowledge that the actual serving process has loaded ``loaded_generation``.

    Transitions ``.ops/mcp_server_live.json`` from ``pending`` -> ``active``
    (``reload_required=False``) and stamps the serving process's own ``serving_pid``
    and loaded artifact digests.
    """
    root = Path(repo_root).expanduser().resolve()
    manifest_path = root / ".ops" / MCP_LIVE_MANIFEST_NAME
    existing = _read_json_dict(manifest_path) or {
        "schema_version": "1.0",
        "server_name": "fractalpus",
        "repo_root": str(root),
        "tool_count": 0,
        "tools": [],
    }
    pid_val = int(serving_pid) if serving_pid is not None else os.getpid()
    resolved_version = str(version or "").strip() or _resolve_package_version(root)
    digest = str(loaded_generation_sha256 or "").strip().lower()
    if not digest:
        fallback_payload = f"{loaded_generation}|{commit_sha}|{resolved_version}".encode()
        digest = compute_sha256_bytes(fallback_payload)

    explicit_prior = str(prior_generation_digest or "").strip().lower()
    if explicit_prior:
        resolved_prior: str | None = explicit_prior
    else:
        existing_active = (
            str(existing.get("loaded_generation_digest") or "").strip().lower()
            or str(existing.get("upgrade_epoch_sha256") or "").strip().lower()
        )
        if existing_active and existing_active != digest:
            resolved_prior = existing_active
        else:
            epoch_data = read_upgrade_epoch(root) or {}
            epoch_prior = str(epoch_data.get("prior_generation_digest") or "").strip().lower()
            existing_prior = str(existing.get("prior_generation_digest") or "").strip().lower()
            resolved_prior = epoch_prior or existing_prior or None

    now_iso = _utc_now_iso()

    existing["pid"] = pid_val
    existing["serving_pid"] = pid_val
    existing["loaded_generation"] = loaded_generation
    existing["loaded_generation_digest"] = digest
    existing["observed_upgrade_epoch"] = loaded_generation
    existing["observed_upgrade_epoch_sha256"] = digest
    existing["upgrade_epoch"] = loaded_generation
    existing["upgrade_epoch_sha256"] = digest
    existing["prior_generation_digest"] = resolved_prior
    existing["pending_generation"] = None
    existing["generation_state"] = "active"
    existing["reload_required"] = False
    existing["acknowledged_utc"] = now_iso
    if commit_sha:
        existing["commit_sha"] = str(commit_sha).strip()
    if native_binary_sha256:
        existing["native_binary_sha256"] = str(native_binary_sha256).strip().lower()
    if wheel_sha256:
        existing["wheel_sha256"] = str(wheel_sha256).strip().lower()
    if resolved_version:
        existing["version"] = resolved_version
    existing["updated_utc"] = now_iso

    _atomic_write_json(manifest_path, existing)
    return existing


def _normalize_tool_names(tools: Any) -> list[str]:
    """Return sorted, deduplicated tool names derived dynamically from a registry."""
    if tools is None:
        return []
    raw_items: list[Any]
    if isinstance(tools, dict):
        raw_items = list(tools.keys())
    elif isinstance(tools, (str, bytes)):
        raw_items = [tools]
    else:
        try:
            raw_items = list(tools)
        except TypeError:
            return []
    names: set[str] = set()
    for item in raw_items:
        candidate = ""
        if isinstance(item, str):
            candidate = item.strip()
        elif isinstance(item, dict):
            candidate = str(item.get("name") or "").strip()
        else:
            attr = getattr(item, "name", None)
            if isinstance(attr, str):
                candidate = attr.strip()
        if candidate:
            names.add(candidate)
    return sorted(names)


def _compute_reload_required(root: Path, observed_epoch: Any) -> bool:
    """Return True when ``.ops/upgrade_epoch.json`` has advanced past ``observed_epoch``."""
    epoch_data = read_upgrade_epoch(root)
    current_epoch = _extract_epoch_int(epoch_data)
    if current_epoch is None:
        return False
    obs_int: int | None = None
    if isinstance(observed_epoch, int) and not isinstance(observed_epoch, bool) and observed_epoch >= 0:
        obs_int = observed_epoch
    elif isinstance(observed_epoch, str) and observed_epoch.strip().isdigit():
        obs_int = int(observed_epoch.strip())
    if obs_int is None:
        return True
    return current_epoch > obs_int


def register_mcp_server_live(
    repo_root: Path | str,
    *,
    tools: Any,
    version: str = "",
    observed_upgrade_epoch: int | str | None = None,
    observed_upgrade_epoch_sha256: str = "",
    serving_pid: int | None = None,
    server_name: str = "fractalpus",
    commit_sha: str = "",
) -> dict[str, Any]:
    """Atomically register an active MCP server with dynamic ``tool_count`` and version."""
    root = Path(repo_root).expanduser().resolve()
    manifest_path = root / ".ops" / MCP_LIVE_MANIFEST_NAME
    existing = _read_json_dict(manifest_path) or {}
    tool_list = _normalize_tool_names(tools)
    resolved_version = str(version or "").strip() or _resolve_package_version(root)
    pid_val = int(serving_pid) if serving_pid is not None else os.getpid()

    epoch_data = read_upgrade_epoch(root) or {}
    effective_epoch: int | str | None = observed_upgrade_epoch
    if effective_epoch is None:
        effective_epoch = _extract_epoch_int(epoch_data)
    effective_digest = str(observed_upgrade_epoch_sha256 or "").strip().lower()
    if not effective_digest and epoch_data:
        effective_digest = str(epoch_data.get("upgrade_epoch_sha256") or "").strip().lower()

    reload_required = _compute_reload_required(root, effective_epoch)
    now_iso = _utc_now_iso()
    existing_receipts = existing.get("effective_receipts")
    if not isinstance(existing_receipts, dict):
        existing_receipts = {}

    payload: dict[str, Any] = {
        **existing,
        "schema_version": "1.0",
        "server_name": str(server_name or "fractalpus").strip() or "fractalpus",
        "pid": pid_val,
        "serving_pid": pid_val,
        "repo_root": str(root),
        "version": resolved_version,
        "tools": tool_list,
        "tool_count": len(tool_list),
        "observed_upgrade_epoch": effective_epoch,
        "observed_upgrade_epoch_sha256": effective_digest or None,
        "loaded_generation": effective_epoch,
        "upgrade_epoch": effective_epoch,
        "reload_required": reload_required,
        "generation_state": "pending" if reload_required else "active",
        "effective_invocations": int(existing.get("effective_invocations") or 0),
        "effective_receipts": existing_receipts,
        "updated_utc": now_iso,
    }
    if commit_sha:
        payload["commit_sha"] = str(commit_sha).strip()
    _atomic_write_json(manifest_path, payload)
    return payload


def record_mcp_tool_invocation(
    repo_root: Path | str,
    *,
    tool_name: str,
    status: str = "effective",
    tools: Any = None,
    version: str = "",
    serving_pid: int | None = None,
) -> dict[str, Any]:
    """Atomically increment ``effective_invocations`` and record an ``mcp:<tool_name>`` receipt."""
    clean_tool = str(tool_name or "").strip()
    if not clean_tool:
        raise ValueError("tool_name must be a non-empty string")
    root = Path(repo_root).expanduser().resolve()
    manifest_path = root / ".ops" / MCP_LIVE_MANIFEST_NAME
    existing = _read_json_dict(manifest_path) or {
        "schema_version": "1.0",
        "server_name": "fractalpus",
        "pid": int(serving_pid) if serving_pid is not None else os.getpid(),
        "repo_root": str(root),
        "tool_count": 0,
        "tools": [],
    }
    if tools is not None:
        tool_list = _normalize_tool_names(tools)
        existing["tools"] = tool_list
        existing["tool_count"] = len(tool_list)

    resolved_version = (
        str(version or "").strip()
        or str(existing.get("version") or "").strip()
        or _resolve_package_version(root)
    )
    if resolved_version:
        existing["version"] = resolved_version
    if serving_pid is not None:
        pid_val = int(serving_pid)
        existing["pid"] = pid_val
        existing["serving_pid"] = pid_val

    observed_ref = existing.get("observed_upgrade_epoch")
    if observed_ref is None:
        observed_ref = existing.get("loaded_generation")
    existing["reload_required"] = _compute_reload_required(root, observed_ref)

    next_count = int(existing.get("effective_invocations") or 0) + 1
    now_iso = _utc_now_iso()
    norm_status = str(status or "effective").strip().lower() or "effective"
    receipt_key = f"mcp:{clean_tool}"
    receipt: dict[str, Any] = {
        "receipt_key": receipt_key,
        "tool_name": clean_tool,
        "status": norm_status,
        "timestamp_utc": now_iso,
        "invocation_seq": next_count,
    }
    existing_receipts = existing.get("effective_receipts")
    if not isinstance(existing_receipts, dict):
        existing_receipts = {}
    prev_entry = existing_receipts.get(receipt_key)
    prev_tool_count = int(prev_entry.get("count") or 0) if isinstance(prev_entry, dict) else 0
    existing_receipts[receipt_key] = {
        "receipt_key": receipt_key,
        "tool_name": clean_tool,
        "status": norm_status,
        "count": prev_tool_count + 1,
        "last_timestamp_utc": now_iso,
    }
    existing["effective_invocations"] = next_count
    existing["last_effective_receipt"] = receipt
    existing["effective_receipts"] = existing_receipts
    existing["updated_utc"] = now_iso

    _atomic_write_json(manifest_path, existing)
    return existing


__all__ = [
    "MCP_LIVE_MANIFEST_NAME",
    "UPGRADE_EPOCH_NAME",
    "ack_serving_process_generation",
    "compute_sha256_bytes",
    "compute_sha256_file",
    "read_mcp_server_live",
    "read_upgrade_epoch",
    "record_mcp_tool_invocation",
    "register_mcp_server_live",
    "resolve_head_commit_sha",
    "stamp_mcp_server_live_epoch",
    "stamp_upgrade_epoch",
]
