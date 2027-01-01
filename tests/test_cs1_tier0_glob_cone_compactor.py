"""Behavioral and adversarial tests for Tier-0 glob-matched progressive cone compactor (#8377)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.memory.cone_compactor import (
    TIER0_DEFAULT_MAX_CHARS,
    TIER0_TOP_SCARS,
    compact_tier0_cone,
    score_glob_intersection,
)
from fractalpus.memory_cone_injector import (
    MAX_CONE_INJECTION_CHARS,
    TIER0_CONE_MAX_CHARS,
    inject_tier0_cone,
)


def _make_flat_cone_entries(count: int = 40) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for idx in range(count):
        if idx < 3:
            entries.append(
                {
                    "kind": "scar",
                    "record_id": f"scar-match-{idx}",
                    "scope": f"fractalpus/memory/cone_mod_{idx}.py",
                    "summary": (
                        f"Matched scar {idx} guard against deadlock on "
                        f"fractalpus/memory/cone_mod_{idx}.py when compacting cones."
                    ),
                    "severity": "high" if idx < 2 else "medium",
                    "score": 0.95 - (idx * 0.1),
                }
            )
        else:
            entries.append(
                {
                    "kind": "scar",
                    "record_id": f"scar-unrelated-{idx}",
                    "scope": f"fractalpus/unrelated_pkg/file_{idx}.py",
                    "summary": (
                        f"Unrelated scar {idx} verbose historical note padding "
                        + ("detailToken " * 14)
                    ),
                    "severity": "low",
                    "score": 0.2,
                }
            )
    return entries


def test_tier0_compresses_8192_flat_cone_under_600_chars_with_75pct_reduction() -> None:
    entries = _make_flat_cone_entries(45)
    raw_flat = "\n".join(str(e["summary"]) for e in entries)
    assert len(raw_flat) >= 8192

    res = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        contract_hash="sha256:abc123def456",
        max_chars=TIER0_DEFAULT_MAX_CHARS,
        top_scars=TIER0_TOP_SCARS,
    )

    assert len(res.block) <= TIER0_DEFAULT_MAX_CHARS
    assert res.output_chars == len(res.block)
    assert res.token_reduction_pct >= 75.0
    assert "contract_hash=sha256:abc123def456" in res.block
    assert "scar-match-0" in res.block
    assert "scar-match-1" in res.block
    assert "scar-match-2" not in res.block
    assert "scar-unrelated-" not in res.block


def test_score_glob_intersection_and_unrelated_exclusion() -> None:
    owned = ["fractalpus/memory/*.py"]
    exact_score = score_glob_intersection(
        {"scope": "fractalpus/memory/cone_compactor.py"}, owned
    )
    unrelated_score = score_glob_intersection(
        {"scope": "fractalpus/ui/theme.py"}, owned
    )
    assert exact_score >= 0.85
    assert unrelated_score == 0.0


def test_tier0_never_truncates_mid_word() -> None:
    long_word_summary = " ".join(f"architectureToken{i}" for i in range(60))
    entries = [
        {
            "kind": "scar",
            "record_id": "scar-long-0",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": long_word_summary,
            "severity": "critical",
            "score": 1.0,
        }
    ]
    res = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        max_chars=180,
    )
    assert len(res.block) <= 180
    for token in res.block.split():
        if token.startswith("architectureToken"):
            suffix = token.removeprefix("architectureToken")
            assert suffix.isdigit(), f"Mid-word truncation detected: {token!r}"


def test_tier0_digest_determinism_and_dedup_suppression() -> None:
    entries = _make_flat_cone_entries(5)
    first = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        contract_hash="sha256:deadbeef",
    )
    second = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        contract_hash="sha256:deadbeef",
    )
    assert first.digest_sha256 == second.digest_sha256
    assert re.fullmatch(r"[0-9a-f]{64}", first.digest_sha256)
    assert first.deduped_suppressed is False

    suppressed_by_last = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        contract_hash="sha256:deadbeef",
        last_digest_sha256=first.digest_sha256,
    )
    assert suppressed_by_last.deduped_suppressed is True
    assert suppressed_by_last.block == ""

    suppressed_by_set = compact_tier0_cone(
        entries=entries,
        owned_globs=["fractalpus/memory/**"],
        contract_hash="sha256:deadbeef",
        seen_digests={first.digest_sha256},
    )
    assert suppressed_by_set.deduped_suppressed is True
    assert suppressed_by_set.block == ""


def test_inject_tier0_cone_preserves_full_ceiling_constant(tmp_path: Path) -> None:
    assert MAX_CONE_INJECTION_CHARS == 8192
    assert TIER0_CONE_MAX_CHARS == 600

    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    graveyard = ops_dir / "graveyard.jsonl"
    rows = [
        {
            "record_id": f"scar-alpha-{i}",
            "kind": "causal_scar",
            "summary": f"Alpha scar {i} protect memory cone boundaries " + ("padding " * 18),
            "t_valid": "2026-01-01T00:00:00Z",
            "status": "active",
            "owned_globs": ["alpha/**"],
        }
        for i in range(4)
    ]
    graveyard.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    res = inject_tier0_cone(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        contract_hash="sha256:contract999",
        record_ledger=False,
    )
    assert len(res.block) <= TIER0_CONE_MAX_CHARS
    assert "contract_hash=sha256:contract999" in res.block
    assert re.fullmatch(r"[0-9a-f]{64}", res.digest_sha256)
    assert res.deduped_suppressed is False

    dup = inject_tier0_cone(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        contract_hash="sha256:contract999",
        last_digest_sha256=res.digest_sha256,
        record_ledger=False,
    )
    assert dup.deduped_suppressed is True
    assert dup.block == ""
