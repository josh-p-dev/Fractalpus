"""EY-2 (#8873) End-to-End Release-to-Upgrade Certification Crucible.

Pure Python 3.10+ stdlib offline pipeline verifying:
1. release_checksums   - synthetic wheel build + dual SHA256SUMS / SHA384SUMS
2. wheel_verify        - real SHA-256 / SHA-384 + zip integrity fail-closed gate
3. isolated_import     - real ``python -I`` subprocess import verification
4. lockfile_sync       - BOM-less UTF-8 ``.ops/fractalpus.lock.json`` + BOM rejection
5. upgrade_state_sync  - BOM-less UTF-8 ``auto_upgrade_state.json`` + BOM rejection
6. census_gate         - 9/9 certification census check gate
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.crucibles.upgrade_rollback_crucible import (
    UpgradeRollbackReceipt,
    run_upgrade_rollback_crucible,
)

UTF8_BOM = b"\xef\xbb\xbf"
SYNTHETIC_PKG_NAME = "ey2_cert_pkg"
SYNTHETIC_MARKER = "ey2-release-to-upgrade-ok"
STAGE_ORDER: tuple[str, ...] = (
    "release_checksums",
    "wheel_verify",
    "isolated_import",
    "lockfile_sync",
    "upgrade_state_sync",
    "census_gate",
)


@dataclass
class StageResult:
    """Single stage outcome in the EY-2 crucible."""

    name: str
    passed: bool
    detail: str
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
        }


@dataclass
class CensusCheck:
    """Single certification census check."""

    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass
class CrucibleReceipt:
    """Structured receipt emitted by ``run_release_to_upgrade_crucible``."""

    release_tag: str
    version: str
    wheel_path: str
    sha256: str
    sha384: str
    stages: list[StageResult] = field(default_factory=list)
    census_checks: list[CensusCheck] = field(default_factory=list)
    census_passed: int = 0
    census_total: int = 9
    failed_stage: str | None = None
    all_passed: bool = False
    exit_code: int = 1
    completed_utc: str = ""
    schema_version: str = "1.0"
    rollback_receipt: UpgradeRollbackReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "release_tag": self.release_tag,
            "version": self.version,
            "wheel_path": self.wheel_path,
            "sha256": self.sha256,
            "sha384": self.sha384,
            "stages": [stage.to_dict() for stage in self.stages],
            "census_checks": [check.to_dict() for check in self.census_checks],
            "census_passed": self.census_passed,
            "census_total": self.census_total,
            "failed_stage": self.failed_stage,
            "all_passed": self.all_passed,
            "exit_code": self.exit_code,
            "completed_utc": self.completed_utc,
        }
        if self.rollback_receipt is not None:
            payload["rollback_receipt"] = self.rollback_receipt.to_dict()
        return payload


def _digest_bytes(data: bytes) -> tuple[str, str]:
    return hashlib.sha256(data).hexdigest(), hashlib.sha384(data).hexdigest()


def _record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={encoded}"


def _write_bom_free_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    path.write_bytes(text.encode("utf-8"))


def _read_strict_bom_free_json(path: Path) -> tuple[dict[str, Any] | None, bool, str]:
    """Return ``(payload, bom_free, error_detail)``."""
    if not path.is_file():
        return None, False, f"missing file: {path.name}"
    raw = path.read_bytes()
    if raw.startswith(UTF8_BOM):
        return None, False, f"utf-8 BOM rejected in {path.name}"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, True, f"invalid JSON in {path.name}: {exc}"
    if not isinstance(parsed, dict):
        return None, True, f"expected JSON object in {path.name}"
    return parsed, True, "ok"


def _parse_sums_file(path: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not path.is_file():
        return mapping
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) == 2:
            digest, filename = parts[0].strip().lower(), parts[1].strip().lstrip("*")
            mapping[filename] = digest
    return mapping


def _build_synthetic_wheel(dist_dir: Path, version: str) -> tuple[Path, str, str]:
    dist_dir.mkdir(parents=True, exist_ok=True)
    dist_ver = version.replace("-", "_")
    wheel_name = f"{SYNTHETIC_PKG_NAME}-{dist_ver}-py3-none-any.whl"
    wheel_path = dist_dir / wheel_name
    dist_info = f"{SYNTHETIC_PKG_NAME}-{dist_ver}.dist-info"

    init_bytes = (
        f'"""Synthetic EY-2 certification package."""\n'
        f'__version__ = {version!r}\n'
        f'CERT_MARKER = {SYNTHETIC_MARKER!r}\n'
    ).encode()
    metadata_bytes = (
        f"Metadata-Version: 2.1\n"
        f"Name: {SYNTHETIC_PKG_NAME}\n"
        f"Version: {version}\n"
        f"Summary: Synthetic wheel for EY-2 release-to-upgrade certification\n"
    ).encode()
    wheel_meta_bytes = (
        b"Wheel-Version: 1.0\n"
        b"Generator: ey2-release-to-upgrade-crucible\n"
        b"Root-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )

    entries: list[tuple[str, bytes]] = [
        (f"{SYNTHETIC_PKG_NAME}/__init__.py", init_bytes),
        (f"{dist_info}/METADATA", metadata_bytes),
        (f"{dist_info}/WHEEL", wheel_meta_bytes),
    ]
    record_lines = [
        f"{arcname},{_record_hash(payload)},{len(payload)}" for arcname, payload in entries
    ]
    record_lines.append(f"{dist_info}/RECORD,,")
    record_bytes = ("\n".join(record_lines) + "\n").encode("utf-8")
    entries.append((f"{dist_info}/RECORD", record_bytes))

    with zipfile.ZipFile(wheel_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload in entries:
            zf.writestr(arcname, payload)

    sha256, sha384 = _digest_bytes(wheel_path.read_bytes())
    (dist_dir / "SHA256SUMS").write_bytes(f"{sha256}  {wheel_name}\n".encode())
    (dist_dir / "SHA384SUMS").write_bytes(f"{sha384}  {wheel_name}\n".encode())
    return wheel_path, sha256, sha384


def _run_isolated_import_probe(wheel_path: Path, unpack_dir: Path, version: str) -> tuple[bool, str]:
    unpack_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path, mode="r") as zf:
        zf.extractall(unpack_dir)

    probe_code = (
        "import json, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        f"import {SYNTHETIC_PKG_NAME} as pkg; "
        "print(json.dumps({'version': pkg.__version__, 'marker': pkg.CERT_MARKER}))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe_code, str(unpack_dir)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return False, f"isolated import exited {proc.returncode}: {err}"
    try:
        payload = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        return False, f"isolated import returned invalid JSON: {exc}"
    if payload.get("version") != version or payload.get("marker") != SYNTHETIC_MARKER:
        return False, f"isolated import payload mismatch: {payload}"
    return True, f"imported {SYNTHETIC_PKG_NAME}=={version} cleanly via python -I"


def _build_census_checks(flags: dict[str, bool], version_parity_detail: str) -> list[CensusCheck]:
    return [
        CensusCheck("archive_valid", flags["archive_valid"], "wheel zip integrity check"),
        CensusCheck("sha256_match", flags["sha256_match"], "SHA256SUMS match"),
        CensusCheck("sha384_match", flags["sha384_match"], "SHA384SUMS match"),
        CensusCheck("isolated_import_ok", flags["isolated_import_ok"], "python -I import probe"),
        CensusCheck("lockfile_bom_free", flags["lockfile_bom_free"], "lockfile UTF-8 BOM absent"),
        CensusCheck("lockfile_schema_ok", flags["lockfile_schema_ok"], "lockfile schema & digests"),
        CensusCheck(
            "upgrade_state_bom_free",
            flags["upgrade_state_bom_free"],
            "upgrade state UTF-8 BOM absent",
        ),
        CensusCheck(
            "upgrade_state_schema_ok",
            flags["upgrade_state_schema_ok"],
            "upgrade state schema & digests",
        ),
        CensusCheck("version_parity", flags["version_parity"], version_parity_detail),
    ]


def run_release_to_upgrade_crucible(
    sandbox_dir: Path,
    *,
    version: str = "0.0.0-cert.1",
    tag: str | None = None,
    post_stage_hook: Callable[[str, Path], None] | None = None,
    include_rollback_crucible: bool = False,
) -> CrucibleReceipt:
    """Execute the 6-stage offline EY-2 release-to-upgrade certification crucible."""
    sandbox = Path(sandbox_dir).resolve()
    sandbox.mkdir(parents=True, exist_ok=True)
    release_tag = tag or f"v{version}"
    dist_dir = sandbox / "dist"
    unpack_dir = sandbox / "isolated_site"
    lockfile_path = sandbox / ".ops" / "fractalpus.lock.json"
    upgrade_state_path = sandbox / "auto_upgrade_state.json"

    stages: list[StageResult] = []
    failed_stage: str | None = None
    wheel_path = dist_dir / f"{SYNTHETIC_PKG_NAME}-{version.replace('-', '_')}-py3-none-any.whl"
    sha256 = ""
    sha384 = ""

    flags: dict[str, bool] = {
        "archive_valid": False,
        "sha256_match": False,
        "sha384_match": False,
        "isolated_import_ok": False,
        "lockfile_bom_free": False,
        "lockfile_schema_ok": False,
        "upgrade_state_bom_free": False,
        "upgrade_state_schema_ok": False,
        "version_parity": False,
    }
    lock_version: str | None = None
    state_version: str | None = None
    rollback_receipt: UpgradeRollbackReceipt | None = None

    def _finish(census_checks: list[CensusCheck]) -> CrucibleReceipt:
        passed_count = sum(1 for item in census_checks if item.passed)
        total_count = len(census_checks)
        all_ok = failed_stage is None and passed_count == total_count
        return CrucibleReceipt(
            release_tag=release_tag,
            version=version,
            wheel_path=str(wheel_path),
            sha256=sha256,
            sha384=sha384,
            stages=stages,
            census_checks=census_checks,
            census_passed=passed_count,
            census_total=total_count,
            failed_stage=failed_stage,
            all_passed=all_ok,
            exit_code=0 if all_ok else 1,
            completed_utc=datetime.now(timezone.utc).isoformat(),
            rollback_receipt=rollback_receipt,
        )

    # Stage 1: release_checksums
    t0 = time.monotonic()
    try:
        wheel_path, sha256, sha384 = _build_synthetic_wheel(dist_dir, version)
        stages.append(
            StageResult(
                "release_checksums",
                True,
                f"built {wheel_path.name} and dual SHA256SUMS/SHA384SUMS",
                int((time.monotonic() - t0) * 1000),
            )
        )
    except OSError as exc:
        failed_stage = "release_checksums"
        stages.append(
            StageResult(
                "release_checksums",
                False,
                f"failed to build synthetic release: {exc}",
                int((time.monotonic() - t0) * 1000),
            )
        )
        return _finish(_build_census_checks(flags, "release_checksums failed"))

    if post_stage_hook is not None:
        post_stage_hook("release_checksums", sandbox)

    # Stage 2: wheel_verify
    t0 = time.monotonic()
    verify_errors: list[str] = []
    if not wheel_path.is_file():
        verify_errors.append("wheel file missing")
    else:
        raw_wheel = wheel_path.read_bytes()
        actual_sha256, actual_sha384 = _digest_bytes(raw_wheel)
        sums256 = _parse_sums_file(dist_dir / "SHA256SUMS")
        sums384 = _parse_sums_file(dist_dir / "SHA384SUMS")
        expected_256 = sums256.get(wheel_path.name)
        expected_384 = sums384.get(wheel_path.name)
        if expected_256 and actual_sha256 == expected_256:
            flags["sha256_match"] = True
        else:
            verify_errors.append("sha256 mismatch")
        if expected_384 and actual_sha384 == expected_384:
            flags["sha384_match"] = True
        else:
            verify_errors.append("sha384 mismatch")
        try:
            with zipfile.ZipFile(wheel_path, mode="r") as zf:
                bad_member = zf.testzip()
            if bad_member is None:
                flags["archive_valid"] = True
            else:
                verify_errors.append(f"corrupt zip member: {bad_member}")
        except zipfile.BadZipFile as exc:
            verify_errors.append(f"bad zip file: {exc}")

    wheel_ok = flags["archive_valid"] and flags["sha256_match"] and flags["sha384_match"]
    stages.append(
        StageResult(
            "wheel_verify",
            wheel_ok,
            "verified zip integrity, SHA-256, and SHA-384" if wheel_ok else "; ".join(verify_errors),
            int((time.monotonic() - t0) * 1000),
        )
    )
    if not wheel_ok:
        failed_stage = "wheel_verify"
        return _finish(_build_census_checks(flags, "wheel_verify failed"))

    if post_stage_hook is not None:
        post_stage_hook("wheel_verify", sandbox)

    # Stage 3: isolated_import
    t0 = time.monotonic()
    import_ok, import_detail = _run_isolated_import_probe(wheel_path, unpack_dir, version)
    flags["isolated_import_ok"] = import_ok
    stages.append(
        StageResult(
            "isolated_import",
            import_ok,
            import_detail,
            int((time.monotonic() - t0) * 1000),
        )
    )
    if not import_ok:
        failed_stage = "isolated_import"
        return _finish(_build_census_checks(flags, "isolated_import failed"))

    if post_stage_hook is not None:
        post_stage_hook("isolated_import", sandbox)

    # Stage 4: lockfile_sync
    t0 = time.monotonic()
    if not lockfile_path.exists():
        _write_bom_free_json(
            lockfile_path,
            {
                "schema_version": "1.0",
                "release_tag": release_tag,
                "version": version,
                "wheel_name": wheel_path.name,
                "sha256": sha256,
                "sha384": sha384,
                "updated_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
    lock_payload, lock_bom_free, lock_err = _read_strict_bom_free_json(lockfile_path)
    flags["lockfile_bom_free"] = lock_bom_free
    if lock_payload is not None:
        lock_version = str(lock_payload.get("version", ""))
        schema_ok = (
            lock_payload.get("release_tag") == release_tag
            and lock_version == version
            and lock_payload.get("sha256") == sha256
            and lock_payload.get("sha384") == sha384
        )
        flags["lockfile_schema_ok"] = schema_ok
        lock_ok = lock_bom_free and schema_ok
        lock_detail = (
            "lockfile BOM-free and consistent"
            if lock_ok
            else "lockfile schema/version/digest mismatch"
        )
    else:
        lock_ok = False
        lock_detail = lock_err

    stages.append(
        StageResult(
            "lockfile_sync",
            lock_ok,
            lock_detail,
            int((time.monotonic() - t0) * 1000),
        )
    )
    if not lock_ok:
        failed_stage = "lockfile_sync"
        return _finish(_build_census_checks(flags, "lockfile_sync failed"))

    if post_stage_hook is not None:
        post_stage_hook("lockfile_sync", sandbox)

    # Stage 5: upgrade_state_sync
    t0 = time.monotonic()
    if not upgrade_state_path.exists():
        _write_bom_free_json(
            upgrade_state_path,
            {
                "schema_version": "1.0",
                "release_tag": release_tag,
                "installed_version": version,
                "sha256": sha256,
                "sha384": sha384,
                "status": "certified",
                "updated_utc": datetime.now(timezone.utc).isoformat(),
            },
        )
    state_payload, state_bom_free, state_err = _read_strict_bom_free_json(upgrade_state_path)
    flags["upgrade_state_bom_free"] = state_bom_free
    if state_payload is not None:
        state_version = str(state_payload.get("installed_version", ""))
        state_schema_ok = (
            state_payload.get("release_tag") == release_tag
            and state_version == version
            and state_payload.get("sha256") == sha256
            and state_payload.get("sha384") == sha384
            and state_payload.get("status") == "certified"
        )
        flags["upgrade_state_schema_ok"] = state_schema_ok
        state_ok = state_bom_free and state_schema_ok
        state_detail = (
            "upgrade state BOM-free and consistent"
            if state_ok
            else "upgrade state schema/version/digest mismatch"
        )
    else:
        state_ok = False
        state_detail = state_err

    stages.append(
        StageResult(
            "upgrade_state_sync",
            state_ok,
            state_detail,
            int((time.monotonic() - t0) * 1000),
        )
    )
    if not state_ok:
        failed_stage = "upgrade_state_sync"
        return _finish(_build_census_checks(flags, "upgrade_state_sync failed"))

    if post_stage_hook is not None:
        post_stage_hook("upgrade_state_sync", sandbox)

    # Stage 6: census_gate
    t0 = time.monotonic()
    flags["version_parity"] = lock_version == version and state_version == version
    version_detail = (
        f"release={version} lock={lock_version} state={state_version}"
        if flags["version_parity"]
        else f"version drift: release={version} lock={lock_version} state={state_version}"
    )
    census_checks = _build_census_checks(flags, version_detail)
    passed_count = sum(1 for item in census_checks if item.passed)
    total_count = len(census_checks)
    census_ok = passed_count == total_count
    stages.append(
        StageResult(
            "census_gate",
            census_ok,
            f"census {passed_count}/{total_count} passed",
            int((time.monotonic() - t0) * 1000),
        )
    )
    if not census_ok:
        failed_stage = "census_gate"
    elif include_rollback_crucible:
        t0 = time.monotonic()
        rollback_receipt = run_upgrade_rollback_crucible(sandbox / "rollback_crucible")
        rollback_ok = rollback_receipt.all_recovered
        stages.append(
            StageResult(
                "upgrade_rollback",
                rollback_ok,
                (
                    f"rollback {rollback_receipt.recovered_scenarios}/"
                    f"{rollback_receipt.total_scenarios} recovered "
                    f"(max {rollback_receipt.max_rollback_ms:.2f}ms)"
                ),
                int((time.monotonic() - t0) * 1000),
            )
        )
        if not rollback_ok:
            failed_stage = "upgrade_rollback"
    return _finish(census_checks)


def format_crucible_report(receipt: CrucibleReceipt) -> str:
    """Render a concise human-readable report for the EY-2 crucible."""
    lines = [
        f"EY-2 Release-to-Upgrade Crucible: {'PASS' if receipt.all_passed else 'FAIL'}",
        f"  tag={receipt.release_tag} version={receipt.version}",
        f"  census={receipt.census_passed}/{receipt.census_total} failed_stage={receipt.failed_stage}",
    ]
    for stage in receipt.stages:
        marker = "OK" if stage.passed else "FAIL"
        lines.append(f"  [{marker}] {stage.name}: {stage.detail}")
    return "\n".join(lines)


__all__ = [
    "STAGE_ORDER",
    "UTF8_BOM",
    "CensusCheck",
    "CrucibleReceipt",
    "StageResult",
    "format_crucible_report",
    "run_release_to_upgrade_crucible",
]
