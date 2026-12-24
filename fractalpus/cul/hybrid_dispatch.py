"""Hybrid CUL-UIA-CDP Fusion Dispatcher (Blueprint S1).

Routes UI interactions deterministically without stealing OS focus:
  1. ``a11y_ref`` lookup (``ElementStore`` or ``a11y_ref_lookup`` callback)
  2. ``cdp_invoke`` (``CDPChannelManager`` or ``cdp_invoker`` callback)
  3. ``uia_invoke`` (``NativeBridge`` or ``uia_invoker`` callback)
  4. ``jev_dirty_tile_fallback`` (when ``force_vision``/``occluded``/``canvas``/
     ``unlabelled`` or all semantic routes miss; via ``vision_fallback``,
     ``vision_pyramid``, or ``modality_router``)

All Windows-only / ``ctypes.WINFUNCTYPE`` hooks are guarded so this module
imports cleanly on both Windows and Linux.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    TargetAllowlist,
    WebSocketCDPTransport,
    _normalize_origin,
)
from fractalpus.cul.element_store import ElementStore
from fractalpus.cul.jev_vision_pyramid import JevVisualPyramid
from fractalpus.cul.modality_router import CulModalityRouter
from fractalpus.cul.native_bridge import NativeBridge

if sys.platform == "win32":  # pragma: no cover - platform guard
    try:
        import ctypes

        _HAS_WINFUNCTYPE = hasattr(ctypes, "WINFUNCTYPE")
    except Exception:
        _HAS_WINFUNCTYPE = False
else:
    _HAS_WINFUNCTYPE = False

DEFAULT_VISION_BASELINE_TOKENS = 1200
DEFAULT_CDP_URL = "http://127.0.0.1:9222"

__all__ = [
    "DEFAULT_CDP_URL",
    "DEFAULT_VISION_BASELINE_TOKENS",
    "DispatchReceipt",
    "HybridDispatcher",
    "build_live_cdp_backend",
    "cdp_semantic_click_and_verify",
    "discover_cdp_targets",
    "get_foreground_window",
    "get_window_pid",
    "load_fixture_dispatcher",
    "parse_target",
]


def get_foreground_window() -> int | None:
    """Return the active OS foreground window handle (HWND) on Windows, else ``None``."""
    if sys.platform != "win32":
        return None
    try:
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return None


def get_window_pid(hwnd: int | None) -> int | None:
    """Return the owning process ID for *hwnd* on Windows, else ``None``."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return int(pid.value) if pid.value else None
    except Exception:
        return None


def parse_target(target: str) -> tuple[str, str]:
    """Split ``"role:name"`` on the first ``:``, else return ``("", target.strip())``."""
    raw = str(target or "").strip()
    if ":" in raw:
        role, name = raw.split(":", 1)
        return role.strip(), name.strip()
    return "", raw


def _is_route_success(res: Any) -> bool:
    """Return True only when a route result represents a successful action."""
    if res is None or res is False:
        return False
    if isinstance(res, dict) and res.get("ok") is False:
        return False
    return True


def _extract_focus_theft_events(res: Any) -> int:
    """Extract non-negative focus-theft event count from a route result."""
    if isinstance(res, dict):
        try:
            return max(0, int(res.get("focus_theft_events", 0)))
        except (TypeError, ValueError):
            return 0
    return 0


def _compute_token_reduction_pct(used: int, baseline: int) -> float:
    return round(max(0.0, (1.0 - used / max(1, baseline)) * 100.0), 2)


@dataclass(frozen=True)
class DispatchReceipt:
    """Structured receipt emitted by :meth:`HybridDispatcher.dispatch`."""

    tab: str
    target: str
    route_taken: str
    focus_theft_events: int
    latency_ms: float
    vlm_tokens_used: int
    vlm_baseline_tokens: int
    vlm_token_reduction_pct: float
    fallback_used: bool
    ok: bool
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this receipt."""
        return {
            "tab": self.tab,
            "target": self.target,
            "route_taken": self.route_taken,
            "focus_theft_events": int(self.focus_theft_events),
            "latency_ms": self.latency_ms,
            "vlm_tokens_used": self.vlm_tokens_used,
            "vlm_baseline_tokens": self.vlm_baseline_tokens,
            "vlm_token_reduction_pct": self.vlm_token_reduction_pct,
            "fallback_used": self.fallback_used,
            "ok": self.ok,
            "error": self.error,
            "details": dict(self.details),
        }


class HybridDispatcher:
    """Deterministic-first UI action dispatcher fusing A11y, CDP, UIA, and Jev vision."""

    def __init__(
        self,
        *,
        element_store: ElementStore | None = None,
        cdp_manager: CDPChannelManager | None = None,
        native_bridge: NativeBridge | None = None,
        modality_router: CulModalityRouter | None = None,
        vision_pyramid: JevVisualPyramid | None = None,
        a11y_ref_lookup: Callable[..., Any] | None = None,
        cdp_invoker: Callable[..., Any] | None = None,
        uia_invoker: Callable[..., Any] | None = None,
        vision_fallback: Callable[..., Any] | None = None,
        vision_baseline_tokens: int = DEFAULT_VISION_BASELINE_TOKENS,
    ) -> None:
        self.element_store = element_store
        self.cdp_manager = cdp_manager
        self.native_bridge = native_bridge
        self.modality_router = modality_router
        self.vision_pyramid = vision_pyramid
        self.a11y_ref_lookup = a11y_ref_lookup
        self.cdp_invoker = cdp_invoker
        self.uia_invoker = uia_invoker
        self.vision_fallback = vision_fallback
        self.vision_baseline_tokens = max(1, int(vision_baseline_tokens))

    def _make_receipt(
        self,
        *,
        tab: str,
        target: str,
        route_taken: str,
        start_ns: int,
        ok: bool,
        fallback_used: bool = False,
        vlm_tokens_used: int = 0,
        focus_theft_events: int = 0,
        error: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> DispatchReceipt:
        latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)
        tokens_used = max(0, int(vlm_tokens_used))
        reduction_pct = (
            _compute_token_reduction_pct(tokens_used, self.vision_baseline_tokens)
            if ok
            else 0.0
        )
        return DispatchReceipt(
            tab=tab,
            target=target,
            route_taken=route_taken,
            focus_theft_events=max(0, int(focus_theft_events)),
            latency_ms=latency_ms,
            vlm_tokens_used=tokens_used,
            vlm_baseline_tokens=self.vision_baseline_tokens,
            vlm_token_reduction_pct=reduction_pct,
            fallback_used=fallback_used,
            ok=ok,
            error=error,
            details=dict(details or {}),
        )

    def _try_a11y_ref(self, tab: str, target: str, role: str, name: str, origin: str) -> Any:
        if self.a11y_ref_lookup is not None:
            return self.a11y_ref_lookup(tab=tab, target=target, role=role, name=name, origin=origin)
        if self.element_store is not None and hasattr(self.element_store, "search"):
            query = name or target
            hits = self.element_store.search(query, app_origin=origin, limit=1)
            if hits:
                return {"hit": hits[0].record.element_key, "confidence": hits[0].confidence}
        return None

    def _try_cdp_invoke(
        self,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        a11y_hit: Any,
    ) -> Any:
        if self.cdp_invoker is not None:
            return self.cdp_invoker(
                tab=tab,
                target=target,
                role=role,
                name=name,
                origin=origin,
                a11y_hit=a11y_hit,
            )
        if self.cdp_manager is not None and hasattr(self.cdp_manager, "invoke"):
            return self.cdp_manager.invoke(tab, target, origin=origin)
        return None

    def _try_uia_invoke(self, tab: str, target: str, role: str, name: str, origin: str) -> Any:
        if self.uia_invoker is not None:
            return self.uia_invoker(tab=tab, target=target, role=role, name=name, origin=origin)
        if self.native_bridge is not None and hasattr(self.native_bridge, "invoke"):
            return self.native_bridge.invoke(tab=tab, target=target, origin=origin)
        return None

    def _try_vision_fallback(
        self,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        reason: str,
        *,
        image: bytes | str | Path | None = None,
    ) -> tuple[Any, int]:
        if self.vision_fallback is not None:
            result = self.vision_fallback(
                tab=tab,
                target=target,
                role=role,
                name=name,
                origin=origin,
                reason=reason,
            )
            if isinstance(result, dict):
                tokens = int(result.get("vlm_tokens_used", 0))
                return result, tokens
            return result, 0
        if self.vision_pyramid is not None and hasattr(self.vision_pyramid, "find_target"):
            if image is None:
                return {
                    "ok": False,
                    "error": "vision_pyramid requires image bytes/path for find_target",
                }, 0
            res = self.vision_pyramid.find_target(
                image,
                target,
                element_store=self.element_store,
                app_origin=origin,
            )
            requests_made = int(getattr(res, "requests_made", 0) or 0)
            raw_vlm_tokens = getattr(res, "vlm_tokens_used", None)
            if raw_vlm_tokens is not None:
                tokens_used = max(0, int(raw_vlm_tokens))
                tokens_estimated = False
            else:
                in_tok = int(getattr(res, "input_tokens", 0) or 0)
                out_tok = int(getattr(res, "output_tokens", 0) or 0)
                if in_tok + out_tok > 0:
                    tokens_used = in_tok + out_tok
                    tokens_estimated = False
                else:
                    tokens_used = max(1, requests_made) * 200
                    tokens_estimated = True
            abstained = bool(getattr(res, "abstained", False))
            matches = list(getattr(res, "matches", None) or ())
            if abstained or not matches:
                abstain_reason = getattr(res, "abstain_reason", None) or "no_matches"
                return {
                    "ok": False,
                    "error": f"vision_pyramid abstained: {abstain_reason}",
                }, tokens_used
            top = matches[0]
            bbox_px = getattr(top, "bbox_px", None)
            details: dict[str, Any] = {
                "source": "vision_pyramid",
                "reason": reason,
                "bbox_px": list(bbox_px) if isinstance(bbox_px, (tuple, list)) else bbox_px,
                "confidence": getattr(top, "confidence", None),
                "requests_made": requests_made,
                "estimated_cost_usd": getattr(res, "estimated_cost_usd", None),
                "answered_model": getattr(res, "answered_model", None),
            }
            if tokens_estimated:
                details["tokens_estimated"] = True
                details["tokens_estimate_note"] = "estimated as max(1, requests_made) * 200"
            return details, tokens_used
        if self.modality_router is not None and hasattr(self.modality_router, "route"):
            return {
                "ok": False,
                "error": "modality_router produced no executable vision route result",
            }, 0
        return None, 0

    def dispatch(
        self,
        *,
        tab: str,
        target: str,
        origin: str = "http://127.0.0.1",
        image: bytes | str | Path | None = None,
        force_vision: bool = False,
        occluded: bool = False,
        canvas: bool = False,
        unlabelled: bool = False,
    ) -> DispatchReceipt:
        """Dispatch a UI action through A11y -> CDP -> UIA -> Jev dirty-tile fallback."""
        start_ns = time.perf_counter_ns()
        role, name = parse_target(target)
        errors: list[str] = []
        focus_theft_events = 0

        bypass_reason: str | None = None
        if force_vision:
            bypass_reason = "force_vision"
        elif occluded:
            bypass_reason = "occluded"
        elif canvas:
            bypass_reason = "canvas"
        elif unlabelled:
            bypass_reason = "unlabelled"

        if bypass_reason is None:
            # 1. a11y_ref lookup
            a11y_hit: Any = None
            try:
                a11y_hit = self._try_a11y_ref(tab, target, role, name, origin)
            except Exception as exc:
                errors.append(f"a11y_ref: {exc}")

            # 2. cdp_invoke
            try:
                cdp_res = self._try_cdp_invoke(tab, target, role, name, origin, a11y_hit)
                focus_theft_events += _extract_focus_theft_events(cdp_res)
                if _is_route_success(cdp_res):
                    details: dict[str, Any] = {"role": role, "name": name, "origin": origin}
                    if a11y_hit is not None:
                        details["a11y_ref"] = a11y_hit
                    if isinstance(cdp_res, dict):
                        details.update(cdp_res)
                    return self._make_receipt(
                        tab=tab,
                        target=target,
                        route_taken="cdp_invoke",
                        start_ns=start_ns,
                        ok=True,
                        fallback_used=False,
                        vlm_tokens_used=0,
                        focus_theft_events=focus_theft_events,
                        details=details,
                    )
                if isinstance(cdp_res, dict) and cdp_res.get("ok") is False:
                    errors.append(f"cdp_invoke: {cdp_res.get('error') or 'returned ok=false'}")
            except Exception as exc:
                errors.append(f"cdp_invoke: {exc}")

            # 3. uia_invoke
            try:
                uia_res = self._try_uia_invoke(tab, target, role, name, origin)
                focus_theft_events += _extract_focus_theft_events(uia_res)
                if _is_route_success(uia_res):
                    details = {"role": role, "name": name, "origin": origin}
                    if isinstance(uia_res, dict):
                        details.update(uia_res)
                    return self._make_receipt(
                        tab=tab,
                        target=target,
                        route_taken="uia_invoke",
                        start_ns=start_ns,
                        ok=True,
                        fallback_used=False,
                        vlm_tokens_used=0,
                        focus_theft_events=focus_theft_events,
                        details=details,
                    )
                if isinstance(uia_res, dict) and uia_res.get("ok") is False:
                    errors.append(f"uia_invoke: {uia_res.get('error') or 'returned ok=false'}")
            except Exception as exc:
                errors.append(f"uia_invoke: {exc}")

            fallback_reason = "semantic_miss"
        else:
            fallback_reason = bypass_reason

        # 4. jev_dirty_tile_fallback
        vision_tokens_used = 0
        try:
            vis_res, tokens_used = self._try_vision_fallback(
                tab, target, role, name, origin, fallback_reason, image=image
            )
            vision_tokens_used = max(0, int(tokens_used))
            focus_theft_events += _extract_focus_theft_events(vis_res)
            if _is_route_success(vis_res):
                details = {
                    "role": role,
                    "name": name,
                    "origin": origin,
                    "reason": fallback_reason,
                }
                if isinstance(vis_res, dict):
                    details.update(vis_res)
                return self._make_receipt(
                    tab=tab,
                    target=target,
                    route_taken="jev_dirty_tile_fallback",
                    start_ns=start_ns,
                    ok=True,
                    fallback_used=True,
                    vlm_tokens_used=vision_tokens_used,
                    focus_theft_events=focus_theft_events,
                    details=details,
                )
            if isinstance(vis_res, dict) and vis_res.get("ok") is False:
                errors.append(
                    f"jev_dirty_tile_fallback: {vis_res.get('error') or 'returned ok=false'}"
                )
        except Exception as exc:
            errors.append(f"jev_dirty_tile_fallback: {exc}")

        fallback_configured = (
            self.vision_fallback is not None
            or (self.vision_pyramid is not None and hasattr(self.vision_pyramid, "find_target"))
            or (self.modality_router is not None and hasattr(self.modality_router, "route"))
        )
        return self._make_receipt(
            tab=tab,
            target=target,
            route_taken="jev_dirty_tile_fallback" if fallback_configured else "unavailable",
            start_ns=start_ns,
            ok=False,
            fallback_used=fallback_configured,
            vlm_tokens_used=vision_tokens_used,
            focus_theft_events=focus_theft_events,
            error="; ".join(errors) if errors else f"no route matched target {target!r} ({fallback_reason})",
            details={"role": role, "name": name, "origin": origin, "reason": fallback_reason},
        )


def discover_cdp_targets(
    cdp_url: str = DEFAULT_CDP_URL,
    *,
    timeout: float = 0.5,
) -> list[dict[str, Any]]:
    """Fetch the live Chrome/CDP debugging target list from ``/json/list``."""
    endpoint = f"{cdp_url.rstrip('/')}/json/list"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except Exception as exc:
        raise RuntimeError(f"CDP endpoint unreachable at {cdp_url}: {exc}") from exc
    try:
        data = json.loads(raw)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError("expected a JSON list of target objects")
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"CDP discovery returned invalid response from {cdp_url}: {exc}") from exc
    return data


def build_live_cdp_backend(
    cdp_url: str = DEFAULT_CDP_URL,
    *,
    origin: str = "http://127.0.0.1",
    timeout: float = 1.0,
) -> tuple[CDPChannelManager, Callable[..., Any]]:
    """Discover live CDP targets and return ``(cdp_manager, cdp_invoker)``."""
    targets = discover_cdp_targets(cdp_url, timeout=timeout)
    allowlist = TargetAllowlist(allowed_origins=[origin])
    ws_url = ""
    for entry in targets:
        candidate_ws = str(entry.get("webSocketDebuggerUrl") or "").strip()
        if candidate_ws:
            ws_url = candidate_ws
            break
    if not ws_url:
        norm_url = cdp_url.rstrip("/")
        if norm_url.startswith("https://"):
            ws_url = "wss://" + norm_url[len("https://") :]
        elif norm_url.startswith("http://"):
            ws_url = "ws://" + norm_url[len("http://") :]
        else:
            ws_url = norm_url
    cdp_manager = CDPChannelManager(
        transport=WebSocketCDPTransport(ws_url, connect_timeout=timeout),
        allowlist=allowlist,
    )
    norm_origin = _normalize_origin(origin)
    registered_pages: list[dict[str, Any]] = []

    for entry in targets:
        target_type = str(entry.get("type") or "").strip().lower()
        target_id = str(entry.get("id") or "").strip()
        target_url = str(entry.get("url") or "").strip()
        target_title = str(entry.get("title") or "")
        target_origin = _normalize_origin(target_url)
        if target_type != "page" or not target_id or not target_origin or target_origin != norm_origin:
            continue
        cdp_manager.register_tab(
            target_id=target_id,
            session_id=f"http:{target_id}",
            origin=target_origin,
            title=target_title,
            url=target_url,
        )
        registered_pages.append(entry)

    def cdp_invoker(
        *,
        tab: str,
        target: str,
        role: str,
        name: str,
        origin: str,
        a11y_hit: Any,
    ) -> dict[str, Any]:
        del role, name, origin, a11y_hit
        tab_key = str(tab or "")
        matched: dict[str, Any] | None = None
        for entry in registered_pages:
            if str(entry.get("id") or "") == tab_key:
                matched = entry
                break
        if matched is None and tab_key:
            for entry in registered_pages:
                eurl = str(entry.get("url") or "")
                etitle = str(entry.get("title") or "")
                if tab_key in eurl or tab_key in etitle:
                    matched = entry
                    break
        if matched is None:
            return {
                "ok": False,
                "error": f"no live CDP target matched tab={tab!r} at {cdp_url}",
                "focus_theft_verified": False,
            }
        target_id = str(matched.get("id") or "").strip()
        target_url = str(matched.get("url") or "").strip()
        target_title = str(matched.get("title") or "")
        ws_url = str(matched.get("webSocketDebuggerUrl") or "")
        target_origin = _normalize_origin(target_url)
        allowlist.check_target(target_id, target_origin)
        return {
            "ok": False,
            "error": "CDP discovery succeeded; action transport unavailable",
            "backend": "cdp_http_discovery",
            "cdp_url": cdp_url,
            "target_id": target_id,
            "url": target_url,
            "title": target_title,
            "webSocketDebuggerUrl": ws_url,
            "requested_target": target,
            "background": None,
            "focus_theft_verified": False,
        }

    return cdp_manager, cdp_invoker


def load_fixture_dispatcher(fixture_path: Path) -> tuple[HybridDispatcher, dict[str, Any]]:
    """Build a :class:`HybridDispatcher` backed by an offline JSON fixture."""
    data = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Fixture JSON must be an object.")

    a11y_map = data.get("a11y_refs") if isinstance(data.get("a11y_refs"), dict) else {}
    cdp_map = data.get("cdp_targets") if isinstance(data.get("cdp_targets"), dict) else {}
    uia_map = data.get("uia_targets") if isinstance(data.get("uia_targets"), dict) else {}
    vision_map = data.get("vision_targets") if isinstance(data.get("vision_targets"), dict) else {}
    baseline = int(data.get("vlm_baseline_tokens", DEFAULT_VISION_BASELINE_TOKENS))

    def _lookup_a11y(*, tab: str, target: str, **_: Any) -> Any:
        return a11y_map.get(f"{tab}:{target}") or a11y_map.get(target)

    def _invoke_cdp(*, tab: str, target: str, **_: Any) -> Any:
        return cdp_map.get(f"{tab}:{target}") or cdp_map.get(target)

    def _invoke_uia(*, tab: str, target: str, **_: Any) -> Any:
        return uia_map.get(f"{tab}:{target}") or uia_map.get(target)

    def _fallback_vision(*, tab: str, target: str, reason: str, **_: Any) -> Any:
        entry = vision_map.get(f"{tab}:{target}") or vision_map.get(target) or vision_map.get("*")
        if isinstance(entry, dict):
            return {"reason": reason, **entry}
        return entry

    dispatcher = HybridDispatcher(
        a11y_ref_lookup=_lookup_a11y,
        cdp_invoker=_invoke_cdp,
        uia_invoker=_invoke_uia,
        vision_fallback=_fallback_vision,
        vision_baseline_tokens=baseline,
    )
    return dispatcher, data


async def _cdp_semantic_click_and_verify_async(
    *,
    browser_ws_url: str,
    target_id: str,
    origin: str,
    target: str = "",
    selector: str | None = None,
    verify_selector: str | None = None,
    expect_active_class: str | None = None,
    settle_timeout: float = 3.0,
    kill_switch: Callable[[], bool] | None = None,
    allowlist: TargetAllowlist | None = None,
    connect_timeout: float = 10.0,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Attach to *target_id* over flattened CDP, click a semantic control, and verify state change."""
    role, name = parse_target(target)
    effective_allowlist = allowlist if allowlist is not None else TargetAllowlist(allowed_origins=[origin])
    transport = WebSocketCDPTransport(browser_ws_url, connect_timeout=connect_timeout)
    manager = CDPChannelManager(transport, allowlist=effective_allowlist, kill_switch=kill_switch)

    before_hwnd: int | None = None
    after_hwnd: int | None = None
    result: dict[str, Any] = {
        "ok": False,
        "focus_theft_events": 0,
        "external_focus_change_events": 0,
        "focus_theft_verified": False,
        "state_changed": False,
        "before_hwnd": None,
        "after_hwnd": None,
        "after_hwnd_pid": None,
        "matched_count": 0,
        "target": target or (selector or ""),
        "details": {},
        "error": None,
    }

    try:
        # Enforce allowlist + kill switch before connecting/attaching.
        manager._assert_not_killed()
        effective_allowlist.check_target(target_id, origin)

        await transport.connect()
        attach_resp = await transport.send(
            {
                "id": 900001,
                "method": "Target.attachToTarget",
                "params": {"targetId": target_id, "flatten": True},
            }
        )
        if "error" in attach_resp:
            result["error"] = f"Target.attachToTarget failed: {attach_resp['error']}"
            return result
        session_id = str((attach_resp.get("result") or {}).get("sessionId") or "").strip()
        if not session_id:
            result["error"] = "Target.attachToTarget returned empty sessionId"
            return result

        manager.register_tab(target_id=target_id, session_id=session_id, origin=origin)

        # Resolve semantic target in DOM and fail closed on any ambiguity/hidden/disabled/zero-rect.
        resolve_js = f"""
(() => {{
  const sel = {json.dumps(selector)};
  const role = {json.dumps(role.lower())};
  const name = {json.dumps(name)};

  let matches = [];
  if (sel) {{
    matches = Array.from(document.querySelectorAll(sel));
  }} else {{
    const candidates = role === "button"
      ? Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"]'))
      : role
        ? Array.from(document.querySelectorAll(`[role="${{role}}"], ${{role}}`))
        : Array.from(document.querySelectorAll('button, a, [role="button"], [role="tab"], input, select'));
    const normName = (name || "").trim().toLowerCase();
    matches = candidates.filter((el) => {{
      const aria = (el.getAttribute("aria-label") || "").trim().toLowerCase();
      const txt = (el.textContent || el.innerText || el.value || "").replace(/\\s+/g, " ").trim().toLowerCase();
      return !normName || aria === normName || txt === normName;
    }});
  }}

  if (matches.length === 0) {{
    return {{ ok: false, matched_count: 0, error: "control not found" }};
  }}
  if (matches.length > 1) {{
    return {{ ok: false, matched_count: matches.length, error: "ambiguous duplicate controls" }};
  }}

  const el = matches[0];
  if (el.disabled || el.getAttribute("aria-disabled") === "true") {{
    return {{ ok: false, matched_count: 1, error: "control is disabled" }};
  }}

  let node = el;
  while (node && node.nodeType === 1) {{
    const st = window.getComputedStyle(node);
    if (st.display === "none" || st.visibility === "hidden" || st.visibility === "collapse" || parseFloat(st.opacity) === 0) {{
      return {{ ok: false, matched_count: 1, error: "control or ancestor is hidden" }};
    }}
    node = node.parentElement;
  }}

  if (typeof el.scrollIntoView === "function") {{
    el.scrollIntoView({{ block: "center", inline: "center" }});
  }}
  const rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) {{
    return {{ ok: false, matched_count: 1, error: "control has zero rect" }};
  }}

  return {{
    ok: true,
    matched_count: 1,
    x: rect.left + rect.width / 2,
    y: rect.top + rect.height / 2,
    tag: el.tagName,
    text: (el.innerText || el.textContent || "").trim().slice(0, 120),
    class_name: String(el.className || ""),
  }};
}})()
"""
        eval_resp = await manager.send_command(
            session_id,
            "Runtime.evaluate",
            {"expression": resolve_js, "returnByValue": True},
        )
        resolve_val = ((eval_resp.get("result") or {}).get("result") or {}).get("value")
        if not isinstance(resolve_val, dict):
            result["error"] = f"unexpected resolve result: {resolve_val!r}"
            return result
        result["matched_count"] = int(resolve_val.get("matched_count", 0))
        if not resolve_val.get("ok"):
            result["error"] = str(resolve_val.get("error") or "control resolution failed")
            return result

        snap_js = f"""
(() => {{
  const vsel = {json.dumps(verify_selector)};
  const expectClass = {json.dumps(expect_active_class)};
  const activePanes = Array.from(document.querySelectorAll('.tab-pane.active')).map((n) => n.id || n.className);
  const bodyText = (document.body ? (document.body.innerText || document.body.textContent || "") : "");
  let verifyEl = null;
  let verifyClass = "";
  let verifyText = "";
  let verifyRowCount = 0;
  let hasExpectClass = false;
  if (vsel) {{
    verifyEl = document.querySelector(vsel);
    if (verifyEl) {{
      verifyClass = String(verifyEl.className || "");
      verifyText = (verifyEl.innerText || verifyEl.textContent || "").trim().slice(0, 400);
      verifyRowCount = verifyEl.querySelectorAll("tr").length;
      if (expectClass) {{
        hasExpectClass = verifyEl.classList ? verifyEl.classList.contains(expectClass) : verifyClass.split(/\\s+/).includes(expectClass);
      }}
    }}
  }}
  return {{
    active_panes: activePanes,
    body_len: bodyText.length,
    body_sig: bodyText.slice(0, 200) + ":" + bodyText.slice(-200),
    verify_exists: Boolean(verifyEl),
    verify_class: verifyClass,
    verify_text: verifyText,
    verify_row_count: verifyRowCount,
    has_expect_class: hasExpectClass,
  }};
}})()
"""

        async def _take_snapshot() -> dict[str, Any]:
            r = await manager.send_command(
                session_id,
                "Runtime.evaluate",
                {"expression": snap_js, "returnByValue": True},
            )
            val = ((r.get("result") or {}).get("result") or {}).get("value")
            return dict(val) if isinstance(val, dict) else {}

        before_hwnd = get_foreground_window()
        result["before_hwnd"] = before_hwnd
        before_snapshot = await _take_snapshot()

        x = float(resolve_val["x"])
        y = float(resolve_val["y"])
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        await manager.send_command(
            session_id,
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )

        deadline = time.monotonic() + max(0.1, float(settle_timeout))
        after_snapshot = before_snapshot
        state_changed = False
        while True:
            await asyncio.sleep(0.1)
            after_snapshot = await _take_snapshot()
            state_changed = after_snapshot != before_snapshot
            expect_ok = (not expect_active_class) or bool(after_snapshot.get("has_expect_class"))
            if state_changed and expect_ok:
                break
            if time.monotonic() >= deadline:
                break

        after_hwnd = get_foreground_window()
        result["after_hwnd"] = after_hwnd
        valid_hwnds = (
            before_hwnd is not None
            and after_hwnd is not None
            and before_hwnd != 0
            and after_hwnd != 0
        )
        focus_theft_verified = False
        focus_theft_events = 0
        external_focus_change_events = 0
        after_hwnd_pid: int | None = None
        if valid_hwnds:
            if before_hwnd == after_hwnd:
                focus_theft_verified = True
            else:
                after_hwnd_pid = get_window_pid(after_hwnd)
                if after_hwnd_pid is None:
                    # Unresolved ownership cannot exonerate the browser.
                    focus_theft_verified = False
                elif owned_pids is not None:
                    focus_theft_verified = True
                    owned_set = {int(p) for p in owned_pids}
                    if after_hwnd_pid in owned_set:
                        focus_theft_events = 1
                    else:
                        external_focus_change_events = 1
                else:
                    focus_theft_verified = True
                    focus_theft_events = 1
        result["after_hwnd_pid"] = after_hwnd_pid
        result["focus_theft_verified"] = focus_theft_verified
        result["focus_theft_events"] = focus_theft_events
        result["external_focus_change_events"] = external_focus_change_events
        result["state_changed"] = state_changed
        result["details"] = {
            "resolve": resolve_val,
            "before_snapshot": before_snapshot,
            "after_snapshot": after_snapshot,
            "target_id": target_id,
            "session_id": session_id,
        }

        if not state_changed:
            result["ok"] = False
            result["error"] = "no state change detected after CDP click"
            return result
        if expect_active_class and not after_snapshot.get("has_expect_class"):
            result["ok"] = False
            result["error"] = f"expected class {expect_active_class!r} not active on {verify_selector!r}"
            return result

        result["ok"] = True
        return result
    except Exception as exc:
        result["ok"] = False
        result["error"] = str(exc)
        return result
    finally:
        await transport.close()


def cdp_semantic_click_and_verify(
    *,
    browser_ws_url: str,
    target_id: str,
    origin: str,
    target: str = "",
    selector: str | None = None,
    verify_selector: str | None = None,
    expect_active_class: str | None = None,
    settle_timeout: float = 3.0,
    kill_switch: Callable[[], bool] | None = None,
    allowlist: TargetAllowlist | None = None,
    connect_timeout: float = 10.0,
    owned_pids: set[int] | list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Synchronous wrapper for :func:`_cdp_semantic_click_and_verify_async`."""
    return asyncio.run(
        _cdp_semantic_click_and_verify_async(
            browser_ws_url=browser_ws_url,
            target_id=target_id,
            origin=origin,
            target=target,
            selector=selector,
            verify_selector=verify_selector,
            expect_active_class=expect_active_class,
            settle_timeout=settle_timeout,
            kill_switch=kill_switch,
            allowlist=allowlist,
            connect_timeout=connect_timeout,
            owned_pids=owned_pids,
        )
    )
