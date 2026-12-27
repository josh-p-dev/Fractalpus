"""Behavioral E2E tests for Octopus Mesh neural routing & quorum policy (R49.4).

Exercises real organs, real temp-repo JSONL ledgers (``.ops/capability_ledger.jsonl``
and ``.ops/topology_eval_ledger.jsonl``), Rev-48 gearing invariants, Hosted-Jev
honesty fallback receipts, and fail-closed Byzantine quorum decisions.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import jev_adapter, jev_receipts
from fractalpus.capability_discovery import _read_ledger_summary_fast
from fractalpus.jev_features import extract_routing_feature_vector
from fractalpus.octopus_mesh.ledger import emit_organ_receipt, summarize_mesh_ledger
from fractalpus.octopus_mesh.neural_routing import (
    REV48_BANNED_TOKENS,
    REV48_L3_MODELS,
    REV48_L4_WORKER_MODELS,
    ROUTE_ORGANS,
    decide_quorum,
    route_task_neural,
)
from fractalpus.topology_ledger import read_ledger_records, validate_ledger_file

ALL_SEVEN_ORGANS = (
    "jev_features",
    "jev_triage_reflex",
    "modality_router",
    "topology_router",
    "topology_ledger",
    "outcome_labels",
    "quorum_policy",
)

REQUIRED_ROUTE_KEYS = {
    "ok",
    "execution_id",
    "features",
    "triage",
    "modality",
    "topology",
    "gearing",
    "jev_receipt",
    "outcome_label",
    "organs_invoked",
    "ledger_events",
}


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. Ledger receipt chaining, defaults, validation, and fast-summary compat
# ---------------------------------------------------------------------------


def test_ledger_receipt_chaining_and_fast_summary_compat(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("value = 42\n", encoding="utf-8")
    features = extract_routing_feature_vector({"files": [sample.name]}).to_dict()
    rec = emit_organ_receipt(
        tmp_path,
        capability_id="jev_features",
        execution_id="exec_chain_001",
        effective=True,
        evidence=features,
        latency_ms=1.25,
        detail={"nested_path": sample},
    )

    assert rec["execution_id"] == "exec_chain_001"
    assert rec["capability_id"] == "jev_features"
    assert rec["effective"] is True
    assert rec["outcome_label"] == "SOUND"
    assert rec["invoked_event_id"]
    assert rec["executed_event_id"]
    assert rec["effective_event_id"]
    assert len(rec["events"]) == 3

    # Verify JSON-safety even when a Path object was supplied in detail
    json.dumps(rec)

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    rows = _read_jsonl(ledger_path)
    assert len(rows) == 3

    invoked, executed, effective = rows
    assert invoked["stage"] == "invoked"
    assert invoked["parent_event_id"] is None
    assert executed["stage"] == "executed"
    assert executed["parent_event_id"] == invoked["event_id"]
    assert effective["stage"] == "effective"
    assert effective["provenance"] == "live_execution"
    assert effective["detail"]["evidence"] == features
    assert effective["parent_event_id"] == executed["event_id"]

    summary = summarize_mesh_ledger(tmp_path)
    assert summary["ledger_path"] == str(ledger_path.resolve())
    assert summary["total_invoked"] == 1
    assert summary["total_executed"] == 1
    assert summary["total_effective"] == 1
    assert summary["capabilities"]["jev_features"] == {
        "invoked": 1,
        "executed": 1,
        "effective": 1,
    }
    assert summary["stage_counts"] == _read_ledger_summary_fast(ledger_path)
    replay = emit_organ_receipt(
        tmp_path, capability_id="jev_features", execution_id=rec["execution_id"],
        effective=True, evidence=features,
    )
    assert replay["effective"] is False
    assert summarize_mesh_ledger(tmp_path)["total_effective"] == 1


def test_ledger_effective_false_defaults_unobserved_and_skips_effective_event(
    tmp_path: Path,
) -> None:
    rec = emit_organ_receipt(
        tmp_path,
        capability_id="modality_router",
        effective=False,
    )

    assert rec["effective"] is False
    assert rec["outcome_label"] == "UNOBSERVED"
    assert rec["invoked_event_id"]
    assert rec["executed_event_id"]
    assert rec["effective_event_id"] is None
    assert len(rec["events"]) == 2

    rows = _read_jsonl(tmp_path / ".ops" / "capability_ledger.jsonl")
    assert [r["stage"] for r in rows] == ["invoked", "executed"]
    assert rows[1]["parent_event_id"] == rows[0]["event_id"]
    assert rows[0]["provenance"] == "live_execution"
    assert rows[0]["detail"]["outcome_label"] == "UNOBSERVED"


def test_ledger_invalid_outcome_label_raises_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        emit_organ_receipt(
            tmp_path,
            capability_id="outcome_labels",
            outcome_label="DEFINITELY_NOT_A_LABEL",
        )


def test_ledger_distinct_auto_execution_ids_do_not_collapse(tmp_path: Path) -> None:
    rec_a = emit_organ_receipt(tmp_path, capability_id="jev_features")
    rec_b = emit_organ_receipt(tmp_path, capability_id="jev_features")

    assert rec_a["execution_id"] != rec_b["execution_id"]
    summary = summarize_mesh_ledger(tmp_path)
    assert summary["capabilities"]["jev_features"] == {
        "invoked": 2,
        "executed": 2,
        "effective": 0,
    }
    assert summary["total_invoked"] == 2
    assert summary["total_executed"] == 2
    assert summary["total_effective"] == 0


# ---------------------------------------------------------------------------
# 2. route_task_neural end-to-end + zero-leakage topology eval ledger
# ---------------------------------------------------------------------------


def test_route_task_neural_end_to_end_and_zero_leakage_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    task = {
        "task_id": "r49-e2e-001",
        "title": "Wire neural routing receipts into octopus mesh",
        "description": "Connect feature extraction, triage, modality, topology, and ledger.",
        "files": ["fractalpus/octopus_mesh/neural_routing.py"],
        "risk": "low",
        "modality": "cli_api",
    }

    result = route_task_neural(task, repo_root=tmp_path)

    assert REQUIRED_ROUTE_KEYS.issubset(result.keys())
    assert result["ok"] is True
    assert result["execution_id"].startswith("nr_")
    assert tuple(result["organs_invoked"]) == ROUTE_ORGANS
    assert len(result["ledger_events"]) == len(ROUTE_ORGANS)
    assert result["outcome_label"] in {"SOUND", "UNOBSERVED"}

    # Entire payload must be JSON-serializable with zero non-JSON objects.
    roundtrip = json.loads(json.dumps(result))
    assert roundtrip["execution_id"] == result["execution_id"]

    # Zero-leakage topology eval ledger validation.
    eval_ledger = tmp_path / ".ops" / "topology_eval_ledger.jsonl"
    assert eval_ledger.is_file()
    validation = validate_ledger_file(eval_ledger)
    assert validation["ok"] is True
    assert validation["count"] == 1
    assert validation["errors"] == []

    records = read_ledger_records(eval_ledger)
    assert len(records) == 1
    assert records[0]["execution_id"] == result["execution_id"]
    assert records[0]["task_id"] == "r49-e2e-001"
    assert records[0]["jev_mode"] == "deterministic_local_fallback"


# ---------------------------------------------------------------------------
# 3. Rev-48 gearing compliance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "task",
    [
        {
            "task_id": "gear-low",
            "title": "Fix typo in docs",
            "files": ["README.md"],
            "risk": "low",
            "offline": True,
        },
        {
            "task_id": "gear-med",
            "title": "Refactor router helper module",
            "files": ["a.py", "b.py", "c.py"],
            "risk": "medium",
            "shared_contracts": 1,
            "offline": True,
        },
        {
            "task_id": "gear-high",
            "title": "Cross-subsystem security and consensus migration",
            "description": "High-risk architectural refactor across security, ledger, quorum, and routing.",
            "files": [f"mod_{i}.py" for i in range(10)],
            "risk": "high",
            "shared_contracts": 4,
            "estimated_steps": 60,
            "l3_model": "claude-opus-4",
            "worker_model": "gemini-flash-lite",
            "offline": True,
        },
    ],
)
def test_rev48_gearing_compliance_no_banned_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: dict
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    result = route_task_neural(task, repo_root=tmp_path)
    gearing = result["gearing"]

    tier_keys = ("l0", "l1", "l2", "l3", "l4", "worker")
    for key in tier_keys:
        model_val = str(gearing[key]).lower()
        assert model_val
        for banned in REV48_BANNED_TOKENS:
            assert banned not in model_val, (
                f"Banned token {banned!r} found in gearing[{key!r}]={gearing[key]!r}"
            )

    assert gearing["l3"] in REV48_L3_MODELS
    assert gearing["l4"] in REV48_L4_WORKER_MODELS
    assert gearing["worker"] in REV48_L4_WORKER_MODELS
    assert gearing["policy"] == "rev48"
    assert gearing["banned_models_checked"] is True


# ---------------------------------------------------------------------------
# 4. Hosted-Jev honesty receipt / deterministic local fallback
# ---------------------------------------------------------------------------


def test_hosted_jev_honesty_offline_and_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    res_unconfigured = route_task_neural(
        {"task_id": "jev-unconf", "title": "Unconfigured Jev check", "files": ["x.py"]},
        repo_root=tmp_path,
    )
    receipt = res_unconfigured["jev_receipt"]
    assert receipt["jev_mode"] == "deterministic_local_fallback"
    assert receipt["live_verified"] is False
    assert receipt["cost_provenance"] == "deterministic_rule"
    assert receipt["jev_mode"] != "hosted_api"

    # Even if an API key is present, explicit offline=True must stay deterministic fallback.
    monkeypatch.setenv("JEV_API_KEY", "dummy-offline-test-key")
    res_offline = route_task_neural(
        {
            "task_id": "jev-offline",
            "title": "Explicit offline Jev check",
            "files": ["y.py"],
            "offline": True,
        },
        repo_root=tmp_path,
    )
    offline_receipt = res_offline["jev_receipt"]
    assert offline_receipt["jev_mode"] == "deterministic_local_fallback"
    assert offline_receipt["live_verified"] is False
    assert offline_receipt["cost_provenance"] == "deterministic_rule"


@pytest.mark.parametrize("case", ["missing", "other_call", "wrong_response", "tampered", "matched"])
def test_hosted_jev_requires_matching_verified_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    (tmp_path / "review.py").write_text("value = 1\n", encoding="utf-8")
    ledger = tmp_path / ".ops" / "jev_receipts.jsonl"
    decision = jev_adapter.JevDecision(
        status="ok",
        answer={"answers": {"pr_risk": "critical", "merge_ready": 0.99}},
        requested_model="jev-1.16.0",
        answered_model="jev-1.16.0",
        state_digest="a" * 64,
        latency_ms=1,
        attempts=1,
        input_tokens=10,
        fallback_reason=None,
        call_id="test-call",
        input_sha256="b" * 64,
        response_sha256="c" * 64,
        receipt_emitted=case != "missing",
    )
    if case != "missing":
        row = jev_receipts.append_receipt(
            {
                "call_id": "another-call" if case == "other_call" else decision.call_id,
                "caller_scope": "fractalpus.jev.triage_reflex",
                "model": decision.answered_model,
                "input_sha256": decision.input_sha256,
                "response_sha256": "d" * 64 if case == "wrong_response" else decision.response_sha256,
                "status": "ok",
            },
            path=ledger,
        )
        if case == "tampered":
            ledger.write_text(json.dumps({**row, "latency_ms": 900}) + "\n", encoding="utf-8")
        assert jev_receipts.verify_receipt_chain(ledger)["ok"] is (case != "tampered")

    monkeypatch.setattr(jev_adapter, "ask_pack", lambda *args, **kwargs: decision)
    result = route_task_neural(
        {"files": ["review.py"], "live_jev": True, "force_live_jev": True}, tmp_path
    )
    triage = result["triage"]
    receipt = result["jev_receipt"]
    assert triage["jev_status"] == "ok"
    assert triage["call_id"] == decision.call_id
    assert triage["receipt_verified"] is (case == "matched")
    assert triage["live_verified"] is (case == "matched")
    assert receipt["live_verified"] is (case == "matched")
    if case == "matched":
        assert receipt["cost_provenance"] == "hosted_api_receipt"
        assert receipt["ledger_sha256"] == row["receipt_sha256"]
        assert triage["merge_ready_prob"] == 0.99
    else:
        assert triage["ledger_sha256"] is None
        assert triage["merge_ready_prob"] is None
        assert receipt["cost_provenance"] == "deterministic_rule"


# ---------------------------------------------------------------------------
# 5. decide_quorum Byzantine / diverse-model consensus and fail-closed cases
# ---------------------------------------------------------------------------


def test_decide_quorum_diverse_models_consensus_approved(tmp_path: Path) -> None:
    proposal = {
        "proposal_id": "prop-approve-1",
        "min_voters": 2,
        "require_diverse_models": True,
        "quorum_ratio": 0.5,
    }
    votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE", "rationale": "ok"},
        {"voter_id": "v2", "model_family": "jev", "choice": "APPROVE", "rationale": "verified"},
    ]

    result = decide_quorum(proposal, votes, repo_root=tmp_path)
    assert result["ok"] is True
    assert result["approved"] is True
    assert result["outcome_label"] == "SOUND"
    assert result["quorum_result"]["outcome"] == "CONSENSUS"
    assert result["quorum_result"]["winner"] == "APPROVE"
    assert result["quorum_result"]["rejected_votes"] == []


@pytest.mark.parametrize(
    ("overrides", "voters", "reason"),
    [
        ({"min_voters": 1, "require_diverse_models": False}, ["me"], "invalid_quorum_policy"),
        ({}, [" ME ", "other"], "byzantine_or_malformed_votes"),
        ({"require_diverse_models": False}, ["v1", "v2"], "invalid_quorum_policy"),
        ({"require_human_approval": False}, ["v1", "v2"], "invalid_quorum_policy"),
        ({"human_approved": True}, ["v1", "v2"], "independent_human_approval_required"),
    ],
)
def test_tier_b_rejects_self_approval_and_untrusted_authorization(
    tmp_path: Path, overrides: dict, voters: list[str], reason: str
) -> None:
    proposal = {"proposal_id": "publish", "tier": "B", "proposer_id": "me", **overrides}
    votes = [
        {"voter_id": voter, "model_family": family, "choice": "APPROVE"}
        for voter, family in zip(voters, ["gemini", "jev"])
    ]
    result = decide_quorum(proposal, votes, tmp_path)
    assert result["approved"] is False
    assert result["outcome_label"] != "SOUND"
    assert result["quorum_result"]["outcome"] == "ESCALATE"
    assert result["quorum_result"]["reason"].startswith(reason)
    assert summarize_mesh_ledger(tmp_path)["total_effective"] == 0


def test_decide_quorum_monoculture_rejected_when_diversity_required(tmp_path: Path) -> None:
    proposal = {
        "proposal_id": "prop-mono-1",
        "min_voters": 2,
        "require_diverse_models": True,
        "quorum_ratio": 0.5,
    }
    votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE", "rationale": "a"},
        {"voter_id": "v2", "model_family": "gemini", "choice": "APPROVE", "rationale": "b"},
    ]

    result = decide_quorum(proposal, votes, repo_root=tmp_path)
    assert result["approved"] is False
    assert result["outcome_label"] == "UNOBSERVED"
    assert result["quorum_result"]["outcome"] != "CONSENSUS"


def test_decide_quorum_insufficient_votes_and_split_tie(tmp_path: Path) -> None:
    proposal = {
        "proposal_id": "prop-short-1",
        "min_voters": 2,
        "require_diverse_models": True,
        "quorum_ratio": 0.5,
    }
    short_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE", "rationale": "solo"},
    ]
    res_short = decide_quorum(proposal, short_votes, repo_root=tmp_path)
    assert res_short["approved"] is False

    tie_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE", "rationale": "yes"},
        {"voter_id": "v2", "model_family": "jev", "choice": "REJECT", "rationale": "no"},
    ]
    res_tie = decide_quorum(
        {**proposal, "proposal_id": "prop-tie-1"},
        tie_votes,
        repo_root=tmp_path,
    )
    assert res_tie["approved"] is False


def test_decide_quorum_malformed_and_duplicate_votes_fail_closed_unsound(
    tmp_path: Path,
) -> None:
    proposal = {
        "proposal_id": "prop-bad-1",
        "min_voters": 2,
        "require_diverse_models": True,
    }
    malformed_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"},
        "not-a-vote-mapping",
    ]
    res_malformed = decide_quorum(proposal, malformed_votes, repo_root=tmp_path)
    assert res_malformed["ok"] is False
    assert res_malformed["approved"] is False
    assert res_malformed["outcome_label"] == "UNSOUND"
    assert len(res_malformed["quorum_result"]["rejected_votes"]) == 1

    dup_votes = [
        {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"},
        {"voter_id": "v1", "model_family": "jev", "choice": "APPROVE"},
    ]
    res_dup = decide_quorum(
        {**proposal, "proposal_id": "prop-dup-1"},
        dup_votes,
        repo_root=tmp_path,
    )
    assert res_dup["ok"] is False
    assert res_dup["approved"] is False
    assert res_dup["outcome_label"] == "UNSOUND"
    assert len(res_dup["quorum_result"]["rejected_votes"]) == 1


# ---------------------------------------------------------------------------
# 6. Cross-check the route and ballot artifacts against lifecycle receipts
# ---------------------------------------------------------------------------


def test_all_seven_organs_recorded_invoked_executed_effective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    (tmp_path / "input.py").write_text("value = 42\n", encoding="utf-8")
    route_res = route_task_neural(
        {
            "task_id": "seven-organs-route",
            "title": "Verify all seven wired organs",
            "files": ["input.py"],
            "risk": "low",
        },
        repo_root=tmp_path,
    )
    assert route_res["ok"] is True
    assert route_res["triage"]["changed_files"] == ["input.py"]
    assert route_res["modality"]["modality_selected"] == "cli_api"
    [record] = read_ledger_records(tmp_path / ".ops" / "topology_eval_ledger.jsonl")
    assert record["execution_id"] == route_res["execution_id"]
    assert record["features"]["files"] == 1
    assert record["predicted_topology"] == route_res["topology"]["dispatch_prediction"]["topology"]

    quorum_res = decide_quorum(
        {
            "proposal_id": "seven-organs-quorum",
            "min_voters": 2,
            "require_diverse_models": True,
        },
        [
            {"voter_id": "v1", "model_family": "gemini", "choice": "APPROVE"},
            {"voter_id": "v2", "model_family": "jev", "choice": "APPROVE"},
        ],
        repo_root=tmp_path,
    )
    assert quorum_res["approved"] is True
    assert quorum_res["quorum_result"]["tallies"] == {"APPROVE": 2}

    summary = summarize_mesh_ledger(tmp_path)
    caps = summary["capabilities"]
    for organ in ALL_SEVEN_ORGANS:
        assert organ in caps, f"Missing organ {organ!r} in capability_ledger summary"
        assert caps[organ]["invoked"] > 0, f"{organ} invoked == 0"
        assert caps[organ]["executed"] > 0, f"{organ} executed == 0"
        assert caps[organ]["effective"] > 0, f"{organ} effective == 0"
