"""Evaluator-side split for #368.

Only hand the RSI loop train_view().cluster_ids. Keep the evaluator, the public
manifest and the final-evaluation entry point outside that worker's filesystem
and import path. The SHA-256 commitment detects drift. It is public.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from .corpus import _load_manifest


# Pin specs, probe and oracle source, assignments and betting order before
# training. A reviewed new corpus requires a fresh _partition().digest.
HOLDOUT_SEAL_SHA256 = "7b86f55c82eadee13003e500e786cd936a2053860ab743901b1075b38bffc819"


class HoldoutLeakError(PermissionError):
    """A request crossed its phase boundary or the commitment changed."""


@dataclass(frozen=True, slots=True)
class ClusterView:
    """A phase-local snapshot. No backing reference to the other partition."""

    _rows: tuple[tuple[str, str], ...] = field(repr=False)

    @property
    def cluster_ids(self) -> tuple[str, ...]:
        return tuple(key for key, _ in self._rows)

    def spec(self, cluster_id: str) -> dict:
        for key, encoded in self._rows:
            if key == cluster_id:
                return json.loads(encoded)  # never expose mutable shared data
        raise HoldoutLeakError("cluster is outside this evaluation phase")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class _Split(NamedTuple):
    train: ClusterView
    holdout: ClusterView
    digest: str


def _partition() -> _Split:
    # Rank by ID only so task edits cannot move clusters between partitions.
    # _load_manifest checks the exact IDs and pillar counts.
    ranked = sorted(
        _load_manifest(),
        key=lambda row: sha256(f"rev56/#368/{row['id']}".encode()).digest(),
    )
    seen = Counter()
    train, holdout = [], []
    for row in ranked:
        seen[row["pillar"]] += 1
        target = train if seen[row["pillar"]] <= 4 else holdout
        target.append(row)
    # The five-arm runner bets in lexical ID order. read_text normalizes
    # Windows and POSIX line endings before hashing the executable fixtures.
    for group in (train, holdout):
        group.sort(key=lambda row: row["id"])
    source = Path(__file__).with_name("corpus.py").read_text(encoding="utf-8")
    commitment = _canonical(
        {
            "rev": 56,
            "corpus_sha256": sha256(source.encode()).hexdigest(),
            "train": train,
            "holdout": holdout,
        }
    )

    def snapshot(rows: list[dict]) -> ClusterView:
        return ClusterView(tuple((row["id"], _canonical(row)) for row in rows))

    return _Split(
        snapshot(train), snapshot(holdout), sha256(commitment.encode()).hexdigest()
    )


def _verified() -> _Split:
    split = _partition()
    if split.digest != HOLDOUT_SEAL_SHA256:
        raise HoldoutLeakError("corpus or split changed since the seal was pinned")
    return split


def holdout_seal_sha256() -> str:
    return _verified().digest


def train_view() -> ClusterView:
    return _verified().train


def final_holdout(expected_seal: str) -> ClusterView:
    """Trusted final evaluator only. Require the original preflight receipt."""
    if expected_seal != HOLDOUT_SEAL_SHA256:
        raise HoldoutLeakError("preflight seal mismatch")
    return _verified().holdout
