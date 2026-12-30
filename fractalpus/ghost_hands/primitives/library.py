"""Composable SemanticPrimitiveLibrary / PrimitiveSession facade."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.ghost_hands.primitives.adapters import (
    GhostHandsPrimitiveAdapter,
    PrimitiveBackendAdapter,
)
from fractalpus.ghost_hands.primitives.hotkeys import normalize_os_name
from fractalpus.ghost_hands.primitives.receipts import (
    PrimitivePipelineResult,
    PrimitiveReceipt,
)
from fractalpus.ghost_hands.primitives.tier_guard import PrimitiveTierGuard
from fractalpus.ghost_hands.primitives.verbs import (
    drag_between_windows,
    edit_cell,
    invoke_menu_command,
    open_app,
    submit_form_field,
    switch_tab,
    wait_visual_stable,
)
from fractalpus.ghost_hands.tier_policy import TierPolicy

__all__ = [
    "PrimitiveSession",
    "SemanticPrimitiveLibrary",
]


class SemanticPrimitiveLibrary:
    """Session-bound, OS-agnostic library of 7 composable semantic GUI primitives."""

    def __init__(
        self,
        backend: PrimitiveBackendAdapter | None = None,
        *,
        ghost_hands: Any = None,
        os_name: str | None = None,
        tier_guard: PrimitiveTierGuard | None = None,
        policy: TierPolicy | None = None,
    ) -> None:
        self._backend: PrimitiveBackendAdapter = (
            backend
            if backend is not None
            else GhostHandsPrimitiveAdapter(ghost_hands=ghost_hands)
        )
        self._os_backend = normalize_os_name(os_name)
        if tier_guard is not None:
            self._tier_guard = tier_guard
        elif policy is not None:
            self._tier_guard = PrimitiveTierGuard(policy=policy)
        elif ghost_hands is not None and hasattr(ghost_hands, "policy"):
            self._tier_guard = PrimitiveTierGuard(policy=ghost_hands.policy)
        else:
            self._tier_guard = PrimitiveTierGuard()
        self._history: list[PrimitiveReceipt] = []

    @property
    def os_backend(self) -> str:
        return self._os_backend

    @property
    def backend(self) -> PrimitiveBackendAdapter:
        return self._backend

    @property
    def tier_guard(self) -> PrimitiveTierGuard:
        return self._tier_guard

    @property
    def history(self) -> tuple[PrimitiveReceipt, ...]:
        return tuple(self._history)

    def _record(self, receipt: PrimitiveReceipt) -> PrimitiveReceipt:
        self._history.append(receipt)
        return receipt

    def open_app(
        self,
        app: str,
        *,
        args: Sequence[str] | None = None,
        window_title: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            open_app(
                self._backend,
                app,
                args=args,
                window_title=window_title,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def switch_tab(
        self,
        target: str | int,
        *,
        index: int | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            switch_tab(
                self._backend,
                target,
                index=index,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def edit_cell(
        self,
        cell: str,
        value: str,
        *,
        clear_first: bool = True,
        commit: bool = True,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            edit_cell(
                self._backend,
                cell,
                value,
                clear_first=clear_first,
                commit=commit,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def drag_between_windows(
        self,
        source_window: str,
        source_target: str,
        dest_window: str,
        dest_target: str,
        *,
        payload: Any = None,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            drag_between_windows(
                self._backend,
                source_window,
                source_target,
                dest_window,
                dest_target,
                payload=payload,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def wait_visual_stable(
        self,
        *,
        stable_frames: int = 3,
        poll_interval_ms: float = 20.0,
        timeout_ms: float = 2000.0,
        max_delta_ratio: float = 0.0,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            wait_visual_stable(
                self._backend,
                stable_frames=stable_frames,
                poll_interval_ms=poll_interval_ms,
                timeout_ms=timeout_ms,
                max_delta_ratio=max_delta_ratio,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def submit_form_field(
        self,
        field_name: str,
        value: str,
        *,
        submit_button: str | None = None,
        submit_key: str = "Enter",
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            submit_form_field(
                self._backend,
                field_name,
                value,
                submit_button=submit_button,
                submit_key=submit_key,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def invoke_menu_command(
        self,
        command: str,
        *,
        hotkey: str | None = None,
        menu_path: Sequence[str] | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> PrimitiveReceipt:
        return self._record(
            invoke_menu_command(
                self._backend,
                command,
                hotkey=hotkey,
                menu_path=menu_path,
                os_name=self._os_backend,
                tier_guard=self._tier_guard,
                context=context,
            )
        )

    def run_pipeline(
        self,
        steps: Sequence[tuple[str, Mapping[str, Any]]],
        *,
        stop_on_error: bool = True,
    ) -> PrimitivePipelineResult:
        """Execute a composed sequence of ``(primitive_name, kwargs)`` steps."""
        dispatch = {
            "open_app": self.open_app,
            "switch_tab": self.switch_tab,
            "edit_cell": self.edit_cell,
            "drag_between_windows": self.drag_between_windows,
            "wait_visual_stable": self.wait_visual_stable,
            "submit_form_field": self.submit_form_field,
            "invoke_menu_command": self.invoke_menu_command,
        }
        start_ns = time.perf_counter_ns()
        receipts: list[PrimitiveReceipt] = []
        paused_at: int | None = None
        failed_at: int | None = None

        for idx, (name, kwargs) in enumerate(steps):
            fn = dispatch.get(name)
            if fn is None:
                raise ValueError(f"Unknown semantic primitive: {name!r}")
            receipt = fn(**dict(kwargs))
            receipts.append(receipt)
            if receipt.tier_b_paused:
                paused_at = idx
                break
            if not receipt.ok:
                failed_at = idx
                if stop_on_error:
                    break

        elapsed_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)
        all_ok = paused_at is None and failed_at is None and all(r.ok for r in receipts)
        return PrimitivePipelineResult(
            ok=all_ok,
            steps=tuple(receipts),
            elapsed_ms=elapsed_ms,
            paused_at_step=paused_at,
            failed_at_step=failed_at,
        )


PrimitiveSession = SemanticPrimitiveLibrary
