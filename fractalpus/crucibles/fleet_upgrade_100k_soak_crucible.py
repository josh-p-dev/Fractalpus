"""100K-node multi-repo upgrade convergence & PQC provenance soak crucible (GO-3 #9175).

Streams deterministic simulated upgrade events across a multi-repo fleet spanning
``win32``, ``darwin``, and ``linux`` platforms and ``canary`` -> ``early`` -> ``general``
rollout rings:

- O(1) bounded memory streaming using lazy ``UpgradeNodeEvent`` generation
  (``@dataclass(frozen=True, slots=True)``) and a single rolling ``hashlib.sha384()``
  digest aggregator plus a bounded per-repo tracker dict (``len == len(repos)``).
- Monotonic semantic-version progression per repository with high-water regression
  detection (fail-closed on single-event or cross-stream downgrades).
- Deterministic fault detection for injected version downgrades, tampered SHA-384
  provenance digests, and invalid event metadata.
- Tamper-evident canonical JSON receipt with ``summary_sha384`` verification and
  ``tracemalloc`` memory telemetry.

Pure Python 3.10+ stdlib. Zero invented concurrency caps and zero time-prediction
or remaining-duration fields in code, keys, or serialized output.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import tracemalloc
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.crucibles.multi_repo_upgrade_convergence_crucible import (
    PLATFORMS,
    RING_ORDER,
    SCHEMA_VERSION,
    ReleaseArtifact,
    build_release_artifact,
    verify_artifact_sha384,
)

DEFAULT_SOAK_NODE_COUNT: int = 100_000
DEFAULT_SOAK_REPOS: tuple[str, ...] = (
    "repo-alpha",
    "repo-beta",
    "repo-gamma",
    "repo-delta",
    "repo-epsilon",
)
SHA384_HEX_LENGTH: int = 96
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdefABCDEF")
_VALID_PLATFORMS: frozenset[str] = frozenset(PLATFORMS)
_VALID_RINGS: frozenset[str] = frozenset(RING_ORDER)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_semver_tuple(version: str) -> tuple[int, int, int]:
    """Parse a strict ``MAJOR.MINOR.PATCH`` semantic version string into a 3-int tuple."""
    if not isinstance(version, str):
        raise TypeError(f"semver must be a str, got {type(version).__name__}")
    raw = version.strip()
    parts = raw.split(".")
    if len(parts) != 3:
        raise ValueError(f"invalid semver {version!r}; expected MAJOR.MINOR.PATCH")
    parsed: list[int] = []
    for part in parts:
        if not part or not part.isascii() or not part.isdigit():
            raise ValueError(f"invalid semver component {part!r} in {version!r}")
        parsed.append(int(part))
    return (parsed[0], parsed[1], parsed[2])


def is_valid_sha384_hex(value: Any) -> bool:
    """Return True if ``value`` is a 96-character hexadecimal SHA-384 digest string."""
    if not isinstance(value, str) or len(value) != SHA384_HEX_LENGTH:
        return False
    return all(ch in _HEX_CHARS for ch in value)


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def canonical_receipt_sha384(receipt_dict: Mapping[str, Any]) -> str:
    """Compute the SHA-384 hex digest of a receipt dict excluding ``summary_sha384``."""
    filtered = {k: v for k, v in receipt_dict.items() if k != "summary_sha384"}
    return hashlib.sha384(_canonical_json_bytes(filtered)).hexdigest()


def verify_soak_receipt_digest(receipt_dict: Mapping[str, Any]) -> bool:
    """Verify ``summary_sha384`` on a serialized soak receipt (fail-closed)."""
    if not isinstance(receipt_dict, Mapping):
        return False
    recorded = receipt_dict.get("summary_sha384")
    if not is_valid_sha384_hex(recorded):
        return False
    expected = canonical_receipt_sha384(receipt_dict)
    return hmac.compare_digest(expected.lower(), recorded.lower())


def _tamper_digest_hex(digest_hex: str) -> str:
    """Return a syntactically valid 96-char hex digest guaranteed to differ from input."""
    replacement = "0" if digest_hex[0].lower() != "0" else "f"
    return replacement * SHA384_HEX_LENGTH


@dataclass(frozen=True, slots=True)
class UpgradeNodeEvent:
    """Lightweight streaming event for a single node upgrade transition."""

    index: int
    node_id: str
    repo: str
    platform: str
    ring: str
    previous_version: str
    target_version: str
    artifact_sha384: str
    expected_sha384: str


@dataclass(frozen=True)
class SoakFaultRecord:
    """First observed fault record for a specific fault category."""

    kind: str
    index: int
    node_id: str
    repo: str
    platform: str
    ring: str
    previous_version: str
    target_version: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "index": self.index,
            "node_id": self.node_id,
            "repo": self.repo,
            "platform": self.platform,
            "ring": self.ring,
            "previous_version": self.previous_version,
            "target_version": self.target_version,
            "detail": self.detail,
        }


@dataclass(slots=True)
class _RepoProgressTracker:
    """Bounded per-repository state retained during streaming verification."""

    repo: str
    node_count: int = 0
    converged_count: int = 0
    downgrade_count: int = 0
    digest_mismatch_count: int = 0
    invalid_event_count: int = 0
    high_water_version: str = ""
    high_water_tuple: tuple[int, int, int] = (0, 0, 0)
    last_version: str = ""
    last_tuple: tuple[int, int, int] = (0, 0, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "node_count": self.node_count,
            "converged_count": self.converged_count,
            "downgrade_count": self.downgrade_count,
            "digest_mismatch_count": self.digest_mismatch_count,
            "invalid_event_count": self.invalid_event_count,
            "high_water_version": self.high_water_version,
            "last_version": self.last_version,
        }


@dataclass(frozen=True)
class FleetUpgradeSoakResult:
    """Deterministic tamper-evident aggregate receipt for a 100K-node soak run."""

    schema_version: str
    total_nodes: int
    processed_nodes: int
    converged_nodes: int
    failed_nodes: int
    converged: bool
    previous_version: str
    target_version: str
    repos: tuple[str, ...]
    platforms_covered: tuple[str, ...]
    rings_covered: tuple[str, ...]
    per_repo_summary: dict[str, dict[str, Any]]
    downgrade_fault_count: int
    digest_fault_count: int
    invalid_fault_count: int
    first_downgrade_fault: SoakFaultRecord | None
    first_digest_fault: SoakFaultRecord | None
    first_invalid_fault: SoakFaultRecord | None
    blocking_reasons: tuple[str, ...]
    rolling_provenance_sha384: str
    peak_traced_bytes: int
    current_traced_bytes: int
    stream_window_objects: int
    tracked_repos: int
    generated_utc: str
    summary_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "total_nodes": self.total_nodes,
            "processed_nodes": self.processed_nodes,
            "converged_nodes": self.converged_nodes,
            "failed_nodes": self.failed_nodes,
            "converged": self.converged,
            "previous_version": self.previous_version,
            "target_version": self.target_version,
            "repos": list(self.repos),
            "platforms_covered": list(self.platforms_covered),
            "rings_covered": list(self.rings_covered),
            "per_repo_summary": {k: dict(v) for k, v in self.per_repo_summary.items()},
            "downgrade_fault_count": self.downgrade_fault_count,
            "digest_fault_count": self.digest_fault_count,
            "invalid_fault_count": self.invalid_fault_count,
            "first_downgrade_fault": (
                self.first_downgrade_fault.to_dict()
                if self.first_downgrade_fault is not None
                else None
            ),
            "first_digest_fault": (
                self.first_digest_fault.to_dict()
                if self.first_digest_fault is not None
                else None
            ),
            "first_invalid_fault": (
                self.first_invalid_fault.to_dict()
                if self.first_invalid_fault is not None
                else None
            ),
            "blocking_reasons": list(self.blocking_reasons),
            "rolling_provenance_sha384": self.rolling_provenance_sha384,
            "peak_traced_bytes": self.peak_traced_bytes,
            "current_traced_bytes": self.current_traced_bytes,
            "stream_window_objects": self.stream_window_objects,
            "tracked_repos": self.tracked_repos,
            "generated_utc": self.generated_utc,
            "summary_sha384": self.summary_sha384,
        }


def iter_simulated_upgrade_events(
    *,
    node_count: int = DEFAULT_SOAK_NODE_COUNT,
    repos: Sequence[str] = DEFAULT_SOAK_REPOS,
    platforms: Sequence[str] = PLATFORMS,
    rings: Sequence[str] = RING_ORDER,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
    artifact: ReleaseArtifact | None = None,
    inject_downgrade_at_index: int | None = None,
    inject_downgrade_indices: Iterable[int] = (),
    inject_downgrade_version: str = "0.9.0",
    inject_tampered_digest_at_index: int | None = None,
    inject_tampered_digest_indices: Iterable[int] = (),
) -> Iterator[UpgradeNodeEvent]:
    """Lazily yield deterministic simulated upgrade events one node at a time."""
    if node_count < 0:
        raise ValueError(f"node_count must be >= 0, got {node_count}")
    repo_tuple = tuple(repos)
    platform_tuple = tuple(platforms)
    ring_tuple = tuple(rings)
    if not repo_tuple:
        raise ValueError("repos must not be empty")
    if not platform_tuple:
        raise ValueError("platforms must not be empty")
    if not ring_tuple:
        raise ValueError("rings must not be empty")

    active_artifact = artifact if artifact is not None else build_release_artifact(target_version)
    expected_sha = active_artifact.sha384_hex
    tampered_sha = _tamper_digest_hex(expected_sha)

    downgrade_set = set(inject_downgrade_indices)
    if inject_downgrade_at_index is not None:
        downgrade_set.add(inject_downgrade_at_index)

    tampered_set = set(inject_tampered_digest_indices)
    if inject_tampered_digest_at_index is not None:
        tampered_set.add(inject_tampered_digest_at_index)

    repo_count = len(repo_tuple)
    platform_count = len(platform_tuple)
    ring_count = len(ring_tuple)
    repo_platform_span = repo_count * platform_count

    for idx in range(node_count):
        repo = repo_tuple[idx % repo_count]
        platform = platform_tuple[(idx // repo_count) % platform_count]
        ring = ring_tuple[(idx // repo_platform_span) % ring_count]
        ev_target = inject_downgrade_version if idx in downgrade_set else target_version
        ev_artifact_sha = tampered_sha if idx in tampered_set else expected_sha
        yield UpgradeNodeEvent(
            index=idx,
            node_id=f"{repo}-{platform}-{ring}-{idx:06d}",
            repo=repo,
            platform=platform,
            ring=ring,
            previous_version=previous_version,
            target_version=ev_target,
            artifact_sha384=ev_artifact_sha,
            expected_sha384=expected_sha,
        )


def _finalize_soak_result(
    *,
    total_nodes: int,
    processed_nodes: int,
    converged_nodes: int,
    failed_nodes: int,
    previous_version: str,
    target_version: str,
    repos: tuple[str, ...],
    platforms_covered: tuple[str, ...],
    rings_covered: tuple[str, ...],
    per_repo_summary: dict[str, dict[str, Any]],
    downgrade_fault_count: int,
    digest_fault_count: int,
    invalid_fault_count: int,
    first_downgrade_fault: SoakFaultRecord | None,
    first_digest_fault: SoakFaultRecord | None,
    first_invalid_fault: SoakFaultRecord | None,
    blocking_reasons: list[str],
    rolling_provenance_sha384: str,
    peak_traced_bytes: int,
    current_traced_bytes: int,
    timestamp: str,
) -> FleetUpgradeSoakResult:
    converged = (
        processed_nodes == total_nodes
        and failed_nodes == 0
        and downgrade_fault_count == 0
        and digest_fault_count == 0
        and invalid_fault_count == 0
        and not blocking_reasons
    )
    unsigned_dict: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "total_nodes": total_nodes,
        "processed_nodes": processed_nodes,
        "converged_nodes": converged_nodes,
        "failed_nodes": failed_nodes,
        "converged": converged,
        "previous_version": previous_version,
        "target_version": target_version,
        "repos": list(repos),
        "platforms_covered": list(platforms_covered),
        "rings_covered": list(rings_covered),
        "per_repo_summary": {k: dict(v) for k, v in per_repo_summary.items()},
        "downgrade_fault_count": downgrade_fault_count,
        "digest_fault_count": digest_fault_count,
        "invalid_fault_count": invalid_fault_count,
        "first_downgrade_fault": (
            first_downgrade_fault.to_dict() if first_downgrade_fault is not None else None
        ),
        "first_digest_fault": (
            first_digest_fault.to_dict() if first_digest_fault is not None else None
        ),
        "first_invalid_fault": (
            first_invalid_fault.to_dict() if first_invalid_fault is not None else None
        ),
        "blocking_reasons": list(blocking_reasons),
        "rolling_provenance_sha384": rolling_provenance_sha384,
        "peak_traced_bytes": peak_traced_bytes,
        "current_traced_bytes": current_traced_bytes,
        "stream_window_objects": 1,
        "tracked_repos": len(per_repo_summary),
        "generated_utc": timestamp,
    }
    summary_sha384 = canonical_receipt_sha384(unsigned_dict)
    return FleetUpgradeSoakResult(
        schema_version=SCHEMA_VERSION,
        total_nodes=total_nodes,
        processed_nodes=processed_nodes,
        converged_nodes=converged_nodes,
        failed_nodes=failed_nodes,
        converged=converged,
        previous_version=previous_version,
        target_version=target_version,
        repos=repos,
        platforms_covered=platforms_covered,
        rings_covered=rings_covered,
        per_repo_summary=per_repo_summary,
        downgrade_fault_count=downgrade_fault_count,
        digest_fault_count=digest_fault_count,
        invalid_fault_count=invalid_fault_count,
        first_downgrade_fault=first_downgrade_fault,
        first_digest_fault=first_digest_fault,
        first_invalid_fault=first_invalid_fault,
        blocking_reasons=tuple(blocking_reasons),
        rolling_provenance_sha384=rolling_provenance_sha384,
        peak_traced_bytes=peak_traced_bytes,
        current_traced_bytes=current_traced_bytes,
        stream_window_objects=1,
        tracked_repos=len(per_repo_summary),
        generated_utc=timestamp,
        summary_sha384=summary_sha384,
    )


def verify_upgrade_event_stream(
    events: Iterable[UpgradeNodeEvent],
    *,
    repos: Sequence[str] = DEFAULT_SOAK_REPOS,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
    artifact: ReleaseArtifact | None = None,
    expected_total_nodes: int | None = None,
    measure_memory: bool = True,
    generated_utc: str | None = None,
) -> FleetUpgradeSoakResult:
    """Consume an upgrade event stream in O(1) memory and emit a signed receipt."""
    timestamp = (
        str(generated_utc).strip()
        if generated_utc is not None and str(generated_utc).strip()
        else _utc_now_iso()
    )
    active_artifact = artifact if artifact is not None else build_release_artifact(target_version)
    expected_artifact_sha = active_artifact.sha384_hex.lower()

    trackers: dict[str, _RepoProgressTracker] = {
        repo: _RepoProgressTracker(repo=repo) for repo in repos
    }
    hasher = hashlib.sha384()
    seen_platforms: set[str] = set()
    seen_rings: set[str] = set()
    processed_nodes = 0
    converged_nodes = 0
    failed_nodes = 0
    downgrade_fault_count = 0
    digest_fault_count = 0
    invalid_fault_count = 0
    first_downgrade_fault: SoakFaultRecord | None = None
    first_digest_fault: SoakFaultRecord | None = None
    first_invalid_fault: SoakFaultRecord | None = None

    started_tracing = False
    if measure_memory and not tracemalloc.is_tracing():
        tracemalloc.start()
        started_tracing = True

    try:
        for event in events:
            processed_nodes += 1
            tracker = trackers.get(event.repo)
            if tracker is None:
                tracker = _RepoProgressTracker(repo=event.repo)
                trackers[event.repo] = tracker
            tracker.node_count += 1
            seen_platforms.add(event.platform)
            seen_rings.add(event.ring)

            event_invalid_reason = ""
            prev_tuple: tuple[int, int, int] | None = None
            target_tuple: tuple[int, int, int] | None = None

            if event.platform not in _VALID_PLATFORMS:
                event_invalid_reason = f"unsupported platform {event.platform!r}"
            elif event.ring not in _VALID_RINGS:
                event_invalid_reason = f"unsupported ring {event.ring!r}"
            elif not is_valid_sha384_hex(event.artifact_sha384):
                event_invalid_reason = "invalid artifact_sha384 hex digest"
            elif not is_valid_sha384_hex(event.expected_sha384):
                event_invalid_reason = "invalid expected_sha384 hex digest"
            else:
                try:
                    prev_tuple = parse_semver_tuple(event.previous_version)
                    target_tuple = parse_semver_tuple(event.target_version)
                except (ValueError, TypeError) as exc:
                    event_invalid_reason = str(exc)

            status = "converged"
            if event_invalid_reason:
                invalid_fault_count += 1
                tracker.invalid_event_count += 1
                failed_nodes += 1
                status = "invalid"
                if first_invalid_fault is None:
                    first_invalid_fault = SoakFaultRecord(
                        kind="invalid_event",
                        index=event.index,
                        node_id=event.node_id,
                        repo=event.repo,
                        platform=event.platform,
                        ring=event.ring,
                        previous_version=event.previous_version,
                        target_version=event.target_version,
                        detail=event_invalid_reason,
                    )
            else:
                assert prev_tuple is not None
                assert target_tuple is not None

                ev_sha_lower = event.artifact_sha384.lower()
                exp_sha_lower = event.expected_sha384.lower()
                if ev_sha_lower == expected_artifact_sha:
                    digest_ok = verify_artifact_sha384(active_artifact, event.expected_sha384)
                else:
                    digest_ok = ev_sha_lower == exp_sha_lower

                downgrade_reason = ""
                if target_tuple < prev_tuple:
                    downgrade_reason = (
                        f"target version {event.target_version} < previous {event.previous_version}"
                    )
                elif tracker.high_water_version and target_tuple < tracker.high_water_tuple:
                    downgrade_reason = (
                        f"target version {event.target_version} < repo high-water "
                        f"{tracker.high_water_version}"
                    )

                if not digest_ok:
                    digest_fault_count += 1
                    tracker.digest_mismatch_count += 1
                    status = "digest_mismatch"
                    if first_digest_fault is None:
                        first_digest_fault = SoakFaultRecord(
                            kind="digest_mismatch",
                            index=event.index,
                            node_id=event.node_id,
                            repo=event.repo,
                            platform=event.platform,
                            ring=event.ring,
                            previous_version=event.previous_version,
                            target_version=event.target_version,
                            detail=(
                                f"artifact sha384 {ev_sha_lower[:16]}... != "
                                f"expected {exp_sha_lower[:16]}..."
                            ),
                        )

                if downgrade_reason:
                    downgrade_fault_count += 1
                    tracker.downgrade_count += 1
                    status = "downgrade" if digest_ok else "downgrade+digest_mismatch"
                    if first_downgrade_fault is None:
                        first_downgrade_fault = SoakFaultRecord(
                            kind="downgrade",
                            index=event.index,
                            node_id=event.node_id,
                            repo=event.repo,
                            platform=event.platform,
                            ring=event.ring,
                            previous_version=event.previous_version,
                            target_version=event.target_version,
                            detail=downgrade_reason,
                        )

                if digest_ok and not downgrade_reason:
                    converged_nodes += 1
                    tracker.converged_count += 1
                    if not tracker.high_water_version or target_tuple >= tracker.high_water_tuple:
                        tracker.high_water_tuple = target_tuple
                        tracker.high_water_version = event.target_version
                    tracker.last_tuple = target_tuple
                    tracker.last_version = event.target_version
                else:
                    failed_nodes += 1

            frame = (
                f"{event.index}|{event.node_id}|{event.repo}|{event.platform}|{event.ring}|"
                f"{event.previous_version}|{event.target_version}|"
                f"{event.artifact_sha384.lower()}|{event.expected_sha384.lower()}|{status}\n"
            )
            hasher.update(frame.encode("utf-8"))

        if measure_memory and tracemalloc.is_tracing():
            current_traced_bytes, peak_traced_bytes = tracemalloc.get_traced_memory()
        else:
            current_traced_bytes, peak_traced_bytes = 0, 0
    finally:
        if started_tracing:
            tracemalloc.stop()

    total_nodes = expected_total_nodes if expected_total_nodes is not None else processed_nodes
    blocking_reasons: list[str] = []
    if processed_nodes != total_nodes:
        blocking_reasons.append(
            f"processed_nodes {processed_nodes} != expected total_nodes {total_nodes}"
        )
    if downgrade_fault_count:
        blocking_reasons.append(
            f"detected {downgrade_fault_count} monotonic version downgrade fault(s)"
        )
    if digest_fault_count:
        blocking_reasons.append(
            f"detected {digest_fault_count} tampered SHA-384 provenance digest fault(s)"
        )
    if invalid_fault_count:
        blocking_reasons.append(
            f"detected {invalid_fault_count} invalid upgrade event fault(s)"
        )

    per_repo_summary = {repo: tracker.to_dict() for repo, tracker in trackers.items()}
    return _finalize_soak_result(
        total_nodes=total_nodes,
        processed_nodes=processed_nodes,
        converged_nodes=converged_nodes,
        failed_nodes=failed_nodes,
        previous_version=previous_version,
        target_version=target_version,
        repos=tuple(trackers.keys()),
        platforms_covered=tuple(sorted(seen_platforms)),
        rings_covered=tuple(ring for ring in RING_ORDER if ring in seen_rings),
        per_repo_summary=per_repo_summary,
        downgrade_fault_count=downgrade_fault_count,
        digest_fault_count=digest_fault_count,
        invalid_fault_count=invalid_fault_count,
        first_downgrade_fault=first_downgrade_fault,
        first_digest_fault=first_digest_fault,
        first_invalid_fault=first_invalid_fault,
        blocking_reasons=blocking_reasons,
        rolling_provenance_sha384=hasher.hexdigest(),
        peak_traced_bytes=peak_traced_bytes,
        current_traced_bytes=current_traced_bytes,
        timestamp=timestamp,
    )


def run_fleet_upgrade_100k_soak_crucible(
    *,
    node_count: int = DEFAULT_SOAK_NODE_COUNT,
    repos: Sequence[str] = DEFAULT_SOAK_REPOS,
    platforms: Sequence[str] = PLATFORMS,
    rings: Sequence[str] = RING_ORDER,
    previous_version: str = "1.0.0",
    target_version: str = "2.0.0",
    artifact: ReleaseArtifact | None = None,
    inject_downgrade_at_index: int | None = None,
    inject_downgrade_indices: Iterable[int] = (),
    inject_downgrade_version: str = "0.9.0",
    inject_tampered_digest_at_index: int | None = None,
    inject_tampered_digest_indices: Iterable[int] = (),
    measure_memory: bool = True,
    generated_utc: str | None = None,
) -> FleetUpgradeSoakResult:
    """Run the 100K-node multi-repo upgrade convergence & PQC provenance soak crucible."""
    active_artifact = artifact if artifact is not None else build_release_artifact(target_version)
    stream = iter_simulated_upgrade_events(
        node_count=node_count,
        repos=repos,
        platforms=platforms,
        rings=rings,
        previous_version=previous_version,
        target_version=target_version,
        artifact=active_artifact,
        inject_downgrade_at_index=inject_downgrade_at_index,
        inject_downgrade_indices=inject_downgrade_indices,
        inject_downgrade_version=inject_downgrade_version,
        inject_tampered_digest_at_index=inject_tampered_digest_at_index,
        inject_tampered_digest_indices=inject_tampered_digest_indices,
    )
    return verify_upgrade_event_stream(
        stream,
        repos=repos,
        previous_version=previous_version,
        target_version=target_version,
        artifact=active_artifact,
        expected_total_nodes=node_count,
        measure_memory=measure_memory,
        generated_utc=generated_utc,
    )
