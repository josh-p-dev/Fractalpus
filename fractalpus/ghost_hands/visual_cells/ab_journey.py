"""Async Playwright/CDP journey and live two-tab execution helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from typing import Any

from fractalpus.ghost_hands.cdp_channel import (
    CDPChannelManager,
    OwnedBrowser,
    TargetAllowlist,
    WebSocketCDPTransport,
    find_chromium_executable,
    has_websockets,
)
from fractalpus.ghost_hands.hybrid_dispatch import get_foreground_window, get_window_pid
from fractalpus.ghost_hands.jev_vision_pyramid import compute_dhash_64, encode_png_rgb
from fractalpus.ghost_hands.visual_cells.ab_assertions import _extract_session_errors
from fractalpus.ghost_hands.visual_cells.ab_constants import (
    _DOM_STATE_JS,
    _VISIBILITY_JS,
    TabSnapshot,
)
from fractalpus.ghost_hands.visual_cells.image_decode import (
    _decode_image_rgb_from_bytes,
)


async def _run_tab_journey(
    manager: CDPChannelManager,
    session_id: str,
    url: str,
    role: str,
    journey: list[dict[str, Any]],
    *,
    timeout: float,
    browser_pid: int | None,
    initial_hwnd: int | None,
    events_by_session: dict[str, list[dict[str, Any]]] | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
    dhash_fn: Any = None,
) -> TabSnapshot:
    started = time.monotonic()
    console_errors: list[str] = []
    network_errors: list[str] = []
    step_snapshots: list[dict[str, Any]] = []
    focus_stolen = 0
    error: str | None = None
    visibility: dict[str, Any] = {}
    dom_state: dict[str, Any] = {}
    screenshot_sha256 = ""
    screenshot_bytes = 0
    screenshot_dhash = ""
    screenshot_png_bytes: bytes | None = None

    def _check_focus() -> None:
        nonlocal focus_stolen
        if browser_pid is None:
            return
        cur_hwnd = get_foreground_window()
        if cur_hwnd is None or cur_hwnd == initial_hwnd:
            return
        if get_window_pid(cur_hwnd) == browser_pid:
            focus_stolen += 1

    try:
        await manager.send_command(session_id, "Page.enable", timeout=timeout)
        await manager.send_command(session_id, "Runtime.enable", timeout=timeout)
        await manager.send_command(session_id, "Log.enable", timeout=timeout)
        await manager.send_command(session_id, "Network.enable", timeout=timeout)
        nav_resp = await manager.send_command(
            session_id, "Page.navigate", {"url": url}, timeout=timeout
        )
        nav_err = (nav_resp.get("result") or {}).get("errorText")
        if nav_err:
            raise RuntimeError(f"Page.navigate failed for {url!r}: {nav_err}")

        for step in journey:
            action = str(step.get("action", "")).strip()
            if action == "wait_ready":
                deadline = time.monotonic() + timeout
                ready_val: Any = None
                while time.monotonic() < deadline:
                    resp = await manager.send_command(
                        session_id,
                        "Runtime.evaluate",
                        {"expression": "document.readyState", "returnByValue": True},
                        timeout=timeout,
                    )
                    eval_result = resp.get("result") or {}
                    if "exceptionDetails" in eval_result:
                        raise RuntimeError(
                            f"Runtime.evaluate exception during wait_ready: {eval_result['exceptionDetails']}"
                        )
                    ready_val = (eval_result.get("result") or {}).get("value")
                    if ready_val == "complete":
                        break
                    await asyncio.sleep(0.05)
                if ready_val != "complete":
                    raise RuntimeError(
                        f"Timed out waiting for document.readyState == 'complete' (got {ready_val!r})"
                    )
            elif action == "wait":
                seconds = float(step.get("seconds", 0.1))
                await asyncio.sleep(max(0.0, seconds))
            elif action == "click":
                selector = str(step.get("selector", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    "if (!el) return false; el.click(); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey click raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "click", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey click failed: selector {selector!r} not found")
            elif action == "type":
                selector = str(step.get("selector", ""))
                text = str(step.get("text", ""))
                expr = (
                    f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
                    f"if (!el) return false; el.value = {json.dumps(text)}; "
                    "el.dispatchEvent(new Event('input', {bubbles: true})); "
                    "el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
                )
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey type raised JS exception for {selector!r}: {eval_result['exceptionDetails']}"
                    )
                ok = bool((eval_result.get("result") or {}).get("value"))
                step_snapshots.append({"action": "type", "selector": selector, "ok": ok})
                if not ok:
                    raise RuntimeError(f"Journey type failed: selector {selector!r} not found")
            elif action == "eval":
                expression = str(step.get("expression", "null"))
                resp = await manager.send_command(
                    session_id,
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True},
                    timeout=timeout,
                )
                eval_result = resp.get("result") or {}
                if "exceptionDetails" in eval_result:
                    raise RuntimeError(
                        f"Journey eval raised JS exception: {eval_result['exceptionDetails']}"
                    )
                val = (eval_result.get("result") or {}).get("value")
                step_snapshots.append({"action": "eval", "value": val})
            _check_focus()

        vis_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _VISIBILITY_JS, "returnByValue": True},
            timeout=timeout,
        )
        vis_result = vis_resp.get("result") or {}
        if "exceptionDetails" in vis_result:
            raise RuntimeError(f"Visibility probe raised JS exception: {vis_result['exceptionDetails']}")
        vis_val = (vis_result.get("result") or {}).get("value")
        if not isinstance(vis_val, dict) or not vis_val:
            raise RuntimeError(f"Visibility probe returned empty/malformed payload: {vis_val!r}")
        visibility = vis_val

        dom_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": _DOM_STATE_JS, "returnByValue": True},
            timeout=timeout,
        )
        dom_result = dom_resp.get("result") or {}
        if "exceptionDetails" in dom_result:
            raise RuntimeError(f"DOM state probe raised JS exception: {dom_result['exceptionDetails']}")
        dom_val = (dom_result.get("result") or {}).get("value")
        if not isinstance(dom_val, dict) or not dom_val:
            raise RuntimeError(f"DOM state probe returned empty/malformed payload: {dom_val!r}")
        dom_state = dict(dom_val)
        preview = str(dom_state.pop("text_preview", ""))
        dom_state["text_sha256"] = hashlib.sha256(preview.encode("utf-8")).hexdigest()
        if step_snapshots:
            dom_state["steps"] = step_snapshots

        if screenshot_format.lower() in {"jpeg", "jpg"}:
            capture_params: dict[str, Any] = {"format": "jpeg", "quality": int(jpeg_quality)}
        else:
            capture_params = {"format": "png"}
        ss_resp = await manager.send_command(
            session_id,
            "Page.captureScreenshot",
            capture_params,
            timeout=timeout,
        )
        ss_b64 = ss_resp.get("result", {}).get("data")
        if not (isinstance(ss_b64, str) and ss_b64):
            raise RuntimeError("Page.captureScreenshot returned empty payload")
        raw = base64.b64decode(ss_b64)
        screenshot_bytes = len(raw)
        screenshot_sha256 = hashlib.sha256(raw).hexdigest()
        screenshot_png_bytes = raw
        active_dhash_fn = dhash_fn or compute_dhash_64
        try:
            screenshot_dhash = active_dhash_fn(raw)
        except (ValueError, OSError):
            try:
                w, h, rgb = _decode_image_rgb_from_bytes(raw)
                screenshot_dhash = active_dhash_fn(encode_png_rgb(w, h, rgb))
            except (ValueError, OSError):
                screenshot_dhash = ""

        _check_focus()
    except Exception as exc:
        error = str(exc)

    if events_by_session is not None:
        c_errs, n_errs = _extract_session_errors(events_by_session.get(session_id, ()))
        console_errors.extend(c_errs)
        network_errors.extend(n_errs)

    return TabSnapshot(
        url=url,
        role=role,
        visibility=visibility,
        dom_state=dom_state,
        screenshot_sha256=screenshot_sha256,
        screenshot_bytes=screenshot_bytes,
        screenshot_dhash=screenshot_dhash,
        screenshot_png_bytes=screenshot_png_bytes,
        console_errors=console_errors,
        network_errors=network_errors,
        focus_stolen=focus_stolen,
        duration_s=round(time.monotonic() - started, 4),
        error=error,
    )


async def _run_live_two_tab(
    baseline_url: str,
    candidate_url: str,
    journey: list[dict[str, Any]],
    *,
    headless: bool = True,
    timeout: float = 15.0,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> tuple[TabSnapshot, TabSnapshot]:
    if not find_chromium_executable():
        raise RuntimeError("No Chromium/Chrome/Edge executable found on this host")
    if not has_websockets():
        raise RuntimeError("The 'websockets' package is required for live CDP A/B diff")

    initial_hwnd = get_foreground_window()
    with OwnedBrowser(headless=headless, startup_timeout=timeout) as browser:
        events_by_session: dict[str, list[dict[str, Any]]] = {}

        def _on_event(msg: dict[str, Any]) -> None:
            sid = msg.get("sessionId")
            if isinstance(sid, str) and sid:
                events_by_session.setdefault(sid, []).append(msg)

        async with WebSocketCDPTransport(
            browser.browser_ws_url,
            connect_timeout=timeout,
            command_timeout=timeout,
            event_handler=_on_event,
        ) as transport:
            base_ctx_id: str | None = None
            cand_ctx_id: str | None = None
            try:
                base_ctx = await transport.send(
                    {"id": 899001, "method": "Target.createBrowserContext", "params": {}}
                )
                cand_ctx = await transport.send(
                    {"id": 899002, "method": "Target.createBrowserContext", "params": {}}
                )
                base_ctx_id = str(base_ctx["result"]["browserContextId"])
                cand_ctx_id = str(cand_ctx["result"]["browserContextId"])

                base_target = await transport.send(
                    {
                        "id": 899003,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": base_ctx_id},
                    }
                )
                cand_target = await transport.send(
                    {
                        "id": 899004,
                        "method": "Target.createTarget",
                        "params": {"url": "about:blank", "browserContextId": cand_ctx_id},
                    }
                )
                base_tid = str(base_target["result"]["targetId"])
                cand_tid = str(cand_target["result"]["targetId"])

                attach_base = await transport.send(
                    {
                        "id": 900001,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": base_tid, "flatten": True},
                    }
                )
                attach_cand = await transport.send(
                    {
                        "id": 900002,
                        "method": "Target.attachToTarget",
                        "params": {"targetId": cand_tid, "flatten": True},
                    }
                )
                base_sid = str(attach_base["result"]["sessionId"])
                cand_sid = str(attach_cand["result"]["sessionId"])

                allowlist = TargetAllowlist(
                    allowed_target_ids=(base_tid, cand_tid),
                    allow_all_origins=True,
                )
                manager = CDPChannelManager(transport, allowlist)
                manager.register_tab(base_tid, base_sid, baseline_url, url=baseline_url)
                manager.register_tab(cand_tid, cand_sid, candidate_url, url=candidate_url)

                base_snap, cand_snap = await asyncio.gather(
                    _run_tab_journey(
                        manager,
                        base_sid,
                        baseline_url,
                        "baseline",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                    _run_tab_journey(
                        manager,
                        cand_sid,
                        candidate_url,
                        "candidate",
                        journey,
                        timeout=timeout,
                        browser_pid=browser.pid,
                        initial_hwnd=initial_hwnd,
                        events_by_session=events_by_session,
                        screenshot_format=screenshot_format,
                        jpeg_quality=jpeg_quality,
                    ),
                )
                return base_snap, cand_snap
            finally:
                for idx, ctx_id in enumerate((base_ctx_id, cand_ctx_id)):
                    if ctx_id:
                        try:
                            await transport.send(
                                {
                                    "id": 899900 + idx,
                                    "method": "Target.disposeBrowserContext",
                                    "params": {"browserContextId": ctx_id},
                                }
                            )
                        except Exception:
                            pass
