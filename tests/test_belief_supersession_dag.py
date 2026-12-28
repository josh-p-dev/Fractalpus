"""Real temp-dir tests for Reason+Expiry Supersession DAG & Belief Lineage Store (#3270)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.commands.belief_dag_cmd import COMMAND_SPEC, cmd_belief_dag, register_parser
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    SupersessionCycleError,
    SupersessionValidationError,
    parse_iso8601_utc,
    record_supersession,
    resolve_active_belief,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)
    return parser


def test_rejects_missing_or_blank_reason(tmp_path: Path) -> None:
    dag_path = tmp_path / ".ops" / "belief_supersession_dag.jsonl"
    graph = BeliefSupersessionGraph(dag_path)

    for bad_reason in ("", "   ", "\t\n"):
        with pytest.raises(SupersessionValidationError, match="reason"):
            graph.add_edge(
                "B1",
                "B2",
                reason=bad_reason,
                expiry_utc="2027-06-01T00:00:00Z",
            )

    assert not dag_path.exists()


@pytest.mark.parametrize(
    "bad_expiry",
    [
        "",
        "   ",
        "not-a-date",
        "2027-06-01",
        "2027-06-01T00:00:00",  # naive, missing timezone
        "2027-13-45T99:00:00Z",
    ],
)
def test_rejects_invalid_or_naive_expiry_utc(tmp_path: Path, bad_expiry: str) -> None:
    dag_path = tmp_path / ".ops" / "belief_supersession_dag.jsonl"
    graph = BeliefSupersessionGraph(dag_path)

    with pytest.raises(SupersessionValidationError, match="expiry_utc"):
        graph.add_edge(
            "B1",
            "B2",
            reason="Updated after new evidence",
            expiry_utc=bad_expiry,
        )

    assert not dag_path.exists()


def test_parse_iso8601_normalizes_offset_to_utc() -> None:
    dt = parse_iso8601_utc("2027-06-01T02:30:00+02:30")
    assert dt.hour == 0
    assert dt.minute == 0
    assert dt.utcoffset().total_seconds() == 0


def test_rejects_direct_self_loop_and_two_node_cycle(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    graph = BeliefSupersessionGraph(dag_path)

    with pytest.raises(SupersessionCycleError, match="Self-loop"):
        graph.add_edge(
            "B1",
            "B1",
            reason="self loop",
            expiry_utc="2027-06-01T00:00:00Z",
        )
    assert not dag_path.exists()

    graph.add_edge("B1", "B2", reason="first update", expiry_utc="2027-06-01T00:00:00Z")
    before_text = dag_path.read_text(encoding="utf-8")

    with pytest.raises(SupersessionCycleError, match="Cycle detected"):
        graph.add_edge("B2", "B1", reason="reverse cycle", expiry_utc="2027-06-01T00:00:00Z")

    assert dag_path.read_text(encoding="utf-8") == before_text


def test_transitive_chain_resolution_and_cycle_rejection(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    record_supersession(
        "B1",
        "B2",
        reason="refinement 1",
        expiry_utc="2027-06-01T00:00:00Z",
        evidence_digest="sha256:aaa",
        dag_path=dag_path,
    )
    record_supersession(
        "B2",
        "B3",
        reason="refinement 2",
        expiry_utc="2027-06-01T00:00:00Z",
        evidence_digest="sha256:bbb",
        dag_path=dag_path,
    )

    before_lines = dag_path.read_text(encoding="utf-8").splitlines()
    assert len(before_lines) == 2

    with pytest.raises(SupersessionCycleError, match="Cycle detected"):
        record_supersession(
            "B3",
            "B1",
            reason="transitive cycle",
            expiry_utc="2027-06-01T00:00:00Z",
            dag_path=dag_path,
        )

    assert dag_path.read_text(encoding="utf-8").splitlines() == before_lines

    now = "2027-01-01T00:00:00Z"
    assert resolve_active_belief("B1", dag_path=dag_path, now_utc=now) == "B3"
    assert resolve_active_belief("B2", dag_path=dag_path, now_utc=now) == "B3"
    assert resolve_active_belief("B3", dag_path=dag_path, now_utc=now) == "B3"
    assert resolve_active_belief("UNKNOWN", dag_path=dag_path, now_utc=now) == "UNKNOWN"


def test_expiry_reactivation_mid_chain_and_head(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    graph = BeliefSupersessionGraph(dag_path)

    graph.add_edge("B1", "B2", reason="first override", expiry_utc="2027-04-01T00:00:00Z")
    graph.add_edge("B2", "B3", reason="temporary override", expiry_utc="2027-02-01T00:00:00Z")

    # Both active -> B1 resolves to B3
    assert graph.resolve_active_belief("B1", now_utc="2027-01-15T00:00:00Z") == "B3"

    # B2 -> B3 expired -> B1 stops at B2, B2 reactivates to B2
    detail_mid = graph.resolve_detail("B1", now_utc="2027-02-15T00:00:00Z")
    assert detail_mid.active_belief_id == "B2"
    assert detail_mid.chain == ("B1", "B2")
    assert len(detail_mid.active_edges_followed) == 1
    assert len(detail_mid.expired_edges_encountered) == 1
    assert graph.resolve_active_belief("B2", now_utc="2027-02-15T00:00:00Z") == "B2"

    # Both expired -> B1 reactivates to B1
    assert graph.resolve_active_belief("B1", now_utc="2027-05-01T00:00:00Z") == "B1"


def test_lineage_query_reports_ancestors_descendants_and_expiry(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    graph = BeliefSupersessionGraph(dag_path)

    graph.add_edge("B1", "B2", reason="r1", expiry_utc="2027-06-01T00:00:00Z")
    graph.add_edge("B2", "B3", reason="r2", expiry_utc="2027-02-01T00:00:00Z")

    lineage = graph.get_lineage("B2", now_utc="2027-03-01T00:00:00Z")
    assert lineage["belief_id"] == "B2"
    assert lineage["active_belief_id"] == "B2"
    assert lineage["ancestors"] == ["B1"]
    assert lineage["descendants"] == ["B3"]
    assert len(lineage["edges"]) == 2
    by_pair = {(e["belief_id"], e["superseded_by"]): e for e in lineage["edges"]}
    assert by_pair[("B1", "B2")]["active"] is True
    assert by_pair[("B2", "B3")]["expired"] is True


def test_corrupt_jsonl_lines_are_quarantined_without_crashing(tmp_path: Path) -> None:
    dag_path = tmp_path / "dag.jsonl"
    valid_1 = {
        "belief_id": "B1",
        "superseded_by": "B2",
        "reason": "valid edge 1",
        "expiry_utc": "2027-06-01T00:00:00Z",
    }
    missing_reason = {
        "belief_id": "B2",
        "superseded_by": "B9",
        "reason": "   ",
        "expiry_utc": "2027-06-01T00:00:00Z",
    }
    bad_expiry = {
        "belief_id": "B2",
        "superseded_by": "B8",
        "reason": "bad expiry",
        "expiry_utc": "tomorrow",
    }
    valid_2 = {
        "belief_id": "B2",
        "superseded_by": "B3",
        "reason": "valid edge 2",
        "expiry_utc": "2027-06-01T00:00:00Z",
    }
    cyclic_edge = {
        "belief_id": "B3",
        "superseded_by": "B1",
        "reason": "corrupt cycle",
        "expiry_utc": "2027-06-01T00:00:00Z",
    }

    raw_lines = [
        "{not valid json",
        "[]",
        json.dumps(valid_1),
        json.dumps(missing_reason),
        json.dumps(bad_expiry),
        json.dumps(valid_2),
        json.dumps(cyclic_edge),
        "",
    ]
    expected_bad_line_numbers = [1, 2, 4, 5, 7]
    expected_valid_edges = [valid_1, valid_2]
    dag_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    graph = BeliefSupersessionGraph(dag_path)
    status = graph.status(now_utc="2027-01-01T00:00:00Z")
    assert status["total_valid_edges"] == len(expected_valid_edges)
    assert status["active_edges"] == len(expected_valid_edges)
    assert status["quarantined_count"] == len(expected_bad_line_numbers)
    assert [q["line_number"] for q in status["quarantined"]] == expected_bad_line_numbers
    assert graph.resolve_active_belief("B1", now_utc="2027-01-01T00:00:00Z") == "B3"

    # Persist quarantine sidecar idempotently
    first = graph.quarantine_corrupt()
    second = graph.quarantine_corrupt()
    assert [q.line_number for q in first] == expected_bad_line_numbers
    assert second == first
    q_records = [
        json.loads(line)
        for line in graph.quarantine_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [rec["line_number"] for rec in q_records] == expected_bad_line_numbers
    assert [rec["digest"] for rec in q_records] == [q.digest for q in first]


def test_cli_discovery_and_end_to_end_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = get_command_spec("belief-dag")
    assert spec is not None
    assert spec.name == COMMAND_SPEC.name

    dag_path = tmp_path / "cli_dag.jsonl"
    parser = _build_parser()

    # supersede B1 -> B2
    args = parser.parse_args(
        [
            "belief-dag",
            "supersede",
            "--belief-id",
            "B1",
            "--superseded-by",
            "B2",
            "--reason",
            "cli test update",
            "--expiry-utc",
            "2027-06-01T00:00:00Z",
            "--evidence-digest",
            "sha256:cli1",
            "--path",
            str(dag_path),
            "--json",
        ]
    )
    assert cmd_belief_dag(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["edge"]["superseded_by"] == "B2"

    # cycle rejected with exit code 2
    cycle_args = parser.parse_args(
        [
            "belief-dag",
            "supersede",
            "--belief-id",
            "B2",
            "--superseded-by",
            "B1",
            "--reason",
            "cycle",
            "--expiry-utc",
            "2027-06-01T00:00:00Z",
            "--path",
            str(dag_path),
            "--json",
        ]
    )
    assert cmd_belief_dag(cycle_args) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False
    assert err["error_type"] == "SupersessionCycleError"

    # resolve
    res_args = parser.parse_args(
        [
            "belief-dag",
            "resolve",
            "--belief-id",
            "B1",
            "--now-utc",
            "2027-01-01T00:00:00Z",
            "--path",
            str(dag_path),
            "--json",
        ]
    )
    assert cmd_belief_dag(res_args) == 0
    res_out = json.loads(capsys.readouterr().out)
    assert res_out["active_belief_id"] == "B2"

    # lineage
    lin_args = parser.parse_args(
        [
            "belief-dag",
            "lineage",
            "--belief-id",
            "B2",
            "--now-utc",
            "2027-01-01T00:00:00Z",
            "--path",
            str(dag_path),
            "--json",
        ]
    )
    assert cmd_belief_dag(lin_args) == 0
    lin_out = json.loads(capsys.readouterr().out)
    assert lin_out["ancestors"] == ["B1"]

    # status
    st_args = parser.parse_args(
        [
            "belief-dag",
            "status",
            "--now-utc",
            "2027-01-01T00:00:00Z",
            "--path",
            str(dag_path),
            "--json",
        ]
    )
    assert cmd_belief_dag(st_args) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["total_valid_edges"] == 1
    assert st_out["active_edges"] == 1
    assert st_out["quarantined_count"] == 0
