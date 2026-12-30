"""Seven OS-agnostic, verifiable semantic GUI primitives for Ghost Hands."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.ghost_hands.delta_verifier import compute_uia_delta
from fractalpus.ghost_hands.primitives.adapters import (
    PrimitiveBackendAdapter,
    compute_frame_delta,
)
from fractalpus.ghost_hands.primitives.hotkeys import (
    normalize_hotkey,
    normalize_os_name,
    resolve_accelerator,
)
from fractalpus.ghost_hands.primitives.receipts import PrimitiveReceipt
from fractalpus.ghost_hands.primitives.tier_guard import PrimitiveTierGuard

__all__ = [
    "drag_between_windows",
    "edit_cell",
    "invoke_menu_command",
    "open_app",
    "submit_form_field",
    "switch_tab",
    "wait_visual_stable",
]


def _elapsed_ms(start_ns: int) -> float:
    return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)


def _safe_capture_state(backend: PrimitiveBackendAdapter) -> dict[str, Any]:
    try:
        state = backend.capture_state()
        return dict(state) if isinstance(state, Mapping) else {}
    except Exception:  # noqa: BLE001
        return {}


def _safe_capture_frame(backend: PrimitiveBackendAdapter) -> bytes | None:
    try:
        frame = backend.capture_frame()
        if frame is None:
            return None
        return bytes(frame)
    except Exception:  # noqa: BLE001
        return None


def _compute_post_delta(
    before_state: Mapping[str, Any],
    after_state: Mapping[str, Any],
    before_frame: bytes | None,
    after_frame: bytes | None,
) -> tuple[bool, dict[str, Any]]:
    uia_diff = compute_uia_delta(before_state, after_state)
    uia_changed = bool(uia_diff["changed_keys"])

    frame_changed = False
    frame_info: dict[str, Any] = {}
    if before_frame is not None and after_frame is not None:
        fdelta = compute_frame_delta(before_frame, after_frame)
        frame_changed = fdelta.changed
        frame_info = {
            "changed": fdelta.changed,
            "delta_ratio": fdelta.delta_ratio,
            "before_sha256": fdelta.before_sha256[:16],
            "after_sha256": fdelta.after_sha256[:16],
            "channel": fdelta.channel,
        }

    verified = uia_changed or frame_changed
    summary: dict[str, Any] = {
        "uia_changed": uia_changed,
        "changed_keys": uia_diff["changed_keys"],
        "frame_changed": frame_changed,
    }
    if frame_info:
        summary["frame_delta"] = frame_info
    return verified, summary


def _paused_receipt(
    *,
    primitive: str,
    start_ns: int,
    os_backend: str,
    grounding_source: str,
    pause_reason: str | None,
    rule_id: str,
    details: dict[str, Any] | None = None,
) -> PrimitiveReceipt:
    return PrimitiveReceipt(
        primitive=primitive,
        ok=False,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=False,
        os_backend=os_backend,
        tier_b_paused=True,
        grounding_source=grounding_source,
        verification_status="paused_tier_b",
        pause_reason=pause_reason or "tier_b_human_confirmation_required",
        error=None,
        delta_summary={},
        details={"rule_id": rule_id, **(details or {})},
    )


def _check_guard(
    tier_guard: PrimitiveTierGuard | None,
    *,
    action: str,
    target: str,
    surface: str = "desktop",
    context: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None, str]:
    guard = tier_guard or PrimitiveTierGuard()
    decision = guard.evaluate(
        action=action,
        target=target,
        surface=surface,
        context=context,
    )
    return decision.allowed, decision.pause_reason, decision.rule_id


def open_app(
    backend: PrimitiveBackendAdapter,
    app: str,
    *,
    args: Sequence[str] | None = None,
    window_title: str | None = None,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Launch or focus an application across OS backends with delta verification."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="open_app",
        target=f"{app} {window_title or ''}".strip(),
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="open_app",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="os_launcher",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"app": app},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.launch_app(app, args=args, window_title=window_title)
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="open_app",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="os_launcher",
            verification_status="failed",
            error=str(exc),
            details={"app": app},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(result.get("grounding_source", "os_launcher"))
    return PrimitiveReceipt(
        primitive="open_app",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={"app": app, "args": list(args or ()), "window_title": window_title, **result},
    )


def switch_tab(
    backend: PrimitiveBackendAdapter,
    target: str | int,
    *,
    index: int | None = None,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Switch to a named or indexed tab using OS-normalized accelerators."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    effective_target: str | int = index if index is not None else target
    hotkey = (
        resolve_accelerator("next_tab", os_name=os_backend)
        if str(effective_target).lower() == "next"
        else (
            resolve_accelerator("prev_tab", os_name=os_backend)
            if str(effective_target).lower() in {"prev", "previous"}
            else (
                normalize_hotkey(f"Primary+{effective_target}", os_name=os_backend)
                if isinstance(effective_target, int) and 1 <= effective_target <= 9
                else None
            )
        )
    )

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="switch_tab",
        target=str(effective_target),
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="switch_tab",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="hotkey" if hotkey else "a11y",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"target": effective_target, "hotkey": hotkey},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.switch_tab(effective_target, hotkey=hotkey)
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="switch_tab",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="hotkey" if hotkey else "a11y",
            verification_status="failed",
            error=str(exc),
            details={"target": effective_target, "hotkey": hotkey},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(result.get("grounding_source", "hotkey" if hotkey else "a11y"))
    return PrimitiveReceipt(
        primitive="switch_tab",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={"target": effective_target, "hotkey": hotkey, **result},
    )


def edit_cell(
    backend: PrimitiveBackendAdapter,
    cell: str,
    value: str,
    *,
    clear_first: bool = True,
    commit: bool = True,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Focus and edit a grid/spreadsheet/table cell with OS-native select-all chord."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    select_all_hotkey = resolve_accelerator("select_all", os_name=os_backend)

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="edit_cell",
        target=f"{cell}={value}",
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="edit_cell",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="a11y",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"cell": cell},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.edit_cell(
            cell,
            value,
            select_all_hotkey=select_all_hotkey,
            clear_first=clear_first,
            commit=commit,
        )
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="edit_cell",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="a11y",
            verification_status="failed",
            error=str(exc),
            details={"cell": cell, "select_all_hotkey": select_all_hotkey},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(result.get("grounding_source", "a11y"))
    return PrimitiveReceipt(
        primitive="edit_cell",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={
            "cell": cell,
            "value": value,
            "select_all_hotkey": select_all_hotkey,
            **result,
        },
    )


def drag_between_windows(
    backend: PrimitiveBackendAdapter,
    source_window: str,
    source_target: str,
    dest_window: str,
    dest_target: str,
    *,
    payload: Any = None,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Drag an item or widget from one window to another with delta verification."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    target_desc = f"{source_window}:{source_target}->{dest_window}:{dest_target}"

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="drag_between_windows",
        target=target_desc,
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="drag_between_windows",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="hybrid",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"target": target_desc},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.drag_between_windows(
            source_window,
            source_target,
            dest_window,
            dest_target,
            payload=payload,
        )
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="drag_between_windows",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="hybrid",
            verification_status="failed",
            error=str(exc),
            details={"target": target_desc},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(result.get("grounding_source", "hybrid"))
    return PrimitiveReceipt(
        primitive="drag_between_windows",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={
            "source_window": source_window,
            "source_target": source_target,
            "dest_window": dest_window,
            "dest_target": dest_target,
            **result,
        },
    )


def wait_visual_stable(
    backend: PrimitiveBackendAdapter,
    *,
    stable_frames: int = 3,
    poll_interval_ms: float = 20.0,
    timeout_ms: float = 2000.0,
    max_delta_ratio: float = 0.0,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Wait until consecutive captured frames converge within ``max_delta_ratio``."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    required_stable = max(2, int(stable_frames))
    poll_sec = max(0.0, float(poll_interval_ms) / 1000.0)
    timeout_sec = max(0.001, float(timeout_ms) / 1000.0)

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="wait_visual_stable",
        target="visual_framebuffer",
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="wait_visual_stable",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="visual_stability",
            pause_reason=pause_reason,
            rule_id=rule_id,
        )

    deadline = time.perf_counter() + timeout_sec
    prev_frame: bytes | None = None
    consecutive_stable = 1
    samples = 0
    last_delta_ratio = 1.0
    last_channel = "raw_bytes"

    while True:
        frame = _safe_capture_frame(backend)
        if frame is None:
            return PrimitiveReceipt(
                primitive="wait_visual_stable",
                ok=False,
                elapsed_ms=_elapsed_ms(start_ns),
                verified_delta=False,
                os_backend=os_backend,
                tier_b_paused=False,
                grounding_source="visual_stability",
                verification_status="failed",
                error="capture_frame returned None",
                details={"samples": samples},
            )
        samples += 1
        if prev_frame is not None:
            fdelta = compute_frame_delta(prev_frame, frame)
            last_delta_ratio = fdelta.delta_ratio
            last_channel = fdelta.channel
            if fdelta.delta_ratio <= max_delta_ratio:
                consecutive_stable += 1
            else:
                consecutive_stable = 1
            if consecutive_stable >= required_stable:
                return PrimitiveReceipt(
                    primitive="wait_visual_stable",
                    ok=True,
                    elapsed_ms=_elapsed_ms(start_ns),
                    verified_delta=True,
                    os_backend=os_backend,
                    tier_b_paused=False,
                    grounding_source="visual_stability",
                    verification_status="verified",
                    delta_summary={
                        "converged": True,
                        "samples": samples,
                        "consecutive_stable": consecutive_stable,
                        "last_delta_ratio": last_delta_ratio,
                        "channel": last_channel,
                    },
                    details={
                        "samples": samples,
                        "stable_frames": required_stable,
                        "last_delta_ratio": last_delta_ratio,
                    },
                )
        prev_frame = frame
        if time.perf_counter() >= deadline:
            return PrimitiveReceipt(
                primitive="wait_visual_stable",
                ok=False,
                elapsed_ms=_elapsed_ms(start_ns),
                verified_delta=False,
                os_backend=os_backend,
                tier_b_paused=False,
                grounding_source="visual_stability",
                verification_status="timeout",
                error=f"visual frame did not stabilize within {timeout_ms}ms",
                delta_summary={
                    "converged": False,
                    "samples": samples,
                    "consecutive_stable": consecutive_stable,
                    "last_delta_ratio": last_delta_ratio,
                    "channel": last_channel,
                },
                details={
                    "samples": samples,
                    "stable_frames": required_stable,
                    "timeout_ms": timeout_ms,
                },
            )
        if poll_sec > 0:
            time.sleep(min(poll_sec, max(0.0, deadline - time.perf_counter())))


def submit_form_field(
    backend: PrimitiveBackendAdapter,
    field_name: str,
    value: str,
    *,
    submit_button: str | None = None,
    submit_key: str = "Enter",
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Fill and submit a form field with Tier-B fail-closed protection."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    submit_hotkey = normalize_hotkey(submit_key, os_name=os_backend)
    target_desc = f"{field_name} {submit_button or ''}".strip()

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="submit_form_field",
        target=target_desc,
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="submit_form_field",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="a11y",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"field": field_name, "submit_button": submit_button},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.submit_form_field(
            field_name,
            value,
            submit_button=submit_button,
            submit_hotkey=submit_hotkey,
        )
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="submit_form_field",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="a11y",
            verification_status="failed",
            error=str(exc),
            details={"field": field_name, "submit_hotkey": submit_hotkey},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(result.get("grounding_source", "a11y"))
    return PrimitiveReceipt(
        primitive="submit_form_field",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={
            "field": field_name,
            "submit_button": submit_button,
            "submit_hotkey": submit_hotkey,
            **result,
        },
    )


def invoke_menu_command(
    backend: PrimitiveBackendAdapter,
    command: str,
    *,
    hotkey: str | None = None,
    menu_path: Sequence[str] | None = None,
    os_name: str | None = None,
    tier_guard: PrimitiveTierGuard | None = None,
    context: Mapping[str, Any] | None = None,
) -> PrimitiveReceipt:
    """Invoke a desktop/web menu or command-palette action with OS-native chords."""
    start_ns = time.perf_counter_ns()
    os_backend = normalize_os_name(os_name)
    resolved_hotkey = (
        normalize_hotkey(hotkey, os_name=os_backend) if hotkey else None
    )
    palette_hotkey = resolve_accelerator("command_palette", os_name=os_backend)
    target_desc = " > ".join(menu_path) if menu_path else command

    allowed, pause_reason, rule_id = _check_guard(
        tier_guard,
        action="invoke_menu_command",
        target=f"{command} {target_desc}".strip(),
        context=context,
    )
    if not allowed:
        return _paused_receipt(
            primitive="invoke_menu_command",
            start_ns=start_ns,
            os_backend=os_backend,
            grounding_source="hotkey" if resolved_hotkey else "a11y",
            pause_reason=pause_reason,
            rule_id=rule_id,
            details={"command": command, "hotkey": resolved_hotkey},
        )

    before_state = _safe_capture_state(backend)
    before_frame = _safe_capture_frame(backend)
    try:
        result = backend.invoke_menu_command(
            command,
            hotkey=resolved_hotkey,
            menu_path=menu_path,
            palette_hotkey=palette_hotkey,
        )
    except Exception as exc:  # noqa: BLE001
        return PrimitiveReceipt(
            primitive="invoke_menu_command",
            ok=False,
            elapsed_ms=_elapsed_ms(start_ns),
            verified_delta=False,
            os_backend=os_backend,
            tier_b_paused=False,
            grounding_source="hotkey" if resolved_hotkey else "a11y",
            verification_status="failed",
            error=str(exc),
            details={"command": command, "hotkey": resolved_hotkey},
        )

    after_state = _safe_capture_state(backend)
    after_frame = _safe_capture_frame(backend)
    verified, delta_summary = _compute_post_delta(
        before_state, after_state, before_frame, after_frame
    )
    ok = bool(result.get("ok", True))
    grounding = str(
        result.get("grounding_source", "hotkey" if resolved_hotkey else "a11y")
    )
    return PrimitiveReceipt(
        primitive="invoke_menu_command",
        ok=ok,
        elapsed_ms=_elapsed_ms(start_ns),
        verified_delta=verified,
        os_backend=os_backend,
        tier_b_paused=False,
        grounding_source=grounding,
        verification_status="verified" if (ok and verified) else ("unverified" if ok else "failed"),
        error=result.get("error"),
        delta_summary=delta_summary,
        details={
            "command": command,
            "hotkey": resolved_hotkey,
            "palette_hotkey": palette_hotkey,
            "menu_path": list(menu_path or ()),
            **result,
        },
    )
