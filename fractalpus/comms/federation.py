"""Cross-repo federation mesh registry, MCP stdio client, and event router.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
import urllib.parse

from fractalpus.comms.directory import resolve_comms_ops_dir
from fractalpus.comms.envelope import (
    CommsEnvelopeV1,
    make_envelope,
    redact_payload,
    redact_secret_text,
)
from fractalpus.comms.router import send_comms_message
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "FederatedRepoNode",
    "validate_federation_path",
    "load_federation_mesh",
    "register_federated_repo",
    "unregister_federated_repo",
    "subscribe_repo_topic",
    "send_via_mcp_stdio",
    "publish_federated_event",
    "get_federation_status",
]

_MESH_FILENAME = "federation_mesh.json"
_EVENTS_FILENAME = "federation_events.jsonl"
_VALID_TRANSPORT_MODES = frozenset({"mcp_stdio", "local_inbox"})
_VALID_FRAMINGS = frozenset({"ndjson", "content_length"})
_REPO_ID_FORBIDDEN_RE = re.compile(r"[\s#*?|\x00]")
_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")
_FORBIDDEN_PART_NAMES = frozenset({
    ".env",
    ".ssh",
    ".aws",
    ".gnupg",
    "credentials",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    ".netrc",
})
_FORBIDDEN_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_comms_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.comms.federation"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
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
            phase=f"comms:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _read_json_file(path: str | Path, default: Any = None) -> Any:
    try:
        target = Path(path)
        if not target.is_file():
            return default
        raw_text = target.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return default
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        return default
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError, TypeError):
        return default


def _validate_non_negative_timeout_s(value: Any, *, field_name: str = "timeout_s") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a non-negative finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(f"{field_name} must be a non-negative finite number, got {value!r}")
    return parsed


@contextmanager
def _file_lock(lock_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Cross-platform advisory file lock (msvcrt on Windows, fcntl on POSIX)."""
    validated_timeout = _validate_non_negative_timeout_s(timeout_s, field_name="timeout_s")
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + validated_timeout

    msvcrt_mod: Any = None
    fcntl_mod: Any = None
    if os.name == "nt":
        try:
            import msvcrt as msvcrt_mod  # type: ignore[import-not-found]
        except ImportError:
            msvcrt_mod = None
    else:
        try:
            import fcntl as fcntl_mod  # type: ignore[import-not-found]
        except ImportError:
            fcntl_mod = None

    if msvcrt_mod is not None:
        fh = open(target, "a+b")
        locked = False
        try:
            while True:
                try:
                    fh.seek(0)
                    msvcrt_mod.locking(fh.fileno(), msvcrt_mod.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    msvcrt_mod.locking(fh.fileno(), msvcrt_mod.LK_UNLCK, 1)
                except OSError:
                    pass
            fh.close()
        return

    if fcntl_mod is not None:
        fh = open(target, "a+b")
        locked = False
        try:
            while True:
                try:
                    fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
            yield
        finally:
            if locked:
                try:
                    fcntl_mod.flock(fh.fileno(), fcntl_mod.LOCK_UN)
                except OSError:
                    pass
            fh.close()
        return

    fd: int | None = None
    acquired = False
    try:
        while True:
            try:
                fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                acquired = True
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            except OSError:
                break
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if acquired:
            try:
                target.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _append_jsonl_locked(
    path: Path,
    record: dict[str, Any],
    lock_timeout_s: float = 5.0,
) -> None:
    validated_timeout = _validate_non_negative_timeout_s(lock_timeout_s, field_name="lock_timeout_s")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f".{target.name}.lock"
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    with _file_lock(lock_path, timeout_s=validated_timeout):
        with open(target, "ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())


def _unquote_until_stable(value: str, *, max_rounds: int = 16) -> str:
    current = value
    for _ in range(max_rounds):
        unquoted = urllib.parse.unquote(current)
        if unquoted == current:
            return current
        current = unquoted
    return current


def _check_forbidden_path_parts(raw: str) -> None:
    normalized = raw.replace("\\", "/")
    for segment in normalized.split("/"):
        stripped_seg = segment.strip()
        if stripped_seg == ".." or (
            stripped_seg and not stripped_seg.rstrip(". ") and stripped_seg.count(".") >= 2
        ):
            raise ValueError(
                f"Path traversal ('..') is forbidden in federation path: {raw!r}"
            )
        if not segment or segment == ".":
            continue
        base = segment.split(":", 1)[0].rstrip(". ").lower()
        if not base:
            continue
        if base in _FORBIDDEN_PART_NAMES:
            raise ValueError(
                f"Forbidden secret/credential path segment rejected by Hard Privacy Rail: {segment!r}"
            )
        if base.startswith(".env."):
            raise ValueError(
                f"Forbidden secret/credential path segment rejected by Hard Privacy Rail: {segment!r}"
            )
        if base.endswith(_FORBIDDEN_SUFFIXES):
            raise ValueError(
                f"Forbidden secret/credential file suffix rejected by Hard Privacy Rail: {segment!r}"
            )


def _is_absolute_local_path(raw: str) -> bool:
    if _DRIVE_ABS_RE.match(raw):
        return True
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    if os.path.isabs(raw):
        return True
    try:
        return Path(raw).is_absolute()
    except (ValueError, TypeError):
        return False


def validate_federation_path(
    path_value: str | Path,
    *,
    allow_remote: bool = False,
) -> str:
    """Validate a federation path against Hard Privacy Rail and OS path hazards.

    Rejects null bytes, Windows drive-relative paths, NTFS Alternate Data Streams,
    non-absolute local paths, and forbidden secret/credential files or directories.
    """
    if isinstance(path_value, Path):
        raw = str(path_value)
    elif isinstance(path_value, str):
        raw = path_value
    else:
        raise ValueError(f"Federation path must be a string or Path, got {type(path_value).__name__}")

    if "\x00" in raw:
        raise ValueError("Federation path must not contain null bytes")

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Federation path must be non-empty")

    if cleaned.lower().startswith("remote://"):
        if not allow_remote:
            raise ValueError("Remote URI path is not permitted in this context")
        remote_body = cleaned[len("remote://"):]
        if not remote_body.strip():
            raise ValueError("Remote URI path must include a non-empty target")
        decoded_body = _unquote_until_stable(remote_body)
        if "\x00" in decoded_body:
            raise ValueError("Federation path must not contain null bytes")
        if ":" in decoded_body:
            raise ValueError(
                f"Colon / NTFS Alternate Data Stream path is forbidden in remote URI: {cleaned!r}"
            )
        _check_forbidden_path_parts(decoded_body)
        return cleaned

    if _DRIVE_REL_RE.match(cleaned):
        raise ValueError(f"Windows drive-relative path is forbidden: {cleaned!r}")

    if _DRIVE_ABS_RE.match(cleaned):
        if ":" in cleaned[2:]:
            raise ValueError(f"Windows NTFS Alternate Data Stream path is forbidden: {cleaned!r}")
    elif ":" in cleaned:
        raise ValueError(f"Colon / NTFS Alternate Data Stream path is forbidden: {cleaned!r}")

    if not _is_absolute_local_path(cleaned):
        raise ValueError(f"Federation local path must be absolute: {cleaned!r}")

    _check_forbidden_path_parts(cleaned)
    return cleaned


def _validate_repo_id(repo_id: str) -> str:
    if not isinstance(repo_id, str):
        raise ValueError("repo_id must be a string")
    cleaned = repo_id.strip()
    if not cleaned:
        raise ValueError("repo_id must be non-empty")
    if _REPO_ID_FORBIDDEN_RE.search(cleaned):
        raise ValueError(
            f"repo_id contains forbidden characters (whitespace, '#', '*', '?', '|', or null): {cleaned!r}"
        )
    return cleaned


def _validate_transport_mode(mode: str) -> str:
    if not isinstance(mode, str):
        raise ValueError("transport_mode must be a string")
    cleaned = mode.strip().lower()
    if cleaned not in _VALID_TRANSPORT_MODES:
        raise ValueError(
            f"Invalid transport_mode {mode!r}; expected one of {sorted(_VALID_TRANSPORT_MODES)}"
        )
    return cleaned


def _validate_mcp_command(
    mcp_command: list[str] | tuple[str, ...] | None,
    *,
    required: bool = False,
) -> list[str]:
    if mcp_command is None:
        if required:
            raise ValueError("mcp_command must be a non-empty list of strings when transport_mode='mcp_stdio'")
        return []
    if not isinstance(mcp_command, (list, tuple)):
        raise ValueError("mcp_command must be a list of strings")
    result: list[str] = []
    for item in mcp_command:
        if not isinstance(item, str):
            raise ValueError("Each element of mcp_command must be a string")
        if "\x00" in item:
            raise ValueError("mcp_command elements must not contain null bytes")
        if not item.strip():
            raise ValueError("mcp_command elements must be non-empty strings")
        result.append(item)
    if required and not result:
        raise ValueError("mcp_command must be non-empty when transport_mode='mcp_stdio'")
    return result


def _normalize_federation_topic(topic: str) -> str:
    if not isinstance(topic, str):
        raise ValueError("topic must be a string")
    if "\x00" in topic:
        raise ValueError("topic must not contain null bytes")
    cleaned = topic.strip()
    if not cleaned:
        raise ValueError("topic must be non-empty")

    if cleaned.lower().startswith("repo:") and "#" in cleaned:
        repo_part, topic_part = cleaned.split("#", 1)
        upstream = repo_part[5:].strip().lower()
        bare = topic_part.strip().lstrip("#").lower()
        if not upstream or not bare:
            raise ValueError(f"Invalid repo-scoped federation topic: {topic!r}")
        if _REPO_ID_FORBIDDEN_RE.search(upstream) or any(ch.isspace() for ch in bare):
            raise ValueError(f"Invalid characters in federation topic: {topic!r}")
        return f"repo:{upstream}#{bare}"

    bare = cleaned.lstrip("#").strip().lower()
    if not bare or any(ch.isspace() for ch in bare):
        raise ValueError(f"Invalid federation topic: {topic!r}")
    return f"#{bare}"


def _normalize_topic_list(topics: list[str] | tuple[str, ...] | None) -> list[str]:
    if not topics:
        return []
    seen: set[str] = set()
    normalized: list[str] = []
    for item in topics:
        norm = _normalize_federation_topic(item)
        if norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return normalized


def _validate_target_address(target_address: str) -> str:
    if not isinstance(target_address, str):
        raise ValueError("target_address must be a string")
    if "\x00" in target_address:
        raise ValueError("target_address must not contain null bytes")
    cleaned = target_address.strip()
    if not cleaned:
        raise ValueError("target_address must be non-empty")
    return cleaned


@dataclass
class FederatedRepoNode:
    """Registered repository node in the cross-repo federation mesh."""

    repo_id: str
    repo_root: str
    ops_dir: str = ""
    transport_mode: str = "local_inbox"
    mcp_command: list[str] = field(default_factory=list)
    subscribed_topics: list[str] = field(default_factory=list)
    target_address: str = "@l0"
    active: bool = True

    def __post_init__(self) -> None:
        self.repo_id = _validate_repo_id(self.repo_id)
        self.repo_root = validate_federation_path(self.repo_root, allow_remote=True)
        self.transport_mode = _validate_transport_mode(self.transport_mode)
        self.mcp_command = _validate_mcp_command(
            self.mcp_command,
            required=(self.transport_mode == "mcp_stdio"),
        )
        self.subscribed_topics = _normalize_topic_list(self.subscribed_topics)
        self.target_address = _validate_target_address(self.target_address)
        self.active = bool(self.active)

        if self.ops_dir and str(self.ops_dir).strip():
            self.ops_dir = validate_federation_path(self.ops_dir, allow_remote=True)
        elif not self.repo_root.lower().startswith("remote://"):
            self.ops_dir = validate_federation_path(
                str(Path(self.repo_root) / ".ops"),
                allow_remote=False,
            )
        else:
            self.ops_dir = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "repo_root": self.repo_root,
            "ops_dir": self.ops_dir,
            "transport_mode": self.transport_mode,
            "mcp_command": list(self.mcp_command),
            "subscribed_topics": list(self.subscribed_topics),
            "target_address": self.target_address,
            "active": self.active,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FederatedRepoNode:
        if not isinstance(data, dict):
            raise ValueError("FederatedRepoNode.from_dict expects a dict")
        return cls(
            repo_id=data.get("repo_id", ""),
            repo_root=data.get("repo_root", ""),
            ops_dir=data.get("ops_dir", ""),
            transport_mode=data.get("transport_mode", "local_inbox"),
            mcp_command=list(data.get("mcp_command") or []),
            subscribed_topics=list(data.get("subscribed_topics") or []),
            target_address=data.get("target_address", "@l0"),
            active=bool(data.get("active", True)),
        )


def _mesh_path(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _MESH_FILENAME


def _mesh_lock_path(ops_dir: str | Path | None = None) -> Path:
    target = _mesh_path(ops_dir)
    return target.parent / f".{target.name}.lock"


def _events_path(ops_dir: str | Path | None = None) -> Path:
    return resolve_comms_ops_dir(ops_dir) / _EVENTS_FILENAME


def _empty_mesh() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "updated_at_utc": _utc_now_iso(),
        "repos": {},
    }


def load_federation_mesh(ops_dir: str | Path | None = None) -> dict[str, Any]:
    """Load `<ops_dir>/federation_mesh.json`, returning an empty mesh if absent."""
    raw = _read_json_file(_mesh_path(ops_dir), default=None)
    if not isinstance(raw, dict):
        return _empty_mesh()
    repos = raw.get("repos")
    return {
        "schema_version": str(raw.get("schema_version") or "1.0"),
        "updated_at_utc": str(raw.get("updated_at_utc") or _utc_now_iso()),
        "repos": dict(repos) if isinstance(repos, dict) else {},
    }


def register_federated_repo(
    repo_id: str,
    repo_root: str | Path,
    *,
    ops_dir: str | Path | None = None,
    remote_ops_dir: str | Path | None = None,
    transport_mode: str = "local_inbox",
    mcp_command: list[str] | None = None,
    subscribed_topics: list[str] | None = None,
    target_address: str = "@l0",
    active: bool = True,
) -> dict[str, Any]:
    """Validate and atomically register a repository node in the federation mesh."""
    validated_root = validate_federation_path(repo_root, allow_remote=True)
    if remote_ops_dir is not None and str(remote_ops_dir).strip():
        resolved_node_ops = validate_federation_path(remote_ops_dir, allow_remote=True)
    elif not validated_root.lower().startswith("remote://"):
        resolved_node_ops = validate_federation_path(
            str(Path(validated_root) / ".ops"),
            allow_remote=False,
        )
    else:
        resolved_node_ops = ""

    node = FederatedRepoNode(
        repo_id=repo_id,
        repo_root=validated_root,
        ops_dir=resolved_node_ops,
        transport_mode=transport_mode,
        mcp_command=list(mcp_command) if mcp_command is not None else [],
        subscribed_topics=list(subscribed_topics) if subscribed_topics is not None else [],
        target_address=target_address,
        active=active,
    )
    node_dict = node.to_dict()
    node_dict["updated_at_utc"] = _utc_now_iso()

    mesh_file = _mesh_path(ops_dir)
    with _file_lock(_mesh_lock_path(ops_dir)):
        mesh = load_federation_mesh(ops_dir)
        mesh["repos"][node.repo_id] = node_dict
        mesh["updated_at_utc"] = node_dict["updated_at_utc"]
        _atomic_write_json(mesh_file, mesh)
    _emit_comms_decision_effect(
        action="register_federated_repo",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/federation.py:register_federated_repo",
        before="unregistered_or_prior",
        after=f"registered:{node.repo_id}",
        receipt_id=node.repo_id,
        effective=True,
        ops_dir=ops_dir,
    )
    return node_dict


def unregister_federated_repo(
    repo_id: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically remove `repo_id` from the federation mesh."""
    clean_id = _validate_repo_id(repo_id)
    mesh_file = _mesh_path(ops_dir)
    with _file_lock(_mesh_lock_path(ops_dir)):
        mesh = load_federation_mesh(ops_dir)
        removed = clean_id in mesh["repos"]
        if removed:
            mesh["repos"].pop(clean_id, None)
            mesh["updated_at_utc"] = _utc_now_iso()
            _atomic_write_json(mesh_file, mesh)
    _emit_comms_decision_effect(
        action="unregister_federated_repo",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/federation.py:unregister_federated_repo",
        before="registered",
        after="unregistered" if removed else "absent",
        receipt_id=clean_id,
        effective=bool(removed),
        ops_dir=ops_dir,
    )
    return {"repo_id": clean_id, "removed": removed}


def subscribe_repo_topic(
    repo_id: str,
    topic: str,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently subscribe an existing registered repo node to `topic`."""
    clean_id = _validate_repo_id(repo_id)
    normalized_topic = _normalize_federation_topic(topic)

    mesh_file = _mesh_path(ops_dir)
    with _file_lock(_mesh_lock_path(ops_dir)):
        mesh = load_federation_mesh(ops_dir)
        entry = mesh["repos"].get(clean_id)
        if not isinstance(entry, dict):
            raise KeyError(f"Federated repo not registered: {clean_id!r}")
        current_topics = _normalize_topic_list(entry.get("subscribed_topics") or [])
        if normalized_topic not in current_topics:
            current_topics.append(normalized_topic)
        entry = dict(entry)
        entry["subscribed_topics"] = current_topics
        now = _utc_now_iso()
        entry["updated_at_utc"] = now
        mesh["repos"][clean_id] = entry
        mesh["updated_at_utc"] = now
        _atomic_write_json(mesh_file, mesh)
    _emit_comms_decision_effect(
        action="subscribe_repo_topic",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/federation.py:subscribe_repo_topic",
        before="unsubscribed_or_existing",
        after=f"subscribed:{normalized_topic}",
        receipt_id=f"{clean_id}:{normalized_topic}",
        effective=True,
        ops_dir=ops_dir,
    )
    return {
        "repo_id": clean_id,
        "topic": normalized_topic,
        "subscribed_topics": current_topics,
    }


def _encode_jsonrpc_message(message: dict[str, Any], framing: str) -> bytes:
    body = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if framing == "content_length":
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        return header + body
    return body + b"\n"


def _read_exact_bytes(stream: Any, length: int) -> bytes:
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_jsonrpc_message(stream: Any, expected_id: int) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON-RPC 2.0 message matching `expected_id`, auto-detecting framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "unexpected_eof_from_mcp_server"

        stripped = line.strip()
        if not stripped:
            continue

        if stripped.lower().startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return None, "invalid_content_length_header"
            if content_length < 0:
                return None, "negative_content_length_header"
            # Consume remaining headers up to blank line.
            while True:
                hdr_line = stream.readline()
                if not hdr_line:
                    return None, "unexpected_eof_in_headers"
                if hdr_line in (b"\r\n", b"\n", b""):
                    break
            raw_body = _read_exact_bytes(stream, content_length)
            if len(raw_body) != content_length:
                return None, "truncated_content_length_body"
            payload_bytes = raw_body
        else:
            payload_bytes = stripped

        try:
            parsed = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return None, f"invalid_json_from_mcp_server: {exc}"

        if not isinstance(parsed, dict):
            return None, "non_object_jsonrpc_message"

        # Skip notifications / unrelated unsolicited messages without matching id.
        msg_id = parsed.get("id")
        if msg_id is None and "method" in parsed:
            continue
        if msg_id == expected_id:
            return parsed, None
        return parsed, f"unexpected_jsonrpc_id: expected={expected_id} got={msg_id!r}"


def _extract_mcp_tool_result(response: dict[str, Any]) -> tuple[Any, bool]:
    result_obj = response.get("result")
    if not isinstance(result_obj, dict):
        return result_obj, False
    is_error = bool(result_obj.get("isError"))
    content = result_obj.get("content")
    if isinstance(content, list) and content:
        first_text: str | None = None
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                first_text = item["text"]
                break
        if first_text is None and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
            first_text = content[0]["text"]
        if first_text is not None:
            try:
                return json.loads(first_text), is_error
            except (json.JSONDecodeError, ValueError):
                return first_text, is_error
    return result_obj, is_error


def send_via_mcp_stdio(
    mcp_command: list[str],
    *,
    tool_name: str,
    arguments: dict[str, Any],
    cwd: str | Path | None = None,
    timeout_s: float = 15.0,
    env_overrides: dict[str, str] | None = None,
    framing: str = "ndjson",
) -> dict[str, Any]:
    """Invoke a remote MCP server tool over stdio JSON-RPC 2.0 (shell=False)."""
    cmd = _validate_mcp_command(mcp_command, required=True)
    if not isinstance(tool_name, str) or not tool_name.strip() or "\x00" in tool_name:
        raise ValueError("tool_name must be a non-empty string without null bytes")
    clean_tool = tool_name.strip()
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be a dict")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("timeout_s must be a positive number")
    timeout_val = float(timeout_s)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_s must be a positive finite number")
    if framing not in _VALID_FRAMINGS:
        raise ValueError(f"Invalid framing {framing!r}; expected one of {sorted(_VALID_FRAMINGS)}")

    safe_cwd: str | None = None
    if cwd is not None and str(cwd).strip():
        safe_cwd = validate_federation_path(cwd, allow_remote=False)

    env = os.environ.copy()
    if env_overrides:
        if not isinstance(env_overrides, dict):
            raise ValueError("env_overrides must be a dict")
        for key, value in env_overrides.items():
            k = str(key)
            v = str(value)
            if "\x00" in k or "\x00" in v:
                raise ValueError("env_overrides must not contain null bytes")
            env[k] = v

    stderr_chunks: list[bytes] = []
    timed_out = threading.Event()
    proc: subprocess.Popen[bytes] | None = None
    timer: threading.Timer | None = None
    stderr_thread: threading.Thread | None = None

    def _emit_mcp(res: dict[str, Any]) -> dict[str, Any]:
        ok = bool(res.get("ok"))
        _emit_comms_decision_effect(
            action="send_via_mcp_stdio",
            consumer_id="fractalpus.comms.router",
            activation_mechanism="fractalpus/comms/federation.py:send_via_mcp_stdio",
            before="mcp_call_pending",
            after="mcp_ok" if ok else "mcp_error",
            receipt_id=clean_tool,
            effective=ok,
            crashed=not ok,
            ops_dir=None,
        )
        return res

    def _fail(
        error_msg: str,
        *,
        init_resp: dict[str, Any] | None = None,
        call_resp: dict[str, Any] | None = None,
        is_error: bool = False,
        result_val: Any = None,
    ) -> dict[str, Any]:
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=0.2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if stderr_thread is not None:
            stderr_thread.join(timeout=0.5)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        full_err = error_msg
        if stderr_text:
            full_err = f"{error_msg}; stderr={stderr_text}"
        return _emit_mcp({
            "ok": False,
            "tool_name": clean_tool,
            "result": result_val,
            "is_error": is_error,
            "raw_response": call_resp,
            "initialize_response": init_resp,
            "framing": framing,
            "error": redact_secret_text(full_err, max_len=1000),
        })

    def _on_timeout() -> None:
        timed_out.set()
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _drain_stderr(stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                stderr_chunks.append(chunk)
        except Exception:
            pass

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            cwd=safe_cwd,
            env=env,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, ValueError) as exc:
        return _fail(f"failed_to_launch_mcp_process: {exc}")

    if proc.stderr is not None:
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
        stderr_thread.start()

    timer = threading.Timer(timeout_val, _on_timeout)
    timer.daemon = True
    timer.start()

    init_resp: dict[str, Any] | None = None
    call_resp: dict[str, Any] | None = None

    try:
        if proc.stdin is None or proc.stdout is None:
            return _fail("mcp_process_pipes_unavailable")

        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "fractalpus-federation",
                    "version": "1.0",
                },
            },
        }
        proc.stdin.write(_encode_jsonrpc_message(init_req, framing))
        proc.stdin.flush()

        init_resp, init_err = _read_jsonrpc_message(proc.stdout, expected_id=1)
        if timed_out.is_set():
            return _fail(f"mcp_timeout_after_{timeout_val}s_during_initialize", init_resp=init_resp)
        if init_err is not None or init_resp is None:
            return _fail(init_err or "initialize_response_missing", init_resp=init_resp)
        if "error" in init_resp and init_resp["error"] is not None:
            return _fail(
                f"mcp_initialize_error: {json.dumps(init_resp['error'], ensure_ascii=False)}",
                init_resp=init_resp,
            )

        initialized_notif = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }
        proc.stdin.write(_encode_jsonrpc_message(initialized_notif, framing))
        proc.stdin.flush()

        call_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": clean_tool,
                "arguments": arguments,
            },
        }
        proc.stdin.write(_encode_jsonrpc_message(call_req, framing))
        proc.stdin.flush()

        call_resp, call_err = _read_jsonrpc_message(proc.stdout, expected_id=2)
        if timed_out.is_set():
            return _fail(
                f"mcp_timeout_after_{timeout_val}s_during_tools_call",
                init_resp=init_resp,
                call_resp=call_resp,
            )
        if call_err is not None or call_resp is None:
            return _fail(
                call_err or "tools_call_response_missing",
                init_resp=init_resp,
                call_resp=call_resp,
            )
        if "error" in call_resp and call_resp["error"] is not None:
            return _fail(
                f"mcp_tools_call_error: {json.dumps(call_resp['error'], ensure_ascii=False)}",
                init_resp=init_resp,
                call_resp=call_resp,
            )

        parsed_result, is_error = _extract_mcp_tool_result(call_resp)
        if is_error:
            return _fail(
                f"mcp_tool_is_error: {json.dumps(parsed_result, ensure_ascii=False, default=str)}",
                init_resp=init_resp,
                call_resp=call_resp,
                is_error=True,
                result_val=parsed_result,
            )
        return _emit_mcp({
            "ok": True,
            "tool_name": clean_tool,
            "result": parsed_result,
            "is_error": False,
            "raw_response": call_resp,
            "initialize_response": init_resp,
            "framing": framing,
            "error": None,
        })
    except (OSError, BrokenPipeError, ValueError) as exc:
        if timed_out.is_set():
            return _fail(
                f"mcp_timeout_after_{timeout_val}s",
                init_resp=init_resp,
                call_resp=call_resp,
            )
        return _fail(
            f"mcp_stdio_io_error: {exc}",
            init_resp=init_resp,
            call_resp=call_resp,
        )
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                        except OSError:
                            pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
        if stderr_thread is not None:
            stderr_thread.join(timeout=0.2)


def _serialize_trigger(trigger: Any) -> dict[str, Any]:
    if isinstance(trigger, dict):
        return {
            "rule_id": str(trigger.get("rule_id") or ""),
            "entity_id": str(trigger.get("entity_id") or ""),
            "delta_rev": trigger.get("delta_rev", 0),
            "action_trigger": str(trigger.get("action_trigger") or ""),
            "llm_tokens_used": int(trigger.get("llm_tokens_used", 0)),
        }
    return {
        "rule_id": str(getattr(trigger, "rule_id", "")),
        "entity_id": str(getattr(trigger, "entity_id", "")),
        "delta_rev": getattr(trigger, "delta_rev", 0),
        "action_trigger": str(getattr(trigger, "action_trigger", "")),
        "llm_tokens_used": int(getattr(trigger, "llm_tokens_used", 0)),
    }


def _relative_custom_ops_dir(node: FederatedRepoNode) -> str | None:
    if not node.ops_dir or node.repo_root.lower().startswith("remote://"):
        return None
    try:
        root_path = Path(node.repo_root).resolve()
        ops_path = Path(node.ops_dir).resolve()
        default_ops = (root_path / ".ops").resolve()
        if ops_path == default_ops:
            return None
        rel = ops_path.relative_to(root_path)
        return rel.as_posix()
    except (OSError, ValueError):
        return None


def _topic_matches_node(
    node: FederatedRepoNode,
    upstream_repo: str,
    bare_topic: str,
) -> bool:
    scoped_target = f"repo:{upstream_repo.strip().lower()}#{bare_topic}"
    global_target = f"#{bare_topic}"
    for sub in node.subscribed_topics:
        try:
            norm = _normalize_federation_topic(sub)
        except ValueError:
            continue
        if norm == scoped_target or norm == global_target:
            return True
    return False


def publish_federated_event(
    upstream_repo: str,
    topic: str,
    payload: dict[str, Any],
    *,
    message: str = "",
    kind: str = "CONTRACT_CHANGE",
    priority: str = "URGENT",
    idempotency_key: str = "",
    ops_dir: str | Path | None = None,
    transport: Callable[[str, str, CommsEnvelopeV1], dict[str, Any]] | None = None,
    env_overrides: dict[str, str] | None = None,
    fallback_to_local_inbox: bool = False,
) -> dict[str, Any]:
    """Evaluate a cross-repo event via FWP3/0-token rules and dispatch to subscribers."""
    clean_upstream = _validate_repo_id(upstream_repo)
    if not isinstance(topic, str) or not topic.strip() or "\x00" in topic:
        raise ValueError("topic must be a non-empty string without null bytes")
    bare_topic = topic.strip().lstrip("#").strip().lower()
    if not bare_topic or any(ch.isspace() for ch in bare_topic):
        raise ValueError(f"Invalid federation topic: {topic!r}")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")

    canonical_topic = f"#{bare_topic}"
    entity_id = f"repo:{clean_upstream}#{bare_topic}"

    redacted_payload = redact_payload(payload)
    clean_msg = redact_secret_text(message, max_len=2000) if message else ""

    eval_delta = dict(redacted_payload)
    eval_delta.setdefault("event", bare_topic)

    # Lazy import preserves zero import-time side effects and parallel sibling contract.
    from fractalpus.wire_fleet_bridge import (
        default_federation_standing_rules,
        evaluate_federated_transition,
    )

    _ = default_federation_standing_rules  # part of frozen cross-module contract
    fwp3_wire_ref, triggers, llm_tokens_used = evaluate_federated_transition(
        entity_id,
        eval_delta,
    )
    if int(llm_tokens_used) != 0:
        raise AssertionError(
            f"Federation standing-rule evaluation must use 0 LLM tokens, got {llm_tokens_used!r}"
        )

    serialized_triggers = [_serialize_trigger(t) for t in (triggers or [])]

    if idempotency_key and str(idempotency_key).strip():
        det_idem_key = str(idempotency_key).strip()
    else:
        canonical_json = json.dumps(
            {
                "upstream_repo": clean_upstream,
                "topic": canonical_topic,
                "kind": kind,
                "priority": priority,
                "message": clean_msg,
                "payload": redacted_payload,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        det_idem_key = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    mesh = load_federation_mesh(ops_dir=ops_dir)
    matched_nodes: list[FederatedRepoNode] = []
    for raw_node in mesh["repos"].values():
        if not isinstance(raw_node, dict):
            continue
        try:
            node = FederatedRepoNode.from_dict(raw_node)
        except ValueError:
            continue
        if not node.active or node.repo_id == clean_upstream:
            continue
        if _topic_matches_node(node, clean_upstream, bare_topic):
            matched_nodes.append(node)

    deliveries: list[dict[str, Any]] = []
    env_payload = {
        "upstream_repo": clean_upstream,
        "topic": canonical_topic,
        "entity_id": entity_id,
        "fwp3_wire_ref": fwp3_wire_ref,
        "llm_tokens_used": 0,
        "triggers": serialized_triggers,
        "event_payload": redacted_payload,
    }
    env_message = clean_msg or f"Federated event {entity_id}"

    for node in matched_nodes:
        env = make_envelope(
            to=node.target_address,
            kind=kind,
            priority=priority,
            message=env_message,
            payload=env_payload,
            sender_role="federation_mesh",
            sender_slot=f"repo:{clean_upstream}",
            idempotency_key=det_idem_key,
        )

        if node.transport_mode == "mcp_stdio":
            bus_args: dict[str, Any] = {
                "to": env.to,
                "kind": env.kind.value,
                "priority": env.priority.value,
                "message": env.message,
                "payload": env.payload,
                "sender_role": env.sender_role,
                "sender_slot": env.sender_slot,
                "idempotency_key": env.idempotency_key,
            }
            rel_ops = _relative_custom_ops_dir(node)
            if rel_ops is not None:
                bus_args["ops_dir"] = rel_ops

            node_cwd: str | None = None
            if not node.repo_root.lower().startswith("remote://"):
                try:
                    if Path(node.repo_root).is_dir():
                        node_cwd = node.repo_root
                except OSError:
                    node_cwd = None

            mcp_res = send_via_mcp_stdio(
                node.mcp_command,
                tool_name="bus_send",
                arguments=bus_args,
                cwd=node_cwd,
                env_overrides=env_overrides,
            )
            mcp_ok = bool(mcp_res.get("ok")) and (
                not isinstance(mcp_res.get("result"), dict)
                or mcp_res["result"].get("ok", True) is not False
            )
            if mcp_ok:
                deliveries.append({
                    "repo_id": node.repo_id,
                    "transport_mode": "mcp_stdio",
                    "target_address": node.target_address,
                    "ok": True,
                    "delivery_state": "mcp_stdio_delivered",
                    "mcp_result": redact_payload(mcp_res.get("result")),
                })
            elif (
                fallback_to_local_inbox
                and node.ops_dir
                and not node.repo_root.lower().startswith("remote://")
            ):
                fallback_res = send_comms_message(
                    to=env.to,
                    kind=env.kind,
                    priority=env.priority,
                    message=env.message,
                    payload=env.payload,
                    sender_role=env.sender_role,
                    sender_slot=env.sender_slot,
                    idempotency_key=env.idempotency_key,
                    ops_dir=node.ops_dir,
                    transport=transport,
                )
                deliveries.append({
                    "repo_id": node.repo_id,
                    "transport_mode": "mcp_stdio",
                    "target_address": node.target_address,
                    "ok": bool(fallback_res.get("ok")),
                    "delivery_state": "spooled_inbox",
                    "fallback_error": redact_secret_text(str(mcp_res.get("error") or ""), max_len=500),
                    "result": redact_payload(fallback_res),
                })
            else:
                deliveries.append({
                    "repo_id": node.repo_id,
                    "transport_mode": "mcp_stdio",
                    "target_address": node.target_address,
                    "ok": False,
                    "delivery_state": "failed",
                    "error": redact_secret_text(str(mcp_res.get("error") or "mcp_delivery_failed"), max_len=500),
                })
        else:
            send_res = send_comms_message(
                to=env.to,
                kind=env.kind,
                priority=env.priority,
                message=env.message,
                payload=env.payload,
                sender_role=env.sender_role,
                sender_slot=env.sender_slot,
                idempotency_key=env.idempotency_key,
                ops_dir=node.ops_dir,
                transport=transport,
            )
            deliveries.append({
                "repo_id": node.repo_id,
                "transport_mode": "local_inbox",
                "target_address": node.target_address,
                "ok": bool(send_res.get("ok")),
                "delivery_state": str(send_res.get("delivery_state") or "spooled_inbox"),
                "result": redact_payload(send_res),
            })

    overall_ok = all(bool(d.get("ok")) for d in deliveries)
    receipt = {
        "timestamp_utc": _utc_now_iso(),
        "ok": overall_ok,
        "upstream_repo": clean_upstream,
        "topic": canonical_topic,
        "entity_id": entity_id,
        "fwp3_wire_ref": fwp3_wire_ref,
        "llm_tokens_used": 0,
        "triggers_fired": serialized_triggers,
        "matched_repos": [node.repo_id for node in matched_nodes],
        "deliveries": redact_payload(deliveries),
        "idempotency_key": det_idem_key,
    }
    _append_jsonl_locked(_events_path(ops_dir), receipt)
    _emit_comms_decision_effect(
        action="publish_federated_event",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/federation.py:publish_federated_event",
        before="event_received",
        after=f"matched:{len(matched_nodes)}:ok:{overall_ok}",
        receipt_id=det_idem_key,
        effective=bool(overall_ok and matched_nodes) or bool(serialized_triggers),
        crashed=not bool(overall_ok),
        ops_dir=ops_dir,
    )

    return {
        "ok": overall_ok,
        "upstream_repo": clean_upstream,
        "topic": canonical_topic,
        "entity_id": entity_id,
        "fwp3_wire_ref": fwp3_wire_ref,
        "llm_tokens_used": 0,
        "triggers_fired": serialized_triggers,
        "matched_repos": [node.repo_id for node in matched_nodes],
        "deliveries": deliveries,
        "idempotency_key": det_idem_key,
    }


def get_federation_status(
    ops_dir: str | Path | None = None,
    *,
    recent_limit: int = 20,
) -> dict[str, Any]:
    """Return a read-only summary of the federation mesh and recent event receipts."""
    if isinstance(recent_limit, bool) or not isinstance(recent_limit, int):
        raise ValueError(f"recent_limit must be a non-negative integer, got {recent_limit!r}")
    if recent_limit < 0:
        raise ValueError(f"recent_limit must be >= 0, got {recent_limit}")
    mesh = load_federation_mesh(ops_dir=ops_dir)
    repos = mesh["repos"]

    topic_index: dict[str, list[str]] = {}
    total_subscriptions = 0
    for repo_id, entry in repos.items():
        if not isinstance(entry, dict):
            continue
        topics = entry.get("subscribed_topics")
        if not isinstance(topics, list):
            continue
        for t in topics:
            t_str = str(t)
            topic_index.setdefault(t_str, []).append(repo_id)
            total_subscriptions += 1

    recent_events: list[dict[str, Any]] = []
    events_file = _events_path(ops_dir)
    if events_file.is_file():
        try:
            lines = events_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        limit = max(0, int(recent_limit))
        slice_lines = lines[-limit:] if limit > 0 else []
        for raw_line in slice_lines:
            cleaned = raw_line.strip()
            if not cleaned:
                continue
            try:
                rec = json.loads(cleaned)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(rec, dict):
                recent_events.append(rec)

    _emit_comms_decision_effect(
        action="get_federation_status",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/federation.py:get_federation_status",
        before="status_read",
        after=f"repos:{len(repos)}:events:{len(recent_events)}",
        receipt_id=f"status:{len(repos)}:{len(recent_events)}",
        effective=bool(repos or recent_events),
        ops_dir=ops_dir,
    )
    return {
        "schema_version": mesh["schema_version"],
        "updated_at_utc": mesh["updated_at_utc"],
        "repo_count": len(repos),
        "subscription_count": total_subscriptions,
        "repos": repos,
        "topic_index": topic_index,
        "recent_events": recent_events,
    }
