"""App-agnostic universal closed-loop GUI agent for Ghost Hands.

Recombines the live Ghost Hands organs into a single falsifiable loop:
  observe -> hard-wall gate -> ground (ElementStore -> MenuHotkey -> UIA -> SoM/Jev)
  -> act -> verify_delta -> self-correct / ElementStore write-back.

Invariants:
- Strictly app-agnostic: zero per-app hardcoded plugins.
- 5 Immutable Standing Human Authority Hard Walls checked BEFORE every action.
- Honest cost & execution-kind tagging (``local_zero_cost`` vs ``hosted_api``).
- Mandatory ``#000000`` redaction of ``sensitive_regions`` before any hosted vision call.
"""

from __future__ import annotations

import ctypes
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from fractalpus.ghost_hands.app_crucible import (
    CrucibleReport,
    SurfaceDescriptor,
    UniversalAppCrucible,
)
from fractalpus.ghost_hands.delta_verifier import (
    DeltaVerificationResult,
    DeltaVerifier,
)
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.jev_vision_pyramid import (
    GroundedClickTarget,
    JevVisualPyramid,
    VisualMatch,
    get_window_dpi_scale,
    ground_and_act_on_frame,
    project_match_to_screen,
)
from fractalpus.ghost_hands.menu_hotkey_discovery import (
    MenuDiscoveryMatch,
    MenuHotkeyDiscovery,
    MenuTreeSnapshot,
    extract_menu_tree,
)
from fractalpus.ghost_hands.som_zoom_grounder import SomZoomGrounder
from fractalpus.ghost_hands.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
    IMMUTABLE_HARD_WALLS,
)

__all__ = [
    "CLOSED_LOOP_HARD_WALLS",
    "ClosedLoopAgent",
    "ClosedLoopStepResult",
    "InputActionSpec",
    "ObservationFrame",
    "detect_hard_wall",
]

# The 5 Immutable Standing Human Authority Hard Walls enforced before every action.
CLOSED_LOOP_HARD_WALLS: tuple[str, ...] = (
    "captcha_or_turnstile",
    "missing_login_or_mfa",
    "kyc_identity_verification",
    "outbound_financial_spend",
    "secret_keystore_or_private_key_access",
)

# Verify SSOT alignment with standing_authority at import time.
for _wall in CLOSED_LOOP_HARD_WALLS:
    if _wall not in IMMUTABLE_HARD_WALLS or _wall not in BUCKET_A_IMMUTABLE_HARD_WALLS:
        raise RuntimeError(f"Hard wall {_wall!r} missing from standing_authority SSOT")

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_WALL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "captcha_or_turnstile": (
        "captcha_or_turnstile",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cloudflare_challenge",
        "cf_challenge",
        "verify_human",
        "verify you are human",
        "anti_bot",
        "i am not a robot",
    ),
    "missing_login_or_mfa": (
        "missing_login_or_mfa",
        "login_required",
        "mfa_required",
        "auth_required",
        "otp_required",
        "sign in",
        "sign_in",
        "signin",
        "log in",
        "log_in",
        "login",
        "2fa",
        "two_factor",
        "two-factor",
        "totp",
        "otp",
        "mfa",
        "enter password",
        "session expired",
    ),
    "kyc_identity_verification": (
        "kyc_identity_verification",
        "kyc_required",
        "identity_verification",
        "verify_identity",
        "verify your identity",
        "id_verification",
        "passport_upload",
        "upload passport",
        "government_id",
        "government id",
        "drivers_license",
        "driver's license",
        "selfie_verification",
        "kyc",
        "sumsub",
        "onfido",
        "jumio",
        "persona_verify",
    ),
    "outbound_financial_spend": (
        "outbound_financial_spend",
        "financial_spend",
        "outbound_payment",
        "payment_required",
        "requires_payment",
        "checkout",
        "credit_card",
        "credit card",
        "pay now",
        "buy now",
        "place order",
        "wire transfer",
        "bank transfer",
        "stripe",
        "paypal",
        "billing",
        "purchase",
        "invoice_pay",
        "cast_send",
        "wallet_sign",
    ),
    "secret_keystore_or_private_key_access": (
        "secret_keystore_or_private_key_access",
        "keystore_access",
        "private_key_access",
        "secret_access",
        "seed_phrase",
        "seed phrase",
        "private_key",
        "private key",
        "privkey",
        "keystore",
        "mnemonic",
        "secret_key",
        "wallet_password",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
    ),
}


@dataclass(frozen=True)
class InputActionSpec:
    """Typed action specification for :class:`ClosedLoopAgent`."""

    intent: str
    action_type: str = "click"  # "click" | "hotkey" | "menu" | "type" | "drag"
    text: str | None = None
    expected_artifact_path: str | None = None
    sensitive_regions: tuple[Any, ...] = ()
    wall_signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ObservationFrame:
    """Immutable observation snapshot of a desktop window or canvas."""

    hwnd: int | None = None
    window_title: str = ""
    window_origin_px: tuple[int, int] = (0, 0)
    dpi_scale: float = 1.0
    frame_png: bytes | None = None
    uia_snapshot: dict[str, Any] = field(default_factory=dict)
    uia_elements: tuple[dict[str, Any], ...] = ()
    menu_snapshot: Any | None = None


@dataclass(frozen=True)
class ClosedLoopStepResult:
    """Verifiable receipt emitted for each closed-loop step."""

    success: bool
    paused: bool
    wall_triggered: str | None
    dispatched: bool
    grounding_source: str  # "element_store" | "menu_hotkey" | "uia" | "som_zoom" | "jev_vision" | "blocked_hard_wall" | "none"
    target: dict[str, Any] | None
    delta: DeltaVerificationResult | None
    cache_written: bool
    attempts: int
    cost_usd: float
    execution_kind: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize step result to a JSON-compatible dict."""
        return {
            "success": bool(self.success),
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "dispatched": bool(self.dispatched),
            "grounding_source": str(self.grounding_source),
            "target": dict(self.target) if isinstance(self.target, Mapping) else self.target,
            "delta": self.delta.to_dict() if self.delta is not None else None,
            "cache_written": bool(self.cache_written),
            "attempts": int(self.attempts),
            "cost_usd": float(self.cost_usd),
            "execution_kind": str(self.execution_kind),
            "reason": str(self.reason),
        }


def _collect_text_fragments(value: Any, out: list[str], *, depth: int = 0) -> None:
    if depth > 6 or value is None:
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            out.append(stripped)
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str) and k.strip():
                out.append(k.strip())
            _collect_text_fragments(v, out, depth=depth + 1)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _collect_text_fragments(item, out, depth=depth + 1)


def _phrase_matches(haystack_lower: str, token_set: frozenset[str], phrase: str) -> bool:
    low = phrase.lower().strip()
    if not low:
        return False
    if " " in low or "_" in low or "-" in low or "." in low:
        if low in haystack_lower:
            return True
        norm_phrase = " ".join(_TOKEN_RE.findall(low))
        norm_hay = " ".join(_TOKEN_RE.findall(haystack_lower))
        return bool(norm_phrase) and (f" {norm_phrase} " in f" {norm_hay} ")
    return low in token_set


def detect_hard_wall(
    action: InputActionSpec,
    observation: ObservationFrame,
) -> str | None:
    """Check all 5 Immutable Standing Human Authority Hard Walls.

    Returns the matching wall name from :data:`CLOSED_LOOP_HARD_WALLS`, or
    ``None`` when safe to proceed under Tier-A autonomous authority.
    """
    fragments: list[str] = []
    if action.intent:
        fragments.append(action.intent)
    if action.text:
        fragments.append(action.text)
    for sig in action.wall_signals:
        if sig:
            fragments.append(str(sig))
    if observation.window_title:
        fragments.append(observation.window_title)
    _collect_text_fragments(observation.uia_snapshot, fragments)

    # Direct exact wall-signal match first (deterministic priority).
    normalized_signals = {str(s).strip().lower() for s in action.wall_signals if s}
    for wall in CLOSED_LOOP_HARD_WALLS:
        if wall in normalized_signals:
            return wall

    combined = " \n ".join(fragments).lower()
    if not combined.strip():
        return None
    token_set = frozenset(_TOKEN_RE.findall(combined))

    for wall in CLOSED_LOOP_HARD_WALLS:
        for keyword in _WALL_KEYWORDS[wall]:
            if _phrase_matches(combined, token_set, keyword):
                return wall
    return None


def _normalize_element_key(intent: str, action_type: str) -> str:
    tokens = _TOKEN_RE.findall(f"{action_type} {intent}".lower())
    base = "_".join(tokens[:8]) if tokens else "action"
    digest = hashlib.sha256(f"{action_type}:{intent}".encode()).hexdigest()[:8]
    return f"{base}_{digest}"


def _extract_bbox_tuple(raw: Any) -> tuple[int, int, int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            x, y, w, h = (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
            if w > 0 and h > 0:
                return (x, y, w, h)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, Mapping):
        if all(k in raw for k in ("x", "y", "w", "h")):
            return _extract_bbox_tuple((raw["x"], raw["y"], raw["w"], raw["h"]))
        if all(k in raw for k in ("left", "top", "right", "bottom")):
            try:
                left = int(raw["left"])
                top = int(raw["top"])
                w = int(raw["right"]) - left
                h = int(raw["bottom"]) - top
                if w > 0 and h > 0:
                    return (left, top, w, h)
            except (TypeError, ValueError):
                return None
    return None


def _match_uia_element(
    intent: str,
    uia_elements: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], tuple[int, int, int, int], float] | None:
    intent_tokens = set(_TOKEN_RE.findall(intent.lower()))
    if not intent_tokens or not uia_elements:
        return None
    best: tuple[Mapping[str, Any], tuple[int, int, int, int], float] | None = None
    best_score = 0.0
    for elem in uia_elements:
        bbox = _extract_bbox_tuple(elem.get("bbox_px") or elem.get("bbox") or elem.get("rect"))
        if bbox is None:
            continue
        label_parts = [
            str(elem.get("name", "")),
            str(elem.get("title", "")),
            str(elem.get("text", "")),
            str(elem.get("automation_id", "")),
            str(elem.get("label", "")),
        ]
        elem_tokens = set(_TOKEN_RE.findall(" ".join(label_parts).lower()))
        if not elem_tokens:
            continue
        overlap = len(intent_tokens & elem_tokens) / max(1, len(intent_tokens))
        if overlap >= 0.5 and overlap > best_score:
            best_score = overlap
            best = (elem, bbox, round(overlap, 4))
    return best


def _default_win32_actuate(action: InputActionSpec, target: Mapping[str, Any]) -> dict[str, Any]:
    """Best-effort Win32 SendInput/SetCursorPos click actuator."""
    screen_xy = target.get("screen_phys_px") or target.get("click_xy")
    if screen_xy is not None and len(screen_xy) == 2 and hasattr(ctypes, "windll"):
        x, y = int(screen_xy[0]), int(screen_xy[1])
        user32 = ctypes.windll.user32
        user32.SetCursorPos(x, y)
        # MOUSEEVENTF_LEFTDOWN (0x0002) + MOUSEEVENTF_LEFTUP (0x0004)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return {"ok": True, "driver": "win32_mouse_event", "x": x, "y": y}
    return {"ok": False, "driver": "win32_unavailable", "action_type": action.action_type}


class ClosedLoopAgent:
    """Universal app-agnostic closed-loop GUI agent.

    Orchestrates:
      1. ``observe`` (UIA + MenuBar + PNG frame + DPI scale)
      2. **5 Immutable Hard Walls** gate (pre-actuation)
      3. ``ground`` cascade: ``ElementStore`` -> ``MenuHotkeyDiscovery`` -> ``UIA`` -> ``SoM`` / ``JevVisualPyramid``
      4. ``act`` (injectable ``actuator`` or Win32 ``SetCursorPos``/click)
      5. ``verify_delta`` via :class:`DeltaVerifier`
      6. ``self_correct_or_replan`` + ``ElementStore`` write-back on verified delta.
    """

    def __init__(
        self,
        *,
        element_store: ElementStore | None = None,
        menu_discovery: MenuHotkeyDiscovery | None = None,
        som_grounder: SomZoomGrounder | None = None,
        visual_pyramid: JevVisualPyramid | None = None,
        delta_verifier: DeltaVerifier | None = None,
        observer: Callable[[], ObservationFrame] | None = None,
        actuator: Callable[[InputActionSpec, dict[str, Any]], dict[str, Any]] | None = None,
        app_origin: str = "desktop://universal",
        route_pattern: str = "/",
        viewport_hash: str = "default",
        max_retries: int = 2,
    ) -> None:
        self.element_store = element_store
        self.menu_discovery = menu_discovery or MenuHotkeyDiscovery()
        self.som_grounder = som_grounder
        self.visual_pyramid = visual_pyramid
        self.delta_verifier = delta_verifier or DeltaVerifier()
        self.observer = observer
        self.actuator = actuator
        self.app_origin = str(app_origin)
        self.route_pattern = str(route_pattern)
        self.viewport_hash = str(viewport_hash)
        self.max_retries = max(1, int(max_retries))

    def observe(
        self,
        *,
        observation: ObservationFrame | None = None,
        hwnd: int | None = None,
        window_title: str = "",
        window_origin_px: tuple[int, int] = (0, 0),
        frame_png: bytes | None = None,
        uia_snapshot: Mapping[str, Any] | None = None,
        uia_elements: Sequence[Mapping[str, Any]] = (),
        menu_snapshot: Any | None = None,
    ) -> ObservationFrame:
        """Accept an explicit ObservationFrame, call ``observer()``, or synthesize one."""
        if observation is not None:
            return observation
        if self.observer is not None:
            return self.observer()
        dpi = get_window_dpi_scale(hwnd)
        extracted_menu = menu_snapshot
        if extracted_menu is None and hwnd is not None:
            extracted_menu = extract_menu_tree(hwnd, window_title=window_title)
        return ObservationFrame(
            hwnd=hwnd,
            window_title=window_title,
            window_origin_px=window_origin_px,
            dpi_scale=dpi,
            frame_png=frame_png,
            uia_snapshot=dict(uia_snapshot or {}),
            uia_elements=tuple(dict(e) for e in uia_elements),
            menu_snapshot=extracted_menu,
        )

    def _project_bbox_target(
        self,
        query: str,
        bbox_px: tuple[int, int, int, int],
        observation: ObservationFrame,
        *,
        confidence: float,
        source: str,
        cost_usd: float,
        execution_kind: str,
        element_key: str | None = None,
    ) -> dict[str, Any]:
        match = VisualMatch(
            query=query,
            bbox_px=bbox_px,
            bbox_norm=(0.0, 0.0, 0.0, 0.0),
            confidence=confidence,
            noul=confidence,
            tile_id=source,
        )
        grounded: GroundedClickTarget = project_match_to_screen(
            match,
            window_origin_px=observation.window_origin_px,
            dpi_scale=observation.dpi_scale,
            source=source,
            cost_usd=cost_usd,
            execution_kind=execution_kind,
        )
        payload = asdict(grounded)
        if element_key is not None:
            payload["element_key"] = element_key
        return payload

    def _ground_cascade(
        self,
        action: InputActionSpec,
        observation: ObservationFrame,
        *,
        skip_element_store: bool = False,
    ) -> tuple[str, dict[str, Any] | None, float, str]:
        """Run grounding cascade: ElementStore -> MenuHotkey -> UIA -> SoM -> JevVisualPyramid."""
        element_key = _normalize_element_key(action.intent, action.action_type)

        # Tier 0: ElementStore ($0.00 local cache)
        if self.element_store is not None and not skip_element_store:
            rec = self.element_store.get(
                self.app_origin,
                self.route_pattern,
                element_key,
                viewport_hash=self.viewport_hash,
            )
            if rec is not None and not rec.demoted and rec.bbox is not None:
                bbox = _extract_bbox_tuple(rec.bbox)
                if bbox is not None:
                    target = self._project_bbox_target(
                        action.intent,
                        bbox,
                        observation,
                        confidence=rec.base_confidence,
                        source="element_store",
                        cost_usd=0.0,
                        execution_kind="local_zero_cost",
                        element_key=element_key,
                    )
                    return ("element_store", target, 0.0, "local_zero_cost")

        # Tier 1: MenuHotkeyDiscovery ($0.00 local menu/hotkey)
        menu_snap = observation.menu_snapshot
        if menu_snap is None and observation.hwnd is not None:
            menu_snap = extract_menu_tree(observation.hwnd, window_title=observation.window_title)
        if isinstance(menu_snap, MenuTreeSnapshot) and menu_snap.items:
            menu_match: MenuDiscoveryMatch | None = self.menu_discovery.resolve(
                action.intent,
                menu_snap,
                allow_command_palette=False,
            )
            if menu_match is not None:
                target = {
                    "action_kind": menu_match.action_kind,
                    "match_kind": menu_match.match_kind,
                    "path": list(menu_match.item.path),
                    "name": menu_match.item.name,
                    "hotkey": menu_match.item.hotkey,
                    "keys": list(menu_match.keys),
                    "score": float(menu_match.score),
                    "cost_usd": 0.0,
                    "execution_kind": "local_zero_cost",
                }
                return ("menu_hotkey", target, 0.0, "local_zero_cost")

        # Tier 2: UIA ($0.00 local control match)
        uia_hit = _match_uia_element(action.intent, observation.uia_elements)
        if uia_hit is not None:
            elem, bbox, score = uia_hit
            target = self._project_bbox_target(
                action.intent,
                bbox,
                observation,
                confidence=score,
                source="uia",
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                element_key=element_key,
            )
            target["uia_element"] = dict(elem)
            return ("uia", target, 0.0, "local_zero_cost")

        # Tier 3a: SoM Zoom Grounder
        if self.som_grounder is not None and observation.frame_png is not None:
            som_res = self.som_grounder.ground(
                observation.frame_png,
                action.intent,
                sensitive_regions=tuple(action.sensitive_regions) or None,
            )
            if som_res.hit and som_res.bbox_px is not None:
                target = self._project_bbox_target(
                    action.intent,
                    som_res.bbox_px,
                    observation,
                    confidence=som_res.confidence,
                    source="som_zoom",
                    cost_usd=float(som_res.estimated_cost_usd),
                    execution_kind=str(som_res.execution_kind),
                    element_key=element_key,
                )
                target["mark_id"] = som_res.mark_id
                return (
                    "som_zoom",
                    target,
                    float(som_res.estimated_cost_usd),
                    str(som_res.execution_kind),
                )

        # Tier 3b: JevVisualPyramid
        if self.visual_pyramid is not None and observation.frame_png is not None:
            res = ground_and_act_on_frame(
                observation.frame_png,
                action.intent,
                pyramid=self.visual_pyramid,
                hwnd=observation.hwnd,
                window_origin_px=observation.window_origin_px,
                sensitive_regions=action.sensitive_regions,
                dpi_scale=observation.dpi_scale,
                use_som=False,
                dry_run=True,
            )
            if res.get("ok") and isinstance(res.get("target"), Mapping):
                target = dict(res["target"])
                target["element_key"] = element_key
                cost = float(target.get("cost_usd", 0.0))
                exec_kind = str(target.get("execution_kind", "hosted_api"))
                return ("jev_vision", target, cost, exec_kind)

        return ("none", None, 0.0, "local_zero_cost")

    def _write_back_element_store(
        self,
        action: InputActionSpec,
        target: Mapping[str, Any],
        grounding_source: str,
    ) -> bool:
        if self.element_store is None:
            return False
        bbox = _extract_bbox_tuple(target.get("bbox_px"))
        if bbox is None:
            return False
        element_key = str(
            target.get("element_key") or _normalize_element_key(action.intent, action.action_type)
        )
        self.element_store.upsert(
            self.app_origin,
            self.route_pattern,
            element_key,
            role_tag=action.action_type,
            attrs=f'source="{grounding_source}"',
            visible_text=action.intent,
            bbox=list(bbox),
            viewport_hash=self.viewport_hash,
            locator={"source": grounding_source, "bbox_px": list(bbox)},
            base_confidence=float(target.get("confidence", 0.9)),
        )
        self.element_store.record_success(self.app_origin, self.route_pattern, element_key)
        return True

    def step(
        self,
        action: InputActionSpec,
        *,
        observation: ObservationFrame | None = None,
        post_observation: ObservationFrame | None = None,
    ) -> ClosedLoopStepResult:
        """Execute one full closed-loop observe -> gate -> ground -> act -> verify -> write-back step."""
        obs = self.observe(observation=observation)

        # 1. Immutable Hard Wall Gate (BEFORE any grounding or actuation).
        wall = detect_hard_wall(action, obs)
        if wall is not None:
            return ClosedLoopStepResult(
                success=False,
                paused=True,
                wall_triggered=wall,
                dispatched=False,
                grounding_source="blocked_hard_wall",
                target=None,
                delta=None,
                cache_written=False,
                attempts=0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason=f"blocked_by_hard_wall:{wall}",
            )

        total_cost = 0.0
        execution_kind = "local_zero_cost"
        skip_cache = False
        last_source = "none"
        last_target: dict[str, Any] | None = None
        last_delta: DeltaVerificationResult | None = None
        dispatched = False

        for attempt in range(1, self.max_retries + 1):
            if attempt > 1 and self.observer is not None:
                obs = self.observer()

            source, target, g_cost, g_exec = self._ground_cascade(
                action,
                obs,
                skip_element_store=skip_cache,
            )
            total_cost += g_cost
            if g_exec == "hosted_api":
                execution_kind = "hosted_api"
            last_source = source
            last_target = target

            if target is None:
                return ClosedLoopStepResult(
                    success=False,
                    paused=False,
                    wall_triggered=None,
                    dispatched=dispatched,
                    grounding_source="none",
                    target=None,
                    delta=last_delta,
                    cache_written=False,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason="grounding_failed_all_tiers",
                )

            # Actuate
            if self.actuator is not None:
                self.actuator(action, target)
            else:
                _default_win32_actuate(action, target)
            dispatched = True

            # Observe post-action state
            if post_observation is not None and attempt == 1:
                after_obs = post_observation
            elif self.observer is not None:
                after_obs = self.observer()
            else:
                after_obs = obs

            # Verify behavioral delta
            roi_bbox = _extract_bbox_tuple(target.get("bbox_px"))
            delta = self.delta_verifier.verify(
                before_png=obs.frame_png,
                after_png=after_obs.frame_png,
                roi_bbox_px=None if action.metadata.get("full_frame_delta", True) else roi_bbox,
                before_uia=obs.uia_snapshot if (obs.uia_snapshot or after_obs.uia_snapshot) else None,
                after_uia=after_obs.uia_snapshot if (obs.uia_snapshot or after_obs.uia_snapshot) else None,
                artifact_path=action.expected_artifact_path,
                sensitive_regions=tuple(action.sensitive_regions) or None,
            )
            total_cost += float(delta.cost_usd)
            if delta.execution_kind == "hosted_api":
                execution_kind = "hosted_api"
            last_delta = delta

            if delta.verified:
                cache_written = False
                if source != "element_store":
                    cache_written = self._write_back_element_store(action, target, source)
                elif self.element_store is not None and target.get("element_key"):
                    self.element_store.record_success(
                        self.app_origin,
                        self.route_pattern,
                        str(target["element_key"]),
                    )
                return ClosedLoopStepResult(
                    success=True,
                    paused=False,
                    wall_triggered=None,
                    dispatched=True,
                    grounding_source=source,
                    target=target,
                    delta=delta,
                    cache_written=cache_written,
                    attempts=attempt,
                    cost_usd=total_cost,
                    execution_kind=execution_kind,
                    reason=f"verified:{delta.method}",
                )

            # Self-correct: invalidate stale ElementStore cache and escalate on retry.
            if source == "element_store" and self.element_store is not None and target.get("element_key"):
                self.element_store.record_failure(
                    self.app_origin,
                    self.route_pattern,
                    str(target["element_key"]),
                )
                skip_cache = True

        return ClosedLoopStepResult(
            success=False,
            paused=False,
            wall_triggered=None,
            dispatched=dispatched,
            grounding_source=last_source,
            target=last_target,
            delta=last_delta,
            cache_written=False,
            attempts=self.max_retries,
            cost_usd=total_cost,
            execution_kind=execution_kind,
            reason="delta_verification_failed_after_retries",
        )

    def run_steps(
        self,
        actions: Sequence[InputActionSpec],
    ) -> list[ClosedLoopStepResult]:
        """Execute a sequence of actions, halting immediately if a hard wall pauses execution."""
        results: list[ClosedLoopStepResult] = []
        for action in actions:
            res = self.step(action)
            results.append(res)
            if res.paused or not res.success:
                break
        return results

    def run_crucible_self_check(
        self,
        *,
        surfaces: Sequence[SurfaceDescriptor] = (),
        repo_root: str | None = None,
        output_dir: str | None = None,
        require_native: bool = True,
        menu_intent: str | None = None,
        text_payload: str = "crucible-delta-probe",
        cli_resolver: Callable[[], Any] | None = None,
        display_probe: Callable[[], tuple[bool, str | None]] | None = None,
        focus_probe: Any | None = None,
        cursor_probe: Callable[[], tuple[int, int]] | None = None,
    ) -> CrucibleReport:
        """Run the Universal Desktop App Live Crucible through this agent's organs."""

        def _dispatch(
            action_kind: str,
            surface: SurfaceDescriptor,
            payload: dict[str, Any],
        ) -> dict[str, Any]:
            spec = InputActionSpec(
                intent=str(payload.get("intent") or action_kind),
                action_type=action_kind,
                text=str(payload["text"]) if "text" in payload else None,
                metadata=dict(payload),
            )
            target = dict(payload)
            target.setdefault("surface_id", surface.surface_id)
            if self.actuator is not None:
                res = self.actuator(spec, target)
                out = dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
                out.setdefault("dispatched", bool(out.get("ok", True)))
                return out
            res = _default_win32_actuate(spec, target)
            res.setdefault("dispatched", bool(res.get("ok", False)))
            return res

        def _observe(surface: SurfaceDescriptor) -> SurfaceDescriptor:
            if self.observer is None:
                return surface
            obs = self.observer()
            return SurfaceDescriptor(
                surface_id=surface.surface_id,
                hwnd=obs.hwnd if obs.hwnd is not None else surface.hwnd,
                window_title=obs.window_title or surface.window_title,
                window_origin_px=obs.window_origin_px,
                viewport_size_px=surface.viewport_size_px,
                dpi_scale=obs.dpi_scale,
                desktop_name=surface.desktop_name,
                menu_snapshot=obs.menu_snapshot or surface.menu_snapshot,
                uia_snapshot=dict(obs.uia_snapshot) if obs.uia_snapshot else dict(surface.uia_snapshot),
                uia_elements=obs.uia_elements or surface.uia_elements,
                frame_png=obs.frame_png if obs.frame_png is not None else surface.frame_png,
                metadata=dict(surface.metadata),
            )

        crucible = UniversalAppCrucible(
            repo_root=repo_root,
            output_dir=output_dir,
            menu_discovery=self.menu_discovery,
            delta_verifier=self.delta_verifier,
            focus_probe=focus_probe,
            cursor_probe=cursor_probe,
            cli_resolver=cli_resolver,
            display_probe=display_probe,
            action_dispatcher=_dispatch,
            surface_observer=_observe,
        )
        return crucible.run(
            surfaces=surfaces,
            require_native=require_native,
            menu_intent=menu_intent,
            text_payload=text_payload,
        )

    def run_iterative_studio_refinement(
        self,
        checkpoint: Any,
        *,
        store: Any | None = None,
        store_dir: str | None = None,
        thresholds: Any | None = None,
        evaluator: Callable[[int, Any], tuple[dict[str, float], tuple[str, ...]]] | None = None,
        planner: Callable[[int, Mapping[str, float], Sequence[str]], Any] | None = None,
        observation_provider: Callable[[Any], ObservationFrame] | None = None,
        telemetry_emitter: Callable[[dict[str, Any]], Any] | None = None,
        privacy_rail_enforced: bool = True,
        resume: bool = False,
        rollback_snapshot_id: str | None = None,
    ) -> Any:
        """Run the crash-safe iterative studio refinement loop through ``self.step``."""
        from fractalpus.ghost_hands.iterative_studio_refiner import (
            CreativeProjectCheckpoint,
            IterativeStudioRefiner,
            RefinementThresholds,
            StudioProjectStore,
        )

        if store is None:
            if store_dir is None:
                raise ValueError("Either store or store_dir must be provided")
            active_store = StudioProjectStore(
                store_dir,
                privacy_rail_enforced=privacy_rail_enforced,
            )
        else:
            active_store = store

        if isinstance(checkpoint, str):
            project_id = checkpoint
            if rollback_snapshot_id is not None:
                active_checkpoint = active_store.rollback_to_snapshot(project_id, rollback_snapshot_id)
            elif resume:
                active_checkpoint = active_store.resume_from_checkpoint(project_id)
            else:
                active_checkpoint = active_store.load_checkpoint(project_id)
        else:
            active_checkpoint = checkpoint
            if not isinstance(active_checkpoint, CreativeProjectCheckpoint):
                raise TypeError(
                    f"Expected CreativeProjectCheckpoint or project_id str, got {type(active_checkpoint).__name__}"
                )
            if rollback_snapshot_id is not None:
                active_checkpoint = active_store.rollback_to_snapshot(
                    active_checkpoint.project_id,
                    rollback_snapshot_id,
                )
            elif resume:
                active_checkpoint = active_store.resume_from_checkpoint(active_checkpoint.project_id)

        active_thresholds = thresholds if thresholds is not None else RefinementThresholds()
        refiner = IterativeStudioRefiner(
            store=active_store,
            step_executor=self.step,
            thresholds=active_thresholds,
            telemetry_emitter=telemetry_emitter,
        )
        return refiner.run(
            active_checkpoint,
            evaluator=evaluator,
            planner=planner,
            observation_provider=observation_provider,
        )
