"""Behavioral tests for P52-2 Planner Council contract arbitration, disjoint ownership,
prior-art & graveyard recall citations, and deterministic frozen plan.md rendering.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.planner_council.contract import (
    PlanContractV1,
    arbitrate_dual_check,
    compile_frozen_plan_markdown,
    globs_can_overlap,
    prove_disjoint_ownership,
    render_frozen_plan_md,
    seal_plan_contract,
    validate_recall_citations,
    verify_plan_contract,
)
from fractalpus.planner_council.council import (
    PlannerCouncilEngine,
    run_planner_council,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONTRACT_MODULE_PATH = _REPO_ROOT / "fractalpus" / "planner_council" / "contract.py"
_BASE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_FIXED_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_FIXED_EXPIRY = "2026-06-05T12:00:00Z"


def _sample_cwp() -> dict[str, Any]:
    return {
        "producer_paths": ["fractalpus/planner_council/contract.py"],
        "runtime_callers": ["fractalpus/planner_council/council.py"],
        "autonomic_trigger": "pre_wave_planner_council_seal",
    }


def _build_sealed_contract(
    *,
    prior_art_citations: list[str] | None = None,
    graveyard_citations: list[str] | None = None,
) -> PlanContractV1:
    return seal_plan_contract(
        work_id="p52-2-contract-arbitration",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=[
            "fractalpus/planner_council/contract.py",
            "fractalpus/planner_council/council.py",
        ],
        intent="Enforce disjoint file ownership, recall citations, and frozen plan.md sealing.",
        alternatives_rejected=[
            "Ad-hoc prose plans without cryptographic scope digest or overlap proof",
        ],
        invariants=[
            "contract.py remains 100% pure stdlib with zero fractalpus.* imports",
            "Overlapping lane globs fail closed before any worker dispatch",
        ],
        verification=[
            "pytest tests/test_p52_planner_council_contract_arbitration.py -q",
        ],
        consumer_wiring_proof=_sample_cwp(),
        council_seats=["a_1:E+A+C+N-O+", "a_2:E+A-C+N-O+"],
        independent_verifier="a_2:E+A-C+N-O+",
        a2_skeptic_verdict="SEALED",
        sealed_utc="2026-06-01T12:00:00Z",
        expiry=_FIXED_EXPIRY,
        prior_art_citations=prior_art_citations,
        graveyard_citations=graveyard_citations,
    )


def _deterministic_llm_runner(
    *,
    a2_verdict: str = "SEALED",
    include_citations: bool = True,
):
    def _runner(seat: str, _system_prompt: str, _user_prompt: str) -> dict[str, Any]:
        base_payload: dict[str, Any] = {
            "intent": "Seal Planner Council contract with disjoint ownership proof and frozen plan.md.",
            "alternatives_rejected": [
                "Skip disjoint ownership check and rely on merge-time conflict resolution",
            ],
            "invariants": [
                "Disjoint ownership proof is deterministic and fails closed on glob overlap",
                "Frozen plan.md includes scope_digest and contract_sha256",
            ],
            "verification": [
                "pytest tests/test_p52_planner_council_contract_arbitration.py -q",
            ],
            "consumer_wiring_proof": _sample_cwp(),
        }
        if include_citations:
            base_payload["prior_art_citations"] = [
                "fractalpus/planner_council/contract.py::verify_plan_contract",
            ]
            base_payload["graveyard_citations"] = [
                "PR#2910 reverted unverified multi-lane glob overlap without fail-closed check",
            ]
        if seat == "a_1":
            return base_payload
        return {
            **base_payload,
            "verdict": a2_verdict,
            "critique": "Verified scope digest, disjoint ownership proof, and recall citations.",
        }

    return _runner


# ---------------------------------------------------------------------------
# 1. Pure-stdlib isolation of contract.py under python -I -S -B
# ---------------------------------------------------------------------------


def test_contract_module_pure_stdlib_isolation() -> None:
    snippet = f"""
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("isolated_plan_contract", {str(_CONTRACT_MODULE_PATH)!r})
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

fractalpus_loaded = [m for m in sys.modules if m == "fractalpus" or m.startswith("fractalpus.")]
assert not fractalpus_loaded, f"Unexpected fractalpus imports: {{fractalpus_loaded}}"

proof = mod.prove_disjoint_ownership({{
    "lane-a": ["fractalpus/alpha/*.py"],
    "lane-b": ["fractalpus/beta/*.py"],
}})
assert proof.ok is True
assert proof.lane_count == 2
assert len(proof.conflicts) == 0

contract = mod.seal_plan_contract(
    work_id="stdlib-isolation-check",
    repo="josh-p-dev/Fractalpus",
    base_sha={_BASE_SHA!r},
    owned_globs=["fractalpus/alpha/*.py"],
    intent="Verify pure stdlib rendering under isolated python.",
    alternatives_rejected=["Require third-party YAML library"],
    invariants=["Zero non-stdlib imports in contract.py"],
    verification=["python -I -S -B -c pass"],
    consumer_wiring_proof={{
        "producer_paths": ["fractalpus/planner_council/contract.py"],
        "runtime_callers": ["fractalpus/planner_council/council.py"],
        "autonomic_trigger": "hook_gate",
    }},
    council_seats=["a_1:bold", "a_2:skeptic"],
    independent_verifier="a_2:skeptic",
    a2_skeptic_verdict="SEALED",
    sealed_utc="2026-06-01T12:00:00Z",
    expiry={_FIXED_EXPIRY!r},
    prior_art_citations=["fractalpus/planner_council/contract.py::seal_plan_contract"],
    graveyard_citations=["Archived hook failure on third-party import in -I -S -B mode"],
)
md = mod.render_frozen_plan_md(contract, ownership_proof=proof)
assert "stdlib-isolation-check" in md
assert contract.scope_digest in md
assert contract.approval_receipt["contract_sha256"] in md
print("PURE_STDLIB_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"Isolated stdlib check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "PURE_STDLIB_OK" in proc.stdout


# ---------------------------------------------------------------------------
# 2. Disjoint file-ownership proofs
# ---------------------------------------------------------------------------


def test_disjoint_ownership_passes_disjoint_lanes() -> None:
    proof = prove_disjoint_ownership(
        {
            "lane-exact-1": ["fractalpus/a/one.py"],
            "lane-exact-2": ["fractalpus/a/two.py"],
            "lane-dir-b": ["fractalpus/b/*.py"],
            "lane-ext-md": ["fractalpus/b/*.md"],
        }
    )
    assert proof.ok is True
    assert proof.lane_count == 4
    assert proof.conflicts == ()


@pytest.mark.parametrize(
    ("pattern_a", "pattern_b"),
    [
        ("fractalpus/a/foo.py", "fractalpus/a/foo.py"),
        ("fractalpus/a/*.py", "fractalpus/a/foo.py"),
        ("fractalpus/**", "fractalpus/bus/client.py"),
        ("fractalpus/a/*.py", "fractalpus/a/test_*.py"),
    ],
)
def test_disjoint_ownership_rejects_overlapping_lanes(pattern_a: str, pattern_b: str) -> None:
    overlaps, reason = globs_can_overlap(pattern_a, pattern_b)
    assert overlaps is True
    assert reason != "disjoint"

    proof = prove_disjoint_ownership(
        {
            "lane-alpha": [pattern_a],
            "lane-beta": [pattern_b],
        }
    )
    assert proof.ok is False
    assert len(proof.conflicts) == 1
    conflict = proof.conflicts[0]
    assert {conflict.lane_a, conflict.lane_b} == {"lane-alpha", "lane-beta"}


# ---------------------------------------------------------------------------
# 3. Prior-Art & Graveyard Recall Citations
# ---------------------------------------------------------------------------


def test_validate_recall_citations_passes_concrete_and_rejects_missing_or_placeholders() -> None:
    ok_errors = validate_recall_citations(
        ["fractalpus/planner_council/contract.py::verify_plan_contract"],
        ["PR#2910 reverted unverified glob overlap"],
        require_citations=True,
    )
    assert ok_errors == ()

    missing_errors = validate_recall_citations([], None, require_citations=True)
    assert "missing_prior_art_citations" in missing_errors
    assert "missing_graveyard_citations" in missing_errors

    for placeholder in ("TBD", "TODO", "...", "<stub>"):
        ph_errors = validate_recall_citations(
            [placeholder],
            ["PR#2910 concrete graveyard entry"],
            require_citations=True,
        )
        assert ph_errors, f"Expected placeholder {placeholder!r} to be rejected"
        assert any("placeholder_prior_art_citations" in err for err in ph_errors)


def test_engine_run_council_rejects_missing_or_placeholder_citations_when_required(
    tmp_path: Path,
) -> None:
    engine = PlannerCouncilEngine(
        repo_root=tmp_path,
        llm_runner=_deterministic_llm_runner(include_citations=False),
        allow_live_clients=False,
    )
    missing_res = engine.run_council(
        work_id="p52-missing-citations",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=["fractalpus/planner_council/contract.py"],
        intent="Require citations fail-closed test.",
        require_citations=True,
        now_utc=_FIXED_NOW,
    )
    assert missing_res.ok is False
    assert missing_res.contract is None
    assert any("prior_art_citations" in err for err in missing_res.errors)
    assert any("graveyard_citations" in err for err in missing_res.errors)

    placeholder_res = engine.run_council(
        work_id="p52-placeholder-citations",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=["fractalpus/planner_council/contract.py"],
        intent="Reject placeholder citations fail-closed test.",
        prior_art_citations=["TBD"],
        graveyard_citations=["<stub>"],
        require_citations=True,
        now_utc=_FIXED_NOW,
    )
    assert placeholder_res.ok is False
    assert placeholder_res.contract is None
    assert any("placeholder_prior_art_citations" in err for err in placeholder_res.errors)
    assert any("placeholder_graveyard_citations" in err for err in placeholder_res.errors)


# ---------------------------------------------------------------------------
# 4. Dual-Check Skeptic Arbitration & Frozen plan.md Contract Rendering
# ---------------------------------------------------------------------------


def test_arbitrate_dual_check_sealed_and_fail_closed_verdicts() -> None:
    disjoint_lanes = {
        "lane-contract": ["fractalpus/planner_council/contract.py"],
        "lane-council": ["fractalpus/planner_council/council.py"],
    }
    sealed = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "SEALED"},
        cross_family_report={"verdict": "SEALED"},
        requires_cross_family=True,
        lane_globs=disjoint_lanes,
        prior_art_citations=["fractalpus/planner_council/contract.py::verify_plan_contract"],
        graveyard_citations=["PR#2910 overlap failure"],
        require_citations=True,
    )
    assert sealed.ok is True
    assert sealed.verdict == "SEALED"
    assert sealed.reasons == ()
    assert sealed.ownership_proof is not None and sealed.ownership_proof.ok is True

    # a_2 CONTESTED -> fails closed
    a2_contested = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "CONTESTED"},
        lane_globs=disjoint_lanes,
    )
    assert a2_contested.ok is False
    assert a2_contested.verdict != "SEALED"
    assert any("a2_verdict_not_sealed" in r for r in a2_contested.reasons)

    # cross-family CONTESTED -> fails closed
    cf_contested = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "SEALED"},
        cross_family_report={"verdict": "CONTESTED"},
        requires_cross_family=True,
        lane_globs=disjoint_lanes,
    )
    assert cf_contested.ok is False
    assert cf_contested.verdict != "SEALED"
    assert any("cross_family_not_approved" in r for r in cf_contested.reasons)

    # ownership conflicts -> fails closed
    overlap_verdict = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "SEALED"},
        lane_globs={
            "lane-a": ["fractalpus/a/*.py"],
            "lane-b": ["fractalpus/a/foo.py"],
        },
    )
    assert overlap_verdict.ok is False
    assert overlap_verdict.verdict != "SEALED"
    assert "ownership_conflict" in overlap_verdict.reasons

    # missing required citations -> fails closed
    missing_cit_verdict = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "SEALED"},
        lane_globs=disjoint_lanes,
        prior_art_citations=[],
        graveyard_citations=[],
        require_citations=True,
    )
    assert missing_cit_verdict.ok is False
    assert missing_cit_verdict.verdict != "SEALED"
    assert "missing_prior_art_citations" in missing_cit_verdict.reasons
    assert "missing_graveyard_citations" in missing_cit_verdict.reasons


def test_render_frozen_plan_md_deterministic_and_complete() -> None:
    prior_art = ["fractalpus/planner_council/contract.py::verify_plan_contract"]
    graveyard = ["PR#2910 reverted unverified glob overlap"]
    contract = _build_sealed_contract(
        prior_art_citations=prior_art,
        graveyard_citations=graveyard,
    )
    proof = prove_disjoint_ownership(
        {
            "lane-contract": ["fractalpus/planner_council/contract.py"],
            "lane-council": ["fractalpus/planner_council/council.py"],
        }
    )
    verdict = arbitrate_dual_check(
        a1_proposal={"status": "PROPOSED"},
        a2_critique={"verdict": "SEALED"},
        lane_globs={
            "lane-contract": ["fractalpus/planner_council/contract.py"],
            "lane-council": ["fractalpus/planner_council/council.py"],
        },
        prior_art_citations=prior_art,
        graveyard_citations=graveyard,
        require_citations=True,
    )

    md_1 = render_frozen_plan_md(contract, ownership_proof=proof, arbitration=verdict)
    md_2 = render_frozen_plan_md(contract, ownership_proof=proof, arbitration=verdict)
    md_alias = compile_frozen_plan_markdown(contract, ownership_proof=proof, arbitration=verdict)

    assert md_1 == md_2
    assert md_1 == md_alias

    expected_fragments = [
        contract.work_id,
        contract.base_sha,
        contract.scope_digest,
        str(contract.approval_receipt["contract_sha256"]),
        contract.intent,
        "## Disjoint File-Ownership Proof",
        "## Prior-Art & Graveyard Recall Citations",
        prior_art[0],
        graveyard[0],
        "## Invariants",
        contract.invariants[0],
        "## Verification Commands",
        contract.verification[0],
        "## Consumer Wiring Proof",
        "pre_wave_planner_council_seal",
        "## Dual-Check Skeptic Arbitration Verdict",
        "SEALED",
    ]
    for fragment in expected_fragments:
        assert fragment in md_1, f"Missing expected fragment in frozen plan.md: {fragment!r}"


# ---------------------------------------------------------------------------
# 5. Real live entrypoint dispatch (run_planner_council)
# ---------------------------------------------------------------------------


def test_run_planner_council_end_to_end_writes_contract_and_frozen_plan_md(
    tmp_path: Path,
) -> None:
    contract_path = tmp_path / "out" / "plan_contract.json"
    plan_md_path = tmp_path / "out" / "plan.md"

    result = run_planner_council(
        repo_root=tmp_path,
        llm_runner=_deterministic_llm_runner(a2_verdict="SEALED", include_citations=True),
        allow_live_clients=False,
        work_id="p52-2-e2e-dispatch",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=[
            "fractalpus/planner_council/contract.py",
            "fractalpus/planner_council/council.py",
        ],
        lane_globs={
            "lane-contract": ["fractalpus/planner_council/contract.py"],
            "lane-council": ["fractalpus/planner_council/council.py"],
        },
        intent="End-to-end Planner Council contract and frozen plan.md dispatch.",
        require_citations=True,
        output_path=contract_path,
        plan_md_output_path=plan_md_path,
        now_utc=_FIXED_NOW,
    )

    assert result.ok is True, f"Expected ok=True, got errors={result.errors}"
    assert result.contract is not None
    assert result.ownership_proof is not None and result.ownership_proof.ok is True
    assert result.arbitration is not None and result.arbitration.ok is True
    assert result.frozen_plan_md is not None

    assert contract_path.is_file()
    assert plan_md_path.is_file()

    saved_json = json.loads(contract_path.read_text(encoding="utf-8"))
    assert saved_json["work_id"] == "p52-2-e2e-dispatch"

    verification = verify_plan_contract(
        contract_path,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=_BASE_SHA,
        target_paths=["fractalpus/planner_council/contract.py"],
        now_utc=_FIXED_NOW,
        expected_work_id="p52-2-e2e-dispatch",
    )
    assert verification.ok is True, f"Saved contract failed verification: {verification}"

    saved_md = plan_md_path.read_text(encoding="utf-8")
    assert saved_md == result.frozen_plan_md
    assert "p52-2-e2e-dispatch" in saved_md
    assert result.contract.scope_digest in saved_md
    assert str(result.contract.approval_receipt["contract_sha256"]) in saved_md
    assert "## Disjoint File-Ownership Proof" in saved_md
    assert "## Prior-Art & Graveyard Recall Citations" in saved_md
    assert "## Dual-Check Skeptic Arbitration Verdict" in saved_md


def test_run_planner_council_fails_closed_on_overlapping_lane_globs(tmp_path: Path) -> None:
    contract_path = tmp_path / "out" / "should_not_exist.json"
    plan_md_path = tmp_path / "out" / "should_not_exist.md"

    result = run_planner_council(
        repo_root=tmp_path,
        llm_runner=_deterministic_llm_runner(a2_verdict="SEALED", include_citations=True),
        allow_live_clients=False,
        work_id="p52-2-overlap-reject",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=["fractalpus/a/*.py", "fractalpus/a/foo.py"],
        lane_globs={
            "lane-1": ["fractalpus/a/*.py"],
            "lane-2": ["fractalpus/a/foo.py"],
        },
        intent="Fail closed on overlapping lane globs.",
        output_path=contract_path,
        plan_md_output_path=plan_md_path,
        now_utc=_FIXED_NOW,
    )

    assert result.ok is False
    assert result.contract is None
    assert result.ownership_proof is not None and result.ownership_proof.ok is False
    assert result.arbitration is not None and result.arbitration.ok is False
    assert any("disjoint_ownership_conflict" in err for err in result.errors)
    assert not contract_path.exists()
    assert not plan_md_path.exists()
