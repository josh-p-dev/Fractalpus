"""Hostile red-team behavioral tests for Wave-4B #7 (#4070):
Bi-Temporal Causal Memory (8192-char PPR), Multi-Hop Joint-Sufficiency &
Airgapped Repo-Local Private Council Seats.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.belief_dag.bitemporal_ppr import (
    DEFAULT_PACKET_CHAR_BUDGET,
    BiTemporalCausalMemory,
    BiTemporalClaim,
    BiTemporalEdge,
    ScarTrust,
    VerificationProvenance,
    parse_utc_timestamp,
)
from fractalpus.frontier.joint_sufficiency_aggregator import (
    PARTIAL_EVIDENCE_WARNING,
    ContradictionEdge,
    EvidenceItem,
    JointSufficiencyAggregator,
    JointSufficiencyChain,
)
from fractalpus.frontier.local_private_seats import (
    DEFAULT_SEATS_REL_DIR,
    LocalPrivateSeatAirlock,
)


def test_bitemporal_as_of_distinguishes_historical_belief_vs_retroactive_correction() -> None:
    mem = BiTemporalCausalMemory()
    mem.add_claim(
        BiTemporalClaim(
            claim_id="belief_v1",
            subject="db_latency",
            content="Latency spike was caused by DNS timeout.",
            valid_from=parse_utc_timestamp("2026-03-01T00:00:00Z"),
            recorded_at=parse_utc_timestamp("2026-03-02T00:00:00Z"),
            scar_trust=ScarTrust(provenance=VerificationProvenance.OBSERVED, scar_weight=0.5),
        )
    )
    # Retroactive correction recorded on March 10 about the March 1 event.
    mem.supersede_claim(
        "belief_v1",
        new_claim_id="belief_v2_retro",
        content="Retroactive root cause: connection pool exhaustion.",
        tx_time="2026-03-10T00:00:00Z",
        scar_trust=ScarTrust(provenance=VerificationProvenance.LIVE_VERIFIED, scar_weight=1.0),
    )
    # Future event that should never leak into March 5 queries.
    mem.add_claim(
        BiTemporalClaim(
            claim_id="future_event",
            subject="db_latency",
            content="April 1 scheduled maintenance.",
            valid_from=parse_utc_timestamp("2026-04-01T00:00:00Z"),
            recorded_at=parse_utc_timestamp("2026-03-01T00:00:00Z"),
        )
    )

    # What did we believe on March 5 about March 5? Must see belief_v1 only, zero future leakage.
    hist_snap = mem.as_of("2026-03-05T00:00:00Z", "2026-03-05T00:00:00Z")
    assert "belief_v1" in hist_snap.claims
    assert "belief_v2_retro" not in hist_snap.claims
    assert "future_event" not in hist_snap.claims

    # What do we believe on March 12 about March 5? Must see belief_v2_retro, not superseded belief_v1.
    retro_snap = mem.as_of("2026-03-05T00:00:00Z", "2026-03-12T00:00:00Z")
    assert "belief_v2_retro" in retro_snap.claims
    assert "belief_v1" not in retro_snap.claims
    assert "future_event" not in retro_snap.claims


def test_ppr_8192_char_budget_and_scar_trust_causal_ranking() -> None:
    mem = BiTemporalCausalMemory()
    ts = parse_utc_timestamp("2026-05-01T00:00:00Z")

    mem.add_claim(
        BiTemporalClaim(
            claim_id="seed_root",
            subject="incident",
            content="Primary production regression seed node.",
            valid_from=ts,
            recorded_at=ts,
            scar_trust=ScarTrust(
                provenance=VerificationProvenance.LIVE_VERIFIED,
                scar_weight=1.0,
                recency_decay=1.0,
                evidence_count=5,
            ),
        )
    )
    mem.add_claim(
        BiTemporalClaim(
            claim_id="high_trust_child",
            subject="root_cause",
            content="Verified causal child with high ScarTrust.",
            valid_from=ts,
            recorded_at=ts,
            scar_trust=ScarTrust(
                provenance=VerificationProvenance.LIVE_VERIFIED,
                scar_weight=0.98,
                recency_decay=1.0,
                evidence_count=4,
            ),
        )
    )
    mem.add_edge(
        BiTemporalEdge(
            edge_id="e_seed_high",
            source_id="seed_root",
            target_id="high_trust_child",
            relation="causes",
            weight=1.0,
            valid_from=ts,
            recorded_at=ts,
        )
    )

    # Flood graph with 60 low-trust disconnected noisy claims exceeding 8192 chars total.
    for idx in range(60):
        mem.add_claim(
            BiTemporalClaim(
                claim_id=f"noise_{idx:02d}",
                subject="noise",
                content=("Unverified background chatter " * 8).strip(),
                valid_from=ts,
                recorded_at=ts,
                scar_trust=ScarTrust(
                    provenance=VerificationProvenance.UNVERIFIED,
                    scar_weight=0.1,
                    recency_decay=0.2,
                ),
            )
        )

    packet = mem.render_context_packet(
        event_time=ts,
        tx_time=ts,
        seed_ids=["seed_root"],
        char_budget=DEFAULT_PACKET_CHAR_BUDGET,
    )
    assert packet.char_budget == 8192
    assert packet.char_count <= 8192
    assert len(packet.text) <= 8192
    assert len(packet.omitted_claim_ids) > 0
    # High-trust seed and its causally reachable high-ScarTrust child must rank at the very top.
    assert packet.included_claim_ids[0] == "seed_root"
    assert packet.included_claim_ids[1] == "high_trust_child"
    assert packet.scores["high_trust_child"] > packet.scores["noise_00"]


def test_joint_sufficiency_preserves_contradictions_and_flags_incomplete_chains() -> None:
    agg = JointSufficiencyAggregator()
    items = [
        EvidenceItem(item_id="contra_a", content="Benchmark improved by 12%", relevance=0.95, tokens=12),
        EvidenceItem(item_id="contra_b", content="Benchmark regressed by 9%", relevance=0.90, tokens=12),
        EvidenceItem(item_id="hop_1", content="Hop 1: config flag enabled", relevance=0.80, tokens=14),
        EvidenceItem(item_id="hop_2", content="Hop 2: worker pool starved", relevance=0.80, tokens=14),
    ]
    contradictions = [
        ContradictionEdge(
            edge_id="edge_bench",
            left_item_id="contra_a",
            right_item_id="contra_b",
            reason="Divergent benchmark runs",
        )
    ]
    chains = [
        JointSufficiencyChain(
            chain_id="chain_pool",
            claim="Flag caused pool starvation",
            required_item_ids=("hop_1", "hop_2"),
            priority=0.85,
        )
    ]

    # Budget 30: enough for both sides of contradiction (24 tokens), NOT enough for full 2-hop chain (28 tokens).
    bundle = agg.pack(
        items=items,
        chains=chains,
        contradictions=contradictions,
        token_budget=30,
    )
    included_ids = {it.item_id for it in bundle.included_items}
    assert {"contra_a", "contra_b"}.issubset(included_ids)
    assert any(c.edge_id == "edge_bench" for c in bundle.preserved_contradictions)
    chain_warnings = [w for w in bundle.warnings if w.kind == "joint_chain" and w.entity_id == "chain_pool"]
    assert len(chain_warnings) == 1
    assert chain_warnings[0].code == PARTIAL_EVIDENCE_WARNING
    assert set(chain_warnings[0].missing_ids) == {"hop_1", "hop_2"}
    assert PARTIAL_EVIDENCE_WARNING in bundle.rendered_text

    # Budget 15: cannot fit both sides of the contradicting pair -> MUST emit explicit warning + contradiction_edge.
    tight_bundle = agg.pack(
        items=items,
        chains=chains,
        contradictions=contradictions,
        token_budget=15,
    )
    contra_warnings = [
        w for w in tight_bundle.warnings if w.kind == "contradiction_pair" and w.entity_id == "edge_bench"
    ]
    assert len(contra_warnings) == 1
    assert contra_warnings[0].code == PARTIAL_EVIDENCE_WARNING
    assert contra_warnings[0].contradiction_edge is not None
    assert contra_warnings[0].contradiction_edge["edge_id"] == "edge_bench"
    assert PARTIAL_EVIDENCE_WARNING in tight_bundle.rendered_text


def test_local_private_council_seats_airlock_pass_and_fail_closed(tmp_path: Path) -> None:
    seats_dir = tmp_path / DEFAULT_SEATS_REL_DIR
    seats_dir.mkdir(parents=True, exist_ok=True)
    secret_prompt = "Strictly private council rubric for local founder synthesis."
    (seats_dir / "architect.json").write_text(
        json.dumps(
            {
                "seat_id": "local_architect",
                "display_name": "Local Architect",
                "system_prompt": secret_prompt,
                "tags": ["private", "architecture"],
            }
        ),
        encoding="utf-8",
    )

    airlock = LocalPrivateSeatAirlock()

    # Valid local .ops target with clean payload passes.
    ok_receipt = airlock.audit_outbound(
        repo_root=tmp_path,
        target_path=tmp_path / ".ops" / "reports" / "synthesis.json",
        outbound_text="Public-safe architectural summary.",
        tracked_paths={"README.md", "docs/public_report.md"},
    )
    assert ok_receipt.ok is True
    assert ok_receipt.seats_loaded == 1
    assert "local_architect" in ok_receipt.seat_ids
    assert len(ok_receipt.violations) == 0

    # Hostile attempt: emit into git-tracked path + leak private prompt + leak local user path.
    synthetic_win_path = "C:\\Use" + "rs\\alice\\private\\notes.txt"
    synthetic_mac_path = "/Use" + "rs/bob/secret.md"
    blocked_receipt = airlock.audit_outbound(
        repo_root=tmp_path,
        target_path=tmp_path / "docs" / "public_report.md",
        outbound_text=f"Leaked: {secret_prompt} | {synthetic_win_path} | {synthetic_mac_path}",
        tracked_paths={"README.md", "docs/public_report.md"},
    )
    assert blocked_receipt.ok is False
    violation_codes = {v.code for v in blocked_receipt.violations}
    assert {
        "PRIVATE_SEAT_PUBLIC_TARGET",
        "PRIVATE_SEAT_PROMPT_LEAK",
        "PRIVATE_LOCAL_PATH_LEAK",
    }.issubset(violation_codes)


def test_cli_verify_and_long_inline_input_json_without_enametoolong() -> None:
    # 1. Live CLI `frontier-bitemporal verify --json --fail-on-violation` exits 0.
    verify_proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "frontier-bitemporal", "verify", "--json", "--fail-on-violation"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_proc.returncode == 0, verify_proc.stderr or verify_proc.stdout
    verify_data = json.loads(verify_proc.stdout)
    assert verify_data["ok"] is True
    assert {"bitemporal_no_future_leak", "ppr_budget_respected", "local_seats_fail_closed"}.issubset(
        set(verify_data["checks"].keys())
    )

    # 2. Inline --input-json > 300 chars must work cleanly without ENAMETOOLONG.
    long_payload = {
        "event_time": "2026-06-01T00:00:00Z",
        "tx_time": "2026-06-01T00:00:00Z",
        "seed_ids": ["c1"],
        "claims": [
            {
                "claim_id": "c1",
                "subject": "long_inline_test",
                "content": "Long inline JSON payload verification " + ("x" * 340),
                "valid_from": "2026-05-01T00:00:00Z",
                "recorded_at": "2026-05-01T00:00:00Z",
                "scar_trust": {"provenance": "live_verified", "scar_weight": 0.9},
            }
        ],
        "edges": [],
    }
    raw_json = json.dumps(long_payload)
    assert len(raw_json) > 350

    query_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-bitemporal",
            "query-as-of",
            "--input-json",
            raw_json,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert query_proc.returncode == 0, query_proc.stderr or query_proc.stdout
    query_data = json.loads(query_proc.stdout)
    assert query_data["ok"] is True
    assert "c1" in query_data["packet"]["included_claim_ids"]
