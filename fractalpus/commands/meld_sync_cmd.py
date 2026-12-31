"""Cellular CLI command: ``fractalpus meld-sync`` (MELD 5-outcome sync & MTPO conflict-repair)."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_MIN_CONFIDENCE: float = 0.6


def _load_json_file(raw_path: str, label: str) -> Any:
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"{label} file not found: {path}")
    text = path.read_text(encoding="utf-8")
    return json.loads(text)


def _load_candidates_list(raw_path: str, label: str = "Candidate") -> list[dict[str, Any]]:
    data = _load_json_file(raw_path, label)
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return list(data)
    raise ValueError(f"{label} JSON must be an object or array of objects.")


def _load_worktree_cones(raw_path: str) -> list[Any]:
    from fractalpus.federation_meld import WorktreeCone

    data = _load_json_file(raw_path, "Cones")
    if not isinstance(data, list):
        raise ValueError("Cones JSON must be an array of WorktreeCone objects.")  # noqa: TRY004
    cones: list[WorktreeCone] = []
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"Cone entry at index {idx} must be a JSON object.")  # noqa: TRY004
        worktree_id = str(item.get("worktree_id", "")).strip()
        worktree_path = str(item.get("worktree_path", "")).strip()
        if not worktree_id or not worktree_path:
            raise ValueError(f"Cone entry at index {idx} requires non-empty worktree_id and worktree_path.")
        raw_touched = item.get("touched_files", ())
        raw_imported = item.get("imported_symbols", ())
        raw_call_sites = item.get("call_sites", {})
        call_sites: dict[str, tuple[str, ...]] = {}
        if isinstance(raw_call_sites, dict):
            for sym, refs in raw_call_sites.items():
                if isinstance(refs, (list, tuple)):
                    call_sites[str(sym)] = tuple(str(r) for r in refs)
                elif refs is not None:
                    call_sites[str(sym)] = (str(refs),)
        elif raw_call_sites:
            raise ValueError(f"Cone entry at index {idx} has invalid call_sites; expected object.")
        cones.append(
            WorktreeCone(
                worktree_id=worktree_id,
                worktree_path=worktree_path,
                touched_files=tuple(str(p) for p in raw_touched) if isinstance(raw_touched, (list, tuple)) else (),
                imported_symbols=tuple(str(s) for s in raw_imported) if isinstance(raw_imported, (list, tuple)) else (),
                call_sites=call_sites,
            )
        )
    return cones


def _empty_outcome_counts() -> dict[str, int]:
    from fractalpus.federation_meld import MeldOutcome

    return {outcome.value: 0 for outcome in MeldOutcome}


def _outcome_value(classification: Any) -> str:
    outcome = classification.outcome
    return outcome.value if hasattr(outcome, "value") else str(outcome)


def _validate_min_confidence(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError(f"--min-confidence must be a finite float in [0.0, 1.0], got {raw!r}.")  # noqa: TRY004
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"--min-confidence must be a finite float in [0.0, 1.0], got {raw!r}.") from exc
    if not math.isfinite(value) or not (0.0 <= value <= 1.0):
        raise ValueError(f"--min-confidence must be a finite float in [0.0, 1.0], got {raw!r}.")
    return value


def _cmd_classify(args: argparse.Namespace) -> int:
    from fractalpus.federation_meld import (
        MeldOutcome,
        build_meld_decision_pair,
        classify_meld_candidate,
        read_meld_ledger,
    )

    accepted_outcomes = frozenset({MeldOutcome.FAST_ACCEPT.value, MeldOutcome.SEMANTIC_MERGE.value})
    blocking_outcomes = frozenset(
        {
            MeldOutcome.QUARANTINE_CONFLICT.value,
            MeldOutcome.REJECT_REGRESSION.value,
            MeldOutcome.HOLD_NEEDS_EVIDENCE.value,
        }
    )
    try:
        min_confidence = _validate_min_confidence(args.min_confidence)
        candidates = _load_candidates_list(args.candidate_file, "Candidate")
        ledger: dict[str, Any] = {}
        if args.ledger:
            ledger_path = Path(args.ledger)
            if ledger_path.is_dir():
                raise ValueError(f"Ledger path is a directory: {ledger_path}")
            if ledger_path.exists():
                # Validate JSON eagerly so malformed ledgers exit 2 instead of silently failing.
                raw_ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
                if not isinstance(raw_ledger, dict):
                    raise ValueError(f"Ledger JSON must be an object: {ledger_path}")
            ledger = read_meld_ledger(ledger_path)

        base_entries = ledger.get("entries", {}) if isinstance(ledger.get("entries"), dict) else {}
        overlay_entries: dict[str, Any] = copy.deepcopy(base_entries)
        counts = _empty_outcome_counts()
        classifications = []
        for candidate in candidates:
            cand_key = candidate.get("key") if isinstance(candidate, dict) else None
            existing_entry = overlay_entries.get(cand_key) if isinstance(cand_key, str) else None
            result = classify_meld_candidate(
                candidate,
                existing_entry=existing_entry,
                min_confidence=min_confidence,
                privacy_mode=str(args.privacy_mode),
            )
            classifications.append(result)
            outcome_val = _outcome_value(result)
            counts[outcome_val] = counts.get(outcome_val, 0) + 1
            if (
                outcome_val in accepted_outcomes
                and isinstance(result.merged_record, dict)
                and isinstance(result.candidate_key, str)
                and result.candidate_key
            ):
                overlay_entries[result.candidate_key] = copy.deepcopy(result.merged_record)
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError, RuntimeError, TypeError) as exc:
        print(f"meld-sync classify error: {exc}", file=sys.stderr)
        return 2

    has_blocking = any(_outcome_value(c) in blocking_outcomes for c in classifications)
    all_accepted = not has_blocking and all(_outcome_value(c) in accepted_outcomes for c in classifications)
    digest_seed = json.dumps(
        {
            "candidate_count": len(classifications),
            "counts": counts,
            "privacy_mode": str(args.privacy_mode),
        },
        sort_keys=True,
    )
    receipt_id = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()[:16]
    decision_contract, decision_effect = build_meld_decision_pair(
        action="classify",
        consumer_id="fractalpus.commands.meld_sync_cmd.classify",
        before=f"candidates={len(candidates)}",
        after=f"accepted={all_accepted};counts={json.dumps(counts, sort_keys=True)}",
        receipt_id=receipt_id,
        effective=all_accepted,
        claimed_state="EFFECTIVE" if all_accepted else "HOLD",
    )

    if getattr(args, "json_out", False):
        payload = {
            "classifications": [c.to_dict() for c in classifications],
            "counts": counts,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"MELD Classify total={len(classifications)} "
            + " ".join(f"{k}={v}" for k, v in counts.items())
        )
        for c in classifications:
            print(f"  [{_outcome_value(c)}] {c.candidate_key}: {c.reason}")

    return 1 if has_blocking else 0


def _cmd_repair_plan(args: argparse.Namespace) -> int:
    from fractalpus.federation_meld import (
        analyze_interface_conflict,
        broadcast_advisory_notices,
    )

    try:
        base_path = Path(args.base_file)
        head_path = Path(args.head_file)
        if not base_path.is_file():
            raise FileNotFoundError(f"Base file not found: {base_path}")
        if not head_path.is_file():
            raise FileNotFoundError(f"Head file not found: {head_path}")
        base_source = base_path.read_text(encoding="utf-8")
        head_source = head_path.read_text(encoding="utf-8")
        module_path = str(args.module_path).strip() if args.module_path else head_path.name
        cones = _load_worktree_cones(args.cones_file) if args.cones_file else []

        signing_key: str | None = None
        if args.signing_key_env is not None:
            env_name = str(args.signing_key_env).strip()
            if not env_name:
                raise ValueError("--signing-key-env must be a non-empty environment variable name.")
            env_value = os.environ.get(env_name)
            if not env_value:
                raise ValueError(
                    f"Environment variable '{env_name}' specified by --signing-key-env is unset or empty."
                )
            signing_key = env_value
        elif args.broadcast:
            raise ValueError(
                "--broadcast requires --signing-key-env referencing a non-empty signing key."
            )

        analysis = analyze_interface_conflict(
            base_source,
            head_source,
            module_path=module_path,
            worktrees=cones,
            signing_key=signing_key,
            test_paths=list(args.test_path or ()),
        )
    except (FileNotFoundError, OSError, SyntaxError, json.JSONDecodeError, ValueError, RuntimeError, TypeError) as exc:
        print(f"meld-sync repair-plan error: {exc}", file=sys.stderr)
        return 2

    drifts = analysis["drifts"]
    cone_matches = analysis["cone_matches"]
    notices = analysis["notices"]
    repair_plan = analysis["repair_plan"]
    decision_contract = analysis["decision_contract"]
    decision_effect = analysis["decision_effect"]

    broadcasted_paths: list[str] = []
    if args.broadcast and notices:
        try:
            written = broadcast_advisory_notices(
                notices,
                signing_key=signing_key,
                require_authenticated=True,
            )
            broadcasted_paths = [str(p) for p in written]
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            print(f"meld-sync repair-plan broadcast error: {exc}", file=sys.stderr)
            return 2

    if getattr(args, "json_out", False):
        payload = {
            "drifts": [d.to_dict() for d in drifts],
            "cone_matches": [m.to_dict() for m in cone_matches],
            "notices": [n.to_dict() for n in notices],
            "broadcasted_paths": broadcasted_paths,
            "repair_plan": repair_plan.to_dict(),
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"MTPO Repair Plan module={module_path} drifts={len(drifts)} "
            f"affected_worktrees={len(cone_matches)} notices={len(notices)} "
            f"broadcasted={len(broadcasted_paths)}"
        )
        for drift in drifts:
            sev = drift.severity.value if hasattr(drift.severity, "value") else str(drift.severity)
            kind = drift.kind.value if hasattr(drift.kind, "value") else str(drift.kind)
            print(f"  [{sev}] {drift.symbol_name} ({kind}): {drift.summary}")

    return 0


def _cmd_sync_worktrees(args: argparse.Namespace) -> int:
    from fractalpus.federation_meld import sync_worktree_ledgers

    try:
        min_confidence = _validate_min_confidence(args.min_confidence)
        candidates = (
            _load_candidates_list(args.candidates_file, "Candidates")
            if args.candidates_file
            else None
        )
        result = sync_worktree_ledgers(
            args.source_ops,
            args.target_ops,
            candidates=candidates,
            repo_root=args.repo_root,
            target_peer=args.target_peer,
            cross_project=bool(args.cross_project),
            global_consent_path=args.global_consent_path,
            min_confidence=min_confidence,
            privacy_mode=str(args.privacy_mode),
        )
    except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError, RuntimeError, TypeError) as exc:
        print(f"meld-sync sync-worktrees error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(
            f"MELD Sync status={result.status} allowed={result.consent.allowed} "
            f"exported_bytes={result.exported_bytes} quarantine={result.quarantine_count} "
            f"ledger={result.ledger_path or 'none'}"
        )

    if result.status == "ok":
        return 0
    if result.status in {"blocked", "quarantined", "partial"}:
        return 1
    return 1


def cmd_meld_sync(args: argparse.Namespace) -> int:
    sub = getattr(args, "meld_sync_subcommand", None)
    if sub == "classify":
        return _cmd_classify(args)
    if sub == "repair-plan":
        return _cmd_repair_plan(args)
    if sub == "sync-worktrees":
        return _cmd_sync_worktrees(args)
    print("meld-sync error: expected subcommand {classify,repair-plan,sync-worktrees}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "meld-sync",
        help="MELD 5-outcome consent-gated sync and CoAgent MTPO conflict-repair engine.",
    )
    sub = p.add_subparsers(dest="meld_sync_subcommand")

    p_classify = sub.add_parser(
        "classify",
        help="Classify candidate patch(es) against an optional ledger (read-only).",
    )
    p_classify.add_argument(
        "--candidate-file",
        required=True,
        help="JSON file containing a candidate object or array of candidate objects.",
    )
    p_classify.add_argument(
        "--ledger",
        default=None,
        help="Optional target ledger JSON path to classify against (read-only).",
    )
    p_classify.add_argument(
        "--min-confidence",
        type=float,
        default=DEFAULT_MIN_CONFIDENCE,
        help="Minimum confidence threshold for admitting candidates.",
    )
    p_classify.add_argument(
        "--privacy-mode",
        choices=["reject", "scrub"],
        default="reject",
        help="Handling mode for secret or machine-local path violations.",
    )
    p_classify.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_classify.set_defaults(func=cmd_meld_sync)

    p_repair = sub.add_parser(
        "repair-plan",
        help="Diff Python interfaces, localize Cone_1 worktrees, and synthesize a repair plan.",
    )
    p_repair.add_argument("--base-file", required=True, help="Upstream/base Python source file path.")
    p_repair.add_argument("--head-file", required=True, help="Downstream/head Python source file path.")
    p_repair.add_argument(
        "--module-path",
        default=None,
        help="Logical module path label (defaults to --head-file basename).",
    )
    p_repair.add_argument(
        "--cones-file",
        default=None,
        help="Optional JSON file containing an array of WorktreeCone objects.",
    )
    p_repair.add_argument(
        "--broadcast",
        action="store_true",
        help="Atomically broadcast signed notices to intersecting worktrees' .ops/advisory_inbox.",
    )
    p_repair.add_argument(
        "--test-path",
        action="append",
        default=[],
        help="Targeted pytest path for verification gates (repeatable).",
    )
    p_repair.add_argument(
        "--signing-key-env",
        default=None,
        help="Environment variable name holding the HMAC signing key.",
    )
    p_repair.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_repair.set_defaults(func=cmd_meld_sync)

    p_sync = sub.add_parser(
        "sync-worktrees",
        help="Sync MELD knowledge ledgers between source and target .ops directories.",
    )
    p_sync.add_argument("--source-ops", required=True, help="Source .ops directory path.")
    p_sync.add_argument("--target-ops", required=True, help="Target .ops directory path.")
    p_sync.add_argument(
        "--candidates-file",
        default=None,
        help="Optional JSON file containing a candidate object or array of candidate objects.",
    )
    p_sync.add_argument(
        "--cross-project",
        action="store_true",
        help="Enforce fail-closed federation consent gate for cross-project sync.",
    )
    p_sync.add_argument("--repo-root", default=None, help="Repository root path for consent lookup.")
    p_sync.add_argument("--target-peer", default=None, help="Target peer repository path or slug.")
    p_sync.add_argument(
        "--global-consent-path",
        default=None,
        help="Optional override path for global federation consent JSON.",
    )
    p_sync.add_argument(
        "--min-confidence",
        type=float,
        default=DEFAULT_MIN_CONFIDENCE,
        help="Minimum confidence threshold for admitting candidates.",
    )
    p_sync.add_argument(
        "--privacy-mode",
        choices=["reject", "scrub"],
        default="reject",
        help="Handling mode for secret or machine-local path violations.",
    )
    p_sync.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_sync.set_defaults(func=cmd_meld_sync)

    p.set_defaults(func=cmd_meld_sync)
    return p


COMMAND_SPEC = CommandSpec(
    name="meld-sync",
    help="MELD 5-outcome consent-gated sync and CoAgent MTPO conflict-repair engine.",
    register_parser=register_parser,
    handler=cmd_meld_sync,
    group="federation",
)
