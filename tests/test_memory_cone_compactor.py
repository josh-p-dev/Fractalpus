"""Unit and live-entrypoint behavioral tests for Memory Cone Compactor (#5763)."""

from __future__ import annotations

from datetime import datetime, timezone

from fractalpus.memory import (
    CompactionReceipt,
    assemble_memory_cone,
    assemble_memory_cone_python,
    compact_cone_records,
    compact_memory_cone,
    estimate_tokens,
    fnv1a_64_hex,
    is_critical_entry,
    is_entry_expired,
    parse_utc_timestamp,
)


def test_deduplicates_canonical_repels_and_scars_preserving_highest_severity_and_recency() -> None:
    now = datetime(2026, 5, 10, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "kind": "repel",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "reason": "Avoid blocking subprocess without timeout.",
            "severity": "medium",
            "strength": 0.4,
            "updated_at_utc": "2026-05-10T10:00:00Z",
            "source": "old-shift",
        },
        {
            "kind": "repel",
            "scope": "FRACTALPUS/MEMORY/NATIVE_CONE_BRIDGE.PY",
            "reason": "  avoid   blocking subprocess without timeout  ",
            "severity": "high",
            "strength": 0.9,
            "updated_at_utc": "2026-05-10T11:30:00Z",
            "source": "recent-shift",
        },
        {
            "kind": "scar",
            "record_id": "scar-lock",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": "Never mutate shared registry while iterating.",
            "severity": "low",
            "score": 0.3,
            "updated_at_utc": "2026-05-09T08:00:00Z",
        },
        {
            "kind": "scar",
            "record_id": "SCAR-LOCK",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": "Never mutate shared registry while iterating!",
            "severity": "critical",
            "score": 0.95,
            "updated_at_utc": "2026-05-10T11:45:00Z",
        },
    ]

    result = compact_memory_cone(entries, now_utc=now)
    receipt = result.receipt
    assert isinstance(receipt, CompactionReceipt)
    assert receipt.input_entries == 4
    assert receipt.output_entries == 2
    assert receipt.deduped == 2
    assert receipt.expired_pruned == 0
    assert receipt.critical_retained == 1
    assert receipt.estimated_tokens_saved > 0

    # Critical scar is ranked ahead of high-severity repel and preserves newest metadata.
    assert result.entries[0]["record_id"] == "SCAR-LOCK"
    assert result.entries[0]["severity"] == "critical"
    assert result.entries[0]["updated_at_utc"] == "2026-05-10T11:45:00Z"
    assert result.entries[1]["severity"] == "high"
    assert result.entries[1]["source"] == "recent-shift"


def test_prunes_expired_reason_expiry_ttl_entries_and_retains_active_ones() -> None:
    now = datetime(2026, 5, 10, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "kind": "repel",
            "scope": "fractalpus/bus/launcher.py",
            "reason": "Temporary lock contention during migration",
            "expires_at_utc": "2026-05-10T11:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/bus/router.py",
            "reason": "Short TTL pheromone expired",
            "deposited_at": parse_utc_timestamp("2026-05-10T11:30:00Z"),
            "ttl_seconds": 600,
        },
        {
            "kind": "scar",
            "record_id": "scar-expired-utc",
            "summary": "Legacy workaround no longer needed",
            "expiry_utc": "2026-05-09T00:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "reason": "Active repel within TTL",
            "deposited_at": parse_utc_timestamp("2026-05-10T11:55:00Z"),
            "ttl_seconds": 3600,
        },
        {
            "kind": "scar",
            "record_id": "p0-secret-guardrail",
            "summary": "P0 guardrail: never log API tokens or credentials",
            "severity": "p0",
            "expires_at_utc": "2026-06-01T00:00:00Z",
        },
    ]

    assert is_entry_expired(entries[0], now_utc=now) is True
    assert is_entry_expired(entries[1], now_utc=now) is True
    assert is_entry_expired(entries[2], now_utc=now) is True
    assert is_entry_expired(entries[3], now_utc=now) is False
    assert is_entry_expired(entries[4], now_utc=now) is False

    result = compact_memory_cone(entries, now_utc=now)
    assert result.receipt.input_entries == 5
    assert result.receipt.expired_pruned == 3
    assert result.receipt.output_entries == 2
    assert result.receipt.critical_retained == 1
    assert result.receipt.estimated_tokens_saved > 0
    assert any("p0-secret-guardrail" in line for line in result.lines)
    assert any("Active repel within TTL" in line for line in result.lines)
    assert all("Temporary lock contention" not in line for line in result.lines)


def test_critical_p0_guardrails_always_retained_under_tight_token_budget() -> None:
    now = datetime(2026, 5, 10, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        {
            "kind": "scar",
            "record_id": "p0-no-force-push",
            "summary": "Never force-push or bypass git safety hooks on main branch.",
            "severity": "critical",
            "score": 1.0,
            "updated_at_utc": "2026-05-10T11:00:00Z",
        },
        {
            "kind": "scar",
            "record_id": "p0-privacy-wall",
            "summary": "Keep real desktop captures strictly local outside git.",
            "critical": True,
            "score": 0.99,
            "updated_at_utc": "2026-05-10T10:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/ui/style.py",
            "reason": "Low-priority cosmetic lint reminder " + ("padding " * 25),
            "severity": "low",
            "score": 0.1,
            "updated_at_utc": "2026-05-01T00:00:00Z",
        },
        {
            "kind": "repel",
            "scope": "fractalpus/ui/theme.py",
            "reason": "Another low-priority verbose hint " + ("detail " * 25),
            "severity": "low",
            "score": 0.2,
            "updated_at_utc": "2026-05-02T00:00:00Z",
        },
    ]

    assert is_critical_entry(entries[0]) is True
    assert is_critical_entry(entries[1]) is True
    assert is_critical_entry(entries[2]) is False

    # Tight token budget trims non-critical verbose entries while retaining both P0 guardrails.
    result = compact_memory_cone(entries, now_utc=now, max_tokens=45)
    assert result.receipt.critical_retained == 2
    assert result.receipt.output_entries == 2
    assert result.receipt.budget_trimmed == 2
    assert result.receipt.estimated_tokens_saved > 0
    assert any("p0-no-force-push" in line for line in result.lines)
    assert any("p0-privacy-wall" in line for line in result.lines)
    assert all("cosmetic lint reminder" not in line for line in result.lines)


def test_compact_memory_cone_block_mode_dedups_and_prunes_inline_expiry() -> None:
    now = datetime(2026, 5, 10, 12, 0, 0, tzinfo=timezone.utc)
    raw_block = (
        "[Cone Memory & Pheromones]\n"
        "[repel:fractalpus/memory/foo.py] Avoid race condition.\n"
        "[repel:FRACTALPUS/MEMORY/FOO.PY]   avoid race condition  \n"
        "[repel:fractalpus/memory/bar.py] Stale lock expires_at_utc=2026-05-10T10:00:00Z\n"
        "[scar:p0-guard] P0 guardrail: verify receipts before claiming done."
    )

    result = compact_memory_cone(block=raw_block, now_utc=now)
    receipt_dict = result.receipt.to_dict()
    for required_key in (
        "input_entries",
        "output_entries",
        "expired_pruned",
        "deduped",
        "estimated_tokens_saved",
        "critical_retained",
    ):
        assert required_key in receipt_dict

    assert result.receipt.input_entries == 4
    assert result.receipt.expired_pruned == 1
    assert result.receipt.deduped == 1
    assert result.receipt.output_entries == 2
    assert result.receipt.critical_retained == 1
    assert result.block.startswith("[Cone Memory & Pheromones]\n")
    assert "Stale lock" not in result.block
    assert "[scar:p0-guard]" in result.block
    assert estimate_tokens(result.block) < estimate_tokens(raw_block)


def test_live_entrypoint_assemble_memory_cone_compacts_and_emits_receipt() -> None:
    """Live-seam behavioral test through assemble_memory_cone_python & assemble_memory_cone."""
    now_ts = parse_utc_timestamp("2026-05-10T12:00:00Z")
    assert now_ts is not None

    scars = [
        {
            "record_id": "p0-guardrail-1",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "summary": "Critical guardrail: fail closed on malformed native JSON.",
            "severity": "critical",
            "score": 0.99,
            "trust_tier": "receipt_verified",
            "updated_at_utc": "2026-05-10T11:50:00Z",
        },
        {
            "record_id": "scar-dup-1",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": "Keep compaction pure stdlib without external packages.",
            "severity": "medium",
            "score": 0.5,
            "trust_tier": "receipt_verified",
            "updated_at_utc": "2026-05-10T09:00:00Z",
        },
        {
            "record_id": "SCAR-DUP-1",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": "Keep compaction pure stdlib without external packages!",
            "severity": "high",
            "score": 0.85,
            "trust_tier": "receipt_verified",
            "updated_at_utc": "2026-05-10T11:40:00Z",
        },
        {
            "record_id": "scar-expired-1",
            "scope": "fractalpus/memory/cone_compactor.py",
            "summary": "Expired temporary scar that should be pruned.",
            "score": 0.9,
            "trust_tier": "receipt_verified",
            "expires_at_utc": "2026-05-10T08:00:00Z",
        },
    ]
    pheromones = [
        {
            "key": "repel-bridge-1",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "kind": "repel",
            "reason": "Avoid shell timeouts on Windows",
            "strength": 0.5,
            "deposited_at": now_ts - 20.0,
            "ttl_seconds": 600.0,
        },
        {
            "key": "repel-bridge-2",
            "scope": "FRACTALPUS/MEMORY/NATIVE_CONE_BRIDGE.PY",
            "kind": "repel",
            "reason": "  avoid shell timeouts on windows. ",
            "strength": 1.2,
            "deposited_at": now_ts - 5.0,
            "ttl_seconds": 600.0,
        },
        {
            "key": "repel-expired",
            "scope": "fractalpus/memory/native_cone_bridge.py",
            "kind": "repel",
            "reason": "Expired repel via expires_at_utc",
            "strength": 2.0,
            "deposited_at": now_ts - 10.0,
            "expires_at_utc": "2026-05-10T11:59:00Z",
        },
    ]

    py_res = assemble_memory_cone_python(
        owned_globs=["fractalpus/memory/**/*.py"],
        scars=scars,
        pheromones=pheromones,
        now_ts=now_ts,
        max_tokens=90,
    )

    assert py_res["ok"] is True
    assert py_res["memory_cone_digest"] == fnv1a_64_hex(py_res["block"])
    assert "p0-guardrail-1" in py_res["block"]
    assert "Expired temporary scar" not in py_res["block"]
    assert "Expired repel via expires_at_utc" not in py_res["block"]

    receipt = py_res["compaction_receipt"]
    assert receipt["input_entries"] == 7
    assert receipt["expired_pruned"] == 2
    assert receipt["deduped"] == 2
    assert receipt["critical_retained"] == 1
    assert receipt["estimated_tokens_saved"] > 0

    assert py_res["provenance"]["deduplicated_counts"]["scars"] == 1
    assert py_res["provenance"]["deduplicated_counts"]["pheromones"] == 1

    # Verify top-level assemble_memory_cone entrypoint returns consistent receipt & digest.
    bridge_res = assemble_memory_cone(
        owned_globs=["fractalpus/memory/**/*.py"],
        scars=scars,
        pheromones=pheromones,
        now_ts=now_ts,
        max_tokens=90,
        prefer_native=False,
    )
    assert bridge_res["block"] == py_res["block"]
    assert bridge_res["memory_cone_digest"] == py_res["memory_cone_digest"]
    assert bridge_res["compaction_receipt"] == py_res["compaction_receipt"]


def test_compact_cone_records_direct_contract() -> None:
    now_ts = 2_000.0
    compacted = compact_cone_records(
        scars=[
            {"record_id": "s1", "summary": "Keep it lean", "score": 0.6, "critical": True},
            {"record_id": "s2", "summary": "Old scar", "score": 0.9, "deposited_at": 1000.0, "ttl_seconds": 100.0},
        ],
        pheromones=[
            {"key": "p1", "kind": "repel", "scope": "a.py", "reason": "Hot file", "strength": 1.0, "deposited_at": 1990.0},
            {"key": "p1", "kind": "repel", "scope": "a.py", "reason": "Hot file", "strength": 0.5, "deposited_at": 1980.0},
        ],
        now_ts=now_ts,
    )
    assert len(compacted.scars) == 1
    assert len(compacted.pheromones) == 1
    assert compacted.receipt.expired_pruned == 1
    assert compacted.receipt.deduped == 1
    assert compacted.receipt.critical_retained == 1
