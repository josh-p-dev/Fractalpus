"""Cross-OS multi-repo auto-upgrade canary rollback & lockfile convergence crucible (FY-2 #9054).

Simulates and verifies a 5-repo fleet across ``win32``, ``darwin``, and ``linux``
rollout rings (``canary`` -> ``early`` -> ``general``):

- SHA-384 checksum verification of release artifacts (fail-closed on mismatch).
- BOM-less UTF-8 ``.ops/fractalpus.lock.json`` lockfile convergence and BOM detection.
- Healthy rollout converges 5/5 repos to the exact target version.
- Ring-1 (``canary``) fault injection halts Ring-2 (``early``) promotion fail-closed
  and rolls Ring-1 back atomically to the exact N-1 state byte-for-byte.

Pure Python 3.10+ stdlib. Zero invented concurrency caps and zero time-prediction
or remaining-duration fields in code, keys, or serialized output.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "1.0"
RING_ORDER: tuple[str, ...] = ("canary", "early", "general")
PLATFORMS: tuple[str, ...] = ("win32", "darwin", "linux")
LOCKFILE_REL_PATH: str = ".ops/fractalpus.lock.json"
UTF8_BOM: bytes = b"\xef\xbb\xbf"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class RepoUpgradeTarget:
    """Single repository target in the cross-OS fleet."""

    node_id: str
    repo: str
    platform: str
    ring: str
    previous_version: str
    target_version: str

    def __post_init__(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"unsupported platform {self.platform!r}; expected one of {PLATFORMS}")
        if self.ring not in RING_ORDER:
            raise ValueError(f"unsupported ring {self.ring!r}; expected one of {RING_ORDER}")


@dataclass(frozen=True)
class ReleaseArtifact:
    """Release artifact payload paired with its SHA-384 digest."""

    version: str
    payload_bytes: bytes
    sha384_hex: str


@dataclass(frozen=True)
class RepoUpgradeOutcome:
    """Observed outcome for a single repository in a crucible run."""

    node_id: str
    repo: str
    platform: str
    ring: str
    previous_version: str
    resulting_version: str
    state: str
    sha384_verified: bool
    lockfile_bom_free: bool
    lockfile_path: str
    rolled_back: bool
    rollback_ok: bool
    error: str
    updated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "repo": self.repo,
            "platform": self.platform,
            "ring": self.ring,
            "previous_version": self.previous_version,
            "resulting_version": self.resulting_version,
            "state": self.state,
            "sha384_verified": self.sha384_verified,
            "lockfile_bom_free": self.lockfile_bom_free,
            "lockfile_path": self.lockfile_path,
            "rolled_back": self.rolled_back,
            "rollback_ok": self.rollback_ok,
            "error": self.error,
            "updated_utc": self.updated_utc,
        }


@dataclass(frozen=True)
class CrucibleResult:
    """Aggregate result of a multi-repo upgrade convergence crucible run."""

    schema_version: str
    target_version: str
    previous_version: str
    total_repos: int
    converged_count: int
    failed_count: int
    rolled_back_count: int
    ring2_halted: bool
    rollback_ok: bool
    all_bom_free: bool
    all_sha384_verified: bool
    platforms_covered: tuple[str, ...]
    outcomes: tuple[RepoUpgradeOutcome, ...]
    blocking_reasons: tuple[str, ...]
    generated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target_version": self.target_version,
            "previous_version": self.previous_version,
            "total_repos": self.total_repos,
            "converged_count": self.converged_count,
            "failed_count": self.failed_count,
            "rolled_back_count": self.rolled_back_count,
            "ring2_halted": self.ring2_halted,
            "rollback_ok": self.rollback_ok,
            "all_bom_free": self.all_bom_free,
            "all_sha384_verified": self.all_sha384_verified,
            "platforms_covered": list(self.platforms_covered),
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "blocking_reasons": list(self.blocking_reasons),
            "generated_utc": self.generated_utc,
        }


def build_release_artifact(version: str, payload: bytes | None = None) -> ReleaseArtifact:
    """Construct a release artifact with a computed SHA-384 hex digest."""
    body = (
        payload
        if payload is not None
        else json.dumps({"version": version, "channel": "stable"}, sort_keys=True).encode("utf-8")
    )
    digest = hashlib.sha384(body).hexdigest()
    return ReleaseArtifact(version=version, payload_bytes=body, sha384_hex=digest)


def verify_artifact_sha384(artifact: ReleaseArtifact, expected_sha384: str) -> bool:
    """Verify artifact payload SHA-384 matches ``expected_sha384`` (fail-closed)."""
    if not isinstance(expected_sha384, str) or not expected_sha384.strip():
        return False
    actual = hashlib.sha384(artifact.payload_bytes).hexdigest()
    return actual.lower() == expected_sha384.strip().lower() == artifact.sha384_hex.lower()


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".lock_tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def write_lockfile_utf8_no_bom(repo_dir: Path, payload: Mapping[str, Any]) -> Path:
    """Write ``.ops/fractalpus.lock.json`` atomically as BOM-less UTF-8."""
    lockfile_path = repo_dir / LOCKFILE_REL_PATH
    encoded = (json.dumps(dict(payload), indent=2, sort_keys=True) + "\n").encode("utf-8")
    if encoded.startswith(UTF8_BOM):
        raise ValueError("refusing to write UTF-8 BOM to lockfile")
    _atomic_write_bytes(lockfile_path, encoded)
    return lockfile_path


def verify_lockfile_bom_free(lockfile_path: Path) -> tuple[bool, bytes]:
    """Read lockfile bytes and verify absence of UTF-8 BOM."""
    raw = lockfile_path.read_bytes()
    bom_free = not raw.startswith(UTF8_BOM)
    if bom_free:
        json.loads(raw.decode("utf-8"))
    return bom_free, raw


def _lockfile_payload(
    target: RepoUpgradeTarget,
    *,
    version: str,
    sha384_hex: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "repo": target.repo,
        "platform": target.platform,
        "ring": target.ring,
        "version": version,
        "sha384": sha384_hex,
    }


def default_five_repo_fleet(
    *,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
) -> tuple[RepoUpgradeTarget, ...]:
    """Return the canonical 5-repo fleet spanning win32, darwin, and linux rings."""
    return (
        RepoUpgradeTarget(
            node_id="repo-alpha-win32",
            repo="repo-alpha",
            platform="win32",
            ring="canary",
            previous_version=previous_version,
            target_version=target_version,
        ),
        RepoUpgradeTarget(
            node_id="repo-beta-darwin",
            repo="repo-beta",
            platform="darwin",
            ring="canary",
            previous_version=previous_version,
            target_version=target_version,
        ),
        RepoUpgradeTarget(
            node_id="repo-gamma-linux",
            repo="repo-gamma",
            platform="linux",
            ring="early",
            previous_version=previous_version,
            target_version=target_version,
        ),
        RepoUpgradeTarget(
            node_id="repo-delta-win32",
            repo="repo-delta",
            platform="win32",
            ring="early",
            previous_version=previous_version,
            target_version=target_version,
        ),
        RepoUpgradeTarget(
            node_id="repo-epsilon-linux",
            repo="repo-epsilon",
            platform="linux",
            ring="general",
            previous_version=previous_version,
            target_version=target_version,
        ),
    )


def _execute_in_root(
    root: Path,
    *,
    fleet: Sequence[RepoUpgradeTarget],
    previous_version: str,
    target_version: str,
    artifact: ReleaseArtifact,
    expected_sha384: str,
    inject_ring1_failure_repo: str | None,
    inject_bom_repo: str | None,
    timestamp: str,
) -> CrucibleResult:
    prev_artifact = build_release_artifact(previous_version)
    n_minus_1_bytes: dict[str, bytes] = {}
    repo_dirs: dict[str, Path] = {}

    for target in fleet:
        rdir = root / target.repo
        lock_path = write_lockfile_utf8_no_bom(
            rdir,
            _lockfile_payload(
                target,
                version=target.previous_version,
                sha384_hex=prev_artifact.sha384_hex,
            ),
        )
        repo_dirs[target.node_id] = rdir
        n_minus_1_bytes[target.node_id] = lock_path.read_bytes()

    sha_ok = verify_artifact_sha384(artifact, expected_sha384)
    blocking_reasons: list[str] = []
    if not sha_ok:
        blocking_reasons.append(
            f"sha384 verification failed for artifact version {target_version}"
        )

    outcomes_by_id: dict[str, RepoUpgradeOutcome] = {}
    ring1_failed = False
    ring1_touched: list[RepoUpgradeTarget] = []

    for ring in RING_ORDER:
        ring_targets = [t for t in fleet if t.ring == ring]
        if ring == "early" and ring1_failed:
            for target in ring_targets:
                lock_path = repo_dirs[target.node_id] / LOCKFILE_REL_PATH
                bom_free, _ = verify_lockfile_bom_free(lock_path)
                outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                    node_id=target.node_id,
                    repo=target.repo,
                    platform=target.platform,
                    ring=target.ring,
                    previous_version=target.previous_version,
                    resulting_version=target.previous_version,
                    state="pending",
                    sha384_verified=sha_ok,
                    lockfile_bom_free=bom_free,
                    lockfile_path=str(lock_path),
                    rolled_back=False,
                    rollback_ok=True,
                    error="ring-2 promotion halted due to ring-1 failure",
                    updated_utc=timestamp,
                )
            continue

        if ring == "general" and ring1_failed:
            for target in ring_targets:
                lock_path = repo_dirs[target.node_id] / LOCKFILE_REL_PATH
                bom_free, _ = verify_lockfile_bom_free(lock_path)
                outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                    node_id=target.node_id,
                    repo=target.repo,
                    platform=target.platform,
                    ring=target.ring,
                    previous_version=target.previous_version,
                    resulting_version=target.previous_version,
                    state="pending",
                    sha384_verified=sha_ok,
                    lockfile_bom_free=bom_free,
                    lockfile_path=str(lock_path),
                    rolled_back=False,
                    rollback_ok=True,
                    error="general promotion halted due to ring-1 failure",
                    updated_utc=timestamp,
                )
            continue

        for target in ring_targets:
            rdir = repo_dirs[target.node_id]
            lock_path = rdir / LOCKFILE_REL_PATH

            if not sha_ok:
                if ring == "canary":
                    ring1_failed = True
                    ring1_touched.append(target)
                outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                    node_id=target.node_id,
                    repo=target.repo,
                    platform=target.platform,
                    ring=target.ring,
                    previous_version=target.previous_version,
                    resulting_version=target.previous_version,
                    state="failed",
                    sha384_verified=False,
                    lockfile_bom_free=True,
                    lockfile_path=str(lock_path),
                    rolled_back=False,
                    rollback_ok=True,
                    error="sha384 checksum mismatch",
                    updated_utc=timestamp,
                )
                continue

            if inject_bom_repo is not None and target.repo == inject_bom_repo:
                payload = _lockfile_payload(
                    target,
                    version=target.target_version,
                    sha384_hex=artifact.sha384_hex,
                )
                contaminated = UTF8_BOM + (
                    json.dumps(payload, indent=2, sort_keys=True) + "\n"
                ).encode("utf-8")
                _atomic_write_bytes(lock_path, contaminated)
            else:
                write_lockfile_utf8_no_bom(
                    rdir,
                    _lockfile_payload(
                        target,
                        version=target.target_version,
                        sha384_hex=artifact.sha384_hex,
                    ),
                )

            if ring == "canary":
                ring1_touched.append(target)

            bom_free, _ = verify_lockfile_bom_free(lock_path)
            if not bom_free:
                msg = f"UTF-8 BOM detected in lockfile for {target.repo}"
                blocking_reasons.append(msg)
                if ring == "canary":
                    ring1_failed = True
                outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                    node_id=target.node_id,
                    repo=target.repo,
                    platform=target.platform,
                    ring=target.ring,
                    previous_version=target.previous_version,
                    resulting_version=target.previous_version,
                    state="failed",
                    sha384_verified=True,
                    lockfile_bom_free=False,
                    lockfile_path=str(lock_path),
                    rolled_back=False,
                    rollback_ok=False,
                    error=msg,
                    updated_utc=timestamp,
                )
                continue

            if (
                ring == "canary"
                and inject_ring1_failure_repo is not None
                and target.repo == inject_ring1_failure_repo
            ):
                msg = f"injected ring-1 canary failure on {target.repo}"
                blocking_reasons.append(msg)
                ring1_failed = True
                outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                    node_id=target.node_id,
                    repo=target.repo,
                    platform=target.platform,
                    ring=target.ring,
                    previous_version=target.previous_version,
                    resulting_version=target.target_version,
                    state="failed",
                    sha384_verified=True,
                    lockfile_bom_free=True,
                    lockfile_path=str(lock_path),
                    rolled_back=False,
                    rollback_ok=False,
                    error=msg,
                    updated_utc=timestamp,
                )
                continue

            outcomes_by_id[target.node_id] = RepoUpgradeOutcome(
                node_id=target.node_id,
                repo=target.repo,
                platform=target.platform,
                ring=target.ring,
                previous_version=target.previous_version,
                resulting_version=target.target_version,
                state="converged",
                sha384_verified=True,
                lockfile_bom_free=True,
                lockfile_path=str(lock_path),
                rolled_back=False,
                rollback_ok=True,
                error="",
                updated_utc=timestamp,
            )

        if ring == "canary" and ring1_failed:
            for touched in ring1_touched:
                lock_path = repo_dirs[touched.node_id] / LOCKFILE_REL_PATH
                original_bytes = n_minus_1_bytes[touched.node_id]
                _atomic_write_bytes(lock_path, original_bytes)
                restored_bom_free, restored_bytes = verify_lockfile_bom_free(lock_path)
                exact_match = restored_bom_free and restored_bytes == original_bytes
                prior = outcomes_by_id[touched.node_id]
                outcomes_by_id[touched.node_id] = RepoUpgradeOutcome(
                    node_id=prior.node_id,
                    repo=prior.repo,
                    platform=prior.platform,
                    ring=prior.ring,
                    previous_version=prior.previous_version,
                    resulting_version=touched.previous_version,
                    state="rolled_back",
                    sha384_verified=prior.sha384_verified,
                    lockfile_bom_free=restored_bom_free,
                    lockfile_path=prior.lockfile_path,
                    rolled_back=True,
                    rollback_ok=exact_match,
                    error=prior.error or "rolled back due to ring-1 canary failure",
                    updated_utc=timestamp,
                )

    ordered_outcomes = tuple(outcomes_by_id[t.node_id] for t in fleet)
    converged_count = sum(1 for o in ordered_outcomes if o.state == "converged")
    failed_count = sum(1 for o in ordered_outcomes if o.state == "failed")
    rolled_back_count = sum(1 for o in ordered_outcomes if o.state == "rolled_back")
    all_bom_free = all(o.lockfile_bom_free for o in ordered_outcomes)
    all_sha384 = all(o.sha384_verified for o in ordered_outcomes)
    rollback_ok = (not ring1_failed) or all(
        o.rollback_ok for o in ordered_outcomes if o.ring == "canary"
    )
    platforms_covered = tuple(sorted({t.platform for t in fleet}))

    return CrucibleResult(
        schema_version=SCHEMA_VERSION,
        target_version=target_version,
        previous_version=previous_version,
        total_repos=len(fleet),
        converged_count=converged_count,
        failed_count=failed_count,
        rolled_back_count=rolled_back_count,
        ring2_halted=ring1_failed,
        rollback_ok=rollback_ok,
        all_bom_free=all_bom_free,
        all_sha384_verified=all_sha384,
        platforms_covered=platforms_covered,
        outcomes=ordered_outcomes,
        blocking_reasons=tuple(blocking_reasons),
        generated_utc=timestamp,
    )


def run_multi_repo_upgrade_crucible(
    *,
    workspace_root: Path | None = None,
    fleet: Sequence[RepoUpgradeTarget] | None = None,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
    artifact: ReleaseArtifact | None = None,
    expected_sha384: str | None = None,
    inject_ring1_failure_repo: str | None = None,
    inject_bom_repo: str | None = None,
    generated_utc: str | None = None,
) -> CrucibleResult:
    """Run the cross-OS multi-repo auto-upgrade convergence & rollback crucible."""
    active_fleet = tuple(
        fleet
        if fleet is not None
        else default_five_repo_fleet(
            previous_version=previous_version,
            target_version=target_version,
        )
    )
    active_artifact = (
        artifact if artifact is not None else build_release_artifact(target_version)
    )
    active_expected = (
        expected_sha384 if expected_sha384 is not None else active_artifact.sha384_hex
    )
    timestamp = (
        str(generated_utc).strip()
        if generated_utc is not None and str(generated_utc).strip()
        else _utc_now_iso()
    )

    if workspace_root is not None:
        workspace_root.mkdir(parents=True, exist_ok=True)
        return _execute_in_root(
            workspace_root,
            fleet=active_fleet,
            previous_version=previous_version,
            target_version=target_version,
            artifact=active_artifact,
            expected_sha384=active_expected,
            inject_ring1_failure_repo=inject_ring1_failure_repo,
            inject_bom_repo=inject_bom_repo,
            timestamp=timestamp,
        )

    with tempfile.TemporaryDirectory(prefix="fy2_upgrade_crucible_") as tmp_dir:
        return _execute_in_root(
            Path(tmp_dir),
            fleet=active_fleet,
            previous_version=previous_version,
            target_version=target_version,
            artifact=active_artifact,
            expected_sha384=active_expected,
            inject_ring1_failure_repo=inject_ring1_failure_repo,
            inject_bom_repo=inject_bom_repo,
            timestamp=timestamp,
        )


from fractalpus.crucibles import (
    fleet_upgrade_100k_soak_crucible as _fleet_upgrade_100k_soak,
)


def run_100k_fleet_upgrade_soak(
    *,
    node_count: int = 100_000,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
    measure_memory: bool = True,
    generated_utc: str | None = None,
) -> Any:
    """Delegate to the GO-3 100K-node streaming fleet upgrade soak crucible."""
    return _fleet_upgrade_100k_soak.run_fleet_upgrade_100k_soak_crucible(
        node_count=node_count,
        previous_version=previous_version,
        target_version=target_version,
        measure_memory=measure_memory,
        generated_utc=generated_utc,
    )
