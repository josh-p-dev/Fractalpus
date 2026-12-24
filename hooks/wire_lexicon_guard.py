"""PreToolUse / PostToolUse hook guarding agent-to-agent `send_message` wire syntax.

Pure Python 3.10+ stdlib fast path (<5ms target). Does NOT eagerly import
`tiktoken` or `fractalpus.wire_protocol` at module import time.

Design principle (generation-time priming > post-hoc retry blocking):
  Generation-time PCP/schema priming combined with `audit` telemetry is
  strongly preferred over post-hoc retry blocking. Blocking a `send_message`
  call after the agent has already generated prose incurs
  `retry_overhead_tokens` (= original_message_tokens + block_feedback_tokens).
  Use `FRACTALPUS_WIRE_ENFORCE=1` or `strict` only when hard enforcement is
  explicitly desired.

Environment variable `FRACTALPUS_WIRE_ENFORCE`:
  - `0`      : disabled (allow, exit 0 immediately, no audit write).
  - `audit`  : (default) logs token metrics to `.ops/wire_audit.jsonl`, exits 0.
  - `1`      : denies verbose non-FWP prose & malformed FWP headers in
               `send_message` (exit 0 + deny JSON); fails open on malformed
               stdin or unknown mode values.
  - `strict` : same deny rules as `1`, plus fails closed (exit 0 + deny JSON)
               on malformed stdin JSON.

Only agent-to-agent `send_message` tool calls are inspected. Human-facing
responses and all other tools are immediately allowed (exit 0, <1ms).
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import importlib.util

try:
    from hooks._hook_envelope import (
        detect_harness,
        format_hook_response,
        resolve_ops_dir,
        resolve_shifts_dir,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    detect_harness = _env_mod.detect_harness
    format_hook_response = _env_mod.format_hook_response
    resolve_ops_dir = _env_mod.resolve_ops_dir
    resolve_shifts_dir = _env_mod.resolve_shifts_dir

VERBOSE_PROSE_TOKEN_THRESHOLD = 24
VERBOSE_PROSE_CHAR_THRESHOLD = 120
DEFAULT_AUDIT_PATH = Path(".ops") / "wire_audit.jsonl"
GEN2_SHORTHAND_DEFAULT = False
EXAMPLE_WIRE = "!FWP1@<hash>|DONE|i=447;s=IR;k=42;x=0"
VALID_MODES = frozenset({"0", "1", "audit", "strict"})
_MESSAGE_KEYS = ("Message", "message", "content", "text", "body")
_FWP_PREFIXES = ("!FWP1@", "!FWP1T@", "!FWP3|")
_FWP_LIKE_PREFIX_RE = re.compile(r"^!FWP(?:1T?|3)\b|^!FWP(?:1T?|3)[@|]")
# BPE-style fast subword tokenizer: splits words, numbers, and individual
# punctuation/symbol chars separately so symbol soup is penalized honestly
# rather than underestimated via `len // 4`.
_BPE_CHUNK_RE = re.compile(r"[A-Za-z]+|[0-9]+|[^\w\s]+")
_FWP1_RE = re.compile(
    r"^!FWP1T?@[A-Za-z0-9_.\-]{1,64}\|[A-Z0-9_]{1,24}(?:\|[^|\r\n]*)*$"
)
_FWP3_RE = re.compile(
    r"^!FWP3\|[A-Z0-9_]{1,24}(?:\s+[^|\r\n]+|\|[^|\r\n]+)(?:\|[^|\r\n]*)*$"
)
_PRIMING_NOTE = (
    "Prefer generation-time PCP/schema priming + audit telemetry over "
    "post-hoc retry blocking to avoid retry_overhead_tokens."
)


def estimate_bpe_tokens(text: str) -> int:
    """Calibrated fast stdlib BPE-style subword token estimator.

    Splits punctuation/symbols separately so cryptic symbol soup is penalized
    honestly (roughly 1 token per symbol) instead of `len // 4`.
    """
    if not text:
        return 0
    tokens = 0
    for match in _BPE_CHUNK_RE.finditer(text):
        chunk = match.group(0)
        ch0 = chunk[0]
        if ch0.isalpha():
            n = len(chunk)
            tokens += 1 if n <= 5 else (n + 4) // 5
        elif ch0.isdigit():
            n = len(chunk)
            tokens += 1 if n <= 3 else (n + 2) // 3
        else:
            # Punctuation / symbols: penalize each character honestly.
            tokens += len(chunk)
    # Count explicit newlines as lightweight boundary tokens.
    tokens += text.count("\n")
    return max(1, tokens)


_AGENT_SEND_MESSAGE_TOOLS = frozenset({
    "send_message",
    "fractalpus__send_message",
    "org_bus__send_message",
})
_HUMAN_DEST_KEYS = (
    "channel",
    "channel_id",
    "recipient",
    "to",
    "target",
    "user",
    "email",
    "room",
    "thread",
    "chat_id",
    "destination",
    "dm",
)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HUMAN_PLATFORM_TOKENS = ("slack", "discord", "telegram", "teams", "whatsapp", "email", "mail")
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
DEFAULT_SHIFTS_DIR = Path("shifts")


def _extract_recipient(args: dict[str, Any]) -> str:
    for key in ("Recipient", "recipient"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_repo_root_hint(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
        return ws[0].strip()
    return None


def _check_recipient_uuid(
    recipient: str,
    payload: dict[str, Any],
    shifts_dir: Path | None = None,
) -> tuple[str | None, str]:
    """Validate a UUID-like Recipient against shifts/*.json cards.

    Returns (suggested_uuid_or_none, slot). Fails open if shifts dir is
    missing/empty or recipient is valid / has no close conflict.
    """
    if not recipient or not _UUID_LIKE_RE.match(recipient):
        return None, ""
    target_dir = (
        shifts_dir
        if shifts_dir is not None
        else resolve_shifts_dir(_extract_repo_root_hint(payload))
    )
    if not target_dir.is_dir():
        return None, ""
    try:
        card_files = list(target_dir.glob("*.json"))
    except OSError:
        return None, ""
    if not card_files:
        return None, ""

    rec_low = recipient.lower()
    caller_id = str(
        payload.get("conversationId")
        or payload.get("conversation_id")
        or payload.get("session_id")
        or payload.get("sender")
        or ""
    ).strip().lower()

    known: dict[str, tuple[str, str]] = {}  # lower_uuid -> (exact_uuid, slot)
    caller_parent: tuple[str, str] | None = None

    for card_path in card_files:
        try:
            data = json.loads(card_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        slot = str(data.get("slot") or data.get("role") or card_path.stem)
        conv_id = str(data.get("conversation_id") or data.get("uuid") or data.get("id") or "").strip()
        parent_id = str(data.get("parent_conversation_id") or "").strip()
        if conv_id and _UUID_LIKE_RE.match(conv_id):
            known.setdefault(conv_id.lower(), (conv_id, slot))
        if parent_id and _UUID_LIKE_RE.match(parent_id):
            known.setdefault(parent_id.lower(), (parent_id, slot))
            if caller_id and conv_id.lower() == caller_id:
                caller_parent = (parent_id, slot)

    if not known or rec_low in known:
        return None, ""

    # 1. Prefix match (first 8 hex chars).
    prefix = rec_low[:8]
    for k_low, (exact_uuid, slot) in known.items():
        if k_low.startswith(prefix):
            return exact_uuid, slot

    # 2. Edit-distance / difflib close match.
    matches = difflib.get_close_matches(rec_low, list(known.keys()), n=1, cutoff=0.75)
    if matches:
        exact_uuid, slot = known[matches[0]]
        return exact_uuid, slot

    # 3. Caller's own parent_conversation_id in its shift card.
    if caller_parent is not None:
        return caller_parent

    return None, ""


def _is_send_message_tool(raw_name: str) -> bool:
    if not raw_name:
        return False
    lowered = raw_name.strip().lower()
    return lowered in _AGENT_SEND_MESSAGE_TOOLS


def _is_human_destination(args: dict[str, Any]) -> bool:
    """Return True if tool arguments clearly target a human-facing chat destination."""
    for key in _HUMAN_DEST_KEYS:
        val = args.get(key)
        if not isinstance(val, str):
            continue
        stripped = val.strip()
        if not stripped:
            continue
        if stripped.startswith("#") or stripped.startswith("@"):
            return True
        if _EMAIL_RE.match(stripped):
            return True
        low = stripped.lower()
        if any(tok in low for tok in _HUMAN_PLATFORM_TOKENS):
            return True
    return False


def _extract_tool_and_args(payload: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """Extract (tool_name, args_dict, hook_event) across all hook payload schemas."""
    hook_event = str(
        payload.get("hook_event_name")
        or payload.get("hookEvent")
        or payload.get("event")
        or "PreToolUse"
    )
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args")
        return name, args if isinstance(args, dict) else {}, hook_event

    if "tool_name" in payload or "tool_input" in payload:
        name = str(payload.get("tool_name") or "")
        args = payload.get("tool_input")
        return name, args if isinstance(args, dict) else {}, hook_event

    if "tool" in payload or "input" in payload:
        name = str(payload.get("tool") or "")
        args = payload.get("input")
        return name, args if isinstance(args, dict) else {}, hook_event

    return "", {}, hook_event


def _extract_message_text(args: dict[str, Any]) -> str:
    for key in _MESSAGE_KEYS:
        val = args.get(key)
        if isinstance(val, str):
            return val
    return ""


def _resolve_mode(explicit_mode: str | None) -> tuple[str, bool]:
    """Return (effective_mode, is_known)."""
    raw = os.environ.get("FRACTALPUS_WIRE_ENFORCE", "audit") if explicit_mode is None else explicit_mode
    normalized = str(raw).strip().lower()
    if normalized in VALID_MODES:
        return normalized, True
    return normalized or "audit", False


def _detect_fwp_register(text: str) -> str:
    if text.startswith("!FWP1T@"):
        return "FWP1T"
    if text.startswith("!FWP1@"):
        return "FWP1"
    if text.startswith("!FWP3|"):
        return "FWP3"
    return "prose"


def _validate_fwp_message(text: str) -> tuple[bool, str]:
    """Validate FWP header/syntax using inline stdlib rules.

    Optionally delegates to `fractalpus.wire_protocol` ONLY if it is already
    present in `sys.modules` (never eagerly imports it).
    """
    mod = sys.modules.get("fractalpus.wire_protocol")
    if mod is not None:
        validator = getattr(mod, "validate_wire_message", None) or getattr(mod, "parse_wire_message", None)
        if callable(validator):
            try:
                res = validator(text)
                if isinstance(res, tuple) and len(res) >= 1 and isinstance(res[0], bool):
                    return res[0], str(res[1]) if len(res) > 1 else ""
                if res is not None and res is not False:
                    return True, ""
                return False, "wire_protocol validator rejected FWP message"
            except Exception as exc:
                return False, f"wire_protocol validation error: {exc}"

    if text.startswith("!FWP1@") or text.startswith("!FWP1T@"):
        if _FWP1_RE.match(text):
            return True, ""
        return False, "Malformed FWP1/FWP1T header (expected !FWP1[T]@<hash>|<OP>|k=v;...)"
    if text.startswith("!FWP3|"):
        if _FWP3_RE.match(text):
            return True, ""
        return False, "Malformed FWP3 header (expected !FWP3|<MSG_TYPE> @<entity_id> Δ<rev> or !FWP3|<id>|<payload>)"
    return False, "Malformed FWP prefix (expected !FWP1@, !FWP1T@, or !FWP3|)"


def _append_audit_record(
    audit_path: Path | None,
    record: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> None:
    target = (
        audit_path
        if audit_path is not None
        else resolve_ops_dir(_extract_repo_root_hint(payload)) / "wire_audit.jsonl"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


def evaluate_hook_payload(
    payload: dict[str, Any],
    *,
    mode: str | None = None,
    audit_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate a hook payload and return the structured guard decision."""
    t0 = time.perf_counter()
    effective_mode, mode_known = _resolve_mode(mode)
    tool_name, args, hook_event = _extract_tool_and_args(payload)

    # Disabled mode: allow immediately, no audit write.
    if effective_mode == "0":
        return {
            "decision": "allow",
            "exit_code": 0,
            "mode": effective_mode,
            "tool_name": tool_name,
            "is_fwp": False,
            "register": "prose",
            "prose_tokens": 0,
            "wire_tokens": 0,
            "estimated_savings_tokens": 0,
            "retry_overhead_tokens": 0,
            "generation_time_primed": False,
            "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": "wire enforcement disabled (FRACTALPUS_WIRE_ENFORCE=0)",
        }

    # Unknown mode fails open (unless somehow equal to strict, which is valid).
    if not mode_known:
        return {
            "decision": "allow",
            "exit_code": 0,
            "mode": effective_mode,
            "tool_name": tool_name,
            "is_fwp": False,
            "register": "prose",
            "prose_tokens": 0,
            "wire_tokens": 0,
            "estimated_savings_tokens": 0,
            "retry_overhead_tokens": 0,
            "generation_time_primed": False,
            "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": f"unknown FRACTALPUS_WIRE_ENFORCE value {effective_mode!r}; failing open",
        }

    # Target ONLY agent-to-agent send_message tool calls.
    if not _is_send_message_tool(tool_name):
        return {
            "decision": "allow",
            "exit_code": 0,
            "mode": effective_mode,
            "tool_name": tool_name,
            "is_fwp": False,
            "register": "n/a",
            "prose_tokens": 0,
            "wire_tokens": 0,
            "estimated_savings_tokens": 0,
            "retry_overhead_tokens": 0,
            "generation_time_primed": False,
            "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": "non-send_message tool; skipped",
        }

    # Bypass human-directed destinations before enforcement or audit logging.
    if _is_human_destination(args):
        return {
            "decision": "allow",
            "exit_code": 0,
            "mode": effective_mode,
            "tool_name": tool_name,
            "is_fwp": False,
            "register": "n/a",
            "prose_tokens": 0,
            "wire_tokens": 0,
            "estimated_savings_tokens": 0,
            "retry_overhead_tokens": 0,
            "generation_time_primed": False,
            "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "reason": "human-directed destination; skipped",
        }

    # PreToolUse(send_message): guard against typo'd UUID Recipient arguments.
    if hook_event.lower() == "pretooluse":
        recipient = _extract_recipient(args)
        suggested_uuid, slot = _check_recipient_uuid(recipient, payload)
        if suggested_uuid is not None:
            enforce_block = effective_mode in ("1", "strict")
            reason = (
                f"Recipient {recipient} not found in shifts index. "
                f"Did you mean {suggested_uuid} (slot={slot})?"
            )
            if not enforce_block:
                reason = f"Warning: {reason}"
            uuid_decision = "deny" if enforce_block else "allow"
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            audit_record = {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "mode": effective_mode,
                "hook_event": hook_event,
                "tool_name": tool_name,
                "is_fwp": False,
                "register": "n/a",
                "prose_tokens": 0,
                "wire_tokens": 0,
                "estimated_savings_tokens": 0,
                "generation_time_primed": False,
                "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
                "decision": uuid_decision,
                "retry_overhead_tokens": 0,
                "latency_ms": latency_ms,
                "reason": reason,
            }
            _append_audit_record(audit_path, audit_record, payload)
            result_uuid: dict[str, Any] = {
                "decision": uuid_decision,
                "exit_code": 0,
                "mode": effective_mode,
                "tool_name": tool_name,
                "is_fwp": False,
                "register": "n/a",
                "prose_tokens": 0,
                "wire_tokens": 0,
                "estimated_savings_tokens": 0,
                "retry_overhead_tokens": 0,
                "generation_time_primed": False,
                "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
                "latency_ms": latency_ms,
                "reason": reason,
            }
            if enforce_block:
                result_uuid["example_wire"] = EXAMPLE_WIRE
                result_uuid["suggestion"] = reason
            return result_uuid

    text = _extract_message_text(args).strip()
    is_fwp_prefix = text.startswith(_FWP_PREFIXES)
    is_fwp_like = is_fwp_prefix or bool(_FWP_LIKE_PREFIX_RE.match(text))
    register = _detect_fwp_register(text)
    msg_tokens = estimate_bpe_tokens(text)
    generation_time_primed = is_fwp_prefix

    decision = "allow"
    exit_code = 0
    reason = "ok"
    prose_tokens = 0 if is_fwp_prefix else msg_tokens
    wire_tokens = msg_tokens if is_fwp_prefix else min(msg_tokens, 16)
    estimated_savings_tokens = max(0, prose_tokens - wire_tokens) if not is_fwp_prefix else 0
    retry_overhead_tokens = 0
    enforce_block = effective_mode in ("1", "strict")

    if is_fwp_like:
        valid, err = _validate_fwp_message(text)
        if not valid:
            reason = f"Malformed FWP message: {err}. {_PRIMING_NOTE}"
            if enforce_block:
                decision = "deny"
                exit_code = 0
                block_feedback_tokens = estimate_bpe_tokens(reason) + estimate_bpe_tokens(EXAMPLE_WIRE)
                retry_overhead_tokens = msg_tokens + block_feedback_tokens
            else:
                reason = f"Warning: {reason}"
        else:
            reason = f"valid {register} wire message"
    else:
        is_verbose = (
            msg_tokens > VERBOSE_PROSE_TOKEN_THRESHOLD
            or len(text) > VERBOSE_PROSE_CHAR_THRESHOLD
        )
        if is_verbose:
            reason = (
                f"Verbose non-FWP prose in send_message ({msg_tokens} est. tokens, "
                f"{len(text)} chars exceeds threshold {VERBOSE_PROSE_TOKEN_THRESHOLD} tokens / "
                f"{VERBOSE_PROSE_CHAR_THRESHOLD} chars). {_PRIMING_NOTE}"
            )
            if enforce_block:
                decision = "deny"
                exit_code = 0
                block_feedback_tokens = estimate_bpe_tokens(reason) + estimate_bpe_tokens(EXAMPLE_WIRE)
                retry_overhead_tokens = msg_tokens + block_feedback_tokens
        else:
            reason = "compact non-FWP send_message within threshold"

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    audit_record = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "mode": effective_mode,
        "hook_event": hook_event,
        "tool_name": tool_name,
        "is_fwp": is_fwp_prefix,
        "register": register,
        "prose_tokens": prose_tokens,
        "wire_tokens": wire_tokens,
        "estimated_savings_tokens": estimated_savings_tokens,
        "generation_time_primed": generation_time_primed,
        "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
        "decision": decision,
        "retry_overhead_tokens": retry_overhead_tokens,
        "latency_ms": latency_ms,
        "reason": reason,
    }
    _append_audit_record(audit_path, audit_record, payload)

    result: dict[str, Any] = {
        "decision": decision,
        "exit_code": exit_code,
        "mode": effective_mode,
        "tool_name": tool_name,
        "is_fwp": is_fwp_prefix,
        "register": register,
        "prose_tokens": prose_tokens,
        "wire_tokens": wire_tokens,
        "estimated_savings_tokens": estimated_savings_tokens,
        "retry_overhead_tokens": retry_overhead_tokens,
        "generation_time_primed": generation_time_primed,
        "gen2_shorthand_default": GEN2_SHORTHAND_DEFAULT,
        "latency_ms": latency_ms,
        "reason": reason,
    }
    if decision == "deny":
        result["example_wire"] = EXAMPLE_WIRE
        result["suggestion"] = (
            f"Format agent-to-agent send_message payloads as FWP wire frames "
            f"(e.g. {EXAMPLE_WIRE}). {_PRIMING_NOTE}"
        )
    return result


def main() -> int:
    effective_mode, mode_known = _resolve_mode(None)
    if effective_mode == "0":
        return 0

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin)
    except Exception as exc:
        if effective_mode == "strict" and mode_known:
            reason = f"Malformed hook payload JSON in strict mode: {exc}. {_PRIMING_NOTE}"
            err_out = format_hook_response(
                decision="deny",
                reason=reason,
                harness=detect_harness({}),
                event_type="PreToolUse",
            )
            sys.stdout.write(json.dumps(err_out) + "\n")
            return 0
        return 0

    if not isinstance(payload, dict):
        if effective_mode == "strict" and mode_known:
            reason = f"Hook payload must be a JSON object in strict mode. {_PRIMING_NOTE}"
            err_out = format_hook_response(
                decision="deny",
                reason=reason,
                harness=detect_harness({}),
                event_type="PreToolUse",
            )
            sys.stdout.write(json.dumps(err_out) + "\n")
            return 0
        return 0

    result = evaluate_hook_payload(payload, mode=effective_mode)
    if result["decision"] == "deny":
        harness = detect_harness(payload)
        out = format_hook_response(
            decision="deny",
            reason=result["reason"],
            harness=harness,
            event_type="PreToolUse",
        )
        sys.stdout.write(json.dumps(out) + "\n")
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
