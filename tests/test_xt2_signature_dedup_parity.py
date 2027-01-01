"""Parity tests for scar_cluster_s0 signature deduplication and deterministic sorting."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "scar_cluster_s0"
SIG_DEDUP_BLOOD = CRATE_DIR / "src" / "signature_dedup.blood"

FNV1A_64_OFFSET = 14695981039346656037
FNV1A_64_PRIME = 1099511628211
U64_MASK = (1 << 64) - 1

EXPECTED_PUB_FNS = (
    "sig_fnv1a_64",
    "cluster_id_for_signature",
    "collapse_duplicate_ids",
    "count_collapsed_duplicates",
    "sort_clusters_deterministic",
    "total_unique_cluster_ids",
    "test_signature_dedup_self",
)


@dataclass(frozen=True)
class ScarCluster:
    """Minimal Python mirror of scar_cluster_s0's ScarCluster record."""

    cluster_id: str
    signature: str
    count: int
    ids: tuple[str, ...] = ()


def fnv1a_64(text: str) -> int:
    """Compute 64-bit FNV-1a hash of UTF-8 text."""
    h = FNV1A_64_OFFSET
    for byte in text.encode("utf-8"):
        h ^= byte
        h = (h * FNV1A_64_PRIME) & U64_MASK
    return h


def cluster_id_for_signature(sig: str) -> str:
    """Return deterministic cluster ID for a normalized signature."""
    return f"sc-{fnv1a_64(sig)}"


def normalize_error_signature(raw: str) -> str:
    """Normalize an error message into a compact deterministic signature."""
    collapsed = re.sub(r"\s+", " ", raw.strip()).lower()
    return re.sub(r"\b\d+\b", "<n>", collapsed)


def collapse_duplicate_ids(ids: list[str] | tuple[str, ...]) -> list[str]:
    """Trim IDs, drop empties, and deduplicate preserving first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw_id in ids:
        trimmed = raw_id.strip()
        if not trimmed or trimmed in seen:
            continue
        seen.add(trimmed)
        result.append(trimmed)
    return result


def count_collapsed_duplicates(raw_count: int, unique_count: int) -> int:
    """Return saturating difference between raw and unique ID counts."""
    return max(0, raw_count - unique_count)


def sort_clusters_deterministic(clusters: list[ScarCluster]) -> list[ScarCluster]:
    """Sort clusters by count desc, signature asc, then cluster_id asc."""
    return sorted(clusters, key=lambda c: (-c.count, c.signature, c.cluster_id))


def test_fnv1a_64_and_cluster_id_deterministic() -> None:
    """FNV-1a 64-bit hash and cluster ID must be stable and well-formed."""
    sig = "timeout waiting for worker"
    digest = fnv1a_64(sig)
    assert 0 <= digest <= U64_MASK
    assert digest == fnv1a_64(sig)
    assert fnv1a_64("") == FNV1A_64_OFFSET
    assert fnv1a_64(sig) != fnv1a_64(sig + "!")

    cid = cluster_id_for_signature(sig)
    assert cid == f"sc-{digest}"
    assert cid == cluster_id_for_signature(sig)


def test_normalize_error_signature() -> None:
    """Normalization trims, lowercases, collapses whitespace, and masks numbers."""
    raw_a = "  Timeout   after 42 ms on node 7\n"
    raw_b = "timeout after 99 ms on node 3"
    assert normalize_error_signature(raw_a) == normalize_error_signature(raw_b)
    assert normalize_error_signature(raw_a) == "timeout after <n> ms on node <n>"


def test_collapse_duplicate_ids_and_counts() -> None:
    """Duplicate collapse trims, skips empties, and preserves first-seen order."""
    raw = ["  id-2 ", "", "id-1", "id-2", "   ", " id-1", "id-3"]
    collapsed = collapse_duplicate_ids(raw)
    assert collapsed == ["id-2", "id-1", "id-3"]

    non_empty_count = sum(1 for item in raw if item.strip())
    assert non_empty_count == 5
    assert count_collapsed_duplicates(non_empty_count, len(collapsed)) == 2
    assert count_collapsed_duplicates(2, 5) == 0


def test_sort_clusters_deterministic() -> None:
    """Clusters sort by count desc, signature asc, then cluster_id asc."""
    c1 = ScarCluster(cluster_id="sc-9", signature="b", count=2)
    c2 = ScarCluster(cluster_id="sc-2", signature="a", count=2)
    c3 = ScarCluster(cluster_id="sc-1", signature="a", count=2)
    c4 = ScarCluster(cluster_id="sc-5", signature="z", count=5)

    ordered = sort_clusters_deterministic([c1, c2, c3, c4])
    assert ordered == [c4, c3, c2, c1]


def test_signature_dedup_blood_contract() -> None:
    """Verify signature_dedup.blood exists and satisfies module hygiene contract."""
    assert SIG_DEDUP_BLOOD.is_file(), f"Missing {SIG_DEDUP_BLOOD.name}"
    text = SIG_DEDUP_BLOOD.read_text(encoding="utf-8")

    assert "namespace scar_cluster_s0" in text
    assert "#[test]" not in text
    assert "@test" not in text
    assert "INVENTED_CAP" not in text

    for symbol in EXPECTED_PUB_FNS:
        assert f"pub fn {symbol}" in text, f"Missing pub fn {symbol}"


def test_blood_test_if_binary_present() -> None:
    """Run `blood test` in scar_cluster_s0 when the blood binary is available."""
    blood_locator = pytest.importorskip("fractalpus.blood_locator")
    blood_bin = blood_locator.find_blood()
    if not blood_bin:
        pytest.skip("blood binary not found")

    result = subprocess.run(
        [str(blood_bin), "test"],
        cwd=CRATE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"blood test failed (rc={result.returncode}):\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
