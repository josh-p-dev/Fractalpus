"""Pure-stdlib autonomy-profile and feature-toggle picker for ``fractalpus init``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_AUTONOMY_PROFILE = "balanced"
DEFAULT_CONSERVATIVE_SLOTS = 2
VALID_ADHOC_MODES: tuple[str, ...] = ("off", "advisory", "enforce")
VALID_PARALLELISM_MODES: tuple[str, ...] = ("conservative", "unlimited")

_TOPOLOGY_PARALLELISM_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_workers_per_l2",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
)

AUTONOMY_PROFILES: dict[str, dict[str, Any]] = {
    "careful": {
        "description": (
            "Safe & quiet — cruise gear, conservative parallelism (default 2 slots), "
            "background automation & Ghost Hands OFF, adhoc interceptor ADVISORY."
        ),
        "gear": "cruise",
        "parallelism": "conservative",
        "max_slots": DEFAULT_CONSERVATIVE_SLOTS,
        "autopilot": False,
        "auto_upgrade": False,
        "release_train": False,
        "ghost_hands": False,
        "adhoc_mode": "advisory",
    },
    "balanced": {
        "description": (
            "Default — high gear, unlimited disjoint fan-out, Ghost Hands ON, "
            "advisory adhoc interceptor, background automation OFF."
        ),
        "gear": "high",
        "parallelism": "unlimited",
        "max_slots": None,
        "autopilot": False,
        "auto_upgrade": False,
        "release_train": False,
        "ghost_hands": True,
        "adhoc_mode": "advisory",
    },
    "high": {
        "description": (
            "Proactive — high gear, unlimited fan-out, autopilot, Ghost Hands, "
            "SmartScript sharing, native hooks & auto-upgrade (canary rollback) ON, "
            "adhoc interceptor ENFORCE."
        ),
        "gear": "high",
        "parallelism": "unlimited",
        "max_slots": None,
        "autopilot": True,
        "auto_upgrade": True,
        "release_train": False,
        "ghost_hands": True,
        "adhoc_mode": "enforce",
    },
    "ultra-aggro": {
        "description": (
            "Full fan-out autopilot — overdrive gear, unlimited fan-out, autopilot / "
            "auto-upgrade (canary rollback) / release-train / Ghost Hands / "
            "SmartScript sharing / native hooks ON, adhoc interceptor ENFORCE."
        ),
        "gear": "overdrive",
        "parallelism": "unlimited",
        "max_slots": None,
        "autopilot": True,
        "auto_upgrade": True,
        "release_train": True,
        "ghost_hands": True,
        "adhoc_mode": "enforce",
    },
}

_PROFILE_ORDER: tuple[str, ...] = tuple(AUTONOMY_PROFILES.keys())


@dataclass(frozen=True)
class AutonomySelection:
    """Resolved autonomy profile and feature toggles for ``.ops/fractalpus.json``."""

    profile: str
    gear: str
    parallelism: str
    max_slots: int | None
    autopilot: bool
    auto_upgrade: bool
    release_train: bool
    ghost_hands: bool
    adhoc_mode: str


def resolve_autonomy_selection(
    profile: str = DEFAULT_AUTONOMY_PROFILE,
    *,
    autopilot: bool | None = None,
    auto_upgrade: bool | None = None,
    release_train: bool | None = None,
    ghost_hands: bool | None = None,
    adhoc_mode: str | None = None,
    max_slots: int | None = None,
) -> AutonomySelection:
    """Resolve an ``AutonomySelection`` from a profile preset plus optional overrides."""
    norm_profile = str(profile or DEFAULT_AUTONOMY_PROFILE).strip().lower()
    preset = AUTONOMY_PROFILES.get(norm_profile)
    if preset is None:
        valid = ", ".join(_PROFILE_ORDER)
        raise ValueError(f"Unknown autonomy profile {profile!r}; expected one of: {valid}")

    resolved_adhoc = str(preset["adhoc_mode"] if adhoc_mode is None else adhoc_mode).strip().lower()
    if resolved_adhoc not in VALID_ADHOC_MODES:
        valid_modes = ", ".join(VALID_ADHOC_MODES)
        raise ValueError(
            f"Invalid adhoc_interceptor mode {adhoc_mode!r}; expected one of: {valid_modes}"
        )

    resolved_parallelism = str(preset["parallelism"])
    resolved_slots: int | None = preset["max_slots"]
    if max_slots is not None:
        if isinstance(max_slots, bool) or int(max_slots) <= 0:
            raise ValueError(f"max_slots must be a positive integer or None, got {max_slots!r}")
        resolved_parallelism = "conservative"
        resolved_slots = int(max_slots)

    return AutonomySelection(
        profile=norm_profile,
        gear=str(preset["gear"]),
        parallelism=resolved_parallelism,
        max_slots=resolved_slots,
        autopilot=bool(preset["autopilot"] if autopilot is None else autopilot),
        auto_upgrade=bool(preset["auto_upgrade"] if auto_upgrade is None else auto_upgrade),
        release_train=bool(preset["release_train"] if release_train is None else release_train),
        ghost_hands=bool(preset["ghost_hands"] if ghost_hands is None else ghost_hands),
        adhoc_mode=resolved_adhoc,
    )


def _default_prompt(label: str, default: str = "") -> str:
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    try:
        answer = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return default
    cleaned = answer.strip()
    return cleaned if cleaned else default


def _parse_profile_answer(raw: str, default: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if cleaned in AUTONOMY_PROFILES:
        return cleaned
    if cleaned.isdigit():
        idx = int(cleaned) - 1
        if 0 <= idx < len(_PROFILE_ORDER):
            return _PROFILE_ORDER[idx]
    return default


def _parse_bool_answer(raw: str, default: bool) -> bool:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if cleaned in ("y", "yes", "on", "true", "1"):
        return True
    if cleaned in ("n", "no", "off", "false", "0"):
        return False
    return default


def _parse_slots_answer(raw: str, default_slots: int | None) -> tuple[str, int | None]:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        if default_slots is None:
            return "unlimited", None
        return "conservative", default_slots
    if cleaned in ("unlimited", "none", "null", "inf", "0"):
        return "unlimited", None
    try:
        parsed = int(cleaned)
    except ValueError:
        if default_slots is None:
            return "unlimited", None
        return "conservative", default_slots
    if parsed <= 0:
        return "unlimited", None
    return "conservative", parsed


def _parse_adhoc_answer(raw: str, default: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if cleaned in VALID_ADHOC_MODES:
        return cleaned
    return default


def run_interactive_autonomy_picker(
    initial: AutonomySelection | None = None,
    prompt_fn: Callable[[str, str], str] | None = None,
    output_fn: Callable[[str], Any] = print,
) -> AutonomySelection:
    """Interactively select an autonomy profile and optional per-toggle overrides."""
    ask = prompt_fn or _default_prompt
    base = initial if initial is not None else resolve_autonomy_selection(DEFAULT_AUTONOMY_PROFILE)

    output_fn("\nSelect autonomy profile:")
    for idx, name in enumerate(_PROFILE_ORDER, start=1):
        marker = " (default)" if name == base.profile else ""
        desc = AUTONOMY_PROFILES[name]["description"]
        output_fn(f"  {idx}. {name}{marker} — {desc}")

    raw_profile = ask("Autonomy profile (1-4 or name)", base.profile)
    chosen_profile = _parse_profile_answer(raw_profile, base.profile)

    if initial is not None and chosen_profile == initial.profile:
        selection = initial
    else:
        selection = resolve_autonomy_selection(chosen_profile)

    parallelism = selection.parallelism
    max_slots = selection.max_slots
    if chosen_profile == "careful":
        default_slot_label = (
            "unlimited"
            if parallelism == "unlimited" or max_slots is None
            else str(max_slots)
        )
        raw_slots = ask(
            "Conservative max parallel slots (positive integer or 'unlimited')",
            default_slot_label,
        )
        parallelism, max_slots = _parse_slots_answer(raw_slots, max_slots)

    raw_custom = ask("Customize individual toggles? [y/N]", "n")
    wants_custom = str(raw_custom or "").strip().lower() in ("y", "yes")

    autopilot = selection.autopilot
    auto_upgrade = selection.auto_upgrade
    release_train = selection.release_train
    ghost_hands = selection.ghost_hands
    adhoc_mode = selection.adhoc_mode

    if wants_custom:
        autopilot = _parse_bool_answer(
            ask(
                "autopilot (background rescue/merge/CI automation) [on/off]",
                "on" if autopilot else "off",
            ),
            autopilot,
        )
        auto_upgrade = _parse_bool_answer(
            ask(
                "auto_upgrade (background package updates) [on/off]",
                "on" if auto_upgrade else "off",
            ),
            auto_upgrade,
        )
        release_train = _parse_bool_answer(
            ask(
                "release_train (continuous micro-releases) [on/off]",
                "on" if release_train else "off",
            ),
            release_train,
        )
        ghost_hands = _parse_bool_answer(
            ask(
                "ghost_hands (browser & desktop automation) [on/off]",
                "on" if ghost_hands else "off",
            ),
            ghost_hands,
        )
        adhoc_mode = _parse_adhoc_answer(
            ask(
                "adhoc_interceptor (off/advisory/enforce)",
                adhoc_mode,
            ),
            adhoc_mode,
        )

    return AutonomySelection(
        profile=chosen_profile,
        gear=selection.gear,
        parallelism=parallelism,
        max_slots=max_slots,
        autopilot=autopilot,
        auto_upgrade=auto_upgrade,
        release_train=release_train,
        ghost_hands=ghost_hands,
        adhoc_mode=adhoc_mode,
    )


def format_autonomy_summary(selection: AutonomySelection) -> str:
    """Format a concise human-readable summary of the resolved autonomy configuration."""
    def _state(flag: bool) -> str:
        return "ON" if flag else "OFF"

    if selection.parallelism == "unlimited" or selection.max_slots is None:
        par_label = "unlimited"
    else:
        par_label = f"conservative (max_slots={selection.max_slots})"

    lines = [
        f"[Autonomy Profile] {selection.profile} (gear={selection.gear}, parallelism={par_label})",
        (
            f"  toggles: autopilot={_state(selection.autopilot)} | "
            f"auto_upgrade={_state(selection.auto_upgrade)} | "
            f"release_train={_state(selection.release_train)} | "
            f"ghost_hands={_state(selection.ghost_hands)} | "
            f"adhoc_interceptor={selection.adhoc_mode}"
        ),
    ]
    return "\n".join(lines)


def _copy_dict_section(cfg: dict[str, Any], key: str) -> dict[str, Any]:
    existing = cfg.get(key)
    return dict(existing) if isinstance(existing, dict) else {}


def apply_autonomy_selection(
    cfg: dict[str, Any],
    selection: AutonomySelection,
    *,
    user_config_path: str | Any | None = None,
) -> dict[str, Any]:
    """Merge ``selection`` into ``cfg`` while preserving schema-valid keys."""
    from fractalpus.onboarding_cells.profile_activation import (
        activate_profile_capabilities,
        has_explicit_user_opt_out,
    )

    out = dict(cfg)
    out["autonomy_profile"] = selection.profile

    gear_state = _copy_dict_section(out, "gear_state")
    gear_state["default"] = selection.gear
    gear_state["active_gear"] = selection.gear
    out["gear_state"] = gear_state

    slot_val: int | None
    if selection.parallelism == "unlimited":
        slot_val = None
    else:
        slot_val = int(selection.max_slots) if selection.max_slots is not None else DEFAULT_CONSERVATIVE_SLOTS

    topology = _copy_dict_section(out, "topology")
    for key in _TOPOLOGY_PARALLELISM_KEYS:
        topology[key] = slot_val
    out["topology"] = topology

    planning = _copy_dict_section(out, "planning")
    planning["default_max_l2_per_l1"] = slot_val
    out["planning"] = planning

    autopilot = _copy_dict_section(out, "autopilot")
    autopilot["enabled"] = bool(selection.autopilot)
    out["autopilot"] = autopilot

    auto_upgrade = _copy_dict_section(out, "auto_upgrade")
    au_opted_out = has_explicit_user_opt_out(out, "auto_upgrade", user_config_path=user_config_path)
    auto_upgrade["enabled"] = False if au_opted_out else bool(selection.auto_upgrade)
    auto_upgrade["verify_canary"] = True
    auto_upgrade["rollback_on_failure"] = True
    out["auto_upgrade"] = auto_upgrade

    release_train = _copy_dict_section(out, "release_train")
    release_train["enabled"] = bool(selection.release_train)
    out["release_train"] = release_train

    ghost_hands = _copy_dict_section(out, "ghost_hands")
    ghost_hands["enabled"] = bool(selection.ghost_hands)
    out["ghost_hands"] = ghost_hands

    ghost_hands = _copy_dict_section(out, "ghost_hands")
    ghost_hands["enabled"] = bool(selection.ghost_hands)
    out["ghost_hands"] = ghost_hands

    out, _activations = activate_profile_capabilities(
        out,
        profile=selection.profile,
        user_config_path=user_config_path,
        explicit_overrides={
            "adhoc_mode": selection.adhoc_mode,
            "auto_upgrade": False if au_opted_out else bool(selection.auto_upgrade),
        },
    )
    return out
