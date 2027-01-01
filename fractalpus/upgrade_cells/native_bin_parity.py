"""4-way native binary parity, unified manifest writer, and Python wheel skew check."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[.\-+].*)?$")


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    match = _SEMVER_RE.match(version.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def sha256_file(path: Path | str) -> str:
    """Compute lowercase hex SHA256 digest of a file."""
    target = Path(path)
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class BinaryParityResult:
    """Outcome of verifying SHA256 parity across native binary directories."""

    in_parity: bool
    expected_sha256: str
    entries: dict[str, str]
    mismatched_dirs: tuple[str, ...]
    missing_dirs: tuple[str, ...]


def verify_native_binary_parity(
    binary_paths: Sequence[Path | str],
    *,
    expected_sha256: str | None = None,
) -> BinaryParityResult:
    """Verify that all target binary locations share an identical SHA256 digest."""
    if not binary_paths:
        raise ValueError("binary_paths must not be empty")

    entries: dict[str, str] = {}
    missing: list[str] = []
    reference = expected_sha256.lower() if expected_sha256 else ""

    for raw in binary_paths:
        path = Path(raw)
        dir_label = str(path.parent)
        if not path.is_file():
            missing.append(dir_label)
            continue
        digest = sha256_file(path)
        entries[dir_label] = digest
        if not reference:
            reference = digest

    mismatched = tuple(
        dir_label for dir_label, digest in entries.items() if digest != reference
    )
    in_parity = not missing and not mismatched and bool(reference)
    return BinaryParityResult(
        in_parity=in_parity,
        expected_sha256=reference,
        entries=entries,
        mismatched_dirs=mismatched,
        missing_dirs=tuple(missing),
    )


def write_unified_manifest(
    manifest_path: Path | str,
    *,
    binary_path: Path | str,
    version: str,
    binary_dirs: Sequence[Path | str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically write ``fractalpus-native-unified-manifest.json`` with real metadata."""
    clean_version = version.strip().lstrip("v")
    parsed = _parse_semver(clean_version)
    if parsed is None or parsed == (0, 0, 0):
        raise ValueError(
            f"Refusing to write placeholder or invalid manifest version: {version!r}"
        )

    bin_file = Path(binary_path)
    if not bin_file.is_file():
        raise FileNotFoundError(f"Native binary not found: {bin_file}")

    size_bytes = bin_file.stat().st_size
    if size_bytes <= 0:
        raise ValueError(f"Refusing to write zero-byte manifest entry for {bin_file}")

    digest = sha256_file(bin_file)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "version": clean_version,
        "size_bytes": size_bytes,
        "sha256": digest,
        "binary_name": bin_file.name,
        "binary_path": str(bin_file),
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    if binary_dirs is not None:
        parity = verify_native_binary_parity(binary_dirs, expected_sha256=digest)
        payload["parity_in_sync"] = parity.in_parity
        payload["parity_mismatched_dirs"] = list(parity.mismatched_dirs)
        payload["parity_missing_dirs"] = list(parity.missing_dirs)
    if extra:
        payload.update(extra)

    out_path = Path(manifest_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(f"{out_path.suffix}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, out_path)
    return payload


@dataclass(frozen=True)
class InterpreterSkewResult:
    """Outcome of checking installed package versions across Python interpreters."""

    skew_detected: bool
    reference_version: str
    reference_interpreter: str
    versions: dict[str, str]
    lagging_interpreters: tuple[str, ...]


def detect_python_wheel_skew(
    interpreter_versions: Mapping[str, str],
) -> InterpreterSkewResult:
    """Detect version skew across discovered Python interpreters."""
    if not interpreter_versions:
        return InterpreterSkewResult(
            skew_detected=False,
            reference_version="",
            reference_interpreter="",
            versions={},
            lagging_interpreters=(),
        )

    parsed_map: dict[str, tuple[int, int, int]] = {}
    for name, ver in interpreter_versions.items():
        parsed = _parse_semver(ver)
        if parsed is not None:
            parsed_map[name] = parsed

    if not parsed_map:
        return InterpreterSkewResult(
            skew_detected=False,
            reference_version="",
            reference_interpreter="",
            versions=dict(interpreter_versions),
            lagging_interpreters=(),
        )

    ref_interp = max(parsed_map, key=lambda name: parsed_map[name])
    ref_tuple = parsed_map[ref_interp]
    ref_version = interpreter_versions[ref_interp].strip().lstrip("v")

    lagging = tuple(
        sorted(name for name, ver_tuple in parsed_map.items() if ver_tuple < ref_tuple)
    )
    return InterpreterSkewResult(
        skew_detected=bool(lagging),
        reference_version=ref_version,
        reference_interpreter=ref_interp,
        versions={k: v.strip().lstrip("v") for k, v in interpreter_versions.items()},
        lagging_interpreters=lagging,
    )


def discover_and_check_python_skew(
    interpreters: Sequence[str] | None = None,
    *,
    package: str = "fractalpus",
) -> InterpreterSkewResult:
    """Query candidate Python executables for installed package version and check skew."""
    candidates = list(interpreters) if interpreters is not None else [sys.executable]
    discovered: dict[str, str] = {}
    probe = (
        f"import importlib.metadata as m; print(m.version({package!r}))"
    )
    for exe in candidates:
        try:
            proc = subprocess.run(
                [exe, "-c", probe],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except OSError:
            continue
        if proc.returncode == 0:
            ver = proc.stdout.strip()
            if ver:
                discovered[exe] = ver
    return detect_python_wheel_skew(discovered)


def verify_live_parity_drift(**kwargs: Any) -> Any:
    """Delegate live post-upgrade parity drift verification to ``live_wheel_hook_parity_drift_verifier``."""
    from fractalpus.upgrade_cells.live_wheel_hook_parity_drift_verifier import (
        verify_live_wheel_hook_parity_drift,
    )

    return verify_live_wheel_hook_parity_drift(**kwargs)
