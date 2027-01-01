"""PreToolUse guards for L0 ops, L1 execution, unbranched cmd counts, and anti-serial fan-out."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import _extract_caller_id, _hook_envelope
from ._cos_ps_lexer import _GIT_GLOBAL_OPTS, _GIT_PUSH_RE, _strip_quoted_msg_args
from ._responses import _advisory_response, _target_level_for
from ._roles import _is_cos_role_value, _resolve_is_chief_of_staff, _resolve_shift_card_dict
from ._shell import _count_launch_one_calls, _expand_command_candidates
from ._state import _modify_l2_state
from ._topology import _DEFAULT_TOPOLOGY, _resolve_non_central_shift_card
from .cos_ops import (
    _READONLY_QUOTED_STR_RE,
    _is_exempt_bus_control_cmd,
    _is_exempt_cos_ops_cmd,
    _is_exempt_readonly_meta_cmd,
)
from .lease_escalation import _deny_with_lease_escalation
from .portfolio_pulse import _has_child_shift_card
from .topology_ceiling import _is_l3_delegation_call, _is_legal_child_launch


_L0_OPS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gh run view", re.compile(r"\bgh\s+run\s+view\b", re.IGNORECASE)),
    ("gh api .../logs", re.compile(r"\bgh\s+api\b[^\r\n;&|]*/logs\b", re.IGNORECASE)),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b", re.IGNORECASE)),
    ("pytest", re.compile(r"(?:^|[;&|\r\n]\s*)(?:(?:python3?|py)\s+(?:-\S+\s+)*-m\s+)?pytest\b", re.IGNORECASE)),
    ("git commit", re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}commit\b", re.IGNORECASE)),
    ("git push", _GIT_PUSH_RE),
    ("bus retire", re.compile(r"\bbus\s+retire\b(?![^\r\n;&|]*--archive\b)", re.IGNORECASE)),
    ("polling loop", re.compile(r"\b(?:while|for|foreach)\b[\s\S]*?\b(?:sleep|Start-Sleep)\b", re.IGNORECASE)),
    (
        "gh pr checks loop",
        re.compile(
            r"(?:\b(?:while|for|foreach)\b[\s\S]*?\bgh\s+pr\s+checks\b|\bgh\s+pr\s+checks\b[\s\S]*?\bgh\s+pr\s+checks\b)",
            re.IGNORECASE,
        ),
    ),
)


_L0_OPS_STATE: dict[str, int] = {}


def reset_l0_ops_guard_state(session_id: str | None = None) -> None:
    """Clear in-memory L0 ops-surface guard escalation counts."""
    if session_id is None:
        _L0_OPS_STATE.clear()
    else:
        sid = str(session_id)
        _L0_OPS_STATE.pop(sid, None)
        prefix = f"{sid}::"
        for k in [key for key in _L0_OPS_STATE if key.startswith(prefix)]:
            _L0_OPS_STATE.pop(k, None)


def _match_l0_ops_surface(cmd_text: str) -> str:
    """Return the matched ops/scraping command label at L0, or empty string if allowed."""
    if not cmd_text or not cmd_text.strip():
        return ""
    for raw_cmd in _expand_command_candidates(cmd_text):
        scrubbed = _READONLY_QUOTED_STR_RE.sub('""', _strip_quoted_msg_args(raw_cmd))
        for label, pat in _L0_OPS_PATTERNS:
            if pat.search(scrubbed):
                return label
    return ""


def _record_l0_ops_hit(
    session_id: str,
    pattern_label: str = "",
    *,
    state_path: Path | None = None,
) -> tuple[int, str]:
    """Increment per-(session_id, pattern_label) L0 ops-surface hit counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    key = f"{sid}::{pattern_label}" if pattern_label else sid
    if state_path is not None:
        data: dict[str, int] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = {str(k): int(v) for k, v in loaded.items()}
        except Exception:
            data = {}
        count = int(data.get(key) or 0) + 1
        data[key] = count
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        count = int(_L0_OPS_STATE.get(key) or 0) + 1
        _L0_OPS_STATE[key] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def _format_l0_ops_guard(reason: str, *, escalation_level: str, count: int) -> str:
    """Format a 1-line L0 ops-surface redirect to chief_of_staff."""
    msg = (
        f"[L0-OPS GUARD] [{escalation_level.upper()} ({count}x)] `{reason}` belongs to "
        f"`chief_of_staff`; delegate it via `fractalpus bus launch-one --level L1 --role chief_of_staff`."
    )
    if reason in ("polling loop", "gh pr checks loop"):
        msg += (
            " Fix (1 line): end your turn cleanly with zero polling tasks for reactive send_message wakeup, "
            "or run a single non-polling check `fractalpus bus status` / ensure watchdog via "
            "`fractalpus autopilot start --background --subsystems heartbeat`."
        )
    return msg


def l0_ops_guard_decision(
    cmd_text: str,
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block L0 ops-surface guard for a shell command."""
    matched_reason = _match_l0_ops_surface(cmd_text)
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_l0_ops_hit(sid, matched_reason, state_path=state_path)
    msg = _format_l0_ops_guard(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


_L1_EXECUTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pytest", re.compile(r"(?:^|[;&|\r\n]\s*)(?:(?:python3?|py)\s+(?:-\S+\s+)*-m\s+)?pytest\b", re.IGNORECASE)),
    ("git commit", re.compile(rf"\bgit\s+{_GIT_GLOBAL_OPTS}commit\b", re.IGNORECASE)),
    ("git push", _GIT_PUSH_RE),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b", re.IGNORECASE)),
    ("gh run rerun", re.compile(r"\bgh\s+run\s+rerun\b", re.IGNORECASE)),
    ("gh issue close", re.compile(r"\bgh\s+issue\s+close\b", re.IGNORECASE)),
    ("merge_train.py / fractalpus train", re.compile(r"(?:\bmerge_train\.py\b|\bfractalpus\s+train\b)", re.IGNORECASE)),
    ("invoke_astra_portable.py", re.compile(r"\binvoke_astra_portable\.py\b", re.IGNORECASE)),
    ("polling loop", re.compile(r"\b(?:while|for|foreach)\b[\s\S]*?\b(?:sleep|Start-Sleep)\b", re.IGNORECASE)),
)


_L1_EXEC_STATE: dict[str, int] = {}


def reset_l1_execution_guard_state(session_id: str | None = None) -> None:
    """Clear in-memory L1 execution-surface guard escalation counts."""
    if session_id is None:
        _L1_EXEC_STATE.clear()
    else:
        _L1_EXEC_STATE.pop(str(session_id), None)


_RECEIPT_DONE_JSON_PATH_RE = re.compile(
    r"(?:^|[\s\"'(=\\/])"
    r"(?:\.ops|artifacts?|bus|shifts|receipts|\.gemini[\\/]antigravity[\\/]brain)"
    r"(?:[\\/][^\s\"'<>|;]*)*[\\/]DONE\.json(?:$|[\s\"')])",
    re.IGNORECASE,
)
_DONE_JSON_WRITE_VERB_RE = re.compile(
    r"^\s*(?:set-content|add-content|out-file|new-item|echo|printf|cat|"
    r"\[(?:system\.)?io\.file\]::writealltext)\b",
    re.IGNORECASE,
)
_DONE_JSON_PY_WRITE_RE = re.compile(
    r"^\s*(?:python3?|py)\s+(?:-[BI]\s+)*-c\s+",
    re.IGNORECASE,
)
_DONE_JSON_PY_UNSAFE_RE = re.compile(
    r"\b(?:subprocess|os\.system|os\.popen|shutil\.rmtree)\b",
    re.IGNORECASE,
)


def _is_l1_done_receipt_write_cmd(cmd_text: str) -> bool:
    """Return True if ``cmd_text`` is a pure write of an L1 ``DONE.json`` receipt.

    Narrowly scoped so product source edits, arbitrary ``.json`` files, and
    chained execution commands (e.g. ``pytest; ... DONE.json``) stay blocked.
    """
    if not cmd_text or not cmd_text.strip():
        return False
    stripped = cmd_text.strip()
    if not _RECEIPT_DONE_JSON_PATH_RE.search(stripped):
        return False
    if _DONE_JSON_WRITE_VERB_RE.search(stripped):
        # Allow single-command write or piped write directly into DONE.json.
        unquoted = _READONLY_QUOTED_STR_RE.sub('""', stripped)
        # Reject chained shell commands; heredoc bodies contain newlines after <<.
        if re.search(r"[;\r\n]|&&|\|\|", unquoted) and "<<" not in unquoted:
            return False
        return True
    return bool(
        _DONE_JSON_PY_WRITE_RE.search(stripped)
        and not _DONE_JSON_PY_UNSAFE_RE.search(stripped)
    )


def _match_l1_execution_surface(cmd_text: str) -> str:
    """Return matched direct-execution command label at L1, or empty string if allowed/exempt."""
    if not cmd_text or not cmd_text.strip():
        return ""
    if _is_exempt_bus_control_cmd(cmd_text) or _is_exempt_readonly_meta_cmd(cmd_text):
        return ""
    if _is_l1_done_receipt_write_cmd(cmd_text):
        return ""
    scrubbed = _strip_quoted_msg_args(cmd_text)
    for label, pat in _L1_EXECUTION_PATTERNS:
        if pat.search(scrubbed):
            return label
    return ""


def _record_l1_exec_hit(session_id: str, state_path: Path | None = None) -> tuple[int, str]:
    """Increment per-session L1 execution-surface hit counter and return (count, escalation_level)."""
    sid = str(session_id or "default")
    if state_path is not None:
        data: dict[str, int] = {}
        try:
            if state_path.is_file():
                loaded = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = {str(k): int(v) for k, v in loaded.items()}
        except Exception:
            data = {}
        count = int(data.get(sid) or 0) + 1
        data[sid] = count
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    else:
        count = int(_L1_EXEC_STATE.get(sid) or 0) + 1
        _L1_EXEC_STATE[sid] = count

    if count >= 3:
        return count, "block"
    if count == 2:
        return count, "yell"
    return count, "whisper"


def _format_l1_execution_guard(reason: str, *, escalation_level: str, count: int) -> str:
    """Format a 1-line L1 execution-surface redirect to parallel L2 lanes or chief_of_staff."""
    msg = (
        f"[L1-EXEC GUARD] [{escalation_level.upper()} ({count}x)] `{reason}` must not run directly at L1; "
        "spawn parallel `--level L2` lanes via `fractalpus bus launch --manifest <MANIFEST.json>` "
        "(or delegate ops to `chief_of_staff`)."
    )
    if reason in ("polling loop", "gh pr checks loop"):
        msg += (
            " Fix (1 line): end your turn cleanly with zero polling tasks for reactive send_message wakeup, "
            "or run a single non-polling check `fractalpus bus status` / ensure watchdog via "
            "`fractalpus autopilot start --background --subsystems heartbeat`."
        )
    return msg


def l1_execution_guard_decision(
    cmd_text: str,
    *,
    session_id: str | None = None,
    state_path: Path | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    """Evaluate stateful whisper -> yell -> block L1 execution guard for a shell command."""
    if role is not None and _is_cos_role_value(role) and _is_exempt_cos_ops_cmd(cmd_text):
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    matched_reason = _match_l1_execution_surface(cmd_text)
    if not matched_reason:
        return {"level": "allow", "signature": "", "count": 0, "message": "", "block": False}
    sid = session_id if session_id is not None else "default"
    count, esc_level = _record_l1_exec_hit(sid, state_path=state_path)
    msg = _format_l1_execution_guard(matched_reason, escalation_level=esc_level, count=count)
    return {
        "level": esc_level,
        "signature": matched_reason,
        "count": count,
        "message": msg,
        "block": esc_level == "block",
    }


def _extract_normalized_roles(source: dict[str, Any] | None) -> set[str]:
    """Extract normalized role identifiers from ``role`` and ``composable_role`` fields."""
    if not isinstance(source, dict):
        return set()
    roles: set[str] = set()
    for key in ("role", "composable_role", "composableRole"):
        val = source.get(key)
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm:
                roles.add(norm)
                roles.add(norm.replace("-", "_"))
    return roles


def _resolve_caller_roles(payload: dict[str, Any], ws_root: Path | None) -> set[str]:
    """Resolve both ``role`` and ``composable_role`` from payload and active shift card."""
    roles = _extract_normalized_roles(payload)
    card = _resolve_shift_card_dict(payload, ws_root)
    if isinstance(card, dict):
        roles.update(_extract_normalized_roles(card))
    if not (isinstance(card, dict) and (card.get("composable_role") or card.get("composableRole"))):
        conv_id = _extract_caller_id(payload)
        if conv_id:
            art_dir = payload.get("artifactDirectoryPath")
            art_path = Path(art_dir) if isinstance(art_dir, str) and art_dir.strip() else None
            nc_card = _resolve_non_central_shift_card(payload, ws_root, conv_id, art_path)
            if isinstance(nc_card, dict):
                roles.update(_extract_normalized_roles(nc_card))
    return roles


@register_guard(priority=50, phases=("PreToolUse",))
def check_command_ops_guards(ctx: GuardContext) -> dict[str, Any] | None:
    if not ctx.is_cmd:
        return None
    level = ctx.level
    cmd_text = ctx.cmd_text
    payload = ctx.payload
    ws_root = ctx.ws_root
    topo = ctx.topo
    anti_serial_msg = ""
    unbranched_deny: str | None = None
    is_cos_ops = False
    if level in ("L0", "L1", "L2"):
        n_launch_one = _count_launch_one_calls(cmd_text)
        is_child_launch = _is_legal_child_launch(
            level, cmd_text, allow_l1_to_l3=(ctx.velocity_tier == "M")
        )
        is_exempt_bus = _is_exempt_bus_control_cmd(cmd_text)
        is_exempt_readonly = _is_exempt_readonly_meta_cmd(cmd_text)
        caller_roles = _resolve_caller_roles(payload, ws_root)
        readonly_roles: set[str] = set()
        for r in (topo.get("readonly_exempt_roles") or _DEFAULT_TOPOLOGY["readonly_exempt_roles"]):
            norm = str(r).strip().lower()
            if norm:
                readonly_roles.add(norm)
                readonly_roles.add(norm.replace("-", "_"))
        is_exempt_readonly_role = bool(caller_roles & readonly_roles)
        l2_is_del, l2_is_verif = (
            _is_l3_delegation_call(ctx.tool_name or "", ctx.args, l2_enforce_mode=ctx.l2_mode)
            if (level == "L2" and ctx.l2_mode != "off")
            else (False, False)
        )
        is_cos_role = _resolve_is_chief_of_staff(payload, ws_root) or (
            "chief_of_staff" in caller_roles
        )
        is_cos_ops = (
            ((level == "L1" and bool(topo.get("direct_l1_cos_ops", True))) or level == "L2")
            and is_cos_role
            and _is_exempt_cos_ops_cmd(cmd_text)
        )
        ctx.is_cos_ops = is_cos_ops
        track_unbranched = (
            (
                (level == "L1" and not ctx.is_declared_l1_sniper and not is_cos_ops and not is_exempt_readonly and not is_exempt_readonly_role)
                or (level == "L2" and not ctx.is_l2_sniper and not is_cos_ops and not is_exempt_readonly and not is_exempt_readonly_role)
            )
            and not is_exempt_bus
            and not is_child_launch
        )
        if n_launch_one > 0 or is_child_launch or l2_is_del or track_unbranched:
            def _update_cmd_state(st: dict[str, Any]) -> tuple[bool, tuple[str | None, str]]:
                changed = False
                deny_msg: str | None = None
                warn_msg = ""
                if n_launch_one > 0:
                    lo_calls = int(st.get("launch_one_calls") or 0) + n_launch_one
                    st["launch_one_calls"] = lo_calls
                    changed = True
                    if lo_calls >= 2:
                        next_lvl = _target_level_for(level, topo)
                        warn_msg = (
                            f"[ANTI-SERIAL FAN-OUT GUARD] Detected {lo_calls} separate "
                            f"`launch-one` calls at {level}. Batch parallel {next_lvl} lanes via "
                            "`fractalpus bus launch --manifest <MANIFEST.json>`."
                        )
                if is_child_launch:
                    st["child_launches"] = int(st.get("child_launches") or 0) + 1
                    changed = True
                if l2_is_del:
                    st["l3_delegations"] = int(st.get("l3_delegations") or 0) + 1
                    st["pending_nudge"] = False
                    if l2_is_verif:
                        st["verifier_spawned"] = True
                    changed = True
                if track_unbranched and int(st.get("child_launches") or 0) == 0:
                    steps = int(st.get("unbranched_cmd_steps") or 0) + 1
                    st["unbranched_cmd_steps"] = steps
                    changed = True
                    if steps >= 8:
                        caller_cid = _extract_caller_id(payload)
                        if caller_cid and _has_child_shift_card(ws_root, caller_cid):
                            st["child_launches"] = 1
                            return True, (None, warn_msg)
                        child_lvl = "L2" if level == "L1" else "L3"
                        if level == "L2":
                            deny_msg = (
                                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} executed {steps} "
                                "non-exempt shell commands with zero child launches. "
                                "Fan out `--level L3` lanes via `fractalpus bus launch-one --level L3` "
                                "or `fractalpus bus launch --manifest <MANIFEST.json>` "
                                "(or use sniper mode for `< 4`-file hotfixes)."
                            )
                        else:
                            deny_msg = (
                                f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} executed {steps} "
                                "non-exempt shell commands with zero child launches. "
                                f"Fan out `--level {child_lvl}` lanes first via "
                                "`fractalpus bus launch --manifest <MANIFEST.json>`."
                            )
                return changed, (deny_msg, warn_msg)

            _, (unbranched_deny, anti_serial_msg) = _modify_l2_state(payload, _update_cmd_state)
        if unbranched_deny is not None:
            return _deny_with_lease_escalation(
                unbranched_deny, ctx.harness, ws_root=ws_root, payload=payload,
                level=level, active_leases=ctx.active_leases, lease_error=ctx.lease_error,
            )

    if level == "L0":
        sid = _extract_caller_id(payload) or "default"
        art_dir = payload.get("artifactDirectoryPath")
        ops_state_path = (
            Path(art_dir) / "l0_ops_guard_state.json"
            if isinstance(art_dir, str) and art_dir.strip()
            else None
        )
        ops_dec = l0_ops_guard_decision(cmd_text, session_id=sid, state_path=ops_state_path)
        if ops_dec["block"]:
            return _deny_with_lease_escalation(
                ops_dec["message"], ctx.harness, ws_root=ws_root, payload=payload,
                level=level, active_leases=ctx.active_leases, lease_error=ctx.lease_error,
            )
        if ops_dec["message"]:
            return _advisory_response(
                ops_dec["message"], ctx.harness, event_type=_hook_envelope.EventType.PRE_TOOL_USE
            )
    elif level == "L1" and not ctx.is_declared_l1_sniper and not is_cos_ops:
        sid = _extract_caller_id(payload) or "default"
        art_dir = payload.get("artifactDirectoryPath")
        l1_state_path = (
            Path(art_dir) / "l1_exec_guard_state.json"
            if isinstance(art_dir, str) and art_dir.strip()
            else None
        )
        l1_dec = l1_execution_guard_decision(cmd_text, session_id=sid, state_path=l1_state_path)
        if l1_dec["block"]:
            return _deny_with_lease_escalation(
                l1_dec["message"], ctx.harness, ws_root=ws_root, payload=payload,
                level=level, active_leases=ctx.active_leases, lease_error=ctx.lease_error,
            )
        if l1_dec["message"]:
            return _advisory_response(
                l1_dec["message"], ctx.harness, event_type=_hook_envelope.EventType.PRE_TOOL_USE
            )

    if anti_serial_msg:
        return _advisory_response(
            anti_serial_msg, ctx.harness, event_type=_hook_envelope.EventType.PRE_TOOL_USE
        )
    return None
