"""Public API for the Ouroboros 3-arena benchmark league package."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from . import ghost_studio_arena, hidden_physics_arena, oss_arena
from .ghost_studio_arena import build_ghost_studio_capsule
from .hidden_physics_arena import build_hidden_physics_capsule, run_two_wave_experiment
from .oss_arena import build_oss_arena_capsule

if TYPE_CHECKING:
    from . import league_runner
    from .league_runner import compute_evalue_contrast, run_3arena_league

ARM_IDS: tuple[str, ...] = (
    "A_cold_single_shot",
    "B_fractalpus_full",
    "C_static_prompt",
    "D_genius_capsule_transplant",
    "E_wiped_baseline",
)

_LAZY_LEAGUE_RUNNER_EXPORTS = frozenset(
    {"league_runner", "compute_evalue_contrast", "run_3arena_league"}
)

__all__ = [
    "ARM_IDS",
    "build_ghost_studio_capsule",
    "build_hidden_physics_capsule",
    "build_oss_arena_capsule",
    "compute_evalue_contrast",
    "ghost_studio_arena",
    "hidden_physics_arena",
    "league_runner",
    "oss_arena",
    "run_3arena_league",
    "run_two_wave_experiment",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY_LEAGUE_RUNNER_EXPORTS:
        _league_runner = importlib.import_module(f"{__name__}.league_runner")
        value: Any = (
            _league_runner if name == "league_runner" else getattr(_league_runner, name)
        )
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
