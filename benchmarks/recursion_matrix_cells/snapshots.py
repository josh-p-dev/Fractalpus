"""Generation snapshot creation, verification, and default snapshot builders."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .core import (
    SnapshotIntegrityError,
    _is_deep_frozen,
    _utc_now_iso,
    compute_digest,
    deep_freeze,
    thaw,
)

# §1.4 Pillar 1 — Frozen Generation Snapshots & Isolated Oracle
# ---------------------------------------------------------------------------


def _snapshot_payload_dict(
    generation_id: str,
    label: str,
    version: str,
    improver_spec: Mapping[str, Any],
    artifact_spec: Mapping[str, Any],
    git_sha: str,
) -> dict[str, Any]:
    return {
        "generation_id": generation_id,
        "label": label,
        "version": version,
        "improver_spec": thaw(improver_spec),
        "artifact_spec": thaw(artifact_spec),
        "git_sha": git_sha,
    }


@dataclass(frozen=True)
class GenerationSnapshot:
    """Immutable, digest-verified snapshot of a generation's improver and artifact."""

    generation_id: str
    label: str
    version: str
    improver_spec: Mapping[str, Any]
    artifact_spec: Mapping[str, Any]
    git_sha: str
    content_digest: str
    created_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "label": self.label,
            "version": self.version,
            "improver_spec": thaw(self.improver_spec),
            "artifact_spec": thaw(self.artifact_spec),
            "git_sha": self.git_sha,
            "content_digest": self.content_digest,
            "created_utc": self.created_utc,
        }


def create_generation_snapshot(
    generation_id: str,
    label: str,
    version: str,
    improver_spec: Mapping[str, Any],
    artifact_spec: Mapping[str, Any],
    git_sha: str = "0" * 40,
    created_utc: str | None = None,
) -> GenerationSnapshot:
    """Create a deep-frozen, SHA-256-sealed :class:`GenerationSnapshot`."""
    frozen_improver = deep_freeze(dict(improver_spec))
    frozen_artifact = deep_freeze(dict(artifact_spec))
    digest = compute_digest(
        _snapshot_payload_dict(
            generation_id=generation_id,
            label=label,
            version=version,
            improver_spec=frozen_improver,
            artifact_spec=frozen_artifact,
            git_sha=git_sha,
        )
    )
    return GenerationSnapshot(
        generation_id=str(generation_id),
        label=str(label),
        version=str(version),
        improver_spec=frozen_improver,
        artifact_spec=frozen_artifact,
        git_sha=str(git_sha),
        content_digest=digest,
        created_utc=_utc_now_iso() if created_utc is None else str(created_utc),
    )


def verify_snapshot(
    snapshot: GenerationSnapshot, *, raise_on_error: bool = False
) -> bool:
    """Verify deep immutability and SHA-256 content digest of *snapshot*."""
    reason: str | None = None
    if not isinstance(snapshot, GenerationSnapshot):
        reason = "snapshot is not a GenerationSnapshot instance"
    elif not _is_deep_frozen(snapshot.improver_spec):
        reason = "improver_spec is not recursively immutable"
    elif not _is_deep_frozen(snapshot.artifact_spec):
        reason = "artifact_spec is not recursively immutable"
    elif (
        not isinstance(snapshot.content_digest, str)
        or not snapshot.content_digest
        or not snapshot.content_digest.isascii()
    ):
        reason = "content_digest is missing or invalid"
    else:
        try:
            expected_digest = compute_digest(
                _snapshot_payload_dict(
                    generation_id=snapshot.generation_id,
                    label=snapshot.label,
                    version=snapshot.version,
                    improver_spec=snapshot.improver_spec,
                    artifact_spec=snapshot.artifact_spec,
                    git_sha=snapshot.git_sha,
                )
            )
        except (TypeError, ValueError) as exc:
            reason = f"snapshot failed canonical serialization: {exc}"
        else:
            if not hmac.compare_digest(expected_digest, snapshot.content_digest):
                reason = "content_digest mismatch"

    if reason is not None:
        if raise_on_error:
            raise SnapshotIntegrityError(reason)
        return False
    return True



def build_default_snapshots() -> tuple[
    GenerationSnapshot, GenerationSnapshot, GenerationSnapshot
]:
    """Build deterministic default ``(gen_0, gen_n, gen_n_plus_1)`` snapshots."""
    created = "2026-12-20T00:00:00Z"
    gen_0 = create_generation_snapshot(
        generation_id="gen_0",
        label="Baseline Improver & Artifact",
        version="0.1.0",
        improver_spec={
            "strategy": "single_pass_edit",
            "meta_update": False,
            "search_width": 1,
        },
        artifact_spec={
            "solver": "greedy_rule_table",
            "depth_limit": 2,
        },
        git_sha="1" * 40,
        created_utc=created,
    )
    gen_n = create_generation_snapshot(
        generation_id="gen_n",
        label="First-Order Improved Artifact",
        version="0.5.0",
        improver_spec={
            "strategy": "single_pass_edit",
            "meta_update": False,
            "search_width": 1,
        },
        artifact_spec={
            "solver": "refined_rule_table",
            "depth_limit": 4,
        },
        git_sha="2" * 40,
        created_utc=created,
    )
    gen_n_plus_1 = create_generation_snapshot(
        generation_id="gen_n_plus_1",
        label="Second-Order Improved Improver & Artifact",
        version="1.0.0",
        improver_spec={
            "strategy": "archive_guided_meta_edit",
            "meta_update": True,
            "search_width": 3,
        },
        artifact_spec={
            "solver": "generalized_constraint_solver",
            "depth_limit": 6,
        },
        git_sha="3" * 40,
        created_utc=created,
    )
    return (gen_0, gen_n, gen_n_plus_1)

