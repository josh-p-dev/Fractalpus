"""Tests for Phase 58 native memory-cone bridge and priority /btw inbox."""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bandwidth import btw_inbox
from fractalpus.bandwidth.btw_inbox import (
    add_btw_note,
    collect_pending_decisions,
    drain_pending_btw_notes,
    format_btw_checkpoint_banner,
    list_btw_notes,
    resolve_btw_note,
)
from fractalpus.memory import native_cone_bridge
from fractalpus.memory.native_cone_bridge import (
    FALLBACK_BACKEND,
    assemble_memory_cone,
    fnv1a_64_hex,
)


def _sample_cone_inputs() -> dict[str, Any]:
    return {
        "owned_globs": ["fractalpus/memory/**", "fractalpus/bandwidth/**"],
        "scars": [
            {
                "record_id": "scar-alpha",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "summary": "Always validate finite numbers in native JSON",
                "score": 0.92,
                "trust_tier": "verified",
                "source": "ci_gate",
                "shift_id": "shift-101",
                "author": "verifier-a",
                "provenance": {"source": "scar_store", "shift_id": "shift-100"},
            },
            {
                "record_id": "scar-beta",
                "scope": "fractalpus/bandwidth/btw_inbox.py",
                "summary": "Use atomic temp-file replace for JSONL rewrites",
                "score": 0.85,
                "trust_tier": "verified",
                "source": "postmortem",
                "shift_id": "shift-102",
                "author": "worker-b",
            },
        ],
        "pheromones": [
            {
                "key": "fractalpus/memory/native_cone_bridge.py",
                "kind": "repel",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "reason": "Avoid blocking subprocess without timeout",
                "strength": 1.0,
                "deposited_at": 995.0,
                "ttl_s": 300.0,
                "source": "pheromone_bus",
                "shift_id": "shift-103",
                "author": "scout-c",
            },
            {
                "key": "fractalpus/bandwidth/btw_inbox.py",
                "kind": "attract",
                "scope": "fractalpus/bandwidth/btw_inbox.py",
                "reason": "Priority drain hot path",
                "strength": 0.8,
                "deposited_at": 998.0,
                "ttl_s": 300.0,
                "source": "telemetry",
                "shift_id": "shift-104",
            },
        ],
        "btw_notes": [
            {
                "id": "btw-01",
                "note": "Keep checkpoint banner under budget",
                "priority": "high",
                "target": "fractalpus/bandwidth/btw_inbox.py",
                "created_at": "2026-05-01T10:00:00Z",
                "source": "human_cli",
                "shift_id": "shift-105",
                "author": "operator",
            }
        ],
        "now_ts": 1000.0,
    }


def test_cone_digest_determinism_and_previous_digest_dedup() -> None:
    payload = _sample_cone_inputs()

    first = assemble_memory_cone(**payload, prefer_native=False)
    second = assemble_memory_cone(**payload, prefer_native=False)

    assert first["ok"] is True
    assert first["memory_cone_digest"] == fnv1a_64_hex(first["block"])
    assert first["memory_cone_digest"] == second["memory_cone_digest"]
    assert first["deduplicated"] is False
    assert first["cone_changed"] is True
    assert first["inject_block"] == first["block"]
    assert first["block"] != ""

    deduped = assemble_memory_cone(
        **payload,
        previous_digest=first["memory_cone_digest"],
        prefer_native=False,
    )
    assert deduped["memory_cone_digest"] == first["memory_cone_digest"]
    assert deduped["deduplicated"] is True
    assert deduped["cone_changed"] is False
    assert deduped["inject_block"] == ""
    assert deduped["block"] == first["block"]

    changed_payload = _sample_cone_inputs()
    changed_payload["btw_notes"] = [
        *changed_payload["btw_notes"],
        {
            "id": "btw-02",
            "note": "New urgent steering note",
            "priority": "critical",
            "target": "fractalpus/memory/native_cone_bridge.py",
            "created_at": "2026-05-01T10:01:00Z",
        },
    ]
    changed = assemble_memory_cone(
        **changed_payload,
        previous_digest=first["memory_cone_digest"],
        prefer_native=False,
    )
    assert changed["memory_cone_digest"] != first["memory_cone_digest"]
    assert changed["deduplicated"] is False
    assert changed["cone_changed"] is True
    assert changed["inject_block"] == changed["block"]


def test_cone_entity_deduplication_keeps_highest_ranked_and_counts() -> None:
    result = assemble_memory_cone(
        owned_globs=["fractalpus/**"],
        scars=[
            {
                "record_id": "SCAR-DUP",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "summary": "Lower score duplicate",
                "score": 0.4,
                "trust_tier": "verified",
            },
            {
                "record_id": " scar-dup ",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "summary": "Higher score winner",
                "score": 0.95,
                "trust_tier": "verified",
            },
            {
                "record_id": "",
                "scope": "fractalpus/bandwidth/btw_inbox.py",
                "summary": "No-ID scar summary",
                "score": 0.3,
                "trust_tier": "verified",
            },
            {
                "record_id": "",
                "scope": "FRACTALPUS/BANDWIDTH/BTW_INBOX.PY",
                "summary": "no-id scar summary",
                "score": 0.8,
                "trust_tier": "verified",
            },
        ],
        pheromones=[
            {
                "key": "fractalpus/memory/native_cone_bridge.py",
                "kind": "repel",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "reason": "Weaker repel",
                "strength": 0.5,
                "deposited_at": 990.0,
                "ttl_s": 200.0,
            },
            {
                "key": "FRACTALPUS/MEMORY/NATIVE_CONE_BRIDGE.PY",
                "kind": "REPEL",
                "scope": "fractalpus/memory/native_cone_bridge.py",
                "reason": "Stronger repel",
                "strength": 1.5,
                "deposited_at": 999.0,
                "ttl_s": 200.0,
            },
        ],
        btw_notes=[
            {
                "id": "btw-low",
                "note": "Freeze schema before release",
                "priority": "low",
                "target": "fractalpus/memory",
                "created_at": "2026-05-01T10:05:00Z",
            },
            {
                "id": "btw-crit",
                "note": "freeze schema before release",
                "priority": "critical",
                "target": "FRACTALPUS/MEMORY",
                "created_at": "2026-05-01T10:06:00Z",
            },
        ],
        now_ts=1000.0,
        prefer_native=False,
    )

    assert len(result["ranked_scars"]) == 2
    assert result["ranked_scars"][0]["summary"] == "Higher score winner"
    assert result["ranked_scars"][0]["score"] == 0.95
    assert result["ranked_scars"][1]["score"] == 0.8

    assert len(result["ranked_pheromones"]) == 1
    assert result["ranked_pheromones"][0]["reason"] == "Stronger repel"

    assert len(result["ranked_btw_notes"]) == 1
    assert result["ranked_btw_notes"][0]["priority"] == "critical"
    assert result["ranked_btw_notes"][0]["id"] == "btw-crit"

    dedup_counts = result["provenance"]["deduplicated_counts"]
    assert dedup_counts == {"scars": 2, "pheromones": 1, "btw_notes": 1}


def test_python_fallback_bridge_latency_under_5ms() -> None:
    payload = _sample_cone_inputs()

    # Warm-up once before measuring.
    warm = assemble_memory_cone(**payload, prefer_native=False)
    assert warm["ok"] is True

    timings_ms: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        res = assemble_memory_cone(**payload, prefer_native=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["ok"] is True
        assert res["wall_ms"] >= 0.0
        timings_ms.append(elapsed_ms)

    assert statistics.median(timings_ms) < 5.0


def test_graceful_native_fallback_missing_disabled_nonzero_and_malformed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _sample_cone_inputs()

    missing_res = assemble_memory_cone(
        **payload,
        native_bin=tmp_path / "does_not_exist",
        prefer_native=True,
    )
    assert missing_res["ok"] is True
    assert missing_res["used_native"] is False
    assert missing_res["backend"] == FALLBACK_BACKEND
    assert missing_res["fallback_reason"] == "binary_not_found"
    assert missing_res["block"] != ""

    disabled_res = assemble_memory_cone(**payload, prefer_native=False)
    assert disabled_res["ok"] is True
    assert disabled_res["used_native"] is False
    assert disabled_res["backend"] == FALLBACK_BACKEND
    assert disabled_res["fallback_reason"] == "prefer_native_disabled"

    real_invoke = native_cone_bridge._invoke_native_stdin_json

    def _run_python_helper(
        cmd: list[str],
        payload_json: str,
        *,
        timeout_s: float,
    ) -> tuple[dict[str, Any] | None, str | None, float]:
        return real_invoke([sys.executable, cmd[0]], payload_json, timeout_s=timeout_s)

    monkeypatch.setattr(native_cone_bridge, "_invoke_native_stdin_json", _run_python_helper)

    nonzero_helper = tmp_path / "fail_nonzero.py"
    nonzero_helper.write_text("import sys\nsys.exit(7)\n", encoding="utf-8")
    nonzero_res = assemble_memory_cone(
        **payload,
        native_bin=nonzero_helper,
        prefer_native=True,
    )
    assert nonzero_res["ok"] is True
    assert nonzero_res["used_native"] is False
    assert nonzero_res["backend"] == FALLBACK_BACKEND
    assert nonzero_res["fallback_reason"] == "nonzero_exit:7"
    assert nonzero_res["binary_sha256"] is not None

    malformed_helper = tmp_path / "emit_malformed.py"
    malformed_helper.write_text("print('{not-valid-json')\n", encoding="utf-8")
    malformed_res = assemble_memory_cone(
        **payload,
        native_bin=malformed_helper,
        prefer_native=True,
    )
    assert malformed_res["ok"] is True
    assert malformed_res["used_native"] is False
    assert malformed_res["backend"] == FALLBACK_BACKEND
    assert malformed_res["fallback_reason"] == "malformed_json"
    assert malformed_res["block"] == disabled_res["block"]


def test_provenance_preserved_across_scars_pheromones_and_btw_notes() -> None:
    payload = _sample_cone_inputs()
    result = assemble_memory_cone(**payload, prefer_native=False)

    scar0 = result["ranked_scars"][0]
    assert scar0["source"] == "ci_gate"
    assert scar0["shift_id"] == "shift-101"
    assert scar0["author"] == "verifier-a"
    assert scar0["provenance"] == {"source": "scar_store", "shift_id": "shift-100"}

    ph0 = result["ranked_pheromones"][0]
    assert ph0["source"] == "pheromone_bus"
    assert ph0["shift_id"] == "shift-103"
    assert ph0["author"] == "scout-c"

    btw0 = result["ranked_btw_notes"][0]
    assert btw0["source"] == "human_cli"
    assert btw0["shift_id"] == "shift-105"
    assert btw0["author"] == "operator"

    prov = result["provenance"]
    assert set(prov["sources"]) == {
        "ci_gate",
        "human_cli",
        "pheromone_bus",
        "postmortem",
        "scar_store",
        "telemetry",
    }
    assert set(prov["shift_ids"]) == {
        "shift-100",
        "shift-101",
        "shift-102",
        "shift-103",
        "shift-104",
        "shift-105",
    }


def test_btw_priority_ordering_and_tie_breakers(tmp_path: Path) -> None:
    inbox = tmp_path / "btw_inbox.jsonl"
    records = [
        {"id": "btw-low", "note": "Low item", "priority": "low", "status": "pending", "created_at": "2026-05-01T00:00:01Z"},
        {"id": "btw-unk", "note": "Unknown priority item", "priority": "mystery", "status": "pending", "created_at": "2026-05-01T00:00:02Z"},
        {"id": "btw-norm-b", "note": "Normal B", "priority": "normal", "status": "pending", "created_at": "2026-05-01T00:00:02Z"},
        {"id": "btw-norm-a", "note": "Normal A", "priority": "normal", "status": "pending", "created_at": "2026-05-01T00:00:02Z"},
        {"id": "btw-high", "note": "High item", "priority": "high", "status": "pending", "created_at": "2026-05-01T00:00:05Z"},
        {"id": "btw-urgent", "note": "Urgent item", "priority": "urgent", "status": "pending", "created_at": "2026-05-01T00:00:06Z"},
        {"id": "btw-crit", "note": "Critical item", "priority": "critical", "status": "pending", "created_at": "2026-05-01T00:00:09Z"},
    ]
    inbox.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    drained = drain_pending_btw_notes(inbox_path=inbox, mark_acked=False)
    assert [r["id"] for r in drained] == [
        "btw-crit",
        "btw-urgent",
        "btw-high",
        "btw-norm-a",
        "btw-norm-b",
        "btw-unk",
        "btw-low",
    ]


def test_btw_budget_partial_drain_limit_and_max_chars(tmp_path: Path) -> None:
    inbox = tmp_path / "btw_inbox.jsonl"
    n1 = add_btw_note("First critical directive", inbox_path=inbox, priority="critical", source="cli", author="ops")
    n2 = add_btw_note("Second urgent directive", inbox_path=inbox, priority="urgent", source="cli", author="ops")
    n3 = add_btw_note("Third normal directive with extra descriptive context", inbox_path=inbox, priority="normal")

    # Drain at most 1 via limit.
    first_batch = drain_pending_btw_notes(inbox_path=inbox, limit=1, mark_acked=True)
    assert [r["id"] for r in first_batch] == [n1["id"]]
    assert first_batch[0]["status"] == "acked"

    still_pending = list_btw_notes(inbox_path=inbox, status="pending")
    assert {r["id"] for r in still_pending} == {n2["id"], n3["id"]}

    # Drain with tight max_chars so only n2 fits and n3 remains pending.
    one_banner_len = len(format_btw_checkpoint_banner([n2]))
    two_banner_len = len(format_btw_checkpoint_banner([n2, n3]))
    assert one_banner_len < two_banner_len

    second_batch = drain_pending_btw_notes(
        inbox_path=inbox,
        max_chars=one_banner_len + 2,
        mark_acked=True,
    )
    assert [r["id"] for r in second_batch] == [n2["id"]]
    assert second_batch[0]["status"] == "acked"

    remaining = list_btw_notes(inbox_path=inbox, status="pending")
    assert [r["id"] for r in remaining] == [n3["id"]]

    third_batch = drain_pending_btw_notes(inbox_path=inbox, mark_acked=True)
    assert [r["id"] for r in third_batch] == [n3["id"]]
    assert list_btw_notes(inbox_path=inbox, status="pending") == []


def test_btw_add_dedupe_prevents_duplicate_spam_and_preserves_provenance(tmp_path: Path) -> None:
    inbox = tmp_path / "btw_inbox.jsonl"

    first = add_btw_note(
        "Check memory cone budget",
        inbox_path=inbox,
        target="l2-memory",
        priority="high",
        source="swarm_board",
        author="coordinator",
        shift_id="shift-201",
        dedupe=True,
    )
    dup = add_btw_note(
        "  check   memory cone budget  ",
        inbox_path=inbox,
        target="L2-MEMORY",
        priority="HIGH",
        source="other_source",
        author="other_author",
        shift_id="shift-999",
        dedupe=True,
    )

    assert first["deduplicated"] is False
    assert dup["deduplicated"] is True
    assert dup["id"] == first["id"]
    assert dup["source"] == "swarm_board"
    assert dup["author"] == "coordinator"
    assert dup["shift_id"] == "shift-201"

    lines = [ln for ln in inbox.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1


def test_format_btw_checkpoint_banner_priority_provenance_and_clean_budget() -> None:
    notes = [
        {
            "id": "btw-low",
            "priority": "low",
            "note": "Low priority cleanup reminder for later",
            "created_at": "2026-05-01T00:00:01Z",
            "source": "cron",
            "author": "bot",
        },
        {
            "id": "btw-crit",
            "priority": "critical",
            "target": "memory_cone",
            "note": "Halt rollout if fallback triggers unexpectedly",
            "created_at": "2026-05-01T00:00:05Z",
            "source": "human_cli",
            "author": "alice",
        },
    ]

    full = format_btw_checkpoint_banner(notes)
    assert full.index("btw-crit") < full.index("btw-low")
    assert "[source=human_cli, author=alice]" in full
    assert "[source=cron, author=bot]" in full

    budget = 95
    bounded = format_btw_checkpoint_banner(notes, max_chars=budget)
    assert len(bounded) <= budget
    assert "btw-crit" in bounded
    # Verify no mid-word corruption if truncated with ellipsis.
    for line in bounded.splitlines():
        if line.endswith("...") and not line.startswith("... (+"):
            prefix = line[:-3]
            assert not prefix.endswith(" ")
            # The last token before "..." must be a complete word from the full line.
            last_token = prefix.split()[-1]
            assert last_token in full.split()


def test_collect_pending_decisions_live_workspace_dispatch(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    # 1. Pending /btw note requiring reply.
    btw_rec = add_btw_note(
        "Approve schema bump?",
        repo_root=tmp_path,
        priority="high",
        source="human_cli",
        author="lead",
    )

    # 2. Tier-B pause JSONL.
    (ops_dir / "ghost_hands_pauses.jsonl").write_text(
        json.dumps(
            {
                "id": "pause-1",
                "status": "awaiting_human",
                "title": "Confirm external publish",
                "priority": "urgent",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Blocked shift handoff.
    shift_dir = ops_dir / "shifts" / "shift-300"
    shift_dir.mkdir(parents=True)
    (shift_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"status": "blocked", "summary": "Waiting on release signoff"}),
        encoding="utf-8",
    )

    # 4. Urgent inbox item.
    urgent_dir = ops_dir / "urgent_inbox"
    urgent_dir.mkdir(parents=True)
    (urgent_dir / "item-1.json").write_text(
        json.dumps({"id": "u1", "status": "open", "title": "Quota alert", "priority": "critical"}),
        encoding="utf-8",
    )

    collected = collect_pending_decisions(repo_root=tmp_path)
    assert collected["pending_btw_count"] == 1
    assert collected["count"] == 4
    decision_ids = {d["id"] for d in collected["decisions"]}
    assert btw_rec["id"] in decision_ids
    assert "gh_pause:pause-1" in decision_ids
    assert "shift:shift-300" in decision_ids
    assert "urgent:u1" in decision_ids

    rendered = btw_inbox.format_decisions_inbox(collected)
    assert "4 Decisions Waiting on You" in rendered
    assert "Confirm external publish" in rendered

    # Resolving the /btw note removes it from pending decisions.
    resolve_btw_note(btw_rec["id"], "Approved", repo_root=tmp_path)
    after_resolve = collect_pending_decisions(repo_root=tmp_path)
    assert after_resolve["pending_btw_count"] == 0
    assert after_resolve["count"] == 3
