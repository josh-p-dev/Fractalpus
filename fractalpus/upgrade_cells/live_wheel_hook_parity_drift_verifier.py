"""Live post-upgrade parity drift verifier for wheel subpackages, hooks, and native binaries.

Pure Python 3.10+ stdlib (zero third-party runtime dependencies).
Cross-checks installed wheel subpackages, hook shims, Python interpreter versions,
and native binary unified manifests/digests via ``native_bin_parity``. Fail-closed
on any missing subpackage, hook shim drift, interpreter skew, stale native binary
epoch/version, or corrupted manifest, emitting a deterministic ``SHA-384`` receipt.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.native_bin_parity import (
    BinaryParityResult,
    detect_python_wheel_skew,
    sha256_file,
    verify_native_binary_parity,
)
from fractalpus.upgrade_cells.native_epoch_stamp_bridge import (
    compare_semver,
    parse_semver,
)

SCHEMA_VERSION = "fractalpus.live_wheel_hook_parity_drift_verifier.v1"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _compute_sha384(payload: Mapping[str, Any]) -> str:
    return hashlib.sha384(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HookShimSpec:
    """Expected contract for an installed hook shim."""

    name: str
    path: Path | str
    expected_version: str
    expected_sha256: str | None = None
    actual_version: str | None = None


@dataclass(frozen=True)
class ParityViolation:
    """Structured fail-closed parity drift violation."""

    code: str
    component: str
    detail: str
    expected: str = ""
    actual: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "component": self.component,
            "detail": self.detail,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class LiveParityDriftReport:
    """Immutable report with deterministic ``SHA-384`` drift receipt."""

    schema: str
    parity_ok: bool
    checked_at_utc: str
    expected_version: str
    expected_epoch: int | None
    violations: tuple[ParityViolation, ...]
    missing_subpackages: tuple[str, ...]
    drifted_hook_shims: tuple[str, ...]
    lagging_interpreters: tuple[str, ...]
    native_manifest_status: str
    native_binary_parity: dict[str, Any]
    digest_sha384: str

    @property
    def ok(self) -> bool:
        return self.parity_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "parity_ok": self.parity_ok,
            "ok": self.ok,
            "checked_at_utc": self.checked_at_utc,
            "expected_version": self.expected_version,
            "expected_epoch": self.expected_epoch,
            "violations": [v.to_dict() for v in self.violations],
            "missing_subpackages": list(self.missing_subpackages),
            "drifted_hook_shims": list(self.drifted_hook_shims),
            "lagging_interpreters": list(self.lagging_interpreters),
            "native_manifest_status": self.native_manifest_status,
            "native_binary_parity": dict(self.native_binary_parity),
            "digest_sha384": self.digest_sha384,
        }


def _check_wheel_subpackages(
    expected_subpackages: Sequence[str],
    present_subpackages: Sequence[str] | None,
    package_root: Path | str | None,
    violations: list[ParityViolation],
) -> list[str]:
    missing: list[str] = []
    expected_norm = sorted({s.strip().strip("/") for s in expected_subpackages if s.strip()})
    if not expected_norm:
        return missing

    if present_subpackages is not None:
        present_set = {s.strip().strip("/") for s in present_subpackages if s.strip()}
        for sub in expected_norm:
            if sub not in present_set:
                missing.append(sub)
    elif package_root is not None:
        root = Path(package_root)
        for sub in expected_norm:
            sub_dir = root / sub
            if not sub_dir.is_dir() or not (sub_dir / "__init__.py").is_file():
                missing.append(sub)
    else:
        missing.extend(expected_norm)

    if missing:
        violations.append(
            ParityViolation(
                code="WHEEL_SUBPACKAGE_MISSING",
                component="wheel_subpackages",
                detail=f"Missing required wheel subpackages: {', '.join(missing)}",
                expected=",".join(expected_norm),
                actual="missing:" + ",".join(missing),
            )
        )
    return sorted(missing)


def _check_hook_shims(
    hook_shims: Sequence[HookShimSpec],
    violations: list[ParityViolation],
) -> list[str]:
    drifted: list[str] = []
    for spec in hook_shims:
        shim_path = Path(spec.path)
        if not shim_path.is_file():
            drifted.append(spec.name)
            violations.append(
                ParityViolation(
                    code="HOOK_SHIM_MISSING",
                    component=f"hook_shim:{spec.name}",
                    detail=f"Hook shim file missing: {shim_path}",
                    expected=str(shim_path),
                    actual="missing",
                )
            )
            continue

        if spec.actual_version is not None:
            exp_ver = spec.expected_version.strip().lstrip("v")
            act_ver = spec.actual_version.strip().lstrip("v")
            if act_ver != exp_ver:
                drifted.append(spec.name)
                violations.append(
                    ParityViolation(
                        code="HOOK_SHIM_VERSION_DRIFT",
                        component=f"hook_shim:{spec.name}",
                        detail=f"Hook shim version mismatch for {spec.name}",
                        expected=exp_ver,
                        actual=act_ver,
                    )
                )

        if spec.expected_sha256 is not None:
            try:
                actual_sha = sha256_file(shim_path)
            except OSError as exc:
                drifted.append(spec.name)
                violations.append(
                    ParityViolation(
                        code="HOOK_SHIM_SHA256_MISMATCH",
                        component=f"hook_shim:{spec.name}",
                        detail=f"Failed to read hook shim {spec.name}: {exc}",
                        expected=spec.expected_sha256.lower(),
                        actual="unreadable",
                    )
                )
                continue
            expected_sha = spec.expected_sha256.lower()
            if actual_sha != expected_sha:
                drifted.append(spec.name)
                violations.append(
                    ParityViolation(
                        code="HOOK_SHIM_SHA256_MISMATCH",
                        component=f"hook_shim:{spec.name}",
                        detail=f"Hook shim SHA-256 drift for {spec.name}",
                        expected=expected_sha,
                        actual=actual_sha,
                    )
                )

    return sorted(set(drifted))


def _check_python_interpreters(
    interpreter_versions: Mapping[str, str],
    expected_version: str,
    violations: list[ParityViolation],
) -> list[str]:
    if not interpreter_versions:
        return []
    skew = detect_python_wheel_skew(interpreter_versions)
    lagging = list(skew.lagging_interpreters)
    if skew.skew_detected:
        violations.append(
            ParityViolation(
                code="PYTHON_INTERPRETER_SKEW",
                component="python_interpreters",
                detail=f"Lagging Python interpreters detected: {', '.join(lagging)}",
                expected=skew.reference_version,
                actual=",".join(f"{k}={interpreter_versions.get(k, '')}" for k in lagging),
            )
        )
    exp_parsed = parse_semver(expected_version)
    if exp_parsed is not None and skew.reference_version:
        ref_parsed = parse_semver(skew.reference_version)
        if ref_parsed is not None and compare_semver(ref_parsed, exp_parsed) != 0:
            violations.append(
                ParityViolation(
                    code="PYTHON_INTERPRETER_SKEW",
                    component="python_interpreters",
                    detail="Reference Python interpreter version differs from expected wheel version",
                    expected=expected_version.strip().lstrip("v"),
                    actual=skew.reference_version,
                )
            )
    return sorted(set(lagging))


def _check_native_manifest(
    manifest_path: Path | str | None,
    expected_version: str,
    expected_epoch: int | None,
    violations: list[ParityViolation],
) -> tuple[str, str | None]:
    if manifest_path is None:
        return ("skipped", None)

    path = Path(manifest_path)
    if not path.is_file():
        violations.append(
            ParityViolation(
                code="NATIVE_MANIFEST_MISSING",
                component="native_manifest",
                detail=f"Unified native manifest missing: {path}",
                expected=str(path),
                actual="missing",
            )
        )
        return ("missing", None)

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, ValueError, TypeError) as exc:
        violations.append(
            ParityViolation(
                code="NATIVE_MANIFEST_CORRUPT",
                component="native_manifest",
                detail=f"Failed to parse unified native manifest: {exc}",
                expected="valid_json_object",
                actual="corrupt",
            )
        )
        return ("corrupt", None)

    if not isinstance(data, dict):
        violations.append(
            ParityViolation(
                code="NATIVE_MANIFEST_CORRUPT",
                component="native_manifest",
                detail="Unified native manifest root must be a JSON object",
                expected="json_object",
                actual=type(data).__name__,
            )
        )
        return ("corrupt", None)

    manifest_version = data.get("version")
    manifest_sha256 = data.get("sha256")
    if not isinstance(manifest_version, str) or not manifest_version.strip():
        violations.append(
            ParityViolation(
                code="NATIVE_MANIFEST_CORRUPT",
                component="native_manifest",
                detail="Unified native manifest missing required 'version' field",
                expected="non_empty_semver",
                actual=repr(manifest_version),
            )
        )
        return ("corrupt", None)

    if not isinstance(manifest_sha256, str) or not manifest_sha256.strip():
        violations.append(
            ParityViolation(
                code="NATIVE_MANIFEST_CORRUPT",
                component="native_manifest",
                detail="Unified native manifest missing required 'sha256' field",
                expected="hex_sha256",
                actual=repr(manifest_sha256),
            )
        )
        return ("corrupt", None)

    exp_parsed = parse_semver(expected_version)
    man_parsed = parse_semver(manifest_version)
    if man_parsed is None or exp_parsed is None:
        violations.append(
            ParityViolation(
                code="NATIVE_VERSION_SKEW",
                component="native_manifest",
                detail="Invalid semver in native manifest or expected wheel version",
                expected=expected_version.strip().lstrip("v"),
                actual=manifest_version.strip().lstrip("v"),
            )
        )
    elif compare_semver(man_parsed, exp_parsed) != 0:
        violations.append(
            ParityViolation(
                code="NATIVE_VERSION_SKEW",
                component="native_manifest",
                detail="Native binary manifest version differs from Python wheel version",
                expected=expected_version.strip().lstrip("v"),
                actual=manifest_version.strip().lstrip("v"),
            )
        )

    if expected_epoch is not None:
        raw_epoch = data.get("epoch")
        if raw_epoch is None or int(raw_epoch) != int(expected_epoch):
            violations.append(
                ParityViolation(
                    code="NATIVE_EPOCH_MISMATCH",
                    component="native_manifest",
                    detail="Native binary manifest epoch does not match expected epoch",
                    expected=str(expected_epoch),
                    actual="missing" if raw_epoch is None else str(raw_epoch),
                )
            )

    return ("ok", manifest_sha256.strip().lower())


def _check_native_binaries(
    binary_paths: Sequence[Path | str],
    expected_sha256: str | None,
    violations: list[ParityViolation],
) -> dict[str, Any]:
    if not binary_paths:
        return {
            "checked": False,
            "in_parity": True,
            "expected_sha256": expected_sha256 or "",
            "mismatched_dirs": [],
            "missing_dirs": [],
        }

    result: BinaryParityResult = verify_native_binary_parity(
        binary_paths,
        expected_sha256=expected_sha256,
    )
    if result.missing_dirs:
        violations.append(
            ParityViolation(
                code="NATIVE_BINARY_MISSING",
                component="native_binaries",
                detail=f"Missing native binary in directories: {', '.join(result.missing_dirs)}",
                expected="present",
                actual=",".join(result.missing_dirs),
            )
        )
    if result.mismatched_dirs:
        violations.append(
            ParityViolation(
                code="NATIVE_BINARY_SHA256_MISMATCH",
                component="native_binaries",
                detail=f"Native binary SHA-256 mismatch in directories: {', '.join(result.mismatched_dirs)}",
                expected=result.expected_sha256,
                actual=",".join(result.mismatched_dirs),
            )
        )

    return {
        "checked": True,
        "in_parity": result.in_parity,
        "expected_sha256": result.expected_sha256,
        "mismatched_dirs": list(result.mismatched_dirs),
        "missing_dirs": list(result.missing_dirs),
    }


def verify_live_wheel_hook_parity_drift(
    *,
    expected_version: str,
    expected_epoch: int | None = None,
    expected_subpackages: Sequence[str] = (),
    present_subpackages: Sequence[str] | None = None,
    package_root: Path | str | None = None,
    hook_shims: Sequence[HookShimSpec] = (),
    interpreter_versions: Mapping[str, str] = (),  # type: ignore[assignment]
    manifest_path: Path | str | None = None,
    binary_paths: Sequence[Path | str] = (),
    expected_binary_sha256: str | None = None,
    checked_at_utc: str | None = None,
) -> LiveParityDriftReport:
    """Verify live post-upgrade parity across wheel subpackages, hooks, and native binaries."""
    timestamp = checked_at_utc if checked_at_utc is not None else _utc_now_iso()
    clean_version = expected_version.strip().lstrip("v")
    violations: list[ParityViolation] = []

    missing_subpackages = _check_wheel_subpackages(
        expected_subpackages,
        present_subpackages,
        package_root,
        violations,
    )
    drifted_hooks = _check_hook_shims(hook_shims, violations)
    lagging_interps = _check_python_interpreters(
        interpreter_versions or {},
        clean_version,
        violations,
    )
    manifest_status, manifest_sha = _check_native_manifest(
        manifest_path,
        clean_version,
        expected_epoch,
        violations,
    )
    effective_expected_sha = expected_binary_sha256 or manifest_sha
    bin_parity_summary = _check_native_binaries(
        binary_paths,
        effective_expected_sha,
        violations,
    )

    parity_ok = len(violations) == 0
    receipt_payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "parity_ok": parity_ok,
        "checked_at_utc": timestamp,
        "expected_version": clean_version,
        "expected_epoch": expected_epoch,
        "violations": [v.to_dict() for v in violations],
        "missing_subpackages": missing_subpackages,
        "drifted_hook_shims": drifted_hooks,
        "lagging_interpreters": lagging_interps,
        "native_manifest_status": manifest_status,
        "native_binary_parity": bin_parity_summary,
    }
    digest_sha384 = _compute_sha384(receipt_payload)

    return LiveParityDriftReport(
        schema=SCHEMA_VERSION,
        parity_ok=parity_ok,
        checked_at_utc=timestamp,
        expected_version=clean_version,
        expected_epoch=expected_epoch,
        violations=tuple(violations),
        missing_subpackages=tuple(missing_subpackages),
        drifted_hook_shims=tuple(drifted_hooks),
        lagging_interpreters=tuple(lagging_interps),
        native_manifest_status=manifest_status,
        native_binary_parity=bin_parity_summary,
        digest_sha384=digest_sha384,
    )


__all__ = [
    "SCHEMA_VERSION",
    "HookShimSpec",
    "LiveParityDriftReport",
    "ParityViolation",
    "verify_live_wheel_hook_parity_drift",
]
