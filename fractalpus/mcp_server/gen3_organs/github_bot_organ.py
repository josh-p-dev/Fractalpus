"""Gen-3 organ cell: ``github_bot`` — PR comment security guard and command parser."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "github_bot",
    "description": "Fail-closed @fractalpus PR comment security gating, trust classification, and smartscript ID validation.",
    "priority": 70,
    "tags": ("github", "pr-bot", "security", "oss-shield"),
}


def _merge_payload(args: dict[str, Any]) -> dict[str, Any]:
    nested = args.get("organ_params")
    if isinstance(nested, dict):
        return {**args, **nested}
    return dict(args)


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch ``github_bot`` actions: ``status``, ``parse_comment``, ``classify_trust``, ``validate_smartscript_id``."""
    from fractalpus.github_bot import (
        TRUSTED_ASSOCIATIONS,
        UNTRUSTED_ASSOCIATIONS,
        VALID_COMMANDS,
        classify_trust_tier,
        parse_pr_comment,
        validate_smartscript_id,
    )

    payload = _merge_payload(args if isinstance(args, dict) else {})
    action = str(payload.get("action") or "status").strip().lower()

    if action == "status":
        return {
            "ok": True,
            "organ": "github_bot",
            "action": "status",
            "available": True,
            "status": "ready",
            "valid_commands": sorted(VALID_COMMANDS),
            "trusted_associations": sorted(TRUSTED_ASSOCIATIONS),
            "untrusted_associations": sorted(UNTRUSTED_ASSOCIATIONS),
            "repo_root": str(repo_root),
        }

    if action == "parse_comment":
        if "body" not in payload:
            return {
                "ok": False,
                "organ": "github_bot",
                "action": "parse_comment",
                "error": "MISSING_BODY",
            }
        decision = parse_pr_comment(
            payload.get("body"),  # type: ignore[arg-type]
            author_association=str(payload.get("author_association") or "NONE"),
            is_fork=bool(payload.get("is_fork", False)),
        )
        return {
            "ok": bool(decision.allowed),
            "organ": "github_bot",
            "action": "parse_comment",
            "decision": decision.to_dict(),
        }

    if action == "classify_trust":
        tier = classify_trust_tier(
            str(payload.get("author_association") or "NONE"),
            is_fork=bool(payload.get("is_fork", False)),
        )
        return {
            "ok": True,
            "organ": "github_bot",
            "action": "classify_trust",
            "trust_tier": tier,
            "author_association": str(payload.get("author_association") or "NONE").strip().upper() or "NONE",
            "is_fork": bool(payload.get("is_fork", False)),
        }

    if action == "validate_smartscript_id":
        raw_id = payload.get("smartscript_id")
        try:
            clean_id = validate_smartscript_id(str(raw_id) if raw_id is not None else "")
        except ValueError as exc:
            return {
                "ok": False,
                "organ": "github_bot",
                "action": "validate_smartscript_id",
                "valid": False,
                "error": str(exc),
            }
        return {
            "ok": True,
            "organ": "github_bot",
            "action": "validate_smartscript_id",
            "valid": True,
            "smartscript_id": clean_id,
        }

    return {
        "ok": False,
        "organ": "github_bot",
        "action": action,
        "error": f"UNKNOWN_ACTION:{action}",
        "supported_actions": ["status", "parse_comment", "classify_trust", "validate_smartscript_id"],
    }
