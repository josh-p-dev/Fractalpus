"""Native PATH stub & binary shadowing audit cell.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
Auto-discovered by ``fractalpus.doctor_cells`` via ``CELL_CHECKS``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ._common import _make_check

CheckFn = Callable[..., dict[str, Any]]

CHECK_ID = "native.path_shadow"
MIN_STUB_BYTES = 1024

_NATIVE_NAMES: tuple[str, ...] = ("fractalpus-native.exe", "fractalpus-native")
_WRAPPER_NAMES: tuple[str, ...] = ("fractalpus.exe", "fractalpus")
_TARGET_NAMES: tuple[str, ...] = (*_NATIVE_NAMES, *_WRAPPER_NAMES)


def audit_native_path_shadow(
    path_env: str | None = None,
    *,
    min_stub_bytes: int = MIN_STUB_BYTES,
    local_bin_dir: Path | None = None,
    fix: bool = False,
    quarantine_dir: Path | None = None,
    size_threshold_bytes: int = 1024 * 1024,
    probe_version: bool = True,
    version_runner: Callable[[Path], str] | None = None,
) -> dict[str, Any]:
    """Scan ``PATH`` entries for stub ``fractalpus`` binaries and native PATH shadowing."""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    matches: list[dict[str, Any]] = []
    native_matches: list[dict[str, Any]] = []
    wrapper_matches: list[dict[str, Any]] = []
    disguised_search_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    for dir_index, raw_dir in enumerate(raw_path.split(os.pathsep)):
        if not raw_dir:
            continue
        directory = Path(raw_dir)
        norm_dir = str(directory).lower() if os.name == "nt" else str(directory)
        if norm_dir not in seen_dirs:
            seen_dirs.add(norm_dir)
            disguised_search_dirs.append(directory)
        if not directory.is_dir():
            continue
        for name in _TARGET_NAMES:
            candidate = directory / name
            if not candidate.is_file():
                continue
            try:
                size_bytes = candidate.stat().st_size
            except OSError:
                continue
            record: dict[str, Any] = {
                "path": str(candidate),
                "name": name,
                "dir": str(directory),
                "dir_index": dir_index,
                "size_bytes": size_bytes,
            }
            matches.append(record)
            if name in _NATIVE_NAMES:
                native_matches.append(record)
            else:
                wrapper_matches.append(record)

    if local_bin_dir is not None:
        lb_path = Path(local_bin_dir)
        lb_norm = str(lb_path).lower() if os.name == "nt" else str(lb_path)
        if lb_norm not in seen_dirs:
            seen_dirs.add(lb_norm)
            disguised_search_dirs.append(lb_path)

    stubs = [m for m in matches if m["size_bytes"] < min_stub_bytes]
    first_wrapper_idx = wrapper_matches[0]["dir_index"] if wrapper_matches else None
    shadowed = bool(
        first_wrapper_idx is not None
        and any(m["dir_index"] <= first_wrapper_idx for m in native_matches)
    )
    wrapper_dirs = {
        (m["dir"].lower() if os.name == "nt" else m["dir"]) for m in wrapper_matches
    }
    native_dirs = {
        (m["dir"].lower() if os.name == "nt" else m["dir"]) for m in native_matches
    }
    duplicate_wrappers = list(wrapper_matches) if len(wrapper_dirs) > 1 else []
    duplicate_natives = list(native_matches) if len(native_dirs) > 1 else []

    disguised: list[dict[str, Any]] = []
    eviction_result: dict[str, Any] | None = None
    try:
        from fractalpus.upgrade_cells.shadow_eviction import (
            detect_disguised_native_binaries,
            evict_disguised_native_binaries,
        )
    except Exception:  # noqa: BLE001
        detect_disguised_native_binaries = None
        evict_disguised_native_binaries = None

    if detect_disguised_native_binaries is not None:
        disguised = detect_disguised_native_binaries(
            disguised_search_dirs,
            size_threshold_bytes=size_threshold_bytes,
            probe_version=probe_version,
            version_runner=version_runner,
        )

    disguised_remaining = list(disguised)
    if disguised and fix and evict_disguised_native_binaries is not None:
        eviction_result = evict_disguised_native_binaries(
            disguised_search_dirs,
            quarantine_dir=quarantine_dir,
            size_threshold_bytes=size_threshold_bytes,
            probe_version=probe_version,
            version_runner=version_runner,
        )
        if eviction_result.get("ok") and not eviction_result.get("deferred"):
            disguised_remaining = []
        else:
            deferred_paths = {
                str(d.get("source") or "") for d in (eviction_result.get("deferred") or [])
            }
            disguised_remaining = [d for d in disguised if d.get("path") in deferred_paths]

    evidence: dict[str, Any] = {
        "matches": matches,
        "native_matches": native_matches,
        "wrapper_matches": wrapper_matches,
        "duplicate_wrappers": duplicate_wrappers,
        "duplicate_natives": duplicate_natives,
        "stubs": stubs,
        "shadowed": shadowed,
        "min_stub_bytes": min_stub_bytes,
        "disguised_native_binaries": disguised,
    }
    if eviction_result is not None:
        evidence["eviction_result"] = eviction_result

    if stubs or shadowed or disguised_remaining or duplicate_wrappers or duplicate_natives:
        symptoms: list[str] = []
        causes: list[str] = []
        remediations: list[str] = []
        if duplicate_wrappers:
            dup_wrapper_paths = ", ".join(m["path"] for m in duplicate_wrappers)
            symptoms.append(
                f"Detected {len(duplicate_wrappers)} duplicate fractalpus wrapper binaries on PATH "
                f"(PATH shadowing): {dup_wrapper_paths}"
            )
            causes.append(
                "Multiple fractalpus/fractalpus.exe executables across different PATH directories "
                "can shadow the active installation with an older or mismatched version."
            )
            remediations.append(
                "Remove stale duplicate fractalpus binaries or reorder PATH so only the intended "
                "fractalpus installation precedes others."
            )
        if duplicate_natives:
            dup_native_paths = ", ".join(m["path"] for m in duplicate_natives)
            symptoms.append(
                f"Detected {len(duplicate_natives)} duplicate fractalpus-native binaries on PATH "
                f"(PATH shadowing): {dup_native_paths}"
            )
            causes.append(
                "Multiple fractalpus-native executables across different PATH directories "
                "can cause version drift or shadow the upgraded native binary."
            )
            remediations.append(
                "Remove stale duplicate fractalpus-native binaries from secondary PATH directories."
            )
        if stubs:
            stub_paths = ", ".join(m["path"] for m in stubs)
            symptoms.append(
                f"Detected {len(stubs)} stub executable(s) smaller than {min_stub_bytes} bytes: "
                f"{stub_paths}"
            )
            causes.append(
                "Zero-byte or truncated stub binaries on PATH can intercept CLI invocations "
                "and fail at runtime."
            )
            remediations.append(
                "Remove any stale or truncated fractalpus/fractalpus-native stubs from PATH "
                "and ensure the intended fractalpus wrapper directory precedes fractalpus-native."
            )
        if shadowed:
            symptoms.append(
                "A fractalpus-native binary precedes or shares the directory of the first "
                "fractalpus wrapper on PATH."
            )
            causes.append(
                "Native binary precedence on PATH can shadow the Python fractalpus wrapper "
                "or route commands to an unintended executable."
            )
            if not stubs:
                remediations.append(
                    "Ensure the intended fractalpus wrapper directory precedes fractalpus-native on PATH."
                )
        if disguised_remaining:
            d_paths = ", ".join(m["path"] for m in disguised_remaining)
            symptoms.append(
                f"Detected {len(disguised_remaining)} disguised native binary/binaries under "
                f"wrapper name(s): {d_paths}"
            )
            causes.append(
                "A native binary placed at fractalpus(.exe) shadows the Python CLI wrapper "
                "and breaks subcommands such as board/bus."
            )
            remediations.append(
                "Run `fractalpus doctor --fix` to quarantine disguised native shadow binaries "
                "into an out-of-PATH backup directory."
            )
        return _make_check(
            CHECK_ID,
            severity="WARN",
            status="warn",
            fixable=bool(disguised_remaining),
            symptom=" ".join(symptoms),
            root_cause=" ".join(causes),
            evidence=evidence,
            remediation=" ".join(remediations),
        )

    evicted_count = len((eviction_result or {}).get("evicted") or [])
    if evicted_count:
        return _make_check(
            CHECK_ID,
            severity="INFO",
            status="ok",
            symptom=(
                f"Evicted {evicted_count} disguised native shadow binary/binaries to quarantine; "
                f"no stub binaries or PATH shadowing remain."
            ),
            evidence=evidence,
        )

    return _make_check(
        CHECK_ID,
        severity="INFO",
        status="ok",
        symptom=(
            f"No stub fractalpus binaries or native PATH shadowing detected "
            f"({len(matches)} match(es) scanned)."
        ),
        evidence=evidence,
    )


def fix_native_path_shadow(
    repo_root: Path | None = None,
    ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Remediate disguised native shadow binaries under ``fractalpus(.exe)``."""
    context = ctx or {}
    return audit_native_path_shadow(
        path_env=context.get("path_env"),
        min_stub_bytes=int(context.get("min_stub_bytes", MIN_STUB_BYTES)),
        local_bin_dir=context.get("local_bin_dir"),
        fix=True,
        quarantine_dir=context.get("quarantine_dir"),
        size_threshold_bytes=int(context.get("size_threshold_bytes", 1024 * 1024)),
        probe_version=bool(context.get("probe_version", True)),
        version_runner=context.get("version_runner"),
    )


def _check_native_path_shadow(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    return audit_native_path_shadow(
        path_env=ctx.get("path_env"),
        min_stub_bytes=int(ctx.get("min_stub_bytes", MIN_STUB_BYTES)),
        local_bin_dir=ctx.get("local_bin_dir"),
        fix=bool(ctx.get("fix", False)),
        quarantine_dir=ctx.get("quarantine_dir"),
        size_threshold_bytes=int(ctx.get("size_threshold_bytes", 1024 * 1024)),
        probe_version=bool(ctx.get("probe_version", True)),
        version_runner=ctx.get("version_runner"),
    )


CELL_CHECKS: dict[str, CheckFn] = {
    CHECK_ID: _check_native_path_shadow,
}

__all__ = [
    "CELL_CHECKS",
    "CHECK_ID",
    "MIN_STUB_BYTES",
    "audit_native_path_shadow",
    "fix_native_path_shadow",
]
