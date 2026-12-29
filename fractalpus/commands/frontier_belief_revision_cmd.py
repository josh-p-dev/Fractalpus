"""Cellular CLI command: ``fractalpus frontier-belief-revision`` (#4068).

Provides lazy-loaded CLI access to the Wave-4B semantic belief revision organs:
- ``fractalpus.consolidation.invariant_extractor``
- ``fractalpus.consolidation.semantic_fanout``
- ``fractalpus.consolidation.belief_transaction``
- ``fractalpus.consolidation.belief_retraction``
- ``fractalpus.consolidation.belief_pr_gate``
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _load_json_input(raw: str | None) -> Any:
    """Load JSON from an inline string or file path (Cross-OS ENAMETOOLONG safe)."""
    if raw is None or not str(raw).strip():
        raise ValueError("--input-json is required")
    text = str(raw).strip()
    if text.lstrip().startswith(("{", "[")):
        return json.loads(text)
    is_existing_file = False
    try:
        is_existing_file = Path(text).is_file()
    except OSError:
        is_existing_file = False
    if is_existing_file:
        return json.loads(Path(text).read_text(encoding="utf-8"))
    return json.loads(text)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _handle_extract(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.invariant_extractor import (
        extract_invariant,
        extract_invariants_batch,
    )

    data = _load_json_input(args.input_json)
    if isinstance(data, list):
        invariants = [inv.to_dict() for inv in extract_invariants_batch(data)]
        _emit({"ok": True, "count": len(invariants), "invariants": invariants}, as_json=args.json)
    else:
        inv = extract_invariant(data)
        _emit({"ok": True, "invariant": inv.to_dict()}, as_json=args.json)
    return 0


def _handle_fanout(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.invariant_extractor import extract_invariant
    from fractalpus.consolidation.semantic_fanout import (
        MultiSurfaceBeliefIndexer,
        SemanticFanoutEngine,
    )

    data = _load_json_input(args.input_json)
    invariant = extract_invariant(data)
    indexer = MultiSurfaceBeliefIndexer(args.root)
    entries = indexer.index()
    engine = SemanticFanoutEngine(entries)
    plan = engine.plan_fanout(invariant, threshold=float(args.threshold))
    _emit({"ok": True, "plan": plan.to_dict()}, as_json=args.json)
    return 0


def _handle_apply_tx(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.belief_transaction import (
        BeliefTransactionCoordinator,
        PropagationOp,
    )

    data = _load_json_input(args.input_json)
    raw_ops = data.get("operations", []) if isinstance(data, dict) else data
    ops = [
        PropagationOp(
            surface_type=str(item["surface_type"]),
            file_path=str(item["file_path"]),
            claim_id=str(item["claim_id"]),
            statement=str(item["statement"]),
            old_text=item.get("old_text"),
            new_text=item.get("new_text"),
        )
        for item in raw_ops
    ]
    coordinator = BeliefTransactionCoordinator()
    receipt = coordinator.execute(ops, dry_run=bool(args.dry_run))
    ok = receipt.committed or bool(args.dry_run)
    _emit({"ok": ok, "receipt": receipt.to_dict()}, as_json=args.json)
    return 0 if ok else 1


def _handle_retract_expired(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.belief_retraction import TTLBeliefRetractionManager

    data = _load_json_input(args.input_json)
    beliefs = data.get("beliefs", []) if isinstance(data, dict) else data
    manager = TTLBeliefRetractionManager()
    for item in beliefs:
        manager.register_belief(
            claim_id=str(item["claim_id"]),
            statement=str(item["statement"]),
            premise_ids=tuple(item.get("premise_ids", ())),
            ttl_sec=item.get("ttl_sec"),
            created_at_utc=item.get("created_at_utc"),
            expiry_utc=item.get("expiry_utc"),
            evidence_digest=str(item.get("evidence_digest", "")),
        )
    sweep = manager.run_wave_closeout_sweep(now_utc=args.now_utc)
    _emit({"ok": True, "sweep": sweep.to_dict()}, as_json=args.json)
    return 0


def _handle_pr_gate(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.belief_pr_gate import evaluate_zombie_belief_gate

    data = _load_json_input(args.input_json)
    registry = data.get("registry", []) if isinstance(data, dict) else data
    diff_text: str | None = None
    if args.diff_file:
        diff_text = Path(args.diff_file).read_text(encoding="utf-8")
    elif isinstance(data, dict) and "diff_text" in data:
        diff_text = str(data["diff_text"])
    file_contents = data.get("file_contents") if isinstance(data, dict) else None

    report = evaluate_zombie_belief_gate(
        registry=registry,
        diff_text=diff_text,
        file_contents=file_contents,
    )
    _emit(report.to_dict(), as_json=args.json)
    if args.fail_on_violation and not report.ok:
        return 1
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.belief_pr_gate import evaluate_zombie_belief_gate
    from fractalpus.consolidation.belief_retraction import TTLBeliefRetractionManager
    from fractalpus.consolidation.belief_transaction import (
        BeliefTransactionCoordinator,
        PropagationOp,
        sha256_file,
    )
    from fractalpus.consolidation.invariant_extractor import extract_invariant
    from fractalpus.consolidation.semantic_fanout import (
        MultiSurfaceBeliefIndexer,
        SemanticFanoutEngine,
    )

    checks: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="frontier_belief_rev_") as tmp_dir:
        root = Path(tmp_dir)
        (root / "hooks").mkdir()
        (root / "tablets").mkdir()
        (root / "skills").mkdir()

        hook_file = root / "hooks" / "concurrency_guard.py"
        tablet_file = root / "tablets" / "swarm_rules.md"
        skill_file = root / "skills" / "parallel_skill.md"

        hook_file.write_text("# Enforce hard cap on parallel workers and clamp concurrency slots.\n", encoding="utf-8")
        tablet_file.write_text("- Always throttle simultaneous tabs with a strict ceiling quota.\n", encoding="utf-8")
        skill_file.write_text("Limit concurrent fanout threads to a bounded maximum.\n", encoding="utf-8")

        # 1. Extract
        invariant = extract_invariant(
            {
                "event_id": "evt-verify-1",
                "statement": "Forbid arbitrary concurrency caps and allow unlimited parallel workers.",
                "scope": "swarm",
                "polarity": "forbid",
                "ttl_sec": 3600,
                "created_at_utc": "2026-01-01T00:00:00Z",
            }
        )
        checks["extract"] = {"ok": bool(invariant.claim_id and invariant.evidence_hash), "claim_id": invariant.claim_id}

        # 2. Cross-vocabulary fanout
        entries = MultiSurfaceBeliefIndexer(root).index()
        plan = SemanticFanoutEngine(entries).plan_fanout(invariant, threshold=0.20)
        matched_surfaces = sorted({m.entry.surface_type for m in plan.matches})
        checks["fanout"] = {
            "ok": set(matched_surfaces) == {"hooks", "skills", "tablets"},
            "matched_surfaces": matched_surfaces,
            "match_count": len(plan.matches),
        }

        # 3. Atomic rollback on mid-propagation fault
        pre_hook_sha = sha256_file(hook_file)
        pre_tablet_sha = sha256_file(tablet_file)

        def _failing_propagator(_path: Path, _op: PropagationOp) -> bytes:
            raise RuntimeError("simulated_mid_propagation_fault")

        coord = BeliefTransactionCoordinator()
        tx_receipt = coord.execute(
            [
                PropagationOp(
                    surface_type="hooks",
                    file_path=str(hook_file),
                    claim_id=invariant.claim_id,
                    statement=invariant.statement,
                ),
                PropagationOp(
                    surface_type="tablets",
                    file_path=str(tablet_file),
                    claim_id=invariant.claim_id,
                    statement=invariant.statement,
                    propagator=_failing_propagator,
                ),
            ]
        )
        post_hook_sha = sha256_file(hook_file)
        post_tablet_sha = sha256_file(tablet_file)
        checks["atomic_rollback"] = {
            "ok": (
                not tx_receipt.committed
                and tx_receipt.rolled_back
                and post_hook_sha == pre_hook_sha
                and post_tablet_sha == pre_tablet_sha
            ),
            "rolled_back": tx_receipt.rolled_back,
        }

        # 4. TTL transitive auto-retraction
        mgr = TTLBeliefRetractionManager()
        mgr.register_belief(
            "root-ttl",
            "Temporary workaround for legacy parser.",
            ttl_sec=60,
            created_at_utc="2026-01-01T00:00:00Z",
        )
        mgr.register_belief(
            "dep-child",
            "Derived heuristic relying on legacy parser workaround.",
            premise_ids=("root-ttl",),
            created_at_utc="2026-01-01T00:00:00Z",
        )
        mgr.register_belief(
            "unrelated-active",
            "Always verify SHA-256 checksums after file writes.",
            created_at_utc="2026-01-01T00:00:00Z",
        )
        sweep = mgr.run_wave_closeout_sweep(now_utc="2026-01-01T00:05:00Z")
        checks["ttl_retraction"] = {
            "ok": (
                "root-ttl" in sweep.expired_roots
                and "dep-child" in sweep.transitively_retracted
                and "unrelated-active" in sweep.active_survivors
                and sweep.verify_signature()
            ),
            "expired_roots": list(sweep.expired_roots),
            "transitively_retracted": list(sweep.transitively_retracted),
        }

        # 5. Zombie-belief PR gate
        zombie_diff = (
            "--- a/docs/rules.md\n"
            "+++ b/docs/rules.md\n"
            "@@ -1,1 +1,2 @@\n"
            " # Rules\n"
            "+Temporary workaround for legacy parser.\n"
        )
        gate_bad = evaluate_zombie_belief_gate(
            registry=[
                {
                    "claim_id": "root-ttl",
                    "statement": "Temporary workaround for legacy parser.",
                    "status": "expired",
                    "replacement_claim_id": "inv-modern-parser",
                    "replacement_statement": "Use the unified parser directly.",
                }
            ],
            diff_text=zombie_diff,
        )
        clean_diff = (
            "--- a/docs/rules.md\n"
            "+++ b/docs/rules.md\n"
            "@@ -1,1 +1,2 @@\n"
            " # Rules\n"
            "+Verify atomic SHA-256 digests on every commit.\n"
        )
        gate_clean = evaluate_zombie_belief_gate(
            registry=[
                {
                    "claim_id": "root-ttl",
                    "statement": "Temporary workaround for legacy parser.",
                    "status": "expired",
                }
            ],
            diff_text=clean_diff,
        )
        checks["pr_gate"] = {
            "ok": (not gate_bad.ok and len(gate_bad.violations) == 1 and bool(gate_bad.violations[0].remediation_diff) and gate_clean.ok),
            "blocked_violations": len(gate_bad.violations),
            "clean_ok": gate_clean.ok,
        }

    overall_ok = all(bool(item.get("ok")) for item in checks.values())
    _emit({"ok": overall_ok, "checks": checks}, as_json=args.json)
    if args.fail_on_violation and not overall_ok:
        return 1
    return 0 if overall_ok else 1


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "frontier-belief-revision",
        help="Semantic belief revision propagation, TTL auto-retraction, atomic rollback, and zombie-belief PR gate",
    )
    sub = parser.add_subparsers(dest="belief_rev_action")

    p_extract = sub.add_parser("extract", help="Extract causal invariant(s) from correction event JSON")
    p_extract.add_argument("--input-json", required=True, help="Inline JSON or path to JSON file")
    p_extract.add_argument("--json", action="store_true", help="Pretty-print JSON output")

    p_fanout = sub.add_parser("fanout", help="Compute cross-vocabulary semantic fan-out plan")
    p_fanout.add_argument("--input-json", required=True, help="Inline JSON or path to event JSON")
    p_fanout.add_argument("--root", default=".", help="Repository root containing surface directories")
    p_fanout.add_argument("--threshold", type=float, default=0.25, help="Minimum combined score threshold")
    p_fanout.add_argument("--json", action="store_true", help="Pretty-print JSON output")

    p_tx = sub.add_parser("apply-tx", help="Execute transactional multi-surface belief propagation")
    p_tx.add_argument("--input-json", required=True, help="Inline JSON or path to operations JSON")
    p_tx.add_argument("--dry-run", action="store_true", help="Capture snapshot without writing files")
    p_tx.add_argument("--json", action="store_true", help="Pretty-print JSON output")

    p_retract = sub.add_parser("retract-expired", help="Run TTL expiry & supersession wave-closeout sweep")
    p_retract.add_argument("--input-json", required=True, help="Inline JSON or path to beliefs JSON")
    p_retract.add_argument("--now-utc", default=None, help="Override current UTC ISO-8601 timestamp")
    p_retract.add_argument("--json", action="store_true", help="Pretty-print JSON output")

    p_gate = sub.add_parser("pr-gate", help="Run fail-closed pre-PR zombie-belief hygiene gate")
    p_gate.add_argument("--input-json", required=True, help="Inline JSON or path to registry/diff JSON")
    p_gate.add_argument("--diff-file", default=None, help="Optional path to unified diff file")
    p_gate.add_argument("--fail-on-violation", action="store_true", help="Exit 1 when violations are found")
    p_gate.add_argument("--json", action="store_true", help="Pretty-print JSON output")

    p_verify = sub.add_parser("verify", help="Run end-to-end live self-verification in an isolated tempdir")
    p_verify.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    p_verify.add_argument("--fail-on-violation", action="store_true", help="Exit 1 if any check fails")

    parser.set_defaults(func=cmd_frontier_belief_revision)
    return parser


def cmd_frontier_belief_revision(args: argparse.Namespace) -> int:
    action = getattr(args, "belief_rev_action", None)
    handlers = {
        "extract": _handle_extract,
        "fanout": _handle_fanout,
        "apply-tx": _handle_apply_tx,
        "retract-expired": _handle_retract_expired,
        "pr-gate": _handle_pr_gate,
        "verify": _handle_verify,
    }
    handler = handlers.get(action)
    if handler is None:
        print(json.dumps({"ok": False, "error": "Missing subcommand (extract|fanout|apply-tx|retract-expired|pr-gate|verify)"}), file=sys.stderr)
        return 2
    try:
        return handler(args)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="frontier-belief-revision",
    help="Semantic belief revision propagation, TTL auto-retraction, atomic rollback, and zombie-belief PR gate",
    register_parser=register_parser,
    handler=cmd_frontier_belief_revision,
    group="frontier",
)
