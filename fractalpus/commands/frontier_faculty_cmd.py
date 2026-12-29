"""Cellular CLI command: ``fractalpus frontier-faculty``.

Provides lazy-loaded CLI access to the Wave-4A autonomous faculty formation
pipeline:
- ``fractalpus.eval.episode_clusterer``
- ``fractalpus.eval.faculty_evidence_dag``
- ``fractalpus.eval.formation_meta_upgrader``
- ``fractalpus.eval.legible_faculty_contract``
- ``fractalpus.eval.faculty_swap_survival_harness``
"""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_faculty_cmd"


def _load_input_json(raw: str | None, *, default: Any = None) -> Any:
    """Parse inline JSON or read a JSON file path with Cross-OS ENAMETOOLONG safety."""
    if raw is None:
        return default
    text = str(raw)
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(text)
    try:
        path = Path(text)
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    return json.loads(text)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _default_episodes_payload() -> list[dict[str, Any]]:
    return [
        {
            "episode_id": "ep-01",
            "description": "Worker lock acquisition timed out during merge synchronization phase",
            "error_class": "LockTimeoutError",
            "phase": "merge_sync",
            "symptom_tags": ["lock_contention", "timeout"],
            "invariant_category": "concurrency_safety",
            "family_label": "alpha_surface_tag",
        },
        {
            "episode_id": "ep-02",
            "description": "Synchronization merge stalled because acquiring worker lock exceeded timeout",
            "error_class": "LockTimeoutError",
            "phase": "merge_sync",
            "symptom_tags": ["timeout", "lock_contention"],
            "invariant_category": "concurrency_safety",
            "family_label": "omega_unrelated_name",
        },
        {
            "episode_id": "ep-03",
            "description": "Schema parser rejected malformed UTF-8 byte sequence in artifact payload",
            "error_class": "UnicodeDecodeError",
            "phase": "artifact_ingest",
            "symptom_tags": ["encoding_corrupt"],
            "invariant_category": "serialization_integrity",
            "family_label": "gamma_parser_tag",
        },
    ]


def _default_benchmark_episodes() -> list[dict[str, Any]]:
    return [
        {
            "episode_id": "bench-fail-1",
            "description": "Worker lock acquisition timed out during merge sync",
            "error_class": "LockTimeoutError",
            "phase": "merge_sync",
            "symptom_tags": ["lock_contention", "timeout"],
            "is_failure": True,
        },
        {
            "episode_id": "bench-fail-2",
            "description": "Merge synchronization stalled waiting for worker lock timeout",
            "error_class": "LockTimeoutError",
            "phase": "merge_sync",
            "symptom_tags": ["timeout"],
            "is_failure": True,
        },
        {
            "episode_id": "bench-clean-1",
            "description": "All unit tests completed cleanly with zero regressions",
            "error_class": "",
            "phase": "verify",
            "symptom_tags": [],
            "is_failure": False,
        },
        {
            "episode_id": "bench-clean-2",
            "description": "Artifact bundle serialized and verified with matching SHA-256 digest",
            "error_class": "",
            "phase": "release",
            "symptom_tags": [],
            "is_failure": False,
        },
    ]


def _build_default_formed_pipeline() -> dict[str, Any]:
    """Run the full end-to-end formation pipeline using lazy imports."""
    clusterer = importlib.import_module("fractalpus.eval.episode_clusterer")
    dag_mod = importlib.import_module("fractalpus.eval.faculty_evidence_dag")
    upgrader_mod = importlib.import_module("fractalpus.eval.formation_meta_upgrader")
    contract_mod = importlib.import_module("fractalpus.eval.legible_faculty_contract")

    raw_episodes = _default_episodes_payload()
    episodes = [clusterer.FailureEpisode.from_dict(item) for item in raw_episodes]
    clustering = clusterer.cluster_episodes(episodes, similarity_threshold=0.22)

    dag = dag_mod.FacultyEvidenceDAG()
    for ep in episodes:
        dag.add_node(f"ev:{ep.episode_id}", "evidence", ep.to_dict())

    for cl in clustering.clusters:
        dag.add_node(f"cl:{cl.cluster_id}", "cluster", cl.to_dict())
        for ep_id in cl.episode_ids:
            dag.add_edge(f"ev:{ep_id}", f"cl:{cl.cluster_id}", relation="clustered_into")

    held_out = [upgrader_mod.EvaluationEpisode.from_dict(item) for item in _default_benchmark_episodes()]
    incumbent = upgrader_mod.FacultyCandidate(
        candidate_id="cand-baseline-v1",
        strategy_name="narrow_exact_only",
        version=1,
        trigger_terms=("nonexistent_exact_token",),
        min_match_score=1.0,
        depth=0,
    )
    upgrader = upgrader_mod.FormationMetaUpgrader(incumbent=incumbent, depth_limit=3, min_uplift=0.02)

    def _gen(curr: Any, depth: int) -> list[Any]:
        if depth == 1:
            return [
                upgrader_mod.FacultyCandidate(
                    candidate_id="cand-zero-uplift",
                    strategy_name="zero_uplift_noop",
                    version=curr.version + 1,
                    trigger_terms=("nonexistent_exact_token",),
                    min_match_score=1.0,
                    depth=depth,
                ),
                upgrader_mod.FacultyCandidate(
                    candidate_id="cand-semantic-lock-v2",
                    strategy_name="semantic_lock_guard",
                    version=curr.version + 1,
                    trigger_terms=("lock", "timeout"),
                    error_classes=("LockTimeoutError",),
                    symptom_tags=("lock_contention", "timeout"),
                    min_match_score=1.5,
                    depth=depth,
                ),
            ]
        return []

    receipts = upgrader.run_recursive_upgrade(_gen, held_out)
    promoted_receipt = next((r for r in receipts if r.promoted), receipts[-1])

    primary_cluster = clustering.clusters[0]
    dag.add_node("fac:lock-guard-org", "faculty", {"candidate_id": upgrader.incumbent.candidate_id})
    dag.add_edge(f"cl:{primary_cluster.cluster_id}", "fac:lock-guard-org", relation="synthesizes")
    dag.add_node("upg:lock-guard-v2", "upgrade_receipt", promoted_receipt.to_dict())
    dag.add_edge("fac:lock-guard-org", "upg:lock-guard-v2", relation="verified_by")
    provenance = dag.export_provenance()
    dag_root = provenance["dag_root_digest"]

    mind_contract = contract_mod.LegibleFacultyContract(
        contract_id="faculty-lock-mind-v1",
        name="Lock Contention Mind Detector",
        scale="mind",
        version=1,
        description="Detects lock timeout failure signatures at the mind scale.",
        decision_predicates=(
            contract_mod.DecisionPredicate(
                predicate_id="pred-lock-err",
                match_field="error_class",
                operator="equals",
                value="LockTimeoutError",
                action="flag",
            ),
        ),
        evidence_dag_root=dag_root,
        evidence_node_ids=("ev:ep-01", "ev:ep-02"),
        uplift_receipt_digest=promoted_receipt.receipt_digest,
    )
    smartscript_contract = contract_mod.LegibleFacultyContract(
        contract_id="faculty-lock-smartscript-v1",
        name="Lock Contention SmartScript Guard",
        scale="smartscript",
        version=1,
        description="Flags lock contention symptoms in deterministic SmartScript execution.",
        decision_predicates=(
            contract_mod.DecisionPredicate(
                predicate_id="pred-lock-tags",
                match_field="symptom_tags",
                operator="contains_any",
                value=("lock_contention", "timeout"),
                action="flag",
            ),
        ),
        evidence_dag_root=dag_root,
        evidence_node_ids=("ev:ep-01", "ev:ep-02", f"cl:{primary_cluster.cluster_id}"),
        uplift_receipt_digest=promoted_receipt.receipt_digest,
        child_contracts=(mind_contract,),
    )
    org_contract = contract_mod.LegibleFacultyContract(
        contract_id="faculty-lock-org-v1",
        name="Lock Contention Org Policy",
        scale="org",
        version=1,
        description="Org-scale policy composing SmartScript and Mind lock contention guards.",
        decision_predicates=(
            contract_mod.DecisionPredicate(
                predicate_id="pred-lock-desc",
                match_field="description",
                operator="contains_any",
                value=("lock", "timeout"),
                action="flag",
            ),
        ),
        evidence_dag_root=dag_root,
        evidence_node_ids=("ev:ep-01", "ev:ep-02", "fac:lock-guard-org"),
        uplift_receipt_digest=promoted_receipt.receipt_digest,
        child_contracts=(smartscript_contract,),
    )
    bundle = contract_mod.FacultyBundle(
        bundle_id="frontier-w4-faculty-bundle-v1",
        contracts=(org_contract,),
        evidence_dag_root=dag_root,
    ).with_computed_digest()

    return {
        "clustering": clustering,
        "dag": dag,
        "provenance": provenance,
        "upgrader": upgrader,
        "receipts": receipts,
        "bundle": bundle,
    }


def _handle_cluster(args: argparse.Namespace, *, as_json: bool) -> int:
    clusterer = importlib.import_module("fractalpus.eval.episode_clusterer")
    raw = _load_input_json(getattr(args, "input_json", None), default=_default_episodes_payload())
    items = raw.get("episodes", []) if isinstance(raw, dict) else raw
    episodes = [clusterer.FailureEpisode.from_dict(item) for item in items]
    threshold = float(getattr(args, "threshold", 0.22))
    result = clusterer.cluster_episodes(episodes, similarity_threshold=threshold)
    _emit({"ok": True, "command": "cluster", **result.to_dict()}, as_json=as_json)
    return 0


def _handle_form(args: argparse.Namespace, *, as_json: bool) -> int:
    contract_mod = importlib.import_module("fractalpus.eval.legible_faculty_contract")
    state = _build_default_formed_pipeline()
    validation = contract_mod.validate_bundle(state["bundle"])
    payload = {
        "ok": validation.valid,
        "command": "form",
        "clustering": state["clustering"].to_dict(),
        "dag_root_digest": state["provenance"]["dag_root_digest"],
        "incumbent": state["upgrader"].incumbent.to_dict(),
        "upgrade_receipts": [r.to_dict() for r in state["receipts"]],
        "bundle": state["bundle"].to_dict(),
        "validation": validation.to_dict(),
    }
    _emit(payload, as_json=as_json)
    return 0 if validation.valid else 1


def _handle_bundle(args: argparse.Namespace, *, as_json: bool) -> int:
    contract_mod = importlib.import_module("fractalpus.eval.legible_faculty_contract")
    raw = _load_input_json(getattr(args, "input_json", None), default=None)
    if raw is None:
        bundle = _build_default_formed_pipeline()["bundle"]
    else:
        bundle = contract_mod.FacultyBundle.deserialize(json.dumps(raw), verify_digest=bool(raw.get("integrity_digest")))
        bundle = bundle.with_computed_digest()
    validation = contract_mod.validate_bundle(bundle)
    payload = {
        "ok": validation.valid,
        "command": "bundle",
        "bundle": bundle.to_dict(),
        "validation": validation.to_dict(),
    }
    _emit(payload, as_json=as_json)
    return 0 if validation.valid else 1


def _handle_verify_swap(args: argparse.Namespace, *, as_json: bool) -> int:
    contract_mod = importlib.import_module("fractalpus.eval.legible_faculty_contract")
    swap_mod = importlib.import_module("fractalpus.eval.faculty_swap_survival_harness")

    raw = _load_input_json(getattr(args, "input_json", None), default=None)
    if isinstance(raw, dict) and "bundle" in raw:
        bundle = contract_mod.FacultyBundle.deserialize(json.dumps(raw["bundle"]), verify_digest=False).with_computed_digest()
        episodes = raw.get("benchmark_episodes", _default_benchmark_episodes())
    else:
        bundle = _build_default_formed_pipeline()["bundle"]
        episodes = _default_benchmark_episodes()

    report = swap_mod.run_swap_survival_harness(bundle, episodes)
    payload = {
        "ok": report.all_passed,
        "command": "verify-swap",
        "report": report.to_dict(),
    }
    _emit(payload, as_json=as_json)
    return 0 if report.all_passed else 1


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    dag_mod = importlib.import_module("fractalpus.eval.faculty_evidence_dag")
    contract_mod = importlib.import_module("fractalpus.eval.legible_faculty_contract")
    swap_mod = importlib.import_module("fractalpus.eval.faculty_swap_survival_harness")

    state = _build_default_formed_pipeline()
    clustering = state["clustering"]
    dag = state["dag"]
    upgrader = state["upgrader"]
    bundle = state["bundle"]

    checks: dict[str, bool] = {}

    # 1. Semantic clustering merges paraphrased ep-01 + ep-02 and separates ep-03
    cluster_sets = [set(c.episode_ids) for c in clustering.clusters]
    checks["semantic_clustering"] = ({"ep-01", "ep-02"} in cluster_sets) and ({"ep-03"} in cluster_sets)

    # 2. DAG cycle rejection
    cycle_rejected = False
    try:
        dag.add_edge("fac:lock-guard-org", "ev:ep-01")
    except dag_mod.CycleError:
        cycle_rejected = True
    checks["dag_cycle_rejection"] = cycle_rejected

    # 3. DAG transitive stale-evidence invalidation
    invalidated = dag.retract_evidence("ev:ep-01", reason="self_verify_retraction")
    checks["dag_transitive_invalidation"] = "fac:lock-guard-org" in invalidated and "upg:lock-guard-v2" in invalidated

    # 4. Meta-upgrader positive-uplift promotion, zero-uplift pruning, and N-1 rollback
    promoted_count = sum(1 for r in state["receipts"] if r.promoted)
    pruned_count = sum(1 for r in state["receipts"] if not r.promoted)
    incumbent_before_rb = upgrader.incumbent.candidate_id
    rb = upgrader.rollback_n_minus_1(reason="self_verify_rollback")
    checks["meta_upgrade_and_rollback"] = (
        promoted_count >= 1
        and pruned_count >= 1
        and rb.rolled_back_from_id == incumbent_before_rb
        and upgrader.incumbent.candidate_id == "cand-baseline-v1"
    )

    # 5. Portable bundle validation & round-trip SHA-256 integrity
    wire = bundle.serialize()
    reloaded = contract_mod.FacultyBundle.deserialize(wire, verify_digest=True)
    validation = contract_mod.validate_bundle(reloaded)
    checks["contract_bundle_portability"] = validation.valid and validation.zero_harness_leakage

    # 6. #365 Swap-out survival verification
    swap_report = swap_mod.run_swap_survival_harness(reloaded, _default_benchmark_episodes())
    checks["swap_out_survival"] = (
        swap_report.all_passed
        and swap_report.survival_retention_rate == 1.0
        and swap_report.zero_harness_leakage
    )

    all_ok = all(checks.values())
    payload = {
        "ok": all_ok,
        "command": "verify",
        "checks": checks,
        "swap_report": swap_report.to_dict(),
    }
    _emit(payload, as_json=as_json)
    if getattr(args, "fail_on_violation", False) and not all_ok:
        return 1
    return 0


def cmd_frontier_faculty(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = getattr(args, "ff_cmd", None)
    if subcmd == "cluster":
        return _handle_cluster(args, as_json=as_json)
    if subcmd == "form":
        return _handle_form(args, as_json=as_json)
    if subcmd == "bundle":
        return _handle_bundle(args, as_json=as_json)
    if subcmd == "verify-swap":
        return _handle_verify_swap(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    _emit({"ok": False, "error": f"Unknown frontier-faculty subcommand: {subcmd!r}"}, as_json=as_json)
    return 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-faculty",
        help="Wave-4A Autonomous Faculty Formation, Meta-Upgrader, Legible Contracts & #365 Swap Survival",
    )
    p_root.set_defaults(func=cmd_frontier_faculty, ff_cmd="verify")
    sub = p_root.add_subparsers(dest="ff_cmd")

    p_cluster = sub.add_parser("cluster", help="Run semantic failure-episode clustering.")
    p_cluster.add_argument("--input-json", default=None, help="Inline JSON or path to JSON episodes file.")
    p_cluster.add_argument("--threshold", type=float, default=0.22, help="Cosine similarity merge threshold.")
    p_cluster.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_cluster.set_defaults(func=cmd_frontier_faculty, ff_cmd="cluster")

    p_form = sub.add_parser("form", help="Run clustering, evidence DAG, meta-upgrade, and contract formation.")
    p_form.add_argument("--input-json", default=None, help="Optional inline JSON or path to JSON input.")
    p_form.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_form.set_defaults(func=cmd_frontier_faculty, ff_cmd="form")

    p_bundle = sub.add_parser("bundle", help="Serialize and validate a portable FacultyBundle.")
    p_bundle.add_argument("--input-json", default=None, help="Optional inline JSON or path to bundle JSON.")
    p_bundle.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_bundle.set_defaults(func=cmd_frontier_faculty, ff_cmd="bundle")

    p_swap = sub.add_parser("verify-swap", help="Run #365 swap-out survival verification harness.")
    p_swap.add_argument("--input-json", default=None, help="Optional inline JSON or path to bundle/episodes JSON.")
    p_swap.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_swap.set_defaults(func=cmd_frontier_faculty, ff_cmd="verify-swap")

    p_verify = sub.add_parser("verify", help="Run end-to-end self-verification of all Wave-4A faculty invariants.")
    p_verify.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit non-zero if any invariant fails.",
    )
    p_verify.set_defaults(func=cmd_frontier_faculty, ff_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-faculty",
    help="Wave-4A Autonomous Faculty Formation, Meta-Upgrader, Legible Contracts & #365 Swap Survival",
    register_parser=register_parser,
    handler=cmd_frontier_faculty,
    group="frontier",
)


def get_commands() -> list[CommandSpec]:
    return [COMMAND_SPEC]
