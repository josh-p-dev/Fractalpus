"""Hosted-Jev modal / popup / focus-shift interrupt detector.

Applies ``#000000`` privacy redaction via :func:`redact_png_regions` before
dispatching frames to hosted Jev (:func:`ask_s1_pack`) or an injectable
``jev_transport`` callable. Fails closed honestly when hosted Jev is
unconfigured or returns an error.
"""

from __future__ import annotations

import base64
import inspect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb, redact_png_regions
from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

ModalKind = Literal["error_modal", "popup", "focus_shift", "none"]
_VALID_MODAL_KINDS: frozenset[str] = frozenset({"error_modal", "popup", "focus_shift", "none"})
_UIA_MODAL_ROLES: frozenset[str] = frozenset(
    {"dialog", "alertdialog", "modal", "popup", "window", "sheet"}
)
_UIA_BUTTON_ROLES: frozenset[str] = frozenset({"button", "pushbutton", "menuitem"})
_UIA_DISMISS_LABELS: frozenset[str] = frozenset(
    {"dismiss", "close", "ok", "okay", "cancel", "got it", "not now", "skip", "x", "×"}
)


def _read_png_bytes(image: bytes | bytearray | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _normalize_modal_kind(raw: Any) -> ModalKind:
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in _VALID_MODAL_KINDS:
            return val  # type: ignore[return-value]
    return "none"


def _parse_dismiss_box_px(
    raw: Any,
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        if all(k in raw for k in ("x", "y", "w", "h")):
            try:
                x, y, w, h = int(raw["x"]), int(raw["y"]), int(raw["w"]), int(raw["h"])
                if w > 0 and h > 0:
                    return (x, y, w, h)
            except (TypeError, ValueError):
                return None
        if all(k in raw for k in ("top", "bottom", "left", "right")):
            try:
                t = float(raw["top"])
                b = float(raw["bottom"])
                lft = float(raw["left"])
                r = float(raw["right"])
                if 0.0 <= t <= 1.0 and 0.0 <= b <= 1.0 and 0.0 <= lft <= 1.0 and 0.0 <= r <= 1.0:
                    x0 = max(0, min(img_w - 1, round(lft * img_w)))
                    y0 = max(0, min(img_h - 1, round(t * img_h)))
                    x1 = max(x0 + 1, min(img_w, round(r * img_w)))
                    y1 = max(y0 + 1, min(img_h, round(b * img_h)))
                    return (x0, y0, x1 - x0, y1 - y0)
            except (TypeError, ValueError):
                return None
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            vals = [float(v) for v in raw]
        except (TypeError, ValueError):
            return None
        if all(0.0 <= v <= 1.0 for v in vals) and any(0.0 < v < 1.0 for v in vals):
            # Normalized (top, bottom, left, right)
            t, b, lft, r = vals
            x0 = max(0, min(img_w - 1, round(lft * img_w)))
            y0 = max(0, min(img_h - 1, round(t * img_h)))
            x1 = max(x0 + 1, min(img_w, round(r * img_w)))
            y1 = max(y0 + 1, min(img_h, round(b * img_h)))
            return (x0, y0, x1 - x0, y1 - y0)
        x, y, w, h = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])
        if w > 0 and h > 0:
            return (x, y, w, h)
    return None


def _iter_uia_nodes(
    uia_metadata: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    """Flatten read-only UIA/AX metadata into a list of node mappings."""
    if uia_metadata is None:
        return []
    nodes: list[Mapping[str, Any]] = []
    if isinstance(uia_metadata, Mapping):
        nodes.append(uia_metadata)
        for key in ("nodes", "windows", "controls", "children"):
            child = uia_metadata.get(key)
            if isinstance(child, Sequence) and not isinstance(child, (str, bytes, bytearray)):
                for item in child:
                    if isinstance(item, Mapping):
                        nodes.append(item)
    elif isinstance(uia_metadata, Sequence) and not isinstance(
        uia_metadata, (str, bytes, bytearray)
    ):
        for item in uia_metadata:
            if isinstance(item, Mapping):
                nodes.append(item)
    return nodes


def _extract_uia_dismiss_box(
    node: Mapping[str, Any],
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int] | None:
    """Extract a hardware-safe dismiss button bounding box from a UIA/AX node."""
    for key in ("dismiss_box_px", "dismiss_bounds", "close_bounds"):
        box = _parse_dismiss_box_px(node.get(key), img_w, img_h)
        if box is not None:
            return box
    for btn_key in ("dismiss_button", "close_button"):
        btn = node.get(btn_key)
        if isinstance(btn, Mapping):
            box = _parse_dismiss_box_px(
                btn.get("bounds", btn.get("rect", btn.get("box"))), img_w, img_h
            )
            if box is not None:
                return box
    for child_key in ("children", "controls", "buttons"):
        children = node.get(child_key)
        if not isinstance(children, Sequence) or isinstance(children, (str, bytes, bytearray)):
            continue
        for child in children:
            if not isinstance(child, Mapping):
                continue
            role = str(child.get("role") or child.get("control_type") or "").strip().lower()
            if role and role not in _UIA_BUTTON_ROLES:
                continue
            label = (
                str(child.get("name") or child.get("label") or child.get("title") or "")
                .strip()
                .lower()
            )
            if label in _UIA_DISMISS_LABELS or any(
                tok in label for tok in ("dismiss", "close", "cancel")
            ):
                box = _parse_dismiss_box_px(
                    child.get("bounds", child.get("rect", child.get("box"))), img_w, img_h
                )
                if box is not None:
                    return box
    return None


def _inspect_uia_modal_metadata(
    uia_metadata: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    img_w: int,
    img_h: int,
) -> tuple[bool, ModalKind, float, tuple[int, int, int, int] | None, str]:
    """Read-only inspection of UIA/AX metadata for modals, popups, or focus shifts."""
    nodes = _iter_uia_nodes(uia_metadata)
    if not nodes:
        return (False, "none", 0.0, None, "")

    fallback_box: tuple[int, int, int, int] | None = None
    for node in nodes:
        if fallback_box is None:
            fallback_box = _extract_uia_dismiss_box(node, img_w, img_h)

    for node in nodes:
        dismiss_box = _extract_uia_dismiss_box(node, img_w, img_h) or fallback_box
        name = str(node.get("name") or node.get("title") or node.get("label") or "").strip()
        suffix = f" ({name})" if name else ""

        if bool(
            node.get("focus_stolen")
            or node.get("focus_stealing")
            or node.get("active_window_changed")
        ):
            return (
                True,
                "focus_shift",
                0.85,
                dismiss_box,
                f"uia_metadata detected focus shift{suffix}",
            )

        explicit_kind = _normalize_modal_kind(node.get("modal_kind") or node.get("kind"))
        if explicit_kind != "none":
            return (
                True,
                explicit_kind,
                0.88,
                dismiss_box,
                f"uia_metadata detected {explicit_kind}{suffix}",
            )

        role = str(node.get("role") or node.get("control_type") or "").strip().lower()
        is_modal_flag = bool(
            node.get("is_modal") or node.get("modal") or node.get("unexpected")
        )
        if role in _UIA_MODAL_ROLES and is_modal_flag:
            inferred_kind: ModalKind = "popup" if role == "popup" else "error_modal"
            return (
                True,
                inferred_kind,
                0.82,
                dismiss_box,
                f"uia_metadata detected modal {role}{suffix}",
            )

    return (False, "none", 0.0, fallback_box, "")


@dataclass(frozen=True)
class ModalInterruptVerdict:
    """Immutable verdict returned by :class:`ModalInterruptDetector`."""

    interrupted: bool
    modal_kind: ModalKind
    confidence: float
    dismiss_box_px: tuple[int, int, int, int] | None
    model_id: str
    execution_kind: str
    hosted_jev_available: bool
    cost_usd: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "interrupted": self.interrupted,
            "modal_kind": self.modal_kind,
            "confidence": self.confidence,
            "dismiss_box_px": list(self.dismiss_box_px) if self.dismiss_box_px is not None else None,
            "model_id": self.model_id,
            "execution_kind": self.execution_kind,
            "hosted_jev_available": self.hosted_jev_available,
            "cost_usd": self.cost_usd,
            "reason": self.reason,
        }


class ModalInterruptDetector:
    """Detects blocking error modals, popups, and focus shifts via hosted Jev."""

    def __init__(
        self,
        *,
        jev_transport: Callable[..., Any] | None = None,
        model_id: str = MODEL_SLUG_JEV_1_16_0,
        confidence_threshold: float = 0.55,
        caller_scope: str = "fractalpus.ghost_hands.visual_recovery.modal_interrupt",
        timeout_s: float | None = 15.0,
        force_stdlib: bool = False,
    ) -> None:
        self._jev_transport = jev_transport
        self.model_id = model_id
        self.confidence_threshold = max(0.0, min(1.0, float(confidence_threshold)))
        self.caller_scope = caller_scope
        self.timeout_s = timeout_s
        self.force_stdlib = bool(force_stdlib)

    def _build_questions(self, context_hint: str) -> list[dict[str, Any]]:
        hint = f" Context: {context_hint.strip()}" if context_hint and context_hint.strip() else ""
        return [
            {
                "id": "modal_present",
                "type": "noul",
                "instructions": (
                    "Is an unexpected error modal, blocking popup dialog, or unintended focus shift "
                    f"obstructing the target workflow in this frame?{hint}"
                ),
            },
            {
                "id": "modal_kind",
                "type": "choice",
                "instructions": (
                    "Classify the visual interruption in this frame as error_modal, popup, "
                    f"focus_shift, or none.{hint}"
                ),
                "criteria": {
                    "error_modal": "A blocking error, warning, or crash dialog modal.",
                    "popup": "An unexpected popup, cookie banner, toast, or permission overlay.",
                    "focus_shift": "Window focus shifted unexpectedly away from the target control.",
                    "none": "No blocking modal, popup, or unintended focus shift is present.",
                },
            },
            {
                "id": "dismiss_box",
                "type": "box",
                "instructions": (
                    "Locate the primary dismiss, close (X), OK, or Cancel button bounding box "
                    "for the blocking modal or popup, if present."
                ),
            },
        ]

    def _invoke_transport(
        self,
        state: dict[str, Any],
        questions: list[dict[str, Any]],
    ) -> Any:
        assert self._jev_transport is not None
        fn = self._jev_transport
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            if "state" in params and "questions" in params:
                kwargs: dict[str, Any] = {"state": state, "questions": questions}
                if "model" in params:
                    kwargs["model"] = self.model_id
                return fn(**kwargs)
        except (TypeError, ValueError):
            pass
        return fn(state, questions)

    def _parse_response(
        self,
        raw: Any,
        img_w: int,
        img_h: int,
    ) -> ModalInterruptVerdict:
        # Handle JevS1Decision-like objects
        if not isinstance(raw, Mapping):
            status = getattr(raw, "status", None)
            answered_model = getattr(raw, "answered_model", None)
            cost_usd = float(getattr(raw, "estimated_cost_usd", 0.0) or 0.0)
            error_msg = getattr(raw, "error", None) or getattr(raw, "skipped_reason", None)
            if status != "ok" or answered_model is None:
                return ModalInterruptVerdict(
                    interrupted=False,
                    modal_kind="none",
                    confidence=0.0,
                    dismiss_box_px=None,
                    model_id=self.model_id,
                    execution_kind="hosted_jev",
                    hosted_jev_available=False,
                    cost_usd=cost_usd,
                    reason=str(error_msg or f"hosted Jev unavailable (status={status!r})"),
                )
            answer = getattr(raw, "answer", None)
            if isinstance(answer, Mapping):
                parsed = dict(answer)
                parsed.setdefault("cost_usd", cost_usd)
                parsed.setdefault("model_id", answered_model or self.model_id)
                parsed.setdefault("hosted_jev_available", True)
                raw = parsed
            else:
                return ModalInterruptVerdict(
                    interrupted=False,
                    modal_kind="none",
                    confidence=0.0,
                    dismiss_box_px=None,
                    model_id=str(answered_model or self.model_id),
                    execution_kind="hosted_jev",
                    hosted_jev_available=True,
                    cost_usd=cost_usd,
                    reason="hosted Jev returned non-mapping answer; defaulting to no interrupt",
                )

        assert isinstance(raw, Mapping)
        hosted_available = bool(raw.get("hosted_jev_available", True))
        cost_usd = float(raw.get("cost_usd", raw.get("estimated_cost_usd", 0.0)) or 0.0)
        model_id = str(raw.get("model_id") or raw.get("answered_model") or self.model_id)

        if not hosted_available or raw.get("status") in {"error", "unavailable", "skipped"}:
            return ModalInterruptVerdict(
                interrupted=False,
                modal_kind="none",
                confidence=0.0,
                dismiss_box_px=None,
                model_id=model_id,
                execution_kind="hosted_jev",
                hosted_jev_available=False,
                cost_usd=cost_usd,
                reason=str(raw.get("reason") or raw.get("error") or "hosted Jev unavailable"),
            )

        modal_kind = _normalize_modal_kind(raw.get("modal_kind"))
        raw_conf = raw.get("confidence")
        if raw_conf is None:
            raw_conf = raw.get("modal_present", 0.0)
        try:
            confidence = max(0.0, min(1.0, float(raw_conf)))
        except (TypeError, ValueError):
            confidence = 0.0

        dismiss_box = _parse_dismiss_box_px(
            raw.get("dismiss_box_px", raw.get("dismiss_box")),
            img_w,
            img_h,
        )

        if "interrupted" in raw:
            interrupted = bool(raw["interrupted"]) and modal_kind != "none"
        else:
            interrupted = modal_kind != "none" and confidence >= self.confidence_threshold

        reason = str(
            raw.get("reason")
            or (
                f"detected {modal_kind} (confidence={confidence:.2f})"
                if interrupted
                else f"no blocking modal interrupt (modal_kind={modal_kind}, confidence={confidence:.2f})"
            )
        )
        return ModalInterruptVerdict(
            interrupted=interrupted,
            modal_kind=modal_kind if interrupted else "none",
            confidence=confidence,
            dismiss_box_px=dismiss_box if interrupted else None,
            model_id=model_id,
            execution_kind="hosted_jev",
            hosted_jev_available=True,
            cost_usd=cost_usd,
            reason=reason,
        )

    def detect(
        self,
        post_png: bytes | bytearray | str | Path,
        *,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
        pre_png: bytes | bytearray | str | Path | None = None,
        context_hint: str = "",
        uia_metadata: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    ) -> ModalInterruptVerdict:
        """Inspect ``post_png`` for blocking modals, popups, or focus shifts."""
        post_bytes = _read_png_bytes(post_png)
        redacted_post, redacted_count = redact_png_regions(
            post_bytes,
            sensitive_regions,
            fill_rgb=(0, 0, 0),
            force_stdlib=self.force_stdlib,
        )
        img_w, img_h, _ = load_png_rgb(redacted_post, force_stdlib=self.force_stdlib)

        state: dict[str, Any] = {
            "image_png_bytes": redacted_post,
            "image_b64": base64.b64encode(redacted_post).decode("ascii"),
            "image_mime": "image/png",
            "image_size": (img_w, img_h),
            "redacted_region_count": redacted_count,
            "context_hint": context_hint,
        }
        if pre_png is not None:
            pre_bytes = _read_png_bytes(pre_png)
            redacted_pre, _ = redact_png_regions(
                pre_bytes,
                sensitive_regions,
                fill_rgb=(0, 0, 0),
                force_stdlib=self.force_stdlib,
            )
            state["pre_image_png_bytes"] = redacted_pre
            state["pre_image_b64"] = base64.b64encode(redacted_pre).decode("ascii")

        questions = self._build_questions(context_hint)

        try:
            if self._jev_transport is not None:
                raw = self._invoke_transport(state, questions)
            else:
                raw = ask_s1_pack(
                    state,
                    questions,
                    model=self.model_id,
                    caller_scope=self.caller_scope,
                    timeout_s=self.timeout_s,
                )
        except Exception as exc:  # noqa: BLE001
            verdict = ModalInterruptVerdict(
                interrupted=False,
                modal_kind="none",
                confidence=0.0,
                dismiss_box_px=None,
                model_id=self.model_id,
                execution_kind="hosted_jev",
                hosted_jev_available=False,
                cost_usd=0.0,
                reason=f"hosted_jev_error: {type(exc).__name__}: {exc}",
            )
        else:
            verdict = self._parse_response(raw, img_w, img_h)

        if uia_metadata is not None:
            uia_hit, uia_kind, uia_conf, uia_box, uia_reason = _inspect_uia_modal_metadata(
                uia_metadata, img_w, img_h
            )
            if verdict.interrupted:
                if verdict.dismiss_box_px is None and uia_box is not None:
                    return ModalInterruptVerdict(
                        interrupted=verdict.interrupted,
                        modal_kind=verdict.modal_kind,
                        confidence=verdict.confidence,
                        dismiss_box_px=uia_box,
                        model_id=verdict.model_id,
                        execution_kind=verdict.execution_kind,
                        hosted_jev_available=verdict.hosted_jev_available,
                        cost_usd=verdict.cost_usd,
                        reason=verdict.reason,
                    )
                return verdict
            if uia_hit:
                return ModalInterruptVerdict(
                    interrupted=True,
                    modal_kind=uia_kind,
                    confidence=uia_conf,
                    dismiss_box_px=uia_box,
                    model_id=verdict.model_id,
                    execution_kind="hybrid_uia_pixel",
                    hosted_jev_available=verdict.hosted_jev_available,
                    cost_usd=verdict.cost_usd,
                    reason=uia_reason,
                )

        return verdict
