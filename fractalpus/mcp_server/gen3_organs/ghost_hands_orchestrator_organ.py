"""Gen-3 organ cell: ``ghost_hands_orchestrator`` — safety walls & multi-agent orchestration."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.orchestrator import (
    compute_headroom_budget,
    dispatch_orchestrator,
)
from fractalpus.ghost_hands.safety_walls import (
    FIVE_IMMUTABLE_HARD_WALLS,
    INPUT_PURITY_EXIT_CODE,
    PrivatePathViolationError,
    SafetyWallGate,
    validate_private_capture_path,
    verify_input_purity,
)

ORGAN_META: dict[str, Any] = {
    "name": "ghost_hands_orchestrator",
    "description": "Unified Ghost Hands multi-agent orchestrator, 5 hard safety walls, input purity & privacy rail organ",
    "priority": 53,
    "tags": ("ghost_hands", "orchestrator", "safety_walls"),
}

_ORCH_ACTIONS = frozenset({"status", "headroom", "budget", "compute-headroom", "run"})


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dispatch Ghost Hands orchestrator and safety-wall actions."""
    action = str(args.get("action", "status") or "status").strip().lower()

    if action in _ORCH_ACTIONS:
        result = dispatch_orchestrator(
            action,
            repo_root=str(repo_root),
            tasks=args.get("tasks") or (),
            output_path=args.get("output_path"),
            ram_per_agent_mb=args.get("ram_per_agent_mb", 256.0),
            free_ram_reserve_mb=args.get("free_ram_reserve_mb", 512.0),
        )
        return {
            **result,
            "organ": ORGAN_META["name"],
            "immutable_hard_walls": list(FIVE_IMMUTABLE_HARD_WALLS),
            "repo_root": str(repo_root),
        }

    if action == "evaluate-safety":
        gate = SafetyWallGate(repo_root=repo_root)
        decision = gate.evaluate(
            str(args.get("intent") or args.get("ui_action") or ""),
            str(args.get("target") or ""),
            surface=str(args.get("surface") or "browser"),
            context=args.get("context") if isinstance(args.get("context"), dict) else None,
        )
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "evaluate-safety",
            "decision": decision.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "verify-purity":
        receipt = args.get("receipt")
        verdict = verify_input_purity(receipt)
        return {
            "ok": verdict.ok,
            "organ": ORGAN_META["name"],
            "action": "verify-purity",
            "input_purity_exit_code": INPUT_PURITY_EXIT_CODE,
            "verdict": verdict.to_dict(),
            "repo_root": str(repo_root),
        }

    if action == "validate-capture-path":
        raw_path = args.get("path")
        if not raw_path:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "validate-capture-path",
                "error": "Missing required 'path' argument",
                "repo_root": str(repo_root),
            }
        try:
            resolved = validate_private_capture_path(raw_path, repo_root=repo_root)
        except (PrivatePathViolationError, ValueError, OSError) as exc:
            return {
                "ok": False,
                "organ": ORGAN_META["name"],
                "action": "validate-capture-path",
                "error": str(exc),
                "repo_root": str(repo_root),
            }
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "validate-capture-path",
            "validated_path": str(resolved),
            "repo_root": str(repo_root),
        }

    if action == "safety-summary":
        gate = SafetyWallGate(repo_root=repo_root)
        return {
            "ok": True,
            "organ": ORGAN_META["name"],
            "action": "safety-summary",
            "safety": gate.summary(),
            "headroom_budget": compute_headroom_budget(),
            "repo_root": str(repo_root),
        }

    return {
        "ok": False,
        "organ": ORGAN_META["name"],
        "error": f"Unknown ghost_hands_orchestrator action: {action!r}",
        "repo_root": str(repo_root),
    }
