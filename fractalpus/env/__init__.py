"""Environment helpers for Fractalpus (PowerShell ``-NoProfile`` and profile guard)."""

from fractalpus.env.powershell_profile_guard import (
    GUARD_BODY,
    GUARD_END_MARKER,
    GUARD_START_MARKER,
    GUARD_VERSION,
    apply_profile_guard,
    benchmark_noprofile_vs_profile,
    build_powershell_argv,
    build_powershell_env,
    check_profile,
    revert_profile_guard,
)

__all__ = [
    "GUARD_BODY",
    "GUARD_END_MARKER",
    "GUARD_START_MARKER",
    "GUARD_VERSION",
    "apply_profile_guard",
    "benchmark_noprofile_vs_profile",
    "build_powershell_argv",
    "build_powershell_env",
    "check_profile",
    "revert_profile_guard",
]
