"""EVO #2150 tests: Unified Bi-Temporal Provenance Hypergraph & HippoRAG-2 PPR Recall.

Covers:
1. Unified bi-temporal provenance fields (t_valid, t_invalid, t_tx_ingested,
   superseded_by, parent_record_ids) across bitemporal_pyramid, CausalScar,
   and HarvestedScar.
2. Pure-Python HippoRAG-2 Personalized PageRank multi-hop recall over active
   edges (current and --as-of point-in-time).
3. 40-question bi-temporal state-flip & 2-hop codebase QA suite (>= 95% accuracy).
4. Strict <= 799-char injection budget enforcement and drop-in CLI cell
   `fractalpus memory query`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.blackboard_g1 import CausalGraveyard, CausalScar
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands.memory_query_cmd import cmd_memory_query, register_memory_parser
from fractalpus.consolidation.reflex_harvester import HarvestedScar
from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_INJECTION_BUDGET_CHARS,
    BiTemporalHypergraph,
    BiTemporalRecord,
    is_record_active,
    load_pyramid_records,
    normalize_bitemporal_record,
    refresh_pyramid,
    render_budgeted_injection,
)


def test_unified_bitemporal_schema_across_all_three_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """bitemporal_pyramid, CausalScar, and HarvestedScar unify onto the 5 bi-temporal fields."""
    monkeypatch.setenv("JEV_API_KEY", "")
    pyramid_path = tmp_path / "pyramid.jsonl"

    r1 = refresh_pyramid(
        [{"source_url": "https://example.org/spec", "summary": "v1 uses sqlite WAL mode"}],
        pyramid_path=pyramid_path,
        no_jev=True,
    )
    assert r1["added"] == 1

    r2 = refresh_pyramid(
        [{"source_url": "https://example.org/spec", "summary": "v2 switches to duckdb parquet"}],
        pyramid_path=pyramid_path,
        no_jev=True,
    )
    assert r2["superseded"] == 1

    recs = load_pyramid_records(pyramid_path)
    assert len(recs) == 2
    old_rec, new_rec = recs[0], recs[1]
    for field_name in ("t_valid", "t_invalid", "t_tx_ingested", "superseded_by", "parent_record_ids"):
        assert field_name in old_rec
        assert field_name in new_rec
    assert old_rec["t_invalid"] is not None
    assert old_rec["superseded_by"] == new_rec["claim_id"]
    assert new_rec["t_invalid"] is None
    assert old_rec["claim_id"] in new_rec["parent_record_ids"]

    # CausalScar backward-compatible defaults + unified fields
    scar = CausalScar(
        scar_id="scar-c1",
        signature="timeout_drift",
        summary="Worker pool timeout fixed by exponential backoff",
        valid_at=1_700_000_000.0,
        parent_scar_id="scar-c0",
    )
    scar_dict = scar.to_dict()
    assert scar_dict["t_valid"] == "2023-11-14T22:13:20Z"
    assert scar_dict["t_invalid"] is None
    assert scar_dict["t_tx_ingested"] == "2023-11-14T22:13:20Z"
    assert scar_dict["superseded_by"] is None
    assert "scar-c0" in scar_dict["parent_record_ids"]

    graveyard = CausalGraveyard()
    graveyard.record_scar(scar)
    graveyard.invalidate_scar("scar-c1", 1_700_003_600.0, superseded_by="scar-c2")
    assert scar.t_invalid == "2023-11-14T23:13:20Z"
    assert scar.superseded_by == "scar-c2"

    # HarvestedScar normalization onto unified BiTemporalRecord
    h_scar = HarvestedScar(
        schema_version="2.0",
        event="scar_promoted",
        id="hscar-1",
        scar_id="hscar-1",
        fingerprint="fp-1",
        created_utc="2026-01-10T00:00:00Z",
        valid_from="2026-01-10T00:00:00Z",
        expires_utc="2026-01-24T00:00:00Z",
        valid_to="2026-01-24T00:00:00Z",
        ttl_days=14,
        ttl_waves=3,
        invalid_at=None,
        superseded_by=None,
        trust_tier="verified",
        state="active",
        status="active",
        antibody_state="active",
        active=True,
        severity="P1",
        source="ci_failure",
        title="Missing lock on ledger write",
        symptom="JSONDecodeError under parallel workers",
        symptom_pattern="JSONDecodeError",
        antibody_advice="Always wrap ledger writes in file_lock",
        do_instead="Use atomic_write_json with file_lock",
        falsifying_receipt_sha256="a" * 64,
        falsifying_receipt="pytest receipt",
        file_line="fractalpus/budget/ledger.py:42",
        command="pytest -q",
        exit_code=1,
        tags=["ledger", "locking"],
    )
    norm_p = normalize_bitemporal_record(new_rec)
    norm_c = normalize_bitemporal_record(scar)
    norm_h = normalize_bitemporal_record(h_scar)
    assert norm_p.kind == "pyramid_claim"
    assert norm_c.kind == "causal_scar"
    assert norm_h.kind == "harvested_scar"
    assert norm_h.t_valid == "2026-01-10T00:00:00Z"
    assert norm_h.t_tx_ingested == "2026-01-10T00:00:00Z"
    assert norm_h.t_invalid is None


def test_40_question_bitemporal_state_flip_and_2hop_codebase_qa_suite() -> None:
    """40-question benchmark: 20 bi-temporal state-flip + 20 2-hop codebase QA (>=95% accuracy)."""
    graph = BiTemporalHypergraph()

    # Part A: 10 subsystems that each undergo a state flip at 2026-06-01T00:00:00Z.
    # Each subsystem produces 2 questions (as_of BEFORE flip, as_of AFTER flip) = 20 questions.
    flips = [
        ("auth_gateway", "hmac_sha256_v1", "ed25519_mtls_v2"),
        ("cache_backend", "redis_cluster_v1", "valkey_sharded_v2"),
        ("queue_broker", "rabbitmq_amqp_v1", "nats_jetstream_v2"),
        ("search_engine", "bm25_inverted_v1", "hipporag_ppr_v2"),
        ("trace_exporter", "jaeger_thrift_v1", "otlp_grpc_v2"),
        ("config_format", "ini_legacy_v1", "toml_strict_v2"),
        ("lock_manager", "flock_advisory_v1", "lease_fencing_v2"),
        ("metrics_sink", "statsd_udp_v1", "prometheus_remote_v2"),
        ("scheduler_mode", "cron_polling_v1", "event_webhook_v2"),
        ("sandbox_driver", "chroot_basic_v1", "seccomp_nsjail_v2"),
    ]

    qa_cases: list[tuple[str, str | None, int, str]] = []
    for idx, (subsys, old_val, new_val) in enumerate(flips):
        old_id = f"flip-{idx}-v1"
        new_id = f"flip-{idx}-v2"
        graph.add_record(
            BiTemporalRecord(
                record_id=old_id,
                kind="pyramid_claim",
                summary=f"Subsystem {subsys} active implementation is {old_val}",
                t_valid="2026-01-01T00:00:00Z",
                t_invalid="2026-06-01T00:00:00Z",
                t_tx_ingested="2026-01-01T00:00:00Z",
                superseded_by=new_id,
                entities=(subsys, old_val),
            )
        )
        graph.add_record(
            BiTemporalRecord(
                record_id=new_id,
                kind="pyramid_claim",
                summary=f"Subsystem {subsys} active implementation is {new_val}",
                t_valid="2026-06-01T00:00:00Z",
                t_invalid=None,
                t_tx_ingested="2026-06-01T00:00:00Z",
                superseded_by=None,
                parent_record_ids=(old_id,),
                entities=(subsys, new_val),
            )
        )
        # Q1: before state flip -> must return old_val (and NOT new_val)
        qa_cases.append((f"what implementation does {subsys} use", "2026-03-15T00:00:00Z", 1, old_val))
        # Q2: after state flip -> must return new_val (and NOT old_val)
        qa_cases.append((f"what implementation does {subsys} use", "2026-09-15T00:00:00Z", 1, new_val))

    # Part B: 20 2-hop codebase QA chains:
    # Query mentions entry_symbol -> Record A links entry_symbol to bridge_module
    # -> Record B links bridge_module to target_invariant (answer).
    for idx in range(20):
        entry_sym = f"entrypoint_alpha_{idx:02d}"
        bridge_mod = f"bridge_kernel_{idx:02d}"
        target_ans = f"invariant_omega_{idx:02d}"
        rec_a_id = f"hop-a-{idx:02d}"
        rec_b_id = f"hop-b-{idx:02d}"

        graph.add_record(
            BiTemporalRecord(
                record_id=rec_a_id,
                kind="causal_scar",
                summary=f"Function {entry_sym} delegates execution to module {bridge_mod}",
                t_valid="2026-02-01T00:00:00Z",
                t_invalid=None,
                t_tx_ingested="2026-02-01T00:00:00Z",
                entities=(entry_sym, bridge_mod),
            )
        )
        graph.add_record(
            BiTemporalRecord(
                record_id=rec_b_id,
                kind="harvested_scar",
                summary=f"Module {bridge_mod} enforces safety rule {target_ans}",
                t_valid="2026-02-01T00:00:00Z",
                t_invalid=None,
                t_tx_ingested="2026-02-01T00:00:00Z",
                entities=(bridge_mod, target_ans),
            )
        )
        qa_cases.append((f"which safety rule applies to {entry_sym}", None, 2, target_ans))

    assert len(qa_cases) == 40

    correct = 0
    for query, as_of, hops, expected_token in qa_cases:
        hits = graph.ppr_recall(query, as_of=as_of, hops=hops, top_k=5)
        if hops == 1:
            # Top-1 hit must contain the exact point-in-time state
            if hits and expected_token in hits[0].record.summary:
                correct += 1
        else:
            # 2-hop target record must be surfaced in top-3 PPR results
            if any(expected_token in h.record.summary for h in hits[:3]):
                correct += 1

    accuracy = correct / len(qa_cases)
    assert accuracy >= 0.95, f"Expected >= 95% accuracy on 40-question QA suite, got {correct}/40 ({accuracy:.1%})"


def test_strict_799_char_injection_budget_and_cli_cell(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify strict <= 799-char injection budget and drop-in `fractalpus memory query` CLI cell."""
    discover_commands()
    spec = get_command_spec("memory")
    assert spec is not None
    assert spec.name == "memory"

    pyramid_path = tmp_path / ".ops" / "research" / "prior_art_pyramid.jsonl"
    pyramid_path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "claim_id": f"claim-budget-{i:02d}",
            "source_url": f"https://example.org/doc/{i}",
            "summary": f"telemetry_pipeline_guard item {i} " + ("x" * 180),
            "valid_from": "2026-01-01T00:00:00Z",
            "t_valid": "2026-01-01T00:00:00Z",
            "t_invalid": None,
            "t_tx_ingested": "2026-01-01T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": [],
        }
        for i in range(12)
    ]
    pyramid_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd", required=True)
    register_memory_parser(sub)

    # Valid run with default 799-char budget
    args = parser.parse_args(
        [
            "memory",
            "query",
            "telemetry_pipeline_guard",
            "--as-of",
            "2026-05-01T00:00:00Z",
            "--hops",
            "2",
            "--budget-chars",
            "799",
            "--repo",
            str(tmp_path),
            "--json",
        ]
    )
    rc = cmd_memory_query(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["budget_chars"] == DEFAULT_INJECTION_BUDGET_CHARS
    assert payload["injection_chars"] <= DEFAULT_INJECTION_BUDGET_CHARS
    assert len(payload["injection"]) <= DEFAULT_INJECTION_BUDGET_CHARS
    assert len(payload["results"]) > 0

    # Budget > 799 must be rejected fail-closed
    bad_args = parser.parse_args(
        ["memory", "query", "telemetry_pipeline_guard", "--budget-chars", "800", "--repo", str(tmp_path)]
    )
    assert cmd_memory_query(bad_args) == 2
    with pytest.raises(ValueError, match="budget_chars"):
        render_budgeted_injection([], budget_chars=800)


def test_is_record_active_bitemporal_boundaries() -> None:
    rec = BiTemporalRecord(
        record_id="r-bound",
        kind="pyramid_claim",
        summary="boundary test",
        t_valid="2026-03-01T00:00:00Z",
        t_invalid="2026-04-01T00:00:00Z",
        t_tx_ingested="2026-03-02T00:00:00Z",
    )
    assert not is_record_active(rec, as_of="2026-02-28T23:59:59Z")
    assert is_record_active(rec, as_of="2026-03-01T00:00:00Z")
    assert is_record_active(rec, as_of="2026-03-31T23:59:59Z")
    assert not is_record_active(rec, as_of="2026-04-01T00:00:00Z")
    assert not is_record_active(rec, as_of="2026-03-15T00:00:00Z", tx_as_of="2026-03-01T12:00:00Z")
    assert is_record_active(rec, as_of="2026-03-15T00:00:00Z", tx_as_of="2026-03-02T00:00:00Z")
