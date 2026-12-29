"""Gen-3 organ cell: ``replay_cards`` — sanitized shareable Swarm Replay Cards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "replay_cards",
    "description": "Sanitized, privacy-verified Swarm Replay Card metrics loading, rendering (svg/html/md), and file generation.",
    "priority": 75,
    "tags": ("replay-cards", "reporting", "privacy", "svg"),
}


def _merge_payload(args: dict[str, Any]) -> dict[str, Any]:
    nested = args.get("organ_params")
    if isinstance(nested, dict):
        return {**args, **nested}
    return dict(args)


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch ``replay_cards`` actions: ``status``, ``render``, ``generate``."""
    from fractalpus.mcp_server.tools import MCPToolError, validate_safe_repo_path
    from fractalpus.replay_cards import (
        SUPPORTED_FORMATS,
        PrivacyLeakError,
        generate_replay_card,
        load_replay_metrics,
        render_replay_card,
    )

    payload = _merge_payload(args if isinstance(args, dict) else {})
    action = str(payload.get("action") or "status").strip().lower()
    raw_input = payload.get("input_path")
    input_path: Path | None = None
    if raw_input is not None and str(raw_input).strip():
        try:
            input_path = validate_safe_repo_path(str(raw_input), repo_root, allow_none=False)
        except MCPToolError as exc:
            return {
                "ok": False,
                "organ": "replay_cards",
                "action": action,
                "error": str(exc),
            }

    if action == "status":
        summary = load_replay_metrics(input_path=input_path, repo_root=repo_root)
        return {
            "ok": True,
            "organ": "replay_cards",
            "action": "status",
            "available": True,
            "status": "ready",
            "supported_formats": list(SUPPORTED_FORMATS),
            "summary": summary.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "render":
        fmt = str(payload.get("format") or "md").strip().lower()
        summary = load_replay_metrics(input_path=input_path, repo_root=repo_root)
        try:
            rendered = render_replay_card(summary, fmt=fmt, verify_privacy=True)
        except (PrivacyLeakError, ValueError) as exc:
            return {
                "ok": False,
                "organ": "replay_cards",
                "action": "render",
                "format": fmt,
                "error": str(exc),
            }
        return {
            "ok": True,
            "organ": "replay_cards",
            "action": "render",
            "format": fmt,
            "bytes": len(rendered.encode("utf-8")),
            "content": rendered,
            "summary": summary.to_dict(),
        }

    if action == "generate":
        raw_out = payload.get("out_path")
        if not raw_out or not str(raw_out).strip():
            return {
                "ok": False,
                "organ": "replay_cards",
                "action": "generate",
                "error": "MISSING_OUT_PATH",
            }
        try:
            out_path = validate_safe_repo_path(str(raw_out), repo_root, allow_none=False)
        except MCPToolError as exc:
            return {
                "ok": False,
                "organ": "replay_cards",
                "action": "generate",
                "error": str(exc),
            }
        explicit_fmt = payload.get("format")
        fmt_arg = str(explicit_fmt).strip().lower() if explicit_fmt is not None else None
        if bool(payload.get("dry_run", False)):
            summary = load_replay_metrics(input_path=input_path, repo_root=repo_root)
            resolved_fmt = fmt_arg or out_path.suffix.lstrip(".").lower() or "svg"
            if resolved_fmt == "htm":
                resolved_fmt = "html"
            elif resolved_fmt == "markdown":
                resolved_fmt = "md"
            elif resolved_fmt not in SUPPORTED_FORMATS:
                resolved_fmt = "svg"
            try:
                rendered = render_replay_card(summary, fmt=resolved_fmt, verify_privacy=True)
            except (PrivacyLeakError, ValueError) as exc:
                return {
                    "ok": False,
                    "organ": "replay_cards",
                    "action": "generate",
                    "dry_run": True,
                    "error": str(exc),
                }
            return {
                "ok": True,
                "organ": "replay_cards",
                "action": "generate",
                "dry_run": True,
                "out_path": out_path.name,
                "format": resolved_fmt,
                "bytes": len(rendered.encode("utf-8")),
                "summary": summary.to_dict(),
            }
        try:
            receipt = generate_replay_card(
                out_path=out_path,
                fmt=fmt_arg,
                input_path=input_path,
                repo_root=repo_root,
            )
        except (PrivacyLeakError, ValueError) as exc:
            return {
                "ok": False,
                "organ": "replay_cards",
                "action": "generate",
                "error": str(exc),
            }
        return {
            **receipt,
            "organ": "replay_cards",
            "action": "generate",
        }

    return {
        "ok": False,
        "organ": "replay_cards",
        "action": action,
        "error": f"UNKNOWN_ACTION:{action}",
        "supported_actions": ["status", "render", "generate"],
    }
