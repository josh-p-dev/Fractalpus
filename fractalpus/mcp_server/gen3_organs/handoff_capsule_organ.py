"""Gen-3 organ cell: ``handoff_capsule`` — Airgap scan, pack, verify & status."""

from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any

from fractalpus.pilots.handoff_capsule.packager import (
    HandoffAirgapError,
    pack_handoff_capsule,
    scan_handoff_airgap,
    verify_handoff_capsule,
)

ORGAN_META: dict[str, Any] = {
    "name": "handoff_capsule",
    "description": "Handoff GeniusCapsuleV1 airgap scanning, packing, verification, and status.",
    "priority": 36,
    "tags": ("handoff-capsule", "genius-capsule", "airgap", "packaging"),
}

_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    ".ssh",
    ".aws",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
    "credentials",
    ".git/config",
)


def _validate_safe_path(
    raw_path: str | Path,
    repo_root: Path,
    *,
    allow_temp: bool = True,
) -> tuple[Path | None, str | None]:
    """Fail-closed path validation rejecting traversal and forbidden secret paths."""
    raw_str = str(raw_path).strip()
    if not raw_str:
        return None, "EMPTY_PATH"

    lowered = raw_str.replace("\\", "/").lower()
    for token in _FORBIDDEN_PATH_TOKENS:
        if token in lowered:
            return None, f"FORBIDDEN_SECRET_PATH:{token}"

    resolved_repo = repo_root.resolve()
    raw_candidate = Path(raw_str)
    is_relative = not raw_candidate.is_absolute()
    candidate = (resolved_repo / raw_candidate).resolve() if is_relative else raw_candidate.resolve()

    resolved_lower = str(candidate).replace("\\", "/").lower()
    for token in _FORBIDDEN_PATH_TOKENS:
        if token in resolved_lower:
            return None, f"FORBIDDEN_SECRET_PATH:{token}"

    allowed_roots = [resolved_repo]
    if allow_temp and not is_relative:
        allowed_roots.append(Path(tempfile.gettempdir()).resolve())

    for root in allowed_roots:
        try:
            candidate.relative_to(root)
            return candidate, None
        except ValueError:
            continue

    return None, f"PATH_TRAVERSAL_REJECTED:{raw_str}"


def _handle_status(repo_root: Path) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    capsules: list[str] = []
    cap_dir = ops_dir / "handoff_capsules"
    if cap_dir.is_dir():
        try:
            capsules.extend(sorted(p.name for p in cap_dir.iterdir() if p.is_file())[:25])
        except OSError:
            pass
    return {
        "ok": True,
        "organ": "handoff_capsule",
        "action": "status",
        "available": True,
        "status": "ready",
        "capsule_dir_present": cap_dir.is_dir(),
        "capsules": capsules,
        "repo_root": str(repo_root),
    }


def _handle_scan_airgap(args: dict[str, Any]) -> dict[str, Any]:
    if "payload" not in args:
        return {
            "ok": False,
            "organ": "handoff_capsule",
            "action": "scan_airgap",
            "clean": False,
            "error": "MISSING_PAYLOAD",
        }
    forbidden = args.get("forbidden_patterns") or ()
    clean, violations = scan_handoff_airgap(args["payload"], forbidden_patterns=tuple(forbidden))
    return {
        "ok": bool(clean),
        "organ": "handoff_capsule",
        "action": "scan_airgap",
        "clean": bool(clean),
        "violation_count": len(violations),
        "violations": list(violations),
    }


def _handle_pack(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    raw_output = args.get("output_path")
    resolved_output: Path | None = None
    if raw_output is not None:
        resolved_output, err = _validate_safe_path(str(raw_output), repo_root, allow_temp=True)
        if err is not None or resolved_output is None:
            return {
                "ok": False,
                "organ": "handoff_capsule",
                "action": "pack",
                "error": err or "INVALID_OUTPUT_PATH",
            }

    try:
        result = pack_handoff_capsule(
            source_repo=repo_root,
            output_path=resolved_output,
            title=str(args.get("title") or "Cross-Repo Handoff Capsule"),
            domain_pack=str(args.get("domain_pack") or "general"),
            publisher_id=str(args.get("publisher_id") or "local"),
            scope=str(args.get("scope") or "intra_repo"),
            scrub=bool(args.get("scrub", True)),
            fail_on_unsanitized=bool(args.get("fail_on_unsanitized", False)),
            forbidden_patterns=tuple(args.get("forbidden_patterns") or ()),
            artifacts_override=args.get("artifacts_override"),
        )
    except HandoffAirgapError as exc:
        return {
            "ok": False,
            "organ": "handoff_capsule",
            "action": "pack",
            "error": f"AIRGAP_VIOLATION:{exc}",
        }

    return {
        "ok": True,
        "organ": "handoff_capsule",
        "action": "pack",
        "capsule_id": result.capsule_id,
        "output_path": str(result.output_path) if result.output_path else None,
        "merkle_root": result.merkle_root,
        "redactions_count": result.redactions_count,
        "hygiene_clean": bool(getattr(result, "hygiene_clean", True)),
    }


def _handle_verify(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    raw_capsule = args.get("capsule_path")
    if not raw_capsule:
        return {
            "ok": False,
            "organ": "handoff_capsule",
            "action": "verify",
            "valid": False,
            "error": "MISSING_CAPSULE_PATH",
        }

    resolved_capsule, err = _validate_safe_path(str(raw_capsule), repo_root, allow_temp=True)
    if err is not None or resolved_capsule is None:
        return {
            "ok": False,
            "organ": "handoff_capsule",
            "action": "verify",
            "valid": False,
            "error": err or "INVALID_CAPSULE_PATH",
        }

    res = verify_handoff_capsule(
        resolved_capsule,
        require_signature=bool(args.get("require_signature", False)),
        forbidden_patterns=tuple(args.get("forbidden_patterns") or ()),
    )
    return {
        "ok": bool(res.valid),
        "organ": "handoff_capsule",
        "action": "verify",
        "valid": bool(res.valid),
        "status": res.status,
        "reasons": list(res.reasons),
        "violations": list(res.violations),
        "capsule_id": res.capsule_id,
        "merkle_root": res.merkle_root,
        "hygiene_clean": res.hygiene_clean,
    }


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch ``handoff_capsule`` organ actions: ``status``, ``scan_airgap``, ``pack``, ``verify``."""
    payload = args if isinstance(args, dict) else {}
    action = str(payload.get("action") or "status").strip().lower()
    if action == "status":
        return _handle_status(repo_root)
    if action == "scan_airgap":
        return _handle_scan_airgap(payload)
    if action == "pack":
        return _handle_pack(payload, repo_root)
    if action == "verify":
        return _handle_verify(payload, repo_root)
    return {
        "ok": False,
        "organ": "handoff_capsule",
        "action": action,
        "error": f"UNKNOWN_ACTION:{action}",
        "supported_actions": ["status", "scan_airgap", "pack", "verify"],
    }
