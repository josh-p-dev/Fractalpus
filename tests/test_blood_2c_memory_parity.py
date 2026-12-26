"""Blood 2C native memory parity, FadeMem decay, and single-writer safety tests.

Validates exact behavioral parity between Python's ``BiTemporalHypergraph`` /
``cmd_memory_query`` / ``Pheromone.effective_strength`` and the native Blood
``fractalpus-memory`` binary (when ``blood`` and ``fractalpus-native/memory/``
are available). Python-only fixture sanity tests always execute.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socketserver
import subprocess
import sys
import threading
from typing import Any

import pytest

from fractalpus.commands.memory_query_cmd import cmd_memory_query
from fractalpus.research.bitemporal_pyramid import (
    DEFAULT_INJECTION_BUDGET_CHARS,
    BiTemporalHypergraph,
    render_budgeted_injection,
)
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    Pheromone,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_DIR = REPO_ROOT / "fractalpus-native" / "memory"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

NOW_ISO = "2026-06-15T12:00:00Z"
NOW_EPOCH = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
AS_OF_PAST_ISO = "2026-05-10T12:00:00Z"
TX_AS_OF_ISO = "2026-06-15T12:00:00Z"
FUTURE_TX_ISO = "2026-07-01T12:00:00Z"
EXPIRED_INVALID_ISO = "2026-05-20T00:00:00Z"


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _prune_blood_cache(blood_bin: Path, db_path: Path) -> None:
    """Prune an isolated Blood cache DB without ever invoking ``blood doctor``."""
    subprocess.run(
        [str(blood_bin), "cache", "prune", "--db", str(db_path)],
        cwd=str(MEMORY_DIR) if MEMORY_DIR.is_dir() else str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True))
            fh.write("\n")


def _parse_json_stdout(stdout: str, context: str) -> Any:
    text = stdout.strip()
    assert text, f"Expected JSON stdout for {context}, got empty output"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first_line = text.splitlines()[0]
        return json.loads(first_line)


def _extract_valid_from(rec: dict[str, Any]) -> Any:
    return rec.get("valid_from", rec.get("t_valid"))


def _extract_valid_to(rec: dict[str, Any]) -> Any:
    for key in ("valid_to", "invalid_at", "t_invalid"):
        if key in rec:
            return rec[key]
    return None


def _extract_recorded_at(rec: dict[str, Any]) -> Any:
    return rec.get("recorded_at", rec.get("t_tx_ingested"))


def _extract_decay_strength(payload: Any) -> float:
    assert isinstance(payload, dict), f"Expected JSON object from decay, got {type(payload).__name__}"
    if "effective_strength" in payload:
        return float(payload["effective_strength"])
    if "strength" in payload:
        return float(payload["strength"])
    raise AssertionError(f"Decay JSON missing effective_strength/strength keys: {payload}")


def _extract_results_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("results", "hits", "records", "capsules"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    raise AssertionError(f"Could not extract results list from payload: {payload}")


@dataclass(frozen=True)
class SyntheticOpsFixture:
    repo_dir: Path
    pyramid_path: Path
    graveyard_path: Path
    causal_graveyard_path: Path
    pheromones_path: Path
    pheromones: dict[str, Pheromone]
    now_iso: str = NOW_ISO
    now_epoch: float = NOW_EPOCH
    as_of_past_iso: str = AS_OF_PAST_ISO
    tx_as_of_iso: str = TX_AS_OF_ISO
    future_tx_iso: str = FUTURE_TX_ISO
    expired_invalid_iso: str = EXPIRED_INVALID_ISO


def _build_synthetic_ops_fixture(tmp_path: Path) -> SyntheticOpsFixture:
    repo_dir = tmp_path / "ops_repo"
    ops_dir = repo_dir / ".ops"
    research_dir = ops_dir / "research"
    research_dir.mkdir(parents=True, exist_ok=True)

    pyramid_path = research_dir / "prior_art_pyramid.jsonl"
    graveyard_path = ops_dir / "graveyard.jsonl"
    causal_graveyard_path = ops_dir / "causal_graveyard.json"
    pheromones_path = ops_dir / "pheromones.jsonl"

    pyramid_rows: list[dict[str, Any]] = [
        {
            "record_id": "claim-active-root",
            "claim_id": "claim-active-root",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "source_url": "https://example.org/bitemporal-hypergraph",
            "summary": "Bitemporal hypergraph provenance recall via personalized pagerank.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": "2026-05-01T00:00:00Z",
            "t_tx_ingested": "2026-05-01T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["fractalpus-native/memory/ppr", "prior_art"],
        },
        {
            "record_id": "claim-active-child",
            "claim_id": "claim-active-child",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "source_url": "https://example.org/budget-injection",
            "summary": "Strict character budget enforcement truncates ranked injection output cleanly.",
            "valid_from": "2026-05-02T00:00:00Z",
            "t_valid": "2026-05-02T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": "2026-05-02T00:00:00Z",
            "t_tx_ingested": "2026-05-02T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": ["claim-active-root"],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["budget_chars", "injection"],
        },
        {
            "record_id": "claim-superseded-old",
            "claim_id": "claim-superseded-old",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "source_url": "https://example.org/legacy-bitemporal",
            "summary": "Legacy bitemporal index strategy superseded by hypergraph provenance graph.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": "2026-06-01T00:00:00Z",
            "t_invalid": "2026-06-01T00:00:00Z",
            "recorded_at": "2026-05-01T00:00:00Z",
            "t_tx_ingested": "2026-05-01T00:00:00Z",
            "superseded_by": "claim-active-root",
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["legacy", "bitemporal"],
        },
        {
            "record_id": "claim-future-tx",
            "claim_id": "claim-future-tx",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "source_url": "https://example.org/future-provenance",
            "summary": "Future ingested provenance hypergraph claim invisible before tx_as_of cutoff.",
            "valid_from": "2026-05-01T00:00:00Z",
            "t_valid": "2026-05-01T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": FUTURE_TX_ISO,
            "t_tx_ingested": FUTURE_TX_ISO,
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["future", "provenance"],
        },
        {
            "record_id": "claim-expired-old",
            "claim_id": "claim-expired-old",
            "kind": "pyramid_claim",
            "capsule_kind": "prior_art",
            "source_url": "https://example.org/expired-hypergraph",
            "summary": "Expired provenance hypergraph claim invalidated before current timestamp.",
            "valid_from": "2026-04-01T00:00:00Z",
            "t_valid": "2026-04-01T00:00:00Z",
            "invalid_at": EXPIRED_INVALID_ISO,
            "t_invalid": EXPIRED_INVALID_ISO,
            "recorded_at": "2026-04-01T00:00:00Z",
            "t_tx_ingested": "2026-04-01T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": [],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["expired", "hypergraph"],
        },
        {
            "record_id": "ep-memory-wave-1",
            "episode_id": "ep-memory-wave-1",
            "kind": "episode",
            "capsule_kind": "episode",
            "summary": "Episode capsule recording memory hypergraph parity wave rollout.",
            "valid_from": "2026-05-05T00:00:00Z",
            "t_valid": "2026-05-05T00:00:00Z",
            "invalid_at": None,
            "t_invalid": None,
            "recorded_at": "2026-05-05T00:00:00Z",
            "t_tx_ingested": "2026-05-05T00:00:00Z",
            "superseded_by": None,
            "parent_record_ids": ["claim-active-root"],
            "owned_globs": ["fractalpus-native/memory/**"],
            "tags": ["episode", "fractalpus-native/memory/**"],
        },
    ]
    _write_jsonl(pyramid_path, pyramid_rows)

    graveyard_rows: list[dict[str, Any]] = [
        {
            "scar_id": "scar-lockfile-busy",
            "record_id": "scar-lockfile-busy",
            "kind": "harvested_scar",
            "capsule_kind": "scar",
            "owned_globs": ["fractalpus-native/memory/**"],
            "antibody_advice": "Avoid concurrent raw JSONL writes; serialize via atomic append-journal or loopback RPC.",
            "created_utc": "2026-05-03T08:00:00Z",
            "t_valid": "2026-05-03T08:00:00Z",
            "t_tx_ingested": "2026-05-03T08:00:00Z",
            "falsifying_receipt_sha256": "a" * 64,
        }
    ]
    _write_jsonl(graveyard_path, graveyard_rows)

    causal_payload = {
        "scars": [
            {
                "scar_id": "cscar-inverted-interval",
                "record_id": "cscar-inverted-interval",
                "capsule_kind": "scar",
                "signature": "inverted_bitemporal_interval",
                "e_value": 18.5,
                "caused_by": ["claim-active-root"],
                "t_valid": "2026-05-04T09:00:00Z",
                "t_tx_ingested": "2026-05-04T09:00:00Z",
                "scope_tags": ["fractalpus-native/memory/**", "bitemporal"],
            }
        ]
    }
    causal_graveyard_path.write_text(
        json.dumps(causal_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    ph_fresh = Pheromone.create(
        kind="attract",
        scope="fractalpus-native/memory/ppr",
        summary="Fresh PPR provenance anchor pheromone.",
        pheromone_id="ph-fresh",
        created_at=NOW_EPOCH,
        ttl_seconds=3600.0,
        strength=1.0,
        tags=("ppr", "fresh"),
    )
    ph_decayed = Pheromone.create(
        kind="claim",
        scope="fractalpus-native/memory/decay",
        summary="Unreinforced decayed pheromone for FadeMem parity.",
        pheromone_id="ph-decayed",
        created_at=NOW_EPOCH - 1200.0,
        ttl_seconds=3600.0,
        strength=1.0,
        tags=("fademem", "decayed"),
    )
    ph_reinforced = Pheromone.create(
        kind="attract",
        scope="fractalpus-native/memory/ppr",
        summary="Reinforced pheromone retaining higher FadeMem strength.",
        pheromone_id="ph-reinforced",
        created_at=NOW_EPOCH - 1200.0,
        ttl_seconds=3600.0,
        strength=1.0,
        tags=("fademem", "reinforced"),
    ).reinforce(now=NOW_EPOCH - 100.0, ttl_seconds=3600.0)
    ph_expired = Pheromone.create(
        kind="repel",
        scope="fractalpus-native/memory/**",
        summary="Expired pheromone past TTL cutoff.",
        pheromone_id="ph-expired",
        created_at=NOW_EPOCH - 7200.0,
        ttl_seconds=3600.0,
        strength=1.0,
        tags=("fademem", "expired"),
    )
    ph_superseded = Pheromone.create(
        kind="claim",
        scope="fractalpus-native/memory/**",
        summary="Superseded pheromone replaced by ph-replacement.",
        pheromone_id="ph-superseded",
        created_at=NOW_EPOCH - 300.0,
        ttl_seconds=3600.0,
        strength=1.0,
        tags=("fademem", "superseded"),
    ).supersede("ph-replacement")

    pheromones = {
        "fresh": ph_fresh,
        "decayed": ph_decayed,
        "reinforced": ph_reinforced,
        "expired": ph_expired,
        "superseded": ph_superseded,
    }
    _write_jsonl(pheromones_path, [ph.to_dict() for ph in pheromones.values()])

    return SyntheticOpsFixture(
        repo_dir=repo_dir,
        pyramid_path=pyramid_path,
        graveyard_path=graveyard_path,
        causal_graveyard_path=causal_graveyard_path,
        pheromones_path=pheromones_path,
        pheromones=pheromones,
    )


def _load_python_hypergraph(fix: SyntheticOpsFixture) -> BiTemporalHypergraph:
    graph = BiTemporalHypergraph()
    graph.load_jsonl(fix.pyramid_path)
    graph.load_jsonl(fix.graveyard_path)
    graph.load_causal_graveyard_json(fix.causal_graveyard_path)
    return graph


def _make_memory_query_args(
    fix: SyntheticOpsFixture,
    query: str,
    *,
    as_of: str | None = None,
    hops: int = 2,
    top_k: int = 10,
    budget_chars: int = DEFAULT_INJECTION_BUDGET_CHARS,
    as_json: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        query=query,
        as_of=as_of,
        hops=hops,
        top_k=top_k,
        budget_chars=budget_chars,
        repo=str(fix.repo_dir),
        pyramid=str(fix.pyramid_path),
        graveyard=str(fix.graveyard_path),
        causal_graveyard=str(fix.causal_graveyard_path),
        json=as_json,
    )


# ---------------------------------------------------------------------------
# 1. Python-only parity-fixture sanity tests (always run, no Blood dependency)
# ---------------------------------------------------------------------------


def test_python_fixture_loads_and_filters_bitemporal(tmp_path: Path) -> None:
    fix = _build_synthetic_ops_fixture(tmp_path)
    graph = _load_python_hypergraph(fix)

    pyramid_lines = [
        line for line in fix.pyramid_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    graveyard_lines = [
        line for line in fix.graveyard_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    causal_scars = json.loads(fix.causal_graveyard_path.read_text(encoding="utf-8"))["scars"]
    expected_total = len(pyramid_lines) + len(graveyard_lines) + len(causal_scars)
    assert len(graph.records) == expected_total

    current_ids = {r.record_id for r in graph.active_records()}
    assert "claim-active-root" in current_ids
    assert "claim-active-child" in current_ids
    assert "ep-memory-wave-1" in current_ids
    assert "scar-lockfile-busy" in current_ids
    assert "cscar-inverted-interval" in current_ids
    assert "claim-superseded-old" not in current_ids
    assert "claim-expired-old" not in current_ids

    # tx_as_of excludes records ingested after TX_AS_OF_ISO.
    tx_ids = {
        r.record_id
        for r in graph.active_records(as_of=fix.now_iso, tx_as_of=fix.tx_as_of_iso)
    }
    assert "claim-future-tx" not in tx_ids
    assert "claim-expired-old" not in tx_ids
    assert "claim-superseded-old" not in tx_ids
    assert "claim-active-root" in tx_ids

    # Point-in-time as_of in the past recovers the historically active superseded claim.
    past_ids = {
        r.record_id
        for r in graph.active_records(as_of=fix.as_of_past_iso, tx_as_of=fix.tx_as_of_iso)
    }
    assert "claim-superseded-old" in past_ids
    assert "claim-future-tx" not in past_ids

    # 2-hop provenance PPR traverses parent_record_ids link.
    hits = graph.ppr_recall(
        "provenance hypergraph",
        as_of=fix.now_iso,
        tx_as_of=fix.tx_as_of_iso,
        hops=2,
        top_k=10,
    )
    by_id = {h.record.record_id: h for h in hits}
    assert "claim-active-root" in by_id
    assert by_id["claim-active-root"].hop_distance == 1
    assert "claim-active-child" in by_id
    assert by_id["claim-active-child"].hop_distance == 2
    assert "claim-future-tx" not in by_id
    assert "claim-expired-old" not in by_id
    assert "claim-superseded-old" not in by_id


def test_python_cmd_memory_query_enforces_budgets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fix = _build_synthetic_ops_fixture(tmp_path)
    for budget in (DEFAULT_INJECTION_BUDGET_CHARS, 200):
        args = _make_memory_query_args(
            fix,
            "provenance hypergraph",
            budget_chars=budget,
            as_json=True,
        )
        rc = cmd_memory_query(args)
        assert rc == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        injection = payload["injection"]
        assert isinstance(injection, str) and len(injection) > 0
        assert len(injection) <= budget
        assert payload["injection_chars"] == len(injection)
        assert len(payload["results"]) > 0


def test_python_fademem_effective_strength_all_five_cases(tmp_path: Path) -> None:
    fix = _build_synthetic_ops_fixture(tmp_path)
    strengths = {
        name: ph.effective_strength(
            now=fix.now_epoch,
            decay_lambda=DEFAULT_DECAY_LAMBDA,
            reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        )
        for name, ph in fix.pheromones.items()
    }
    for name, val in strengths.items():
        assert 0.0 <= val <= 1.0, f"{name} strength out of [0, 1]: {val}"

    assert strengths["fresh"] == pytest.approx(1.0)
    assert strengths["expired"] == 0.0
    assert strengths["superseded"] == 0.0
    assert 0.0 < strengths["decayed"] < strengths["reinforced"] < strengths["fresh"]


# ---------------------------------------------------------------------------
# 2. Live Blood binary fixture & parity tests (skip cleanly when unavailable)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def memory_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")
    if not MEMORY_DIR.is_dir():
        pytest.skip(f"Blood native memory package not found at {MEMORY_DIR}")

    build_dir = tmp_path_factory.mktemp("blood_2c_memory_build")
    db_path = build_dir / "blood_db"
    out_bin = build_dir / (
        "fractalpus-memory.exe" if sys.platform == "win32" else "fractalpus-memory"
    )

    try:
        check_res = subprocess.run(
            [str(blood_bin), "check", "--db", str(db_path)],
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert check_res.returncode == 0, (
            f"blood check failed (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = subprocess.run(
            [str(blood_bin), "lint", "--db", str(db_path)],
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lint_combined = f"{lint_res.stdout}\n{lint_res.stderr}"
        assert lint_res.returncode == 0 and "0 lint findings" in lint_combined, (
            f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
        )

        test_res = subprocess.run(
            [str(blood_bin), "test", "--show-output", "--db", str(db_path)],
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        test_combined = f"{test_res.stdout}\n{test_res.stderr}"
        assert test_res.returncode == 0 and "failed=0" in test_combined, (
            f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
        )

        build_res = subprocess.run(
            [
                str(blood_bin),
                "build",
                "--release",
                "--db",
                str(db_path),
                "-o",
                str(out_bin),
            ],
            cwd=str(MEMORY_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert build_res.returncode == 0, (
            f"blood build --release failed (rc={build_res.returncode}):\n"
            f"STDOUT:\n{build_res.stdout}\nSTDERR:\n{build_res.stderr}"
        )
        assert out_bin.is_file(), f"Expected built binary at {out_bin}"

        yield out_bin
    finally:
        _prune_blood_cache(blood_bin, db_path)


def test_blood_vs_python_ppr_recall_parity(
    memory_binary: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fix = _build_synthetic_ops_fixture(tmp_path)
    graph = _load_python_hypergraph(fix)
    query_text = "provenance hypergraph"

    # 1. Parity across strict injection budgets (799 and 200) and default active view.
    for budget in (DEFAULT_INJECTION_BUDGET_CHARS, 200):
        py_results = graph.ppr_recall(query_text, hops=2, top_k=10)
        py_injection = render_budgeted_injection(py_results, budget_chars=budget)

        args = _make_memory_query_args(fix, query_text, hops=2, top_k=10, budget_chars=budget)
        assert cmd_memory_query(args) == 0
        py_cli_payload = json.loads(capsys.readouterr().out)
        assert len(py_cli_payload["injection"]) <= budget

        blood_res = subprocess.run(
            [
                str(memory_binary),
                "query",
                query_text,
                "--hops",
                "2",
                "--top-k",
                "10",
                "--budget-chars",
                str(budget),
                "--pyramid",
                str(fix.pyramid_path),
                "--graveyard",
                str(fix.graveyard_path),
                "--causal-graveyard",
                str(fix.causal_graveyard_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert blood_res.returncode == 0, (
            f"blood query failed (rc={blood_res.returncode}):\n"
            f"STDOUT:\n{blood_res.stdout}\nSTDERR:\n{blood_res.stderr}"
        )
        blood_payload = _parse_json_stdout(blood_res.stdout, f"query budget={budget}")
        blood_injection = str(blood_payload.get("injection", ""))
        assert len(blood_injection) <= budget
        assert len(py_injection) <= budget

        blood_results = _extract_results_list(blood_payload)
        assert [r["record_id"] for r in blood_results] == [h.record.record_id for h in py_results]
        for b_hit, p_hit in zip(blood_results, py_results):
            assert int(b_hit["hop_distance"]) == int(p_hit.hop_distance)
            assert abs(float(b_hit["score"]) - float(p_hit.score)) < 1e-4

    # 2. Bi-temporal as_of & tx_as_of point-in-time parity.
    for as_of, tx_as_of in (
        (fix.as_of_past_iso, fix.tx_as_of_iso),
        (fix.now_iso, fix.tx_as_of_iso),
    ):
        py_pit = graph.ppr_recall(
            "bitemporal", as_of=as_of, tx_as_of=tx_as_of, hops=2, top_k=10
        )
        blood_pit_res = subprocess.run(
            [
                str(memory_binary),
                "query",
                "bitemporal",
                "--as-of",
                as_of,
                "--tx-as-of",
                tx_as_of,
                "--hops",
                "2",
                "--top-k",
                "10",
                "--budget-chars",
                str(DEFAULT_INJECTION_BUDGET_CHARS),
                "--pyramid",
                str(fix.pyramid_path),
                "--graveyard",
                str(fix.graveyard_path),
                "--causal-graveyard",
                str(fix.causal_graveyard_path),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert blood_pit_res.returncode == 0, (
            f"blood PIT query failed (rc={blood_pit_res.returncode}):\n"
            f"STDOUT:\n{blood_pit_res.stdout}\nSTDERR:\n{blood_pit_res.stderr}"
        )
        blood_pit_payload = _parse_json_stdout(
            blood_pit_res.stdout, f"query as_of={as_of} tx_as_of={tx_as_of}"
        )
        blood_pit_results = _extract_results_list(blood_pit_payload)
        assert [r["record_id"] for r in blood_pit_results] == [h.record.record_id for h in py_pit]
        for b_hit, p_hit in zip(blood_pit_results, py_pit):
            assert int(b_hit["hop_distance"]) == int(p_hit.hop_distance)
            assert abs(float(b_hit["score"]) - float(p_hit.score)) < 1e-4

    # 3. Per-glob cone query surfaces scar, prior_art, pheromone, and episode capsules.
    cone_res = subprocess.run(
        [
            str(memory_binary),
            "query",
            "memory",
            "--globs",
            "fractalpus-native/memory/**",
            "--pyramid",
            str(fix.pyramid_path),
            "--graveyard",
            str(fix.graveyard_path),
            "--causal-graveyard",
            str(fix.causal_graveyard_path),
            "--pheromones",
            str(fix.pheromones_path),
            "--now-ts",
            str(fix.now_epoch),
            "--budget-chars",
            str(DEFAULT_INJECTION_BUDGET_CHARS),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cone_res.returncode == 0, (
        f"blood glob cone query failed (rc={cone_res.returncode}):\n"
        f"STDOUT:\n{cone_res.stdout}\nSTDERR:\n{cone_res.stderr}"
    )
    cone_payload = _parse_json_stdout(cone_res.stdout, "glob cone query")
    cone_results = _extract_results_list(cone_payload)
    assert cone_results, "Expected non-empty glob cone results"
    capsule_kinds = {r.get("capsule_kind") for r in cone_results}
    assert {"scar", "prior_art", "pheromone", "episode"}.issubset(capsule_kinds), (
        f"Missing expected capsule_kinds in {capsule_kinds}"
    )
    for rec in cone_results:
        assert _extract_valid_from(rec) is not None, f"Missing valid_from/t_valid in {rec}"
        assert (
            "valid_to" in rec or "invalid_at" in rec or "t_invalid" in rec
        ), f"Missing valid_to/invalid_at/t_invalid in {rec}"
        assert _extract_recorded_at(rec) is not None, f"Missing recorded_at/t_tx_ingested in {rec}"
        _ = _extract_valid_to(rec)


def test_blood_vs_python_fademem_decay_parity(memory_binary: Path, tmp_path: Path) -> None:
    fix = _build_synthetic_ops_fixture(tmp_path)
    for name, ph in fix.pheromones.items():
        py_strength = ph.effective_strength(
            now=fix.now_epoch,
            decay_lambda=DEFAULT_DECAY_LAMBDA,
            reinforce_alpha=DEFAULT_REINFORCE_ALPHA,
        )
        cmd = [
            str(memory_binary),
            "decay",
            "--strength",
            str(ph.strength),
            "--created-at",
            str(ph.created_at),
            "--now",
            str(fix.now_epoch),
            "--ttl",
            str(ph.ttl_seconds),
            "--access-count",
            str(ph.access_count),
            "--decay-lambda",
            str(DEFAULT_DECAY_LAMBDA),
            "--reinforce-alpha",
            str(DEFAULT_REINFORCE_ALPHA),
            "--json",
        ]
        if ph.superseded_by is not None:
            cmd.append("--superseded")

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, (
            f"blood decay failed for {name} (rc={res.returncode}):\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
        payload = _parse_json_stdout(res.stdout, f"decay:{name}")
        blood_strength = _extract_decay_strength(payload)
        assert 0.0 <= blood_strength <= 1.0, f"{name} blood strength out of [0, 1]: {blood_strength}"
        assert abs(py_strength - blood_strength) < 1e-6, (
            f"FadeMem parity mismatch for {name}: py={py_strength} blood={blood_strength}"
        )


def test_blood_append_journal_atomic_and_rejects_inverted_interval(
    memory_binary: Path, tmp_path: Path
) -> None:
    journal_path = tmp_path / "memory_journal.jsonl"
    valid_record = {
        "record_id": "claim-journal-appended",
        "kind": "pyramid_claim",
        "capsule_kind": "prior_art",
        "summary": "Atomic journal record appended for Windows single-writer safety.",
        "t_valid": "2026-06-01T00:00:00Z",
        "valid_from": "2026-06-01T00:00:00Z",
        "t_invalid": None,
        "t_tx_ingested": "2026-06-01T00:00:00Z",
        "recorded_at": "2026-06-01T00:00:00Z",
        "parent_record_ids": [],
        "entities": ["atomic", "journal", "single-writer"],
        "tags": ["journal"],
    }
    ok_res = subprocess.run(
        [
            str(memory_binary),
            "append-journal",
            "--path",
            str(journal_path),
            "--record-json",
            json.dumps(valid_record, separators=(",", ":")),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ok_res.returncode == 0, (
        f"append-journal failed (rc={ok_res.returncode}):\n"
        f"STDOUT:\n{ok_res.stdout}\nSTDERR:\n{ok_res.stderr}"
    )
    assert journal_path.is_file()
    lines = [ln.strip() for ln in journal_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["record_id"] == "claim-journal-appended"

    # Inverted interval (valid_from >= valid_to) must be rejected.
    inverted_record = dict(valid_record)
    inverted_record["record_id"] = "claim-journal-inverted"
    inverted_record["valid_from"] = "2026-06-10T00:00:00Z"
    inverted_record["t_valid"] = "2026-06-10T00:00:00Z"
    inverted_record["valid_to"] = "2026-06-01T00:00:00Z"
    inverted_record["t_invalid"] = "2026-06-01T00:00:00Z"
    bad_res = subprocess.run(
        [
            str(memory_binary),
            "append-journal",
            "--path",
            str(journal_path),
            "--record-json",
            json.dumps(inverted_record, separators=(",", ":")),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_res.returncode != 0, "Expected non-zero exit code for inverted bi-temporal interval"

    # Subsequent query reads the appended valid record.
    q_res = subprocess.run(
        [
            str(memory_binary),
            "query",
            "atomic journal",
            "--pyramid",
            str(journal_path),
            "--budget-chars",
            str(DEFAULT_INJECTION_BUDGET_CHARS),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert q_res.returncode == 0, (
        f"post-append query failed (rc={q_res.returncode}):\n"
        f"STDOUT:\n{q_res.stdout}\nSTDERR:\n{q_res.stderr}"
    )
    q_payload = _parse_json_stdout(q_res.stdout, "post-append query")
    q_ids = [r["record_id"] for r in _extract_results_list(q_payload)]
    assert "claim-journal-appended" in q_ids
    assert "claim-journal-inverted" not in q_ids


def test_blood_rpc_mutate_loopback_and_non_loopback_refusal(memory_binary: Path) -> None:
    received: list[dict[str, Any]] = []

    class _Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            raw = self.rfile.readline()
            if not raw:
                return
            req = json.loads(raw.decode("utf-8"))
            received.append(req)
            resp = {"ok": True, "op": req.get("op")}
            self.wfile.write((json.dumps(resp, separators=(",", ":")) + "\n").encode("utf-8"))
            self.wfile.flush()

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    with _Server(("127.0.0.1", 0), _Handler) as srv:
        host, port = srv.server_address
        thread = threading.Thread(target=srv.handle_request, daemon=True)
        thread.start()

        params = {"record_id": "rpc-rec-1", "summary": "Loopback mutation test"}
        ok_res = subprocess.run(
            [
                str(memory_binary),
                "rpc-mutate",
                "--addr",
                f"{host}:{port}",
                "--op",
                "memory_append",
                "--params-json",
                json.dumps(params, separators=(",", ":")),
                "--request-id",
                "req-2c-1",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        thread.join(timeout=5)
        assert ok_res.returncode == 0, (
            f"loopback rpc-mutate failed (rc={ok_res.returncode}):\n"
            f"STDOUT:\n{ok_res.stdout}\nSTDERR:\n{ok_res.stderr}"
        )
        assert len(received) == 1
        assert received[0].get("op") == "memory_append"

    # Non-loopback addresses must be refused fail-closed.
    bad_res = subprocess.run(
        [
            str(memory_binary),
            "rpc-mutate",
            "--addr",
            "192.0.2.1:9999",
            "--op",
            "memory_append",
            "--params-json",
            json.dumps({"record_id": "rpc-denied"}, separators=(",", ":")),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_res.returncode != 0, "Expected non-zero exit code for non-loopback rpc-mutate address"
