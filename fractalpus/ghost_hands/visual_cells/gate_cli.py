"""Public Visual PR Gate entrypoints and CLI reflex adapters."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.errors import BlockedOriginError, KillSwitchError
from fractalpus.ghost_hands.privacy_rail import validate_private_output_dir
from fractalpus.ghost_hands.visual_cells.models import (
    VisualPrGateConfig,
    VisualPrReceipt,
)
from fractalpus.ghost_hands.visual_cells.pr_gate import VisualPrGate


def format_visual_gate_error(
    exc: BaseException,
    *,
    context: str | None = None,
) -> dict[str, Any]:
    """Format an exception from the visual PR gate into a deterministic error dict."""
    if isinstance(exc, FileNotFoundError):
        code = "file_not_found"
    elif isinstance(exc, PermissionError):
        code = "permission_denied"
    elif isinstance(exc, OSError):
        code = "os_error"
    elif isinstance(exc, ValueError):
        code = "invalid_input"
    elif isinstance(exc, KillSwitchError):
        code = "kill_switch"
    elif isinstance(exc, BlockedOriginError):
        code = "blocked_origin"
    else:
        code = "runtime_error"

    payload: dict[str, Any] = {
        "ok": False,
        "verdict": "FAIL",
        "error": code,
        "detail": str(exc),
    }
    filename = getattr(exc, "filename", None)
    if filename is not None:
        payload["path"] = str(filename)
    if context is not None:
        payload["context"] = context
    return payload


def run_visual_pr_gate(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    config: VisualPrGateConfig | None = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Callable[..., Any] | None = None,
) -> VisualPrReceipt:
    """Convenience entry point for running :class:`VisualPrGate`."""
    gate = VisualPrGate(config=config)
    return gate.verify_pair(
        baseline,
        candidate,
        mode=mode,
        target_label=target_label,
        ask_pack_fn=ask_pack_fn,
    )


def run_visual_pr_gate_safe(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    config: VisualPrGateConfig | None = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run :func:`run_visual_pr_gate` and return a deterministic JSON-safe dict.

    Input/filesystem errors are translated via :func:`format_visual_gate_error`.
    Safety exceptions (``KillSwitchError``, ``BlockedOriginError``) propagate
    fail-closed.
    """
    try:
        receipt = run_visual_pr_gate(
            baseline,
            candidate,
            config=config,
            mode=mode,
            target_label=target_label,
            ask_pack_fn=ask_pack_fn,
        )
    except (FileNotFoundError, PermissionError, OSError, ValueError) as exc:
        return format_visual_gate_error(exc, context=target_label)
    return {"ok": receipt.verdict != "FAIL", **receipt.to_dict()}


def run_cli_visual_qa(
    *,
    target: str,
    out_path: str | Path | None = None,
    db_path: str | Path | None = None,
    trace_path: str | Path | None = None,
    ghost_hands_bin: str | Path | None = None,
    vision_mode: str = "jev-pyramid",
    kill_switch_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the v3 Visual-QA pipeline against a local file or loopback URL."""
    from fractalpus.ghost_hands.visual_qa_runner import run_visual_qa

    return run_visual_qa(
        target=target,
        out_path=out_path,
        db_path=db_path,
        trace_path=trace_path,
        ghost_hands_bin=ghost_hands_bin,
        vision_mode=vision_mode,
        kill_switch_path=kill_switch_path,
        repo_root=repo_root,
    )


def run_cli_auto_pr_visual_reflex(
    *,
    repo_root: str | Path = ".",
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    explicit_files: list[str] | tuple[str, ...] | None = None,
    live: bool | None = None,
    offline: bool = False,
    screenshots_dir: str | Path | None = None,
    outcomes_path: str | Path | None = None,
    receipts_path: str | Path | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    strict: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the Auto-Ghost Hands Visual PR Gate + optional Jev-1.16.0 vision reflex."""
    if screenshots_dir is not None:
        screenshots_dir = validate_private_output_dir(
            screenshots_dir,
            repo_root=repo_root if (Path(repo_root) / ".git").exists() else None,
        )

    from fractalpus.ghost_hands.auto_pr_visual_reflex import run_auto_pr_visual_reflex

    return run_auto_pr_visual_reflex(
        repo_root=repo_root,
        base_ref=base_ref,
        head_ref=head_ref,
        explicit_files=explicit_files,
        live=live,
        offline=offline,
        screenshots_dir=screenshots_dir,
        outcomes_path=outcomes_path,
        receipts_path=receipts_path,
        model=model,
        strict=strict,
        ask_pack_fn=ask_pack_fn,
    )
