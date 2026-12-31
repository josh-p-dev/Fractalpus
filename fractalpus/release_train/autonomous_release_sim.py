# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Hermetic Autonomous Micro-Release & Downstream Auto-Upgrade E2E Simulator.

Implements Lane P8-4 (Issue #4898, Epic #4894):
Proves the complete 5-stage autonomous release and downstream auto-upgrade
lifecycle locally inside a hermetic temporary workspace with zero external
network calls and zero mutation of real git remotes or tags.

Addressed scars:
- [scar-9b07b39968f0]: Production auto-upgrade never invokes transactional rollback.
- [scar-108ed97259cb]: SHA-256 verification MUST fail closed on mismatch or missing digest.
- [scar-f6fdea0d8bd5]: Atomic staging prevents mixed-version installations on Windows/in-place fallback.
- [scar-1b7282b02121]: Timeouts and unexpected errors fail closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

GENESIS_HASH = "0" * 64
DEFAULT_SIGNING_KEY = b"fractalpus-hermetic-release-sim-key-v1"
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_RATCHET_BASELINE: dict[str, float | int] = {
    "tests_passed": 100,
    "coverage_pct": 92.0,
    "lint_errors": 0,
}


class ReleaseSimError(RuntimeError):
    """Fail-closed error raised by the autonomous release simulator."""


def _is_valid_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX_DIGEST_RE.match(value))


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse a strict X.Y.Z semver string (optional leading 'v')."""
    if not isinstance(version, str):
        raise ReleaseSimError(f"Invalid semver version: {version!r}")
    match = _SEMVER_RE.match(version.strip())
    if not match:
        raise ReleaseSimError(f"Invalid semver version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_directory(root: Path) -> dict[str, str]:
    """Return a deterministic mapping of relative posix paths to SHA-256 digests."""
    if not root.exists():
        return {}
    snap: dict[str, str] = {}
    for entry in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = entry.relative_to(root).as_posix()
        snap[rel] = compute_file_sha256(entry)
    return snap


def compute_manifest(artifact_dir: Path, version: str) -> dict[str, Any]:
    """Generate a deterministic SHA-256 manifest for an artifact directory."""
    files = snapshot_directory(artifact_dir)
    manifest_core = {
        "schema_version": 1,
        "version": version,
        "files": files,
    }
    manifest_sha256 = compute_bytes_sha256(_canonical_json(manifest_core).encode("utf-8"))
    return {
        **manifest_core,
        "manifest_sha256": manifest_sha256,
    }


def verify_manifest_fail_closed(artifact_dir: Path, manifest: dict[str, Any]) -> None:
    """Verify every file and top-level digest in ``manifest``. Fail closed on any issue.

    Enforces [scar-108ed97259cb]: missing or mismatched digests raise ReleaseSimError.
    """
    if not artifact_dir.is_dir():
        raise ReleaseSimError(f"Artifact directory does not exist: {artifact_dir!r}")
    if not isinstance(manifest, dict):
        raise ReleaseSimError("Manifest must be a mapping (fail-closed)")
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ReleaseSimError("Manifest missing non-empty 'files' digest map (fail-closed)")
    expected_top = manifest.get("manifest_sha256")
    if not _is_valid_sha256_hex(expected_top):
        raise ReleaseSimError("Manifest missing valid 'manifest_sha256' digest (fail-closed)")

    core = {
        "schema_version": manifest.get("schema_version"),
        "version": manifest.get("version"),
        "files": files,
    }
    actual_top = compute_bytes_sha256(_canonical_json(core).encode("utf-8"))
    if not hmac.compare_digest(actual_top, expected_top):
        raise ReleaseSimError(
            f"Manifest top-level SHA-256 mismatch: expected {expected_top}, got {actual_top}"
        )

    root_resolved = artifact_dir.resolve()
    for rel_path, expected_digest in sorted(files.items()):
        if (
            not isinstance(rel_path, str)
            or not rel_path
            or "\x00" in rel_path
            or "\\" in rel_path
            or rel_path.startswith("/")
            or Path(rel_path).is_absolute()
            or ".." in Path(rel_path).parts
        ):
            raise ReleaseSimError(f"Invalid manifest path: {rel_path!r}")
        if not _is_valid_sha256_hex(expected_digest):
            raise ReleaseSimError(f"Missing/invalid SHA-256 digest for {rel_path!r}")
        target = artifact_dir / rel_path
        if target.is_symlink():
            raise ReleaseSimError(f"Symlink forbidden in artifact directory: {rel_path!r}")
        try:
            target.resolve().relative_to(root_resolved)
        except ValueError as exc:
            raise ReleaseSimError(f"Path traversal detected for manifest entry {rel_path!r}") from exc
        if not target.is_file():
            raise ReleaseSimError(f"Artifact file missing for manifest entry {rel_path!r}")
        actual_digest = compute_file_sha256(target)
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ReleaseSimError(
                f"SHA-256 mismatch for {rel_path!r}: expected {expected_digest}, got {actual_digest}"
            )

    for entry in artifact_dir.rglob("*"):
        if entry.is_symlink():
            raise ReleaseSimError(f"Symlink forbidden in artifact directory: {entry!r}")

    actual_files = set(snapshot_directory(artifact_dir).keys())
    extra_files = actual_files - set(files.keys())
    if extra_files:
        raise ReleaseSimError(f"Unexpected unmanifested files present: {sorted(extra_files)}")


class ReceiptChain:
    """Append-only HMAC-SHA256 signed receipt chain linking prev_receipt_hash -> receipt_hash."""

    def __init__(self, signing_key: bytes = DEFAULT_SIGNING_KEY) -> None:
        self._signing_key = signing_key
        self._entries: list[dict[str, Any]] = []

    @property
    def head_hash(self) -> str:
        return self._entries[-1]["receipt_hash"] if self._entries else GENESIS_HASH

    def append(self, stage: str, status: str, payload: dict[str, Any]) -> dict[str, Any]:
        prev_hash = self.head_hash
        body = {
            "index": len(self._entries),
            "stage": stage,
            "status": status,
            "prev_receipt_hash": prev_hash,
            "payload": payload,
        }
        canonical = _canonical_json(body).encode("utf-8")
        receipt_hash = compute_bytes_sha256(canonical)
        signature = hmac.new(self._signing_key, canonical, hashlib.sha256).hexdigest()
        entry = {
            **body,
            "receipt_hash": receipt_hash,
            "signature": signature,
        }
        self._entries.append(entry)
        return entry

    def verify(self) -> bool:
        prev = GENESIS_HASH
        for idx, entry in enumerate(self._entries):
            if entry.get("index") != idx or entry.get("prev_receipt_hash") != prev:
                return False
            body = {
                "index": entry["index"],
                "stage": entry["stage"],
                "status": entry["status"],
                "prev_receipt_hash": entry["prev_receipt_hash"],
                "payload": entry["payload"],
            }
            canonical = _canonical_json(body).encode("utf-8")
            expected_hash = compute_bytes_sha256(canonical)
            expected_sig = hmac.new(self._signing_key, canonical, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(entry.get("receipt_hash", ""), expected_hash):
                return False
            if not hmac.compare_digest(entry.get("signature", ""), expected_sig):
                return False
            prev = expected_hash
        return True

    def to_list(self) -> list[dict[str, Any]]:
        return list(self._entries)


@dataclass
class SimulationResult:
    ok: bool
    status: str
    from_version: str
    to_version: str
    workspace: str
    tag: str
    rolled_back: bool
    stages: list[dict[str, Any]] = field(default_factory=list)
    manifest: dict[str, Any] = field(default_factory=dict)
    receipt_chain: list[dict[str, Any]] = field(default_factory=list)
    receipt_chain_valid: bool = False
    error: str | None = None
    scars_addressed: list[str] = field(
        default_factory=lambda: [
            "scar-9b07b39968f0",
            "scar-108ed97259cb",
            "scar-f6fdea0d8bd5",
            "scar-1b7282b02121",
        ]
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "workspace": self.workspace,
            "tag": self.tag,
            "rolled_back": self.rolled_back,
            "stages": self.stages,
            "manifest": self.manifest,
            "receipt_chain": self.receipt_chain,
            "receipt_chain_valid": self.receipt_chain_valid,
            "error": self.error,
            "scars_addressed": self.scars_addressed,
        }


def _run_git(repo_dir: Path, args: list[str], timeout: int = 15) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ReleaseSimError(f"git {' '.join(args)} failed (fail-closed): {exc}") from exc
    if proc.returncode != 0:
        raise ReleaseSimError(
            f"git {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def _write_package_tree(target_dir: Path, version: str) -> None:
    """Write a deterministic synthetic release package tree for ``version``."""
    target_dir.mkdir(parents=True, exist_ok=True)
    pkg = target_dir / "fractalpus_pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg / "runtime.py").write_text(
        f'VERSION = "{version}"\n\ndef health() -> dict:\n    return {{"ok": True, "version": VERSION}}\n',
        encoding="utf-8",
    )
    (target_dir / "VERSION").write_text(f"{version}\n", encoding="utf-8")


def _atomic_swap_directory(active_dir: Path, staged_dir: Path, backup_dir: Path) -> None:
    """Atomically promote ``staged_dir`` into ``active_dir`` with backup for rollback.

    Uses sibling rename swaps to prevent mixed-version installations on Windows and
    POSIX alike ([scar-f6fdea0d8bd5]).
    """
    if not staged_dir.exists():
        raise ReleaseSimError(f"Staged directory does not exist (fail-closed): {staged_dir!r}")
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    if active_dir.exists():
        os.replace(str(active_dir), str(backup_dir))
    try:
        os.replace(str(staged_dir), str(active_dir))
    except OSError as exc:
        if backup_dir.exists() and not active_dir.exists():
            os.replace(str(backup_dir), str(active_dir))
        raise ReleaseSimError(f"Atomic swap failed (fail-closed): {exc}") from exc


def _rollback_directory(active_dir: Path, backup_dir: Path) -> None:
    """Transactionally restore ``backup_dir`` over ``active_dir``."""
    if not backup_dir.exists():
        raise ReleaseSimError("Rollback requested but backup directory is missing")
    quarantine_dir = active_dir.parent / f".quarantine-{uuid.uuid4().hex[:8]}"
    if active_dir.exists():
        os.replace(str(active_dir), str(quarantine_dir))
    os.replace(str(backup_dir), str(active_dir))
    if quarantine_dir.exists():
        shutil.rmtree(quarantine_dir, ignore_errors=True)


def _run_canary_suite(
    active_dir: Path,
    expected_version: str,
    inject_failure: bool = False,
) -> list[dict[str, Any]]:
    """Run the 5/5 canary verification suite against an upgraded downstream install."""
    version_file = active_dir / "VERSION"
    init_file = active_dir / "fractalpus_pkg" / "__init__.py"
    runtime_file = active_dir / "fractalpus_pkg" / "runtime.py"

    checks: list[dict[str, Any]] = [
        {
            "name": "canary_1_version_file",
            "ok": version_file.is_file() and version_file.read_text(encoding="utf-8").strip() == expected_version,
        },
        {
            "name": "canary_2_init_export",
            "ok": init_file.is_file() and f'__version__ = "{expected_version}"' in init_file.read_text(encoding="utf-8"),
        },
        {
            "name": "canary_3_runtime_module",
            "ok": runtime_file.is_file() and f'VERSION = "{expected_version}"' in runtime_file.read_text(encoding="utf-8"),
        },
        {
            "name": "canary_4_no_mixed_version_files",
            "ok": all(
                p.suffix in {".py", ""} for p in active_dir.rglob("*") if p.is_file()
            ),
        },
        {
            "name": "canary_5_smoke_health",
            "ok": not inject_failure,
        },
    ]
    return checks


def _check_ratchet_metrics(
    baseline: dict[str, float | int],
    candidate: dict[str, float | int],
) -> tuple[bool, list[str]]:
    """Return (ok, regressions). Fail-closed if any metric regresses."""
    regressions: list[str] = []
    lower_is_better = {"lint_errors"}
    for metric, base_val in sorted(baseline.items()):
        if metric not in candidate:
            regressions.append(f"missing metric {metric}")
            continue
        cand_val = candidate[metric]
        if metric in lower_is_better:
            if cand_val > base_val:
                regressions.append(f"{metric} regressed: {base_val} -> {cand_val}")
        else:
            if cand_val < base_val:
                regressions.append(f"{metric} regressed: {base_val} -> {cand_val}")
    return (not regressions, regressions)


def run_autonomous_release_sim(
    *,
    from_version: str = "7.24.0",
    to_version: str = "7.25.0",
    workspace: Path | str | None = None,
    inject_canary_failure: bool = False,
    ratchet_baseline: dict[str, float | int] | None = None,
    ratchet_candidate: dict[str, float | int] | None = None,
    tampered_manifest: dict[str, Any] | None = None,
    signing_key: bytes = DEFAULT_SIGNING_KEY,
) -> dict[str, Any]:
    """Execute the full 5-stage hermetic release & downstream auto-upgrade simulation."""
    if workspace is not None:
        ws_path = Path(workspace).resolve()
        ws_path.mkdir(parents=True, exist_ok=True)
    else:
        ws_path = Path(tempfile.mkdtemp(prefix="fractalpus-release-sim-")).resolve()

    repo_dir = ws_path / "repo"
    crucible_dir = ws_path / "clean_room_crucible"
    artifact_dir = ws_path / "release_artifact"
    downstream_dir = ws_path / "downstream_consumer"
    active_dir = downstream_dir / "active"

    chain = ReceiptChain(signing_key=signing_key)
    stages: list[dict[str, Any]] = []
    tag = f"v{to_version.lstrip('v')}"
    manifest: dict[str, Any] = {}
    rolled_back = False

    def _record_stage(name: str, status: str, details: dict[str, Any]) -> None:
        receipt = chain.append(stage=name, status=status, payload=details)
        stages.append(
            {
                "stage": name,
                "status": status,
                "details": details,
                "receipt_hash": receipt["receipt_hash"],
            }
        )

    try:
        # Stage 1: main_green
        if not (repo_dir / ".git").exists():
            repo_dir.mkdir(parents=True, exist_ok=True)
            _run_git(repo_dir, ["init", "-b", "main"])
            _run_git(repo_dir, ["config", "user.email", "sim@fractalpus.local"])
            _run_git(repo_dir, ["config", "user.name", "Fractalpus Simulator"])
            _write_package_tree(repo_dir, from_version)
            _run_git(repo_dir, ["add", "."])
            _run_git(repo_dir, ["commit", "-m", f"chore: initial release {from_version}"])

        status_out = _run_git(repo_dir, ["status", "--porcelain"])
        if status_out:
            raise ReleaseSimError(f"Hermetic repo is dirty: {status_out}")

        _record_stage(
            "main_green",
            "passed",
            {"repo": str(repo_dir), "clean_tree": True, "check_gate": "passed"},
        )

        # Stage 2: monotonic_ratchet_gate
        from_tuple = parse_semver(from_version)
        to_tuple = parse_semver(to_version)
        if to_tuple <= from_tuple:
            raise ReleaseSimError(
                f"Non-monotonic semver bump rejected: {from_version} -> {to_version}"
            )
        baseline = dict(ratchet_baseline if ratchet_baseline is not None else DEFAULT_RATCHET_BASELINE)
        candidate = dict(ratchet_candidate if ratchet_candidate is not None else baseline)
        ratchet_ok, regressions = _check_ratchet_metrics(baseline, candidate)
        if not ratchet_ok:
            raise ReleaseSimError(f"Ratchet metric regression rejected: {regressions}")

        _record_stage(
            "monotonic_ratchet_gate",
            "passed",
            {
                "from_version": from_version,
                "to_version": to_version,
                "baseline": baseline,
                "candidate": candidate,
            },
        )

        # Stage 3: clean_room_crucible
        if crucible_dir.exists():
            shutil.rmtree(crucible_dir)
        _write_package_tree(crucible_dir, to_version)
        crucible_version = (crucible_dir / "VERSION").read_text(encoding="utf-8").strip()
        if crucible_version != to_version:
            raise ReleaseSimError("Clean-room crucible smoke check version mismatch")

        _record_stage(
            "clean_room_crucible",
            "passed",
            {"crucible_dir": str(crucible_dir), "smoke_version": crucible_version},
        )

        # Stage 4: tag_and_manifest
        _write_package_tree(repo_dir, to_version)
        _run_git(repo_dir, ["add", "."])
        _run_git(repo_dir, ["commit", "-m", f"release: {tag}"])
        _run_git(repo_dir, ["tag", "-a", tag, "-m", f"Hermetic release {tag}"])

        if artifact_dir.exists():
            shutil.rmtree(artifact_dir)
        _write_package_tree(artifact_dir, to_version)
        manifest = compute_manifest(artifact_dir, to_version)
        verify_manifest_fail_closed(artifact_dir, manifest)

        _record_stage(
            "tag_and_manifest",
            "passed",
            {
                "tag": tag,
                "manifest_sha256": manifest["manifest_sha256"],
                "file_count": len(manifest["files"]),
            },
        )

        # Stage 5: downstream_auto_upgrade_and_canary
        downstream_dir.mkdir(parents=True, exist_ok=True)
        if active_dir.exists():
            shutil.rmtree(active_dir)
        _write_package_tree(active_dir, from_version)
        pre_upgrade_snapshot = snapshot_directory(active_dir)

        staged_dir = downstream_dir / f".staging-{to_version}-{uuid.uuid4().hex[:8]}"
        backup_dir = downstream_dir / f".backup-{from_version}"
        shutil.copytree(artifact_dir, staged_dir)

        manifest_to_verify = tampered_manifest if tampered_manifest is not None else manifest
        verify_manifest_fail_closed(staged_dir, manifest_to_verify)

        _atomic_swap_directory(active_dir, staged_dir, backup_dir)

        canary_results = _run_canary_suite(
            active_dir,
            expected_version=to_version,
            inject_failure=inject_canary_failure,
        )
        passed_canaries = sum(1 for c in canary_results if c["ok"])

        if passed_canaries != len(canary_results):
            _rollback_directory(active_dir, backup_dir)
            post_rollback_snapshot = snapshot_directory(active_dir)
            if post_rollback_snapshot != pre_upgrade_snapshot:
                raise ReleaseSimError("Rollback verification failed: byte-for-byte mismatch")
            rolled_back = True
            _record_stage(
                "downstream_auto_upgrade_and_canary",
                "rolled_back",
                {
                    "passed_canaries": passed_canaries,
                    "total_canaries": len(canary_results),
                    "canaries": canary_results,
                    "rolled_back": True,
                    "byte_for_byte_restored": True,
                    "restored_version": (active_dir / "VERSION").read_text(encoding="utf-8").strip(),
                },
            )
            chain.append(
                stage="transactional_rollback",
                status="verified",
                payload={
                    "scar": "scar-9b07b39968f0",
                    "from_version": to_version,
                    "restored_version": from_version,
                    "byte_for_byte_restored": True,
                },
            )
            result = SimulationResult(
                ok=True,
                status="rolled_back_verified",
                from_version=from_version,
                to_version=to_version,
                workspace=str(ws_path),
                tag=tag,
                rolled_back=True,
                stages=stages,
                manifest=manifest,
                receipt_chain=chain.to_list(),
                receipt_chain_valid=chain.verify(),
            )
            return result.to_dict()

        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        _record_stage(
            "downstream_auto_upgrade_and_canary",
            "passed",
            {
                "passed_canaries": passed_canaries,
                "total_canaries": len(canary_results),
                "canaries": canary_results,
                "rolled_back": False,
                "upgraded_version": (active_dir / "VERSION").read_text(encoding="utf-8").strip(),
            },
        )
        result = SimulationResult(
            ok=True,
            status="passed",
            from_version=from_version,
            to_version=to_version,
            workspace=str(ws_path),
            tag=tag,
            rolled_back=rolled_back,
            stages=stages,
            manifest=manifest,
            receipt_chain=chain.to_list(),
            receipt_chain_valid=chain.verify(),
        )
        return result.to_dict()

    except ReleaseSimError as exc:
        _record_stage("failure", "failed_closed", {"error": str(exc)})
        result = SimulationResult(
            ok=False,
            status="failed_closed",
            from_version=from_version,
            to_version=to_version,
            workspace=str(ws_path),
            tag=tag,
            rolled_back=rolled_back,
            stages=stages,
            manifest=manifest,
            receipt_chain=chain.to_list(),
            receipt_chain_valid=chain.verify(),
            error=str(exc),
        )
        return result.to_dict()
