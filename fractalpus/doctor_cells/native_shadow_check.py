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
) -> dict[str, Any]:
    """Scan ``PATH`` entries for stub ``fractalpus`` binaries and native PATH shadowing."""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    matches: list[dict[str, Any]] = []
    native_matches: list[dict[str, Any]] = []
    wrapper_matches: list[dict[str, Any]] = []

    for dir_index, raw_dir in enumerate(raw_path.split(os.pathsep)):
        if not raw_dir:
            continue
        directory = Path(raw_dir)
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

    stubs = [m for m in matches if m["size_bytes"] < min_stub_bytes]
    first_wrapper_idx = wrapper_matches[0]["dir_index"] if wrapper_matches else None
    shadowed = bool(
        first_wrapper_idx is not None
        and any(m["dir_index"] <= first_wrapper_idx for m in native_matches)
    )

    evidence: dict[str, Any] = {
        "matches": matches,
        "native_matches": native_matches,
        "wrapper_matches": wrapper_matches,
        "stubs": stubs,
        "shadowed": shadowed,
        "min_stub_bytes": min_stub_bytes,
    }

    if stubs or shadowed:
        symptoms: list[str] = []
        causes: list[str] = []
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
        if shadowed:
            symptoms.append(
                "A fractalpus-native binary precedes or shares the directory of the first "
                "fractalpus wrapper on PATH."
            )
            causes.append(
                "Native binary precedence on PATH can shadow the Python fractalpus wrapper "
                "or route commands to an unintended executable."
            )
        return _make_check(
            CHECK_ID,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=" ".join(symptoms),
            root_cause=" ".join(causes),
            evidence=evidence,
            remediation=(
                "Remove any stale or truncated fractalpus/fractalpus-native stubs from PATH "
                "and ensure the intended fractalpus wrapper directory precedes fractalpus-native."
            ),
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


def _check_native_path_shadow(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    return audit_native_path_shadow(
        path_env=ctx.get("path_env"),
        min_stub_bytes=int(ctx.get("min_stub_bytes", MIN_STUB_BYTES)),
    )


CELL_CHECKS: dict[str, CheckFn] = {
    CHECK_ID: _check_native_path_shadow,
}

__all__ = ["CELL_CHECKS", "CHECK_ID", "MIN_STUB_BYTES", "audit_native_path_shadow"]
