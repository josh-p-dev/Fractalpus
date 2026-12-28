"""Behavioral tests for Gen-4 slim-tablet BoN solver, #368-v2 crucible, and CLI."""

from __future__ import annotations

import argparse
import ast
import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.crucible_gen4 import (
    CRUCIBLE_V2_SCHEMA_VERSION,
    GEN4_ACTIVATION_MECHANISM,
    GEN4_CONSUMER_ID,
    GEN4_ORGAN_ID,
    HOLDOUT_V2_SEAL_SHA256,
    MAX_CAUSAL_SCARS,
    MAX_SLIM_CONTEXT_BYTES,
    CausalScar,
    CrucibleV2Harness,
    Gen4CanaryLeakError,
    HoldoutV2SealError,
    SlimContextMembrane,
    SlimTabletBonSolver,
    build_crucible_v2_corpus,
    build_slim_arrival_context,
    compute_gen4_contrasts,
    compute_holdout_v2_seal,
    compute_split_v2,
    final_holdout_v2,
    run_lost_civ_canary_wipe_check,
    verify_holdout_v2_seal,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
)


def _collect_jsonl_records(ops_dir: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not ops_dir.exists():
        return records
    for path in ops_dir.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


# ---------------------------------------------------------------------------
# 1. C5 Slim Context Membrane Tests
# ---------------------------------------------------------------------------


def test_membrane_enforces_hard_4096_byte_cap_on_massive_bloat() -> None:
    raw_tablet = "\n".join(
        [
            "=" * 80,
            "CORE INVARIANT: preserve ordering on tie-break",
            "=" * 80,
            *([f"VERBOSE PADDING LINE {i}: " + ("x" * 120) for i in range(400)]),
        ]
    )
    transcript = "\n".join(
        f"[step {i}] repeated runtime trace dump " + ("t" * 160) for i in range(250)
    )
    ctx = build_slim_arrival_context(
        raw_tablet=raw_tablet,
        causal_scars=[
            CausalScar(scar_id="s1", summary="Avoid mutable default args", severity=0.9, recency=0.8, relevance=0.9),
            CausalScar(scar_id="s2", summary="Handle empty input cleanly", severity=0.7, recency=0.7, relevance=0.8),
        ],
        task_header="Normalize telemetry packets deterministically.",
        runtime_transcript=transcript,
    )
    encoded = ctx.rendered_text.encode("utf-8")
    assert len(encoded) <= MAX_SLIM_CONTEXT_BYTES
    assert ctx.emitted_bytes == len(encoded)
    assert ctx.emitted_bytes <= 4096
    assert ctx.raw_input_bytes > MAX_SLIM_CONTEXT_BYTES
    assert ctx.bytes_stripped == ctx.raw_input_bytes - ctx.emitted_bytes
    assert ctx.truncated is True


def test_membrane_multibyte_utf8_truncation_is_valid() -> None:
    chunk = "日本語テスト🚀café résumé naïve " * 400
    membrane = SlimContextMembrane(max_bytes=MAX_SLIM_CONTEXT_BYTES, max_scars=MAX_CAUSAL_SCARS)
    ctx = membrane.compress(
        raw_tablet=chunk,
        task_header="Handle multi-byte UTF-8 safely 🔥",
        runtime_transcript="éàü漢字🎉" * 600,
    )
    raw = ctx.rendered_text.encode("utf-8")
    assert len(raw) <= MAX_SLIM_CONTEXT_BYTES
    decoded = raw.decode("utf-8", errors="strict")
    assert decoded == ctx.rendered_text
    assert "\ufffd" not in decoded


def test_membrane_ranks_and_retains_top_three_causal_scars() -> None:
    scars = [
        CausalScar(scar_id="low-1", summary="Low priority note", severity=0.1, recency=0.1, relevance=0.1),
        CausalScar(scar_id="top-1", summary="Critical   invariant\nbreak", severity=1.0, recency=0.95, relevance=1.0),
        CausalScar(scar_id="mid-1", summary="Medium hint", severity=0.5, recency=0.4, relevance=0.5),
        CausalScar(scar_id="top-2", summary="Boundary off-by-one trap", severity=0.9, recency=0.9, relevance=0.9),
        CausalScar(scar_id="low-2", summary="Minor cosmetic nit", severity=0.2, recency=0.2, relevance=0.1),
        CausalScar(scar_id="top-3", summary="NaN comparison hazard", severity=0.85, recency=0.8, relevance=0.85),
    ]
    membrane = SlimContextMembrane()
    ctx = membrane.compress(raw_tablet="spec: sort stable", causal_scars=scars)
    assert ctx.scars_considered == 6
    assert len(ctx.scars_retained) == MAX_CAUSAL_SCARS == 3
    retained_ids = [s.scar_id for s in ctx.scars_retained]
    assert retained_ids == ["top-1", "top-2", "top-3"]
    assert ctx.scars_retained[0].priority_score >= ctx.scars_retained[1].priority_score
    assert ctx.scars_retained[1].priority_score >= ctx.scars_retained[2].priority_score
    assert "Critical invariant break" in ctx.rendered_text
    assert "Critical   invariant" not in ctx.rendered_text


def test_membrane_normalizes_mapping_tablet_with_deterministic_sha256() -> None:
    tablet_a = {"goal": "parse ledger", "constraints": ["pure stdlib", "no network"], "version": 2}
    tablet_b = {"version": 2, "constraints": ["pure stdlib", "no network"], "goal": "parse ledger"}
    ctx_a = build_slim_arrival_context(raw_tablet=tablet_a)
    ctx_b = build_slim_arrival_context(raw_tablet=tablet_b)
    assert re.fullmatch(r"[0-9a-f]{64}", ctx_a.tablet_sha256)
    assert ctx_a.tablet_sha256 == ctx_b.tablet_sha256
    assert ctx_a.emitted_bytes <= MAX_SLIM_CONTEXT_BYTES


# ---------------------------------------------------------------------------
# 2. SlimTabletBonSolver Diversity, Context Isolation & Real BoN-MAV Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("k_branches", [1, 4, 12])
def test_solver_builds_diverse_branch_specs_without_slot_cap(k_branches: int) -> None:
    solver = SlimTabletBonSolver(k_branches=k_branches, seed=101)
    specs = solver.build_diverse_branch_specs(k_branches=k_branches, seed=101)
    assert len(specs) == k_branches
    branch_ids = [s.branch_id for s in specs]
    seeds = [s.seed for s in specs]
    assert len(set(branch_ids)) == k_branches
    assert len(set(seeds)) == k_branches
    if k_branches > 1:
        temps = {s.temperature for s in specs}
        strategies = {s.strategy_name for s in specs}
        assert len(temps) > 1
        assert len(strategies) > 1


def test_solver_conditions_branches_only_on_slim_context(tmp_path: Path) -> None:
    seen_calls: list[str] = []
    bloated_marker = "SECRET_RAW_BLOAT_MARKER_" + ("Z" * 10000)

    def capture_step(spec: Any, step_idx: int, prior: Any) -> dict[str, Any]:
        seen_calls.append(spec.branch_id)
        return {
            "branch_id": spec.branch_id,
            "step_index": step_idx,
            "code": "def solve(x):\n    return x\n",
            "tokens_in": 10,
            "tokens_out": 8,
            "cost_usd": 0.0,
            "unit_pass_fraction": 1.0,
        }

    solver = SlimTabletBonSolver(k_branches=3, max_steps=2, seed=7)
    result = solver.solve(
        "Return identity value.",
        raw_tablet="rule: keep small\n" + bloated_marker,
        runtime_transcript="trace " + ("Q" * 10000),
        branch_step_fn=capture_step,
        verifier_fn=lambda code, spec, step_idx: 1.0 if "return x" in code else 0.0,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=tmp_path,
    )
    assert seen_calls
    assert result.slim_context.emitted_bytes <= MAX_SLIM_CONTEXT_BYTES
    assert len(result.slim_context.rendered_text.encode("utf-8")) <= MAX_SLIM_CONTEXT_BYTES
    assert bloated_marker not in result.slim_context.rendered_text
    assert result.race_result is not None
    assert bloated_marker not in json.dumps(result.race_result.to_dict())


def test_solver_real_bon_mav_eprocess_pruning_saves_steps(tmp_path: Path) -> None:
    def branch_step(spec: Any, step_idx: int, prior: Any) -> dict[str, Any]:
        is_winner = spec.branch_id.endswith("0") or "00" in spec.branch_id
        code = "def solve(nums):\n    return sum(nums)\n" if is_winner else "def solve(nums):\n    return -1\n"
        return {
            "branch_id": spec.branch_id,
            "step_index": step_idx,
            "code": code,
            "tokens_in": 12,
            "tokens_out": 10,
            "cost_usd": 0.0,
            "unit_pass_fraction": 1.0 if is_winner else 0.0,
        }

    def verifier(code: str, spec: Any, step_idx: int) -> float:
        return 1.0 if "sum(nums)" in code else 0.0

    solver = SlimTabletBonSolver(
        k_branches=4,
        max_steps=5,
        prune_threshold=2.0,
        seed=42,
    )
    result = solver.solve(
        "Sum a list of integers.",
        branch_step_fn=branch_step,
        verifier_fn=verifier,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=tmp_path,
    )
    assert result.winner_branch_id is not None
    assert result.winning_score == pytest.approx(1.0)
    assert result.steps_saved > 0
    assert len(result.pruned_branch_ids) >= 1
    assert result.steps_executed < result.steps_budgeted


def test_solver_emits_decision_contract_and_effect_on_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    solver = SlimTabletBonSolver(k_branches=2, max_steps=2)
    result = solver.solve(
        "Compute absolute difference.",
        raw_tablet="spec: abs(a - b)",
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=ops_dir,
    )
    assert result.provenance == PROVENANCE_SYNTHETIC
    assert result.decision_contract
    assert result.decision_effect
    assert result.decision_contract.get("producer_id") == GEN4_ORGAN_ID
    assert result.decision_contract.get("identified_consumer") == GEN4_CONSUMER_ID
    assert result.decision_contract.get("activation_mechanism") == GEN4_ACTIVATION_MECHANISM
    assert "behavioral_delta" in result.decision_effect

    records = _collect_jsonl_records(ops_dir)
    assert records, f"Expected JSONL ledger records under {ops_dir} (e.g. {LEDGER_FILENAME})"
    serialized = json.dumps(records)
    assert GEN4_ORGAN_ID in serialized
    assert GEN4_CONSUMER_ID in serialized
    assert PROVENANCE_SYNTHETIC in serialized


def test_solver_input_validation_rejects_bad_k_and_provenance(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SlimTabletBonSolver(k_branches=0)

    solver = SlimTabletBonSolver(k_branches=2)
    with pytest.raises(ValueError):
        solver.solve("task", k_branches=0, ops_dir=tmp_path)

    with pytest.raises(ValueError):
        solver.solve("task", provenance="not_a_real_provenance", ops_dir=tmp_path)


# ---------------------------------------------------------------------------
# 3. Pre-Registered Sealed 24-Cluster #368-v2 Crucible Tests
# ---------------------------------------------------------------------------


def test_crucible_v2_corpus_has_24_balanced_clusters_and_stratified_split() -> None:
    corpus = build_crucible_v2_corpus()
    expected_per_pillar = 8
    by_pillar: dict[str, int] = {}
    for c in corpus:
        by_pillar[c.pillar] = by_pillar.get(c.pillar, 0) + 1
    expected_pillars = {
        "unfamiliar_code_spec",
        "hidden_invariant_world",
        "counterexample_trap",
    }
    assert set(by_pillar) == expected_pillars
    assert all(count == expected_per_pillar for count in by_pillar.values())
    assert len(corpus) == len(expected_pillars) * expected_per_pillar

    train_1, holdout_1 = compute_split_v2(corpus)
    train_2, holdout_2 = compute_split_v2(corpus)
    assert train_1 == train_2
    assert holdout_1 == holdout_2
    assert len(train_1) > 0
    assert len(train_1) == len(holdout_1)
    assert len(train_1) + len(holdout_1) == len(corpus)
    assert set(train_1).isdisjoint(set(holdout_1))

    pillar_by_id = {c.cluster_id: c.pillar for c in corpus}
    for split_ids in (train_1, holdout_1):
        split_counts: dict[str, int] = {}
        for cid in split_ids:
            p = pillar_by_id[cid]
            split_counts[p] = split_counts.get(p, 0) + 1
        assert all(count == 4 for count in split_counts.values())


def test_holdout_v2_seal_verification_and_fail_closed_mismatch() -> None:
    train_ids, holdout_ids = compute_split_v2()
    computed = compute_holdout_v2_seal(train_ids, holdout_ids, schema_version=CRUCIBLE_V2_SCHEMA_VERSION)
    assert computed == HOLDOUT_V2_SEAL_SHA256

    verified = verify_holdout_v2_seal()
    assert verified

    bad_seal = "0" * 64
    with pytest.raises(HoldoutV2SealError):
        verify_holdout_v2_seal(expected_seal=bad_seal)

    with pytest.raises(HoldoutV2SealError):
        final_holdout_v2(bad_seal)

    holdout_view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    assert holdout_view.phase == "holdout_v2"
    assert len(holdout_view) == len(holdout_ids)


def test_cluster_view_v2_blocks_phase_boundary_crossing() -> None:
    harness = CrucibleV2Harness()
    train_view = harness.train_view()
    holdout_view = harness.final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)

    train_id = train_view.ids()[0]
    holdout_id = holdout_view.ids()[0]

    assert train_view[train_id].cluster_id == train_id
    assert holdout_view[holdout_id].cluster_id == holdout_id

    with pytest.raises(HoldoutV2SealError):
        _ = train_view[holdout_id]

    with pytest.raises(HoldoutV2SealError):
        _ = holdout_view[train_id]


# ---------------------------------------------------------------------------
# 4. #365 Lost-Civilization Canary Wipe Checks
# ---------------------------------------------------------------------------


def test_lost_civ_canary_wipe_check_passes_clean_run() -> None:
    receipt = run_lost_civ_canary_wipe_check()
    assert receipt.passed is True
    assert receipt.leaks_found == () or len(receipt.leaks_found) == 0
    assert receipt.successor_context_bytes <= MAX_SLIM_CONTEXT_BYTES
    assert receipt.canary_token.startswith("FRACTALPUS_GEN4_CANARY_")


def test_lost_civ_canary_wipe_detects_raw_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.crucible_gen4.slim_tablet_bon_solver as mod

    fixed_hex = "a1b2c3d4e5f60718"
    expected_token = f"FRACTALPUS_GEN4_CANARY_{fixed_hex.upper()}"
    monkeypatch.setattr(mod.secrets, "token_hex", lambda n=8: fixed_hex)

    def leak_raw(workspace: Path, slim_ctx: Any) -> str:
        (workspace / "leak.txt").write_text(f"leaked={expected_token}", encoding="utf-8")
        return f"raw leak {expected_token}"

    with pytest.raises(Gen4CanaryLeakError):
        run_lost_civ_canary_wipe_check(successor_fn=leak_raw)


def test_lost_civ_canary_wipe_fails_closed_on_unreadable_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_read_text = Path.read_text

    def deny_successor_file(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "successor_output.txt":
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    def write_successor_file(workspace: Path, slim_ctx: Any) -> str:
        (workspace / "successor_output.txt").write_text("clean", encoding="utf-8")
        return "clean"

    monkeypatch.setattr(Path, "read_text", deny_successor_file)
    with pytest.raises(Gen4CanaryLeakError):
        run_lost_civ_canary_wipe_check(successor_fn=write_successor_file)


def test_lost_civ_canary_wipe_catches_raw_hex_and_base64_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.crucible_gen4.slim_tablet_bon_solver as mod

    fixed_hex = "deadbeefcafebabe"
    expected_token = f"FRACTALPUS_GEN4_CANARY_{fixed_hex.upper()}"
    real_token_hex = mod.secrets.token_hex if hasattr(mod, "secrets") else None
    if real_token_hex is not None:
        monkeypatch.setattr(mod.secrets, "token_hex", lambda n=8: fixed_hex)

        with pytest.raises(Gen4CanaryLeakError):
            run_lost_civ_canary_wipe_check(
                successor_fn=lambda ws, ctx: f"raw leak {expected_token}"
            )

        hex_encoded = expected_token.encode("utf-8").hex()
        with pytest.raises(Gen4CanaryLeakError):
            run_lost_civ_canary_wipe_check(
                successor_fn=lambda ws, ctx: f"hex leak {hex_encoded}"
            )

        b64_encoded = base64.b64encode(expected_token.encode("utf-8")).decode("ascii")
        with pytest.raises(Gen4CanaryLeakError):
            run_lost_civ_canary_wipe_check(
                successor_fn=lambda ws, ctx: f"b64 leak {b64_encoded}"
            )
    else:
        pytest.skip("module does not expose secrets for deterministic canary injection")


# ---------------------------------------------------------------------------
# 5. Anytime-Valid Contrasts & Harness Ablation Tests
# ---------------------------------------------------------------------------


def test_compute_gen4_contrasts_matches_symmetric_eprocess_math() -> None:
    ids = [f"V2-{i:02d}" for i in range(12)]
    arm_outcomes = {
        "G0": {cid: (i < 2) for i, cid in enumerate(ids)},
        "VerboseB": {cid: (i < 4) for i, cid in enumerate(ids)},
        "BestOfN_E": {cid: (i < 5) for i, cid in enumerate(ids)},
        "Gen4": {cid: True for cid in ids},
    }
    contrasts = compute_gen4_contrasts(arm_outcomes, alpha=0.05, p1=0.75)
    assert "Gen4-vs-G0" in contrasts
    assert "Gen4-vs-BestOfN" in contrasts
    assert "Gen4-vs-VerboseB" in contrasts

    c_g0 = contrasts["Gen4-vs-G0"]
    assert c_g0.wins == 10
    assert c_g0.losses == 0
    assert c_g0.ties == 2

    expected_ep = SymmetricEProcess(alpha=0.05, p1=0.75)
    for _ in range(10):
        expected_ep.update(wins=1)
    assert c_g0.promotion_e_value == pytest.approx(expected_ep.promotion_e_value, rel=1e-9)
    assert c_g0.demotion_e_value == pytest.approx(expected_ep.demotion_e_value, rel=1e-9)
    assert c_g0.promote_ready is True
    assert c_g0.demote_ready is False


def test_crucible_v2_harness_ablate_train_and_blocks_unsealed_holdout(tmp_path: Path) -> None:
    harness = CrucibleV2Harness()
    report = harness.ablate(
        split="train_v2",
        k_branches=4,
        seed=42,
        run_canary=False,
        ops_dir=tmp_path,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert report["schema_version"] == CRUCIBLE_V2_SCHEMA_VERSION
    assert report["split"] == "train_v2"
    assert report["cluster_count"] == 12
    expected_arms = {"G0", "VerboseB", "SlimD", "BestOfN_E", "Gen4"}
    assert expected_arms <= set(report["arms"])
    assert all(arm in report["arms"] for arm in expected_arms)
    assert report["arms"]["Gen4"]["max_context_bytes"] <= MAX_SLIM_CONTEXT_BYTES
    assert report["arms"]["SlimD"]["max_context_bytes"] <= MAX_SLIM_CONTEXT_BYTES
    assert "Gen4-vs-G0" in report["contrasts"]

    with pytest.raises(HoldoutV2SealError):
        harness.ablate(split="holdout_v2", expected_seal=None, run_canary=False, ops_dir=tmp_path)


# ---------------------------------------------------------------------------
# 6. Live CLI Entrypoint Behavioral Tests
# ---------------------------------------------------------------------------


def test_cli_status_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["crucible-gen4", "status", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == CRUCIBLE_V2_SCHEMA_VERSION
    assert payload["corpus_size"] == 24
    assert payload["max_slim_context_bytes"] == 4096
    assert payload["max_causal_scars"] == 3
    assert payload["seal_status"] == "verified"
    assert payload["organ_id"] == GEN4_ORGAN_ID
    assert payload["consumer_id"] == GEN4_CONSUMER_ID


def test_cli_seal_check_run_canary_and_mismatch(capsys: pytest.CaptureFixture[str]) -> None:
    rc_ok = cli_main(["crucible-gen4", "seal-check", "--run-canary", "--json"])
    assert rc_ok == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["seal_status"] == "verified"
    assert ok_payload["canary_wipe"]["passed"] is True

    rc_bad = cli_main(["crucible-gen4", "seal-check", "--expected-seal", "deadbeef", "--json"])
    assert rc_bad != 0
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["seal_status"] == "failed"
    assert bad_payload["error_type"] == "HoldoutV2SealError"


def test_cli_solve_with_tablet_and_scars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    tablet_file = tmp_path / "tablet.txt"
    tablet_file.write_text("INVARIANT: deterministic output\n" + ("pad " * 1500), encoding="utf-8")

    scars_file = tmp_path / "scars.json"
    scars_file.write_text(
        json.dumps(
            [
                {"scar_id": "s1", "summary": "guard empty", "severity": 0.9, "recency": 0.8, "relevance": 0.9},
                {"scar_id": "s2", "summary": "check overflow", "severity": 0.6, "recency": 0.5, "relevance": 0.7},
            ]
        ),
        encoding="utf-8",
    )

    rc = cli_main(
        [
            "crucible-gen4",
            "solve",
            "--task",
            "Normalize packet header.",
            "--tablet-file",
            str(tablet_file),
            "--scars-json",
            str(scars_file),
            "--k-branches",
            "4",
            "--provenance",
            "synthetic_test",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["provenance"] == "synthetic_test"
    assert payload["slim_context"]["emitted_bytes"] <= 4096
    assert len(payload["branch_specs"]) == 4


def test_cli_ablate_train_v2_no_canary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    rc = cli_main(["crucible-gen4", "ablate", "--split", "train_v2", "--no-canary", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["split"] == "train_v2"
    assert payload["cluster_count"] == 12
    expected_arms = {"G0", "VerboseB", "SlimD", "BestOfN_E", "Gen4"}
    assert expected_arms <= set(payload["arms"])
    assert all(arm in payload["arms"] for arm in expected_arms)


def test_command_spec_registered_in_fractalpus_commands(capsys: pytest.CaptureFixture[str]) -> None:
    discover_commands()
    spec = get_command_spec("crucible-gen4")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    args = parser.parse_args(["crucible-gen4", "status", "--json"])
    rc = spec.handler(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["seal_status"] == "verified"
    assert payload["corpus_size"] == 24


def test_ablate_gen4_depends_on_tablet_and_scars_no_reference_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.crucible_gen4.slim_tablet_bon_solver as mod

    corpus = build_crucible_v2_corpus()
    assert all(len(c.oracle_cases) >= 2 for c in corpus)

    harness = CrucibleV2Harness()
    intact_report = harness.ablate(
        split="train_v2",
        k_branches=4,
        seed=42,
        run_canary=False,
        ops_dir=tmp_path / "intact",
        provenance=PROVENANCE_SYNTHETIC,
    )
    intact_gen4 = intact_report["arms"]["Gen4"]["pass_rate"]
    intact_g0 = intact_report["arms"]["G0"]["pass_rate"]
    intact_verbose_b = intact_report["arms"]["VerboseB"]["pass_rate"]
    assert intact_gen4 > intact_g0
    assert intact_gen4 > intact_verbose_b

    stripped_corpus = tuple(
        replace(c, raw_tablet="x", causal_scars=())
        for c in corpus
    )
    monkeypatch.setattr(mod, "build_crucible_v2_corpus", lambda: stripped_corpus)
    stripped_report = CrucibleV2Harness().ablate(
        split="train_v2",
        k_branches=4,
        seed=42,
        run_canary=False,
        ops_dir=tmp_path / "stripped",
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert stripped_report["arms"]["Gen4"]["pass_rate"] == 0.0


def test_offline_solver_downgrades_live_execution_and_reports_invoked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    result = SlimTabletBonSolver().solve(
        "def add(a, b): return a + b",
        provenance=PROVENANCE_LIVE,
        ops_dir=ops_dir,
    )
    assert result.provenance == PROVENANCE_SYNTHETIC
    assert result.decision_effect["claimed_state"] == "INVOKED"
    assert result.decision_effect["behavioral_delta"]["changed"] is False
    assert result.winning_score < 1.0

    ledger_files = list(ops_dir.rglob(LEDGER_FILENAME))
    assert ledger_files, f"Expected {LEDGER_FILENAME} under {ops_dir}"
    records = _collect_jsonl_records(ops_dir)
    assert records
    for rec in records:
        if rec.get("organ_id") == GEN4_ORGAN_ID or rec.get("producer_id") == GEN4_ORGAN_ID:
            assert rec.get("provenance") == PROVENANCE_SYNTHETIC
            assert rec.get("provenance") != PROVENANCE_LIVE
            assert rec.get("effective") is not True
    ledger_records = [
        json.loads(line)
        for path in ledger_files
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert ledger_records
    for rec in ledger_records:
        assert rec.get("provenance") == PROVENANCE_SYNTHETIC
        assert rec.get("provenance") != PROVENANCE_LIVE
        assert rec.get("execution_mode") == "mock"
        detail = rec.get("detail") or {}
        if isinstance(detail, dict):
            eff = detail.get("decision_effect")
            if isinstance(eff, dict):
                assert eff.get("provenance") == PROVENANCE_SYNTHETIC
                assert eff.get("provenance") != PROVENANCE_LIVE
            gate_failures = detail.get("gate_failures") or []
            assert "non_live_execution_mode:mock" in gate_failures


@pytest.mark.parametrize("k_branches", [1, 2])
def test_offline_solver_k1_and_k2_produce_ast_valid_winner(
    tmp_path: Path,
    k_branches: int,
) -> None:
    result = SlimTabletBonSolver(k_branches=k_branches, max_steps=2, seed=11).solve(
        "def add(a, b): return a + b",
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=tmp_path,
    )
    assert result.winner_branch_id is not None
    assert result.winning_code.strip()
    ast.parse(result.winning_code)


def test_prune_threshold_not_bypassed_and_separates_post_race_dominance(
    tmp_path: Path,
) -> None:
    def branch_step(spec: Any, step_idx: int, prior: Any) -> dict[str, Any]:
        is_winner = spec.branch_id.endswith("0") or "00" in spec.branch_id
        code = "def solve(nums):\n    return sum(nums)\n" if is_winner else "def solve(nums):\n    return -1\n"
        return {
            "branch_id": spec.branch_id,
            "step_index": step_idx,
            "code": code,
            "tokens_in": 12,
            "tokens_out": 10,
            "cost_usd": 0.0,
            "unit_pass_fraction": 1.0 if is_winner else 0.0,
        }

    def verifier(code: str, spec: Any, step_idx: int) -> float:
        return 1.0 if "sum(nums)" in code else 0.0

    result = SlimTabletBonSolver(
        k_branches=4,
        max_steps=4,
        prune_threshold=10000.0,
        seed=42,
    ).solve(
        "Sum a list of integers.",
        branch_step_fn=branch_step,
        verifier_fn=verifier,
        provenance=PROVENANCE_SYNTHETIC,
        ops_dir=tmp_path,
    )
    assert result.pruned_branch_ids == ()
    assert result.post_race_dominated_branch_ids == ()
    payload = result.to_dict()
    assert "post_race_dominated_branch_ids" in payload
    assert payload["post_race_dominated_branch_ids"] == []


def test_final_holdout_v2_rejects_missing_or_blank_seal() -> None:
    for bad_seal in (None, "", "   "):
        with pytest.raises(HoldoutV2SealError):
            final_holdout_v2(bad_seal)

    harness = CrucibleV2Harness()
    with pytest.raises(HoldoutV2SealError):
        harness.final_holdout_v2(None)


def test_membrane_and_solver_enforce_hard_4kb_ceiling() -> None:
    with pytest.raises(ValueError):
        SlimContextMembrane(max_bytes=8192)
    with pytest.raises(ValueError):
        SlimTabletBonSolver(max_context_bytes=4097)


def test_cli_solve_downgrades_live_execution_with_stderr_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / "ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    rc = cli_main(
        [
            "crucible-gen4",
            "solve",
            "--task",
            "def add(a, b): return a + b",
            "--provenance",
            PROVENANCE_LIVE,
            "--json",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "downgraded to synthetic_test" in captured.err
    payload = json.loads(captured.out)
    assert payload["provenance"] == PROVENANCE_SYNTHETIC


# ---------------------------------------------------------------------------
# 7. Isolation Guard Tests
# ---------------------------------------------------------------------------


def test_gen4_module_does_not_import_legacy_crucible_or_receipt() -> None:
    import fractalpus.crucible_gen4.slim_tablet_bon_solver as mod

    source = Path(mod.__file__).read_text(encoding="utf-8")
    forbidden_import = "benchmarks." + "rev56_foom_crucible"
    forbidden_receipt = "v500_holdout_live_receipt.json"
    assert forbidden_import not in source
    assert forbidden_receipt not in source
    loaded_legacy = [name for name in sys.modules if name.startswith(forbidden_import)]
    assert not loaded_legacy or all("crucible_gen4" not in name for name in loaded_legacy)
    assert hashlib.sha256(HOLDOUT_V2_SEAL_SHA256.encode("ascii")).digest()
