"""Living MCP parity verifier for Wave-4C drop-in Gen-3 organs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.mcp_server.discovery import discover_gen3_organs

REQUIRED_WAVE4_ORGANS: tuple[str, ...] = (
    "truth_check",
    "handoff_capsule",
)


def verify_wave4_mcp_parity(organs_dir: Path | None = None) -> dict[str, Any]:
    """Verify live dynamic discovery of Wave-4C Gen-3 MCP organs with zero errors."""
    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(organs_dir=organs_dir, record_errors=errors)
    discovered_names = [str(o["name"]) for o in organs]
    missing = [name for name in REQUIRED_WAVE4_ORGANS if name not in discovered_names]
    ok = len(missing) == 0 and len(errors) == 0
    return {
        "schema_version": "Wave4McpParityReceiptV1",
        "ok": ok,
        "required_organs": list(REQUIRED_WAVE4_ORGANS),
        "discovered_organs": discovered_names,
        "missing_organs": missing,
        "discovery_errors": errors,
        "total_organs_discovered": len(organs),
    }


__all__ = [
    "REQUIRED_WAVE4_ORGANS",
    "verify_wave4_mcp_parity",
]
