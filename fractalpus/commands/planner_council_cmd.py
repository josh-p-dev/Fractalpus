"""Cellular CLI command: ``fractalpus plan-council`` (seal | verify | status).

# wiring-exempt: reason=wave1_a_and_1_b_hook_bus_wiring_follows_pr3137 expiry=2027-01-15
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.planner_council.contract import (
    DEFAULT_CONTRACTS_REL_DIR,
    default_contract_path,
    seal_plan_contract,
    verify_plan_contract,
)
from fractalpus.planner_council.council import PlannerCouncilEngine


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_plan_council(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "plan_council_cmd", None) or "status"
    repo_root = Path(getattr(args, "repo_root", None) or ".").resolve()

    if subcmd == "verify":
        contract_path = Path(str(getattr(args, "contract")))
        result = verify_plan_contract(
            contract_path,
            repo=getattr(args, "repo", None),
            current_base_sha=getattr(args, "base_sha", None),
            target_paths=list(getattr(args, "target_path", None) or ()),
            now_utc=getattr(args, "now_utc", None),
        )
        _print_json(result.to_dict())
        return 0 if result.ok else 1

    if subcmd == "status":
        contracts_dir = repo_root / DEFAULT_CONTRACTS_REL_DIR
        contracts: list[dict[str, Any]] = []
        scopes: list[dict[str, Any]] = []
        if contracts_dir.is_dir():
            for entry in sorted(contracts_dir.glob("*.json")):
                if entry.name.startswith("scope_"):
                    try:
                        data = json.loads(entry.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        scopes.append({"path": str(entry), "ok": False, "error": str(exc)})
                        continue
                    scopes.append(
                        {
                            "path": str(entry),
                            "work_id": data.get("work_id"),
                            "cumulative_count": data.get("cumulative_count"),
                            "updated_utc": data.get("updated_utc"),
                        }
                    )
                elif entry.name.startswith("contract_") or entry.suffix == ".json":
                    ver = verify_plan_contract(entry)
                    contracts.append({"path": str(entry), **ver.to_dict()})
        _print_json(
            {
                "ok": True,
                "contracts_dir": str(contracts_dir),
                "contracts": contracts,
                "scope_ledgers": scopes,
            }
        )
        return 0

    if subcmd == "seal":
        from_json = getattr(args, "from_json", None)
        out_arg = getattr(args, "output", None)
        if from_json:
            src = Path(str(from_json))
            try:
                raw = json.loads(src.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("Input JSON must be an object")
                receipt = raw.get("approval_receipt") if isinstance(raw.get("approval_receipt"), dict) else {}
                contract = seal_plan_contract(
                    work_id=str(raw["work_id"]),
                    repo=str(raw["repo"]),
                    base_sha=str(raw["base_sha"]),
                    owned_globs=list(raw["owned_globs"]),
                    intent=str(raw["intent"]),
                    alternatives_rejected=list(raw["alternatives_rejected"]),
                    invariants=list(raw["invariants"]),
                    verification=list(raw["verification"]),
                    consumer_wiring_proof=dict(raw["consumer_wiring_proof"]),
                    council_seats=list(raw.get("council_seats") or receipt.get("council_seats") or ()),
                    independent_verifier=str(
                        raw.get("independent_verifier") or receipt.get("independent_verifier") or ""
                    ),
                    a2_skeptic_verdict=str(
                        raw.get("a2_skeptic_verdict") or receipt.get("a2_skeptic_verdict") or ""
                    ),
                    expiry=str(raw["expiry"]),
                    cross_family_sha256=(
                        raw.get("cross_family_sha256")
                        if "cross_family_sha256" in raw
                        else receipt.get("cross_family_sha256")
                    ),
                    sealed_utc=(
                        raw.get("sealed_utc")
                        if "sealed_utc" in raw
                        else receipt.get("sealed_utc")
                    ),
                )
            except Exception as exc:
                _print_json({"ok": False, "error": f"seal_from_json_failed:{exc}"})
                return 1
            dest = Path(str(out_arg)) if out_arg else default_contract_path(repo_root, contract.work_id)
            saved = contract.save_atomic(dest)
            _print_json({"ok": True, "saved_path": str(saved), "contract": contract.to_dict()})
            return 0

        work_id = getattr(args, "work_id", None)
        repo = getattr(args, "repo", None)
        base_sha = getattr(args, "base_sha", None)
        owned_globs = list(getattr(args, "owned_glob", None) or ())
        intent = getattr(args, "intent", None)
        missing = [
            name
            for name, val in (
                ("--work-id", work_id),
                ("--repo", repo),
                ("--base-sha", base_sha),
                ("--owned-glob", owned_globs),
                ("--intent", intent),
            )
            if not val
        ]
        if missing:
            _print_json({"ok": False, "error": "missing_required_args", "missing": missing})
            return 2

        dest = Path(str(out_arg)) if out_arg else default_contract_path(repo_root, str(work_id))
        max_rounds = int(getattr(args, "max_rounds", 3))
        if max_rounds < 2:
            _print_json({"ok": False, "error": f"invalid_max_rounds:{max_rounds}"})
            return 2
        engine = PlannerCouncilEngine(repo_root=repo_root)
        result = engine.run_council(
            work_id=str(work_id),
            repo=str(repo),
            base_sha=str(base_sha),
            owned_globs=owned_globs,
            intent=str(intent),
            context_summary=str(getattr(args, "context", None) or ""),
            expiry_hours=float(getattr(args, "expiry_hours", 72.0)),
            output_path=dest,
            max_rounds=max_rounds,
        )
        _print_json(result.to_dict())
        return 0 if result.ok else 1

    _print_json({"ok": False, "error": "UNKNOWN_SUBCOMMAND", "supported": ["seal", "verify", "status"]})
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "plan-council",
        help="AmbitionMaxxing Planner Council and canonical PlanContractV1 seal/verifier.",
    )
    sub = p_root.add_subparsers(dest="plan_council_cmd")

    p_verify = sub.add_parser("verify", help="Verify a sealed PlanContractV1 deterministically (<5ms).")
    p_verify.add_argument("--contract", required=True, help="Path to PlanContractV1 JSON file.")
    p_verify.add_argument("--repo", default=None, help="Expected normalized repo root or owner/name.")
    p_verify.add_argument("--base-sha", dest="base_sha", default=None, help="Expected git base SHA.")
    p_verify.add_argument(
        "--target-path",
        dest="target_path",
        action="append",
        default=[],
        help="Target file path to verify against owned_globs (repeatable).",
    )
    p_verify.add_argument("--now-utc", dest="now_utc", default=None, help="Override UTC ISO-8601 clock.")
    p_verify.set_defaults(func=cmd_plan_council)

    p_status = sub.add_parser("status", help="Inspect sealed PlanContractV1 files and scope ledgers.")
    p_status.add_argument("--repo-root", dest="repo_root", default=".", help="Repository root.")
    p_status.set_defaults(func=cmd_plan_council)

    p_seal = sub.add_parser("seal", help="Run the Planner Council or seal a PlanContractV1 from JSON.")
    p_seal.add_argument("--repo-root", dest="repo_root", default=".", help="Repository root.")
    p_seal.add_argument("--from-json", dest="from_json", default=None, help="Seal from a prepared JSON draft.")
    p_seal.add_argument("--output", default=None, help="Output path for the sealed contract JSON.")
    p_seal.add_argument("--work-id", dest="work_id", default=None, help="Unique work identifier.")
    p_seal.add_argument("--repo", default=None, help="Repository root or owner/name.")
    p_seal.add_argument("--base-sha", dest="base_sha", default=None, help="Grounded git base SHA.")
    p_seal.add_argument(
        "--owned-glob",
        dest="owned_glob",
        action="append",
        default=[],
        help="Owned file glob pattern (repeatable).",
    )
    p_seal.add_argument("--intent", default=None, help="Real architectural objective.")
    p_seal.add_argument("--context", default="", help="Optional context summary for the council.")
    p_seal.add_argument("--expiry-hours", dest="expiry_hours", type=float, default=72.0, help="Contract TTL in hours.")
    p_seal.add_argument(
        "--max-rounds",
        dest="max_rounds",
        type=int,
        default=3,
        help="Maximum a_1 -> a_2 reconciliation rounds (>= 2; default: 3).",
    )
    p_seal.set_defaults(func=cmd_plan_council)

    p_root.set_defaults(func=cmd_plan_council)
    return p_root


COMMAND_SPEC = CommandSpec(
    name="plan-council",
    help="AmbitionMaxxing Planner Council and canonical PlanContractV1 seal/verifier.",
    register_parser=register_parser,
    handler=cmd_plan_council,
    group="planning",
)
