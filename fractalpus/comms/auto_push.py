"""Event-driven automatic comms pushes and silence-without-DONE detection.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .envelope import EnvelopeKind, EnvelopePriority, redact_payload
from .push import (
    DeadEndpointCircuitBreaker,
    comms_push,
    get_default_breaker,
)
from .router import send_comms_message

try:
    from hooks._hook_envelope import (
        atomic_write_json as _hook_atomic_write_json,
        check_or_claim_receipt as _hook_check_or_claim_receipt,
        read_json_file as _hook_read_json_file,
        redact_secret_text as _hook_redact_secret_text,
        resolve_ops_dir as _hook_resolve_ops_dir,
        safe_cid as _hook_safe_cid,
    )
except Exception:  # pragma: no cover - fallback when hooks is not on sys.path
    _hook_atomic_write_json = None
    _hook_check_or_claim_receipt = None
    _hook_read_json_file = None
    _hook_redact_secret_text = None
    _hook_resolve_ops_dir = None
    _hook_safe_cid = None

__all__ = [
    "PR_URL_RE",
    "handle_auto_push_event",
    "handle_event",
    "handle_post_tool_or_stop",
    "push_to_endpoint",
]

PR_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")

_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?",
)
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_API_KEY_RE = re.compile(
    r"\bsk-(?:ant|proj)-[A-Za-z0-9_-]{12,}\b|\bsk-[A-Za-z0-9_-]{20,}\b|\bAIza[0-9A-Za-z_-]{20,}\b"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key)"
    r"\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)

_WRITE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "write",
    "edit",
    "multiedit",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "create_file",
    "save_file",
    "afterfileedit",
})

_SHELL_TOOLS = frozenset({
    "run_command",
    "bash",
    "shell",
    "execute_command",
    "terminal",
    "run_shell_command",
    "aftershellexecution",
})

_STOP_EVENTS = frozenset({
    "stop",
    "turnend",
    "subagentstop",
    "sessionstop",
    "afteragentresponse",
})

_DONE_PATH_IN_CMD_RE = re.compile(r"""["']?([^\s"'|;&><]*DONE\.json)["']?""", re.IGNORECASE)
_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)
_CIRCUIT_FALLBACK_REASONS = frozenset({
    "circuit_open_dead_endpoint",
    "connection_refused_circuit_opened",
    "retired_endpoint",
})
_EMIT_GUARD = threading.local()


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
    if getattr(_EMIT_GUARD, "active", False):
        return None
    _EMIT_GUARD.active = True
    try:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation
        except Exception:
            return None
        organ_id = "fractalpus.comms.auto_push"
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
                decision_contract=contract,
                decision_effect=effect,
                detail={"action": action, **(detail or {})},
                ops_dir=eff_ops,
            )
        except Exception:
            return None
    finally:
        _EMIT_GUARD.active = False


def _parse_non_negative_int(value: Any, default: int = 0) -> int:
    """Parse a non-negative integer, rejecting bool, NaN, Inf, and negatives."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return default
        return int(value) if value.is_integer() else default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            parsed = int(stripped)
        except ValueError:
            return default
        return parsed if parsed >= 0 else default
    return default


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_cid(cid: str) -> str:
    if _hook_safe_cid is not None:
        return _hook_safe_cid(cid)
    raw = "" if cid is None else str(cid)
    cleaned = _SAFE_CID_RE.sub("_", raw)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    return cleaned[:128] if cleaned else "unknown"


def _redact_secret_text(text: str, max_len: int = 240) -> str:
    if _hook_redact_secret_text is not None:
        return _hook_redact_secret_text(text, max_len=max_len)
    cleaned = "" if text is None else str(text)
    if cleaned:
        cleaned = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", cleaned)
        cleaned = _GITHUB_TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
        cleaned = _API_KEY_RE.sub("[REDACTED_API_KEY]", cleaned)
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
        cleaned = _KV_SECRET_RE.sub(r"\1[REDACTED]", cleaned)
    if max_len > 0 and len(cleaned) > max_len:
        if max_len > 3:
            return cleaned[: max_len - 3] + "..."
        return cleaned[:max_len]
    return cleaned


def _read_json_file(path: str | Path, default: Any = None) -> Any:
    if _hook_read_json_file is not None:
        return _hook_read_json_file(path, default=default)
    try:
        target = Path(path)
        if not target.is_file():
            return default
        raw_text = target.read_text(encoding="utf-8-sig").strip()
        if not raw_text:
            return default
        return json.loads(raw_text)
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return default


def _atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    if _hook_atomic_write_json is not None:
        _hook_atomic_write_json(path, data, indent=indent)
        return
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


def _check_or_claim_receipt(
    spool_dir: Path,
    sha256_hex: str,
    receipt: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    if _hook_check_or_claim_receipt is not None:
        return _hook_check_or_claim_receipt(spool_dir, sha256_hex, receipt)
    spool = Path(spool_dir)
    key = re.sub(r"[^a-fA-F0-9]", "", str(sha256_hex or "")).lower() or _safe_cid(str(sha256_hex or ""))
    receipt_path = spool / f"{key}.json"
    if receipt_path.is_file():
        return (True, _read_json_file(receipt_path, default={}))
    if receipt is None:
        return (False, None)
    spool.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        fd = os.open(str(receipt_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return (True, _read_json_file(receipt_path, default={}))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except Exception:
        try:
            receipt_path.unlink()
        except OSError:
            pass
        raise
    return (False, receipt)


def _resolve_ops_dir(ops_dir: str | Path | None = None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    if _hook_resolve_ops_dir is not None:
        return _hook_resolve_ops_dir()
    env_val = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return Path.cwd() / ".ops"


def _normalize_event_name(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("_", "").replace("-", "").replace(" ", "")


def _extract_event_fields(event: Any) -> dict[str, Any]:
    if isinstance(event, dict):
        raw = event
        tool_call = raw.get("toolCall") if isinstance(raw.get("toolCall"), dict) else {}
        tool_name = str(
            raw.get("tool_name")
            or raw.get("tool")
            or tool_call.get("name")
            or ""
        )
        tool_input: dict[str, Any] = {}
        for key in ("tool_input", "input", "parameters", "args"):
            candidate = raw.get(key)
            if isinstance(candidate, dict):
                tool_input = candidate
                break
        if not tool_input and isinstance(tool_call.get("args"), dict):
            tool_input = tool_call["args"]

        tool_output = None
        for key in ("tool_response", "tool_output", "output", "result", "response"):
            if key in raw and raw.get(key) is not None:
                tool_output = raw.get(key)
                break
        if tool_output is None and isinstance(raw.get("toolResult"), dict):
            tr = raw["toolResult"]
            tool_output = tr.get("result", tr.get("output", tr))

        cid = str(
            raw.get("conversationId")
            or raw.get("conversation_id")
            or raw.get("composer_id")
            or raw.get("session_id")
            or raw.get("sessionId")
            or ""
        )
        ws_raw = raw.get("workspacePaths") or raw.get("workspace_paths") or raw.get("workspace_roots") or []
        workspace_paths = [str(p) for p in ws_raw] if isinstance(ws_raw, list) else ([str(ws_raw)] if ws_raw else [])
        cwd = str(raw.get("cwd") or (workspace_paths[0] if workspace_paths else ""))
        event_name = ""
        for key in ("hook_event_name", "event", "event_type"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                event_name = val.strip()
                break
        return {
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_output": tool_output,
            "conversation_id": cid,
            "cwd": cwd,
            "workspace_paths": workspace_paths,
            "event_name": event_name,
            "raw": raw,
        }

    # Duck-typed HookEvent
    raw = getattr(event, "raw", None)
    raw_dict = raw if isinstance(raw, dict) else {}
    tool_name = str(getattr(event, "tool_name", "") or "")
    raw_input = getattr(event, "tool_input", None)
    tool_input = raw_input if isinstance(raw_input, dict) else {}
    tool_output = getattr(event, "tool_output", None)
    if tool_output is None:
        tool_output = getattr(event, "tool_result", None)
    cid = str(getattr(event, "conversation_id", "") or getattr(event, "session_id", "") or "")
    ws = getattr(event, "workspace_paths", None)
    workspace_paths = [str(p) for p in ws] if isinstance(ws, list) else []
    cwd = str(getattr(event, "cwd", "") or (workspace_paths[0] if workspace_paths else ""))
    event_name = ""
    for key in ("hook_event_name", "event", "event_type"):
        val = raw_dict.get(key)
        if isinstance(val, str) and val.strip():
            event_name = val.strip()
            break
    if not event_name:
        ev_type = getattr(event, "event_type", None)
        if ev_type is not None:
            event_name = str(getattr(ev_type, "value", ev_type))
    return {
        "tool_name": tool_name,
        "tool_input": tool_input,
        "tool_output": tool_output,
        "conversation_id": cid,
        "cwd": cwd,
        "workspace_paths": workspace_paths,
        "event_name": event_name,
        "raw": raw_dict,
    }


def _extract_command_text(tool_input: dict[str, Any]) -> str:
    for key in ("command", "CommandLine", "cmd", "command_line", "script"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _stringify_output(output: Any) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    try:
        return json.dumps(output, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(output)


def _extract_done_target(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: str,
) -> tuple[bool, str]:
    norm_tool = tool_name.strip().lower()
    if norm_tool in _WRITE_TOOLS:
        for key in ("path", "Path", "file_path", "TargetFile", "target_file", "filepath", "filename"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                if Path(val.strip()).name.lower() == "done.json":
                    return True, val.strip()
        return False, ""

    cmd = _extract_command_text(tool_input)
    if cmd and (norm_tool in _SHELL_TOOLS or not norm_tool):
        match = _DONE_PATH_IN_CMD_RE.search(cmd)
        if match:
            candidate = match.group(1)
            if cwd and not Path(candidate).is_absolute():
                return True, str(Path(cwd) / candidate)
            return True, candidate
    return False, ""


def _parse_done_payload(done_path: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any]:
    candidate_paths: list[Path] = []
    if done_path:
        p = Path(done_path)
        candidate_paths.append(p)
        if not p.is_absolute() and cwd:
            candidate_paths.append(Path(cwd) / p)
    for path in candidate_paths:
        parsed = _read_json_file(path, default=None)
        if isinstance(parsed, dict):
            return parsed

    for key in ("content", "Content", "CodeContent", "ReplacementContent", "new_string", "new_str", "text"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except (json.JSONDecodeError, ValueError, TypeError):
                pass
    return {}


def _sha256_hex(parts: list[str]) -> str:
    canonical = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _has_cid_push_receipt(receipts_dir: Path, cid: str) -> bool:
    if not cid or not receipts_dir.is_dir():
        return False
    try:
        for entry in receipts_dir.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".json":
                continue
            data = _read_json_file(entry, default=None)
            if isinstance(data, dict) and str(data.get("conversation_id") or "") == cid:
                return True
    except OSError:
        return False
    return False


def _done_json_exists_in_workspace(cwd: str, workspace_paths: list[str]) -> bool:
    roots: list[str] = []
    if cwd:
        roots.append(cwd)
    for ws in workspace_paths:
        if ws and ws not in roots:
            roots.append(ws)
    for root in roots:
        if (Path(root) / "DONE.json").is_file():
            return True
    return False


def _push_pr_ready(
    pr_url: str,
    *,
    cid: str,
    sender_role: str,
    sender_slot: str,
    receipts_dir: Path,
    resolved_ops: Path,
    transport: Callable[..., Any] | None,
    source: str,
    extra_payload: dict[str, Any] | None = None,
) -> tuple[bool, bool, dict[str, Any] | None]:
    pr_hash = _sha256_hex(["pr_ready", pr_url])
    receipt_record = {
        "trigger": source,
        "kind": EnvelopeKind.PR_READY.value,
        "pr_url": _redact_secret_text(pr_url, max_len=512),
        "conversation_id": _redact_secret_text(cid, max_len=128),
        "claimed_at_utc": _utc_now_iso(),
    }
    already_claimed, _ = _check_or_claim_receipt(receipts_dir, pr_hash, receipt_record)
    if already_claimed:
        return (False, True, None)

    payload_dict: dict[str, Any] = {"pr_url": pr_url, "source": source}
    if extra_payload:
        payload_dict.update(extra_payload)
    redacted_payload = redact_payload(payload_dict)

    result = send_comms_message(
        to="#pr-ready",
        kind=EnvelopeKind.PR_READY.value,
        priority=EnvelopePriority.NORMAL.value,
        message=_redact_secret_text(f"PR ready for review: {pr_url}", max_len=500),
        payload=redacted_payload,
        sender_cid=cid,
        sender_role=sender_role,
        sender_slot=sender_slot,
        idempotency_key=pr_hash,
        ops_dir=resolved_ops,
        transport=transport,
    )
    action = {
        "trigger": source,
        "kind": EnvelopeKind.PR_READY.value,
        "to": "#pr-ready",
        "pr_url": _redact_secret_text(pr_url, max_len=512),
        "receipt_key": pr_hash,
        "result": result,
    }
    if isinstance(result, dict) and isinstance(result.get("delivery_receipt"), dict):
        action["delivery_receipt"] = result["delivery_receipt"]
    return (True, False, action)


def handle_auto_push_event(
    event: Any,
    *,
    ops_dir: str | Path | None = None,
    transport: Callable[..., Any] | None = None,
    push_heartbeat_alert_on_stop: bool = False,
) -> dict[str, Any]:
    """Process a hook event and emit idempotent comms pushes or silence markers."""
    resolved_ops = _resolve_ops_dir(ops_dir)
    receipts_dir = resolved_ops / "comms_push_receipts"
    fields = _extract_event_fields(event)

    tool_name = fields["tool_name"]
    tool_input = fields["tool_input"]
    tool_output = fields["tool_output"]
    cid = fields["conversation_id"]
    cwd = fields["cwd"]
    workspace_paths = fields["workspace_paths"]
    event_name = fields["event_name"]

    triggered = False
    duplicate_suppressed = False
    actions: list[dict[str, Any]] = []
    silence_marker: str | None = None

    # Trigger 1: DONE.json written
    is_done_write, done_path = _extract_done_target(tool_name, tool_input, cwd)
    if is_done_write:
        done_data = _parse_done_payload(done_path, tool_input, cwd)
        status = str(done_data.get("status") or "done").strip()
        pr_url = str(done_data.get("pr_url") or done_data.get("pr") or "").strip()
        if not pr_url:
            match = PR_URL_RE.search(_stringify_output(done_data))
            if match:
                pr_url = match.group(0)
        sender_role = str(done_data.get("role") or done_data.get("sender_role") or "")
        sender_slot = str(done_data.get("slot") or done_data.get("lane") or done_data.get("sender_slot") or "")

        norm_path = done_path.replace("\\", "/")
        done_hash = _sha256_hex(["done_json", norm_path, status, pr_url])
        done_receipt = {
            "trigger": "done_json",
            "kind": EnvelopeKind.DONE.value,
            "path": _redact_secret_text(norm_path, max_len=512),
            "status": _redact_secret_text(status, max_len=128),
            "pr_url": _redact_secret_text(pr_url, max_len=512),
            "conversation_id": _redact_secret_text(cid, max_len=128),
            "claimed_at_utc": _utc_now_iso(),
        }
        already_claimed, _ = _check_or_claim_receipt(receipts_dir, done_hash, done_receipt)
        if already_claimed:
            duplicate_suppressed = True
        else:
            summary = str(done_data.get("summary") or done_data.get("message") or f"DONE.json written ({status})")
            done_payload = redact_payload({
                "path": norm_path,
                "status": status,
                "pr_url": pr_url,
                "done": done_data,
            })
            result = send_comms_message(
                to="@parent",
                kind=EnvelopeKind.DONE.value,
                priority=EnvelopePriority.NORMAL.value,
                message=_redact_secret_text(summary, max_len=500),
                payload=done_payload,
                sender_cid=cid,
                sender_role=sender_role,
                sender_slot=sender_slot,
                idempotency_key=done_hash,
                ops_dir=resolved_ops,
                transport=transport,
            )
            done_action = {
                "trigger": "done_json",
                "kind": EnvelopeKind.DONE.value,
                "to": "@parent",
                "receipt_key": done_hash,
                "result": result,
            }
            if isinstance(result, dict) and isinstance(result.get("delivery_receipt"), dict):
                done_action["delivery_receipt"] = result["delivery_receipt"]
            actions.append(done_action)
            triggered = True

        if pr_url:
            pr_trig, pr_dup, pr_action = _push_pr_ready(
                pr_url,
                cid=cid,
                sender_role=sender_role,
                sender_slot=sender_slot,
                receipts_dir=receipts_dir,
                resolved_ops=resolved_ops,
                transport=transport,
                source="done_json_pr_ready",
                extra_payload={"path": norm_path, "status": status},
            )
            if pr_dup:
                duplicate_suppressed = True
            if pr_trig and pr_action is not None:
                actions.append(pr_action)
                triggered = True

    # Trigger 2: gh pr create shell output containing a GitHub PR URL
    cmd_text = _extract_command_text(tool_input)
    if cmd_text and _GH_PR_CREATE_RE.search(cmd_text):
        output_text = _stringify_output(tool_output)
        seen_urls: set[str] = set()
        for pr_url in PR_URL_RE.findall(output_text):
            if pr_url in seen_urls:
                continue
            seen_urls.add(pr_url)
            pr_trig, pr_dup, pr_action = _push_pr_ready(
                pr_url,
                cid=cid,
                sender_role="",
                sender_slot="",
                receipts_dir=receipts_dir,
                resolved_ops=resolved_ops,
                transport=transport,
                source="gh_pr_create",
            )
            if pr_dup:
                duplicate_suppressed = True
            if pr_trig and pr_action is not None:
                actions.append(pr_action)
                triggered = True

    # Trigger 3: Unexpected Stop / turn-end without DONE.json and without comms push receipt for CID
    norm_event = _normalize_event_name(event_name)
    if norm_event in _STOP_EVENTS:
        has_done = _done_json_exists_in_workspace(cwd, workspace_paths)
        has_receipt = _has_cid_push_receipt(receipts_dir, cid)
        if not has_done and not has_receipt:
            silence_dir = resolved_ops / "comms_silence"
            marker_path = silence_dir / f"{_safe_cid(cid)}.json"
            existing = _read_json_file(marker_path, default={})
            prev_count = 0
            first_seen = _utc_now_iso()
            if isinstance(existing, dict):
                prev_count = _parse_non_negative_int(existing.get("stop_count"), default=0)
                if isinstance(existing.get("first_seen_utc"), str) and existing["first_seen_utc"]:
                    first_seen = existing["first_seen_utc"]

            now_utc = _utc_now_iso()
            marker_data = redact_payload({
                "status": "silent_without_done",
                "stop_count": prev_count + 1,
                "nudge_after_s": 120,
                "parent_alert_after_s": 240,
                "conversation_id": _redact_secret_text(cid, max_len=128),
                "event_name": _redact_secret_text(event_name, max_len=64),
                "cwd": _redact_secret_text(cwd, max_len=512),
                "first_seen_utc": first_seen,
                "last_seen_utc": now_utc,
                "updated_at_utc": now_utc,
            })
            _atomic_write_json(marker_path, marker_data)
            silence_marker = str(marker_path)
            triggered = True

            if push_heartbeat_alert_on_stop:
                alert_idem = _sha256_hex(["stop_silence_alert", cid, str(prev_count + 1)])
                alert_result = send_comms_message(
                    to="@parent",
                    kind=EnvelopeKind.HEARTBEAT_ALERT.value,
                    priority=EnvelopePriority.URGENT.value,
                    message=_redact_secret_text(
                        f"Agent {cid or 'unknown'} stopped without DONE.json (stop_count={prev_count + 1})",
                        max_len=500,
                    ),
                    payload=marker_data,
                    sender_cid=cid,
                    idempotency_key=alert_idem,
                    ops_dir=resolved_ops,
                    transport=transport,
                )
                alert_action = {
                    "trigger": "stop_silence_alert",
                    "kind": EnvelopeKind.HEARTBEAT_ALERT.value,
                    "to": "@parent",
                    "silence_marker": silence_marker,
                    "receipt_key": alert_idem,
                    "result": alert_result,
                }
                if isinstance(alert_result, dict) and isinstance(alert_result.get("delivery_receipt"), dict):
                    alert_action["delivery_receipt"] = alert_result["delivery_receipt"]
                actions.append(alert_action)

    has_circuit_fallback = False
    for act in actions:
        res = act.get("result") if isinstance(act, dict) else None
        if not isinstance(res, dict):
            continue
        if res.get("circuit_open") is True:
            has_circuit_fallback = True
            break
        deliveries = res.get("deliveries")
        if isinstance(deliveries, list):
            for delivery in deliveries:
                if not isinstance(delivery, dict):
                    continue
                if (
                    delivery.get("circuit_open") is True
                    or delivery.get("reason") in _CIRCUIT_FALLBACK_REASONS
                ):
                    has_circuit_fallback = True
                    break
        if has_circuit_fallback:
            break

    is_clean_noop = not triggered and not duplicate_suppressed
    effect_detail: dict[str, Any] | None
    if has_circuit_fallback:
        effect_detail = {"outcome": "spooled_fallback", "circuit_open": True}
    elif is_clean_noop:
        effect_detail = {"outcome": "noop"}
    else:
        effect_detail = None

    _emit_comms_decision_effect(
        ops_dir=resolved_ops,
        action="handle_auto_push_event",
        consumer_id="fractalpus.comms.router",
        activation_mechanism="fractalpus/comms/auto_push.py:handle_auto_push_event",
        effective=bool(triggered),
        crashed=False,
        before="event_received",
        after="pushed_or_marked" if triggered else ("duplicate_suppressed" if duplicate_suppressed else "no_trigger"),
        receipt_id=str(
            actions[0].get("receipt_key")
            if actions
            else (silence_marker or _sha256_hex([event_name or "event", cid]))
        ),
        detail=effect_detail,
    )

    return {
        "ok": True,
        "triggered": triggered,
        "duplicate_suppressed": duplicate_suppressed,
        "actions": actions,
        "silence_marker": silence_marker,
    }


def push_to_endpoint(
    endpoint: str,
    payload: Any = None,
    *,
    dial_fn: Callable[[str, Any], Any] | None = None,
    breaker: DeadEndpointCircuitBreaker | None = None,
    timeout_s: float = 2.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Thin live-consumer wrapper around :func:`fractalpus.comms.push.comms_push`."""
    return comms_push(
        endpoint,
        payload,
        dial_fn=dial_fn,
        breaker=breaker if breaker is not None else get_default_breaker(),
        timeout_s=timeout_s,
        now=now,
    )


handle_event = handle_auto_push_event
handle_post_tool_or_stop = handle_auto_push_event
