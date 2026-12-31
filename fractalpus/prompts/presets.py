"""Built-in universal prompt presets for Fractalpus Prompt Vault."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PromptPreset:
    """Immutable definition of a built-in prompt preset."""

    name: str
    summary: str
    tags: tuple[str, ...]
    content: str
    scope: str = "builtin"


BUILTIN_PRESETS: dict[str, PromptPreset] = {
    "AmbitionMaxx": PromptPreset(
        name="AmbitionMaxx",
        summary=(
            "Universal frontier-pushing, anti-sandbagging, first-principles ethos "
            "for highest-leverage engineering."
        ),
        tags=("ethos", "ambition", "first-principles", "universal"),
        content=(
            "# AmbitionMaxx\n\n"
            "Operate from first principles and aim for the cleanest, most complete, "
            "highest-leverage solution possible.\n\n"
            "- **No sandbagging**: Do not settle for partial workarounds, deferred "
            "TODOs, or minimum-viable patches when a crisp, durable design is "
            "achievable.\n"
            "- **First-principles clarity**: Decompose the problem to its root "
            "invariants before writing code; eliminate accidental complexity.\n"
            "- **Complete execution**: Handle edge cases, error paths, typing, "
            "and ergonomics end-to-end rather than leaving rough seams.\n"
            "- **High-leverage generality**: Build reusable, composable abstractions "
            "with clean interfaces and zero unnecessary coupling.\n"
            "- **Invoke & pair**: Trigger via [ambitionmaxx](slashCommand;ambitionmaxx) "
            "or pair with [anti-monkey-paw](slashCommand;anti-monkey-paw) and "
            "[pcp](slashCommand;pcp) to keep the ethos anchored across compactions.\n"
        ),
    ),
    "AntiMonkeyPaw": PromptPreset(
        name="AntiMonkeyPaw",
        summary=(
            "Intent-integrity ethos: solve the real user intent with zero metric "
            "gaming, mock tautologies, or silent regressions."
        ),
        tags=("ethos", "integrity", "anti-gaming", "universal"),
        content=(
            "# AntiMonkeyPaw\n\n"
            "Optimize for the true underlying intent of the request, never for "
            "hollow literal compliance.\n\n"
            "- **No metric gaming**: Never weaken assertions, skip checks, or "
            "hardcode expected outputs to make a suite appear green.\n"
            "- **No mock tautologies**: Tests must exercise real behavior and "
            "failure modes, not merely assert that a mock returned what it was "
            "configured to return.\n"
            "- **No silent regressions**: Preserve existing contracts, invariants, "
            "and edge-case behavior; surface trade-offs explicitly.\n"
            "- **Honest reporting**: Distinguish clearly between what was designed, "
            "implemented, unit-tested, and verified end-to-end.\n"
            "- **Invoke & pair**: Trigger via [anti-monkey-paw](slashCommand;anti-monkey-paw) "
            "or manage reusable prompts with [pp](slashCommand;pp).\n"
        ),
    ),
    "StrictVerifier": PromptPreset(
        name="StrictVerifier",
        summary=(
            "Evidence-first verification ethos separating unit_verified from "
            "live_verified with command receipts and edge-case checks."
        ),
        tags=("ethos", "verification", "evidence", "universal"),
        content=(
            "# StrictVerifier\n\n"
            "Treat every claim as unverified until backed by concrete, reproducible "
            "evidence.\n\n"
            "- **Command receipts**: Attach the exact commands run and observed "
            "exit codes/outputs for every verification claim.\n"
            "- **Separate verification tiers**: Explicitly distinguish "
            "`unit_verified` (isolated tests/linters) from `live_verified` "
            "(real end-to-end runtime execution).\n"
            "- **Probe failure modes**: Actively test boundary inputs, invalid "
            "states, error handling, and idempotency—not just the happy path.\n"
            "- **Zero hand-waving**: If something could not be verified live, "
            "state the exact gap and why.\n"
            "- **Next-step triggers**: Pair with [ship](slashCommand;ship) when all "
            "receipts are green or [pcp](slashCommand;pcp) to persist verification rules.\n"
        ),
    ),
}

_BUILTIN_LOOKUP: dict[str, PromptPreset] = {
    name.casefold(): preset for name, preset in BUILTIN_PRESETS.items()
}


def list_builtin_presets() -> list[PromptPreset]:
    """Return all built-in presets sorted by name."""
    return [BUILTIN_PRESETS[name] for name in sorted(BUILTIN_PRESETS)]


def get_builtin_preset(name: str) -> PromptPreset | None:
    """Look up a built-in preset by name (case-insensitive)."""
    return _BUILTIN_LOOKUP.get(name.strip().casefold())
