"""Response envelope and guard message builders."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._context import _hook_envelope
from ._topology import _normalize_level


def _build_pre_invocation_pulse(
    level: str,
    pulse_msg: str = "",
    *,
    sniper_max_files: int = 10,
    zone: str = "GREEN",
    zone_reason: str = "",
) -> str:
    """Return a crisp single-line PreInvocation pulse (zero newlines)."""
    cap = max(1, int(sniper_max_files))
    norm_zone = str(zone or "GREEN").strip().upper()
    if norm_zone not in ("GREEN", "YELLOW", "RED"):
        norm_zone = "UNKNOWN"
    clean_reason = " ".join(str(zone_reason or "").splitlines()).strip()
    if norm_zone == "RED":
        zone_tag = f"RED ({clean_reason})" if clean_reason else "RED"
        action_prefix = "ROTATE IMMEDIATELY via /shift-handoff"
    elif norm_zone == "YELLOW":
        zone_tag = f"YELLOW ({clean_reason})" if clean_reason else "YELLOW"
        action_prefix = "prepare /shift-handoff"
    else:
        zone_tag = norm_zone
        action_prefix = ""

    if level == "L0":
        tail = "delegate via fractalpus bus launch-one --level L1"
    elif level == "L1":
        tail = (
            f">={cap + 1} files: launch-one --level L2 | "
            f"1-{cap} files: launch-sniper --sniper-file <f>"
        )
    else:
        tail = (
            f">={cap + 1} files: launch-one --level L3 | "
            f"1-{cap} files: launch-sniper --sniper-file <f>"
        )
    if action_prefix:
        base = f"[FRACTAL-TOPOLOGY GUARD] {level} | {zone_tag} | {action_prefix} | {tail}"
    else:
        base = f"[FRACTAL-TOPOLOGY GUARD] {level} | {zone_tag} | {tail}"
    clean_pulse = " ".join(pulse_msg.splitlines()).strip() if pulse_msg else ""
    return f"{base} | {clean_pulse}" if clean_pulse else base


def _format_fanout_cap(val: Any) -> str:
    """Format a fan-out width cap where `0`/`None` means unbounded (physics-bounded)."""
    if val is None or (isinstance(val, int) and not isinstance(val, bool) and val <= 0):
        return "unbounded (physics-bounded)"
    return str(val)


def _format_max_suffix(val: Any, unit: str = "") -> str:
    """Format a parenthetical cap suffix without ever emitting `max 0` or `max None`."""
    if val is None or (isinstance(val, int) and not isinstance(val, bool) and val <= 0):
        return "(physics-bounded by disjointness & host/budget backpressure)"
    tail = f" {unit}" if unit else ""
    return f"(max {val}{tail})"


def _build_l2_strict_swarm_add_block_message(topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        '[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: L2 must not call native `swarm{action:"add"}` '
        'when `l2_enforce_mode == "strict"`.\n'
        "Launch an independent Mode A top-level L3 conversation instead:\n"
        "  fractalpus bus launch-one --level L3 --role builder --auto-role-layer "
        '--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir> '
        f"{_format_max_suffix(max_l3, 'per L2')}\n"
        "`invoke_subagent` for research/subagents is L3 leaf-only "
        "(only tool-native `browser`/`image-generator` are allowed at coordinators; "
        "use `fractalpus bus launch --manifest` or `fractalpus bus launch-one` for research scouts)."
    )


def _build_l2_soft_limit_zero_block_message(target: str, topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        f"[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: Direct L2 product edit to `{target}` is forbidden "
        "when `l2_enforce_mode == \"strict\"` and `l2_direct_edit_soft_limit=0`.\n"
        "Delegate ALL product edits via Mode A top-level L3:\n"
        "  fractalpus bus launch-one --level L3 --role builder --auto-role-layer "
        '--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir> '
        f"{_format_max_suffix(max_l3, 'per L2')}"
    )


def _build_contract_lock_deny_message(pinned_path: str, manifest_path: Path, detail: str = "") -> str:
    from .contract_lock import _CONTRACT_FILENAME

    suffix = f" ({detail})" if detail else ""
    return (
        f"[FRACTAL-TOPOLOGY GUARD] IMMUTABLE CONTRACT LOCK: `{pinned_path}` is pinned by "
        f"`{_CONTRACT_FILENAME}` (`{manifest_path.as_posix()}`){suffix}. "
        "Edits to contract-pinned files are denied at ALL levels (L0/L1/L2/L3/worker) "
        "unless an explicit L1/L0 unlock token is provided with BOTH a non-empty `Reason` "
        "and a non-expired ISO-8601 UTC `Expiry` "
        "(via payload `contractUnlock`/`contract_unlock`, `.ops/contract_unlock.json`, "
        "or `<artifactDirectoryPath>/scratch/contract_unlock.json`)."
    )


def _build_l4_block_message(bad_level: str) -> str:
    return (
        f"[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: Depth > L3 (L4+) is forbidden "
        f"(attempted `--level {bad_level}`). Maximum conversation depth is L3; "
        'use Mode B atomic subagents via `invoke_subagent` or `swarm{action:"add"}` inside L3.'
    )


def _build_l2_pre_invocation_reminder(topo: dict[str, Any]) -> str:
    max_l3 = topo.get("max_parallel_l3_per_l2")
    max_sub = topo.get("max_subagents_per_l3")
    soft = topo.get("l2_direct_edit_soft_limit", 2)
    return (
        "[FRACTAL-TOPOLOGY GUARD] L2->L3 Decomposition Contract:\n"
        f"- Sniper escape hatch: 1-file single-concern edit (< {soft} files) may stay direct at L2.\n"
        f'- Mode B (atomic subagents): >= {soft} files or >= 2 concerns -> `invoke_subagent` / `swarm{{action:"add"}}` {_format_max_suffix(max_sub, "per L3")}.\n'
        f"- Mode A (independent L3): >= 5 files or deep slices -> `fractalpus bus launch-one --level L3 ...` {_format_max_suffix(max_l3, 'per L2')}. "
        "Mandatory read-only verifier separation (builder never grades own homework)."
    )


def _build_l2_pending_nudge(state: dict[str, Any], topo: dict[str, Any]) -> str:
    files = list(state.get("edited_files") or [])
    buckets = list(state.get("concern_buckets") or [])
    max_l3 = topo.get("max_parallel_l3_per_l2")
    return (
        f"[FRACTAL-TOPOLOGY L2->L3 NUDGE] Direct L2 edits crossed threshold "
        f"(files={len(files)}: {', '.join(files[:5])}; concerns={', '.join(buckets) or 'none'}; l3_delegations=0).\n"
        f"Mode A (deep / >=5-file slice): fractalpus bus launch-one --level L3 "
        f"--role builder --auto-role-layer --slot <slot> --title \"<title>\" --epic <N> --issue <M> "
        f"--brief-file <brief.md> --output-dir <dir> {_format_max_suffix(max_l3)}\n"
        'Mode B (2-4 files / orthogonal concerns): `invoke_subagent` or `swarm{action:"add", '
        'workspace:"inherit", name:"l3-impl|l3-test|l3-docs|l3-verifier", ...}`\n'
        "Independent verifier rule: spawn a read-only `verifier` / `skeptic` subagent — the builder never grades its own homework."
    )


def _build_l2_strict_block_message(state: dict[str, Any], topo: dict[str, Any]) -> str:
    files = list(state.get("edited_files") or [])
    buckets = list(state.get("concern_buckets") or [])
    return (
        f"[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK: Direct L2 edits crossed threshold "
        f"(files={len(files)}: {', '.join(files[:5])}; concerns={', '.join(buckets) or 'none'}; l3_delegations=0).\n"
        "Delegate at least one L3 / atomic subagent before continuing:\n"
        "  Mode A: fractalpus bus launch-one --level L3 --role builder --auto-role-layer ...\n"
        '  Mode B: `invoke_subagent` or `swarm{action:"add", workspace:"inherit", name:"l3-impl|l3-test|l3-verifier", ...}`\n'
        "Independent verifier rule: spawn a read-only `verifier` / `skeptic` subagent — the builder never grades its own homework."
    )


def _target_level_for(level: str, topo: dict[str, Any]) -> str:
    law = str(topo.get("fanout_law", {}).get(level, "")).strip()
    for part in law.split("|"):
        part = part.strip()
        if part.lower().startswith("org_bus:") and ":" in part:
            _, target = part.split(":", 1)
            target = target.strip().upper()
            if target in ("L1", "L2", "L3"):
                return target
    if level == "L0":
        return "L1"
    if level == "L1":
        return "L2"
    return "L3"


def build_guard_message(
    level: str,
    violation_kind: str,
    target: str,
    topo: dict[str, Any],
) -> str:
    """Build actionable `[FRACTAL-TOPOLOGY GUARD]` message for blocks and reminders."""
    next_level = _target_level_for(level, topo)
    law = str(topo.get("fanout_law", {}).get(level, f"org_bus:{next_level}"))
    max_l1 = topo.get("max_parallel_l1")
    max_l2 = topo.get("max_parallel_l2_per_l1")
    max_w = topo.get("max_workers_per_l2")
    role_choices = (
        "chief_of_staff|researcher|architect|builder|coordinator|verifier|integrator|skeptic"
        if next_level == "L1"
        else "chief_of_staff|researcher|architect|builder|verifier|integrator|skeptic"
    )
    cmd = (
        f"fractalpus bus launch-one --level {next_level} "
        f"--role <{role_choices}> --auto-role-layer "
        f'--slot <slot> --title "<title>" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>'
    )
    gh_plan = (
        "GitHub Issues Law: Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
        "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
        "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA)."
    )
    why = (
        "Why: isolated context windows, zero context rot, independent /swarm boards, "
        "and physics-bounded parallelism (by disjointness & host/budget backpressure; "
        f"fan-out budgets: max_parallel_l1={_format_fanout_cap(max_l1)}, "
        f"max_parallel_l2_per_l1={_format_fanout_cap(max_l2)}, "
        f"max_workers_per_l2={_format_fanout_cap(max_w)})."
    )
    if violation_kind == "reminder":
        return (
            f"[FRACTAL-TOPOLOGY GUARD] Active caller level is {level} (`{law}`). "
            f"Delegate code edits and worker fan-out to {next_level} via:\n"
            f"  {cmd}\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    if violation_kind == "swarm_add":
        return (
            f'[FRACTAL-TOPOLOGY GUARD] HARD BLOCK: {level} must not call flat `swarm{{action:"add"}}` '
            f"(effective law: `{law}`; unconditionally blocked at L0/L1). "
            f"Launch an independent {next_level} conversation instead:\n"
            f"  {cmd}\n"
            f"Non-`add` swarm actions (status, kill, model, models, title) remain allowed. "
            f"L3 owns intra-L3 `/swarm` worker boards.\n"
            f"{gh_plan}\n"
            f"{why}"
        )
    return (
        f"[FRACTAL-TOPOLOGY GUARD] {level} must not edit `{target}` directly (`{law}`). "
        f"Delegate implementation to {next_level} instead:\n"
        f"  {cmd}\n"
        f"{gh_plan}\n"
        f"{why}"
    )


def build_compact_preinvocation_reminder(
    level: str,
    *,
    state_changed: bool = False,
    escalation_level: str = "",
    detail: str = "",
) -> str:
    """Return a concise 1-line PreInvocation reminder on normal turns; expand only on change/escalation."""
    lvl = _normalize_level(level)
    esc = str(escalation_level or "").strip().lower()
    if not state_changed and esc not in {"whisper", "yell", "block"}:
        return f"[FRACTAL {lvl}] Batch parallel calls; stay inside owned_globs; verify with primary receipts."
    extra = f" {detail.strip()}" if detail and detail.strip() else ""
    tag = f"ESCALATE:{esc.upper()}" if esc in {"whisper", "yell", "block"} else "STATE-CHANGE"
    return (
        f"[FRACTAL {lvl} | {tag}] Review the prior signal before continuing.{extra}\n"
        "Next action: fix the root cause on the exact failing line and re-run the targeted test."
    )


def _allow_response(harness: str) -> dict[str, Any]:
    return {"decision": "allow"} if harness == "antigravity" else {}


def _deny_response(reason: str, harness: str) -> dict[str, Any]:
    if harness == "antigravity":
        return _hook_envelope.format_hook_response(
            decision="deny",
            reason=reason,
            harness=_hook_envelope.Harness.ANTIGRAVITY,
            event_type=_hook_envelope.EventType.PRE_TOOL_USE,
        )
    target_harness = (
        _hook_envelope.Harness.CLAUDE_CODE
        if harness == _hook_envelope.Harness.CLAUDE_CODE.value
        else _hook_envelope.Harness.CODEX
    )
    return _hook_envelope.format_hook_response(
        decision="deny",
        reason=reason,
        harness=target_harness,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )


def _advisory_response(
    message: str,
    harness: str,
    *,
    event_type: Any = None,
) -> dict[str, Any]:
    """Emit advisory/whisper/pulse using harness-appropriate schema (never leak `injectSteps` to Codex/Claude)."""
    ev_type = event_type if event_type is not None else _hook_envelope.EventType.PRE_INVOCATION
    if harness in (_hook_envelope.Harness.CODEX.value, _hook_envelope.Harness.CLAUDE_CODE.value):
        target_harness = (
            _hook_envelope.Harness.CLAUDE_CODE
            if harness == _hook_envelope.Harness.CLAUDE_CODE.value
            else _hook_envelope.Harness.CODEX
        )
        return _hook_envelope.format_hook_response(
            decision="allow",
            harness=target_harness,
            event_type=ev_type,
            additional_context=message,
            system_message=message,
        )
    if harness == "codex_or_generic":
        return _hook_envelope.format_hook_response(
            decision="allow",
            harness=_hook_envelope.Harness.CODEX,
            event_type=ev_type,
            additional_context=message,
            system_message=message,
        )
    return _hook_envelope.format_hook_response(
        decision="allow",
        harness=_hook_envelope.Harness.ANTIGRAVITY,
        event_type=_hook_envelope.EventType.PRE_INVOCATION,
        system_message=message,
    )


def _fail_closed_response(reason: str, payload: Any = None) -> dict[str, Any]:
    """Build a fail-closed deny response understood by both Antigravity and Codex/Claude."""
    safe_reason = _hook_envelope.redact_secret_text(reason, max_len=360)
    if isinstance(payload, dict):
        detected = _hook_envelope.detect_harness(payload)
        if detected == _hook_envelope.Harness.ANTIGRAVITY:
            return _hook_envelope.format_hook_response(
                decision="deny",
                reason=safe_reason,
                harness=_hook_envelope.Harness.ANTIGRAVITY,
                event_type=_hook_envelope.EventType.PRE_TOOL_USE,
            )
    return _hook_envelope.format_hook_response(
        decision="deny",
        reason=safe_reason,
        harness=_hook_envelope.Harness.CODEX,
        event_type=_hook_envelope.EventType.PRE_TOOL_USE,
    )
