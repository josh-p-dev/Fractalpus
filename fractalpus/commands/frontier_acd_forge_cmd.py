"""Cellular CLI command: ``fractalpus frontier-acd``.

Provides lazy-loaded CLI access to the Frontier F9 organ:
- ``fractalpus.evolution.acd_skill_forge``

CRITICAL: ``fractalpus.evolution.acd_skill_forge`` is imported lazily inside
handlers and helpers so CLI startup stays fast and fails gracefully with
``ModuleUnavailable`` (exit 1) if absent.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_acd_forge_cmd"
CONSUMER_ID = "fractalpus.cli"
_MOD_ACD = "fractalpus.evolution.acd_skill_forge"


def _sha256_hex(obj: Any) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-acd {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        err_type = payload.get("error_type", "Error")
        err_msg = payload.get("error", str(payload))
        print(f"frontier-acd error ({err_type}): {err_msg}", file=sys.stderr)


def _lazy_import_acd() -> Any | None:
    try:
        return importlib.import_module(_MOD_ACD)
    except (ModuleNotFoundError, ImportError):
        return None


def _check_organ_spec(module_path: str) -> dict[str, Any]:
    try:
        spec = importlib.util.find_spec(module_path)
    except (ModuleNotFoundError, ValueError):
        spec = None
    return {
        "module": module_path,
        "available": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
    }


def _unavailable_response(*, command: str, as_json: bool) -> int:
    payload: dict[str, Any] = {
        "ok": False,
        "command": command,
        "available": False,
        "module": _MOD_ACD,
        "error_type": "ModuleUnavailable",
        "error": f"Frontier F9 ACD organ module not installed: {_MOD_ACD}",
    }
    _emit_cli_activation(
        phase=command,
        before=f"module={_MOD_ACD}",
        after="available=false",
        receipt_id=f"facd-{command}-unavailable",
        changed=False,
        detail={"module": _MOD_ACD, "available": False},
    )
    _emit_error(payload, as_json=as_json)
    return 1


def _load_json_or_file(
    raw_json: str | None,
    file_path: str | None,
    *,
    label: str,
) -> Any:
    """Load JSON safely without calling ``Path.exists()`` on inline JSON strings (Linux ENAMETOOLONG guard)."""
    if raw_json is not None and file_path is not None:
        raise ValueError(f"Specify either inline JSON or file path for {label}, not both.")

    if raw_json is not None:
        stripped = raw_json.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON for {label}: {exc}") from exc
        # Fallback: only check path if it does not look like inline JSON.
        try:
            candidate_path = Path(raw_json)
            if candidate_path.is_file():
                return json.loads(candidate_path.read_text(encoding="utf-8"))
        except OSError:
            pass
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for {label}: {exc}") from exc

    if file_path is not None:
        stripped = file_path.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(file_path)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid inline JSON in {label}: {exc}") from exc
        try:
            path = Path(file_path)
            exists = path.is_file()
        except OSError as exc:
            raise ValueError(f"Invalid file path for {label}: {exc}") from exc
        if not exists:
            raise ValueError(f"{label} file not found: {file_path}")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {label} file {file_path}: {exc}") from exc

    return None


def _parse_csv_arg(raw: str | None) -> tuple[str, ...] | None:
    if not raw:
        return None
    parts = tuple(p.strip() for p in raw.split(",") if p.strip())
    return parts or None


def _parse_tasks_payload(mod: Any, data: Any) -> list[Any]:
    raw_list = data["tasks"] if isinstance(data, dict) and "tasks" in data else data
    if not isinstance(raw_list, list):
        raise ValueError("Tasks payload must be a JSON array or an object containing 'tasks'.")
    return [mod.ChallengeTaskV1.from_dict(item) for item in raw_list]


def _resolve_state_dir(args: argparse.Namespace) -> tuple[Path, tempfile.TemporaryDirectory[str] | None]:
    raw = getattr(args, "state_dir", None)
    if raw:
        path = Path(raw)
        path.mkdir(parents=True, exist_ok=True)
        return path, None
    tmp = tempfile.TemporaryDirectory(prefix="fp_acd_cli_")
    return Path(tmp.name), tmp


def _handle_explore(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_acd()
    if mod is None:
        return _unavailable_response(command="explore", as_json=as_json)

    state_dir, tmp_ctx = _resolve_state_dir(args)
    try:
        domains = _parse_csv_arg(getattr(args, "domains", None))
        failure_modes = _parse_csv_arg(getattr(args, "failure_modes", None))
        count = int(getattr(args, "count", 6))
        seed = int(getattr(args, "seed", 42))
        out_path = getattr(args, "out", None)

        engine = mod.ACDSkillForgeEngine(state_dir=state_dir)
        tasks, receipts = engine.explore(
            domains=domains,
            failure_modes=failure_modes,
            count=count,
            seed=seed,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "explore",
            "seed": seed,
            "count": len(tasks),
            "tasks": [t.to_dict() for t in tasks],
            "feasibility_receipts": [r.to_dict() for r in receipts],
        }
        if out_path:
            dest = Path(out_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            payload["out"] = str(dest)

        _emit_cli_activation(
            phase="explore",
            before=f"count={count},seed={seed}",
            after=f"feasible_tasks={len(tasks)}",
            receipt_id=f"facd-explore:{_sha256_hex(payload)[:16]}",
            changed=len(tasks) > 0,
            detail={"seed": seed, "feasible_tasks": len(tasks)},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        _emit_error(
            {"ok": False, "command": "explore", "error_type": type(exc).__name__, "error": str(exc)},
            as_json=as_json,
        )
        return 2
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _handle_forge(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_acd()
    if mod is None:
        return _unavailable_response(command="forge", as_json=as_json)

    state_dir, tmp_ctx = _resolve_state_dir(args)
    try:
        seed = int(getattr(args, "seed", 42))
        skill_name = getattr(args, "skill_name", None)
        lineage_parent = getattr(args, "lineage_parent", None)
        out_path = getattr(args, "out", None)

        tasks_data = _load_json_or_file(
            getattr(args, "tasks_json", None),
            getattr(args, "tasks_file", None),
            label="tasks",
        )
        engine = mod.ACDSkillForgeEngine(state_dir=state_dir)
        if tasks_data is not None:
            tasks = _parse_tasks_payload(mod, tasks_data)
        else:
            explored, _ = engine.explore(count=6, seed=seed)
            split = engine.firewall.split_tasks(explored, seed=seed)
            tasks = list(split.train_tasks)

        skill = engine.forge(
            tasks,
            skill_name=skill_name,
            lineage_parent=lineage_parent,
            seed=seed,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "command": "forge",
            "seed": seed,
            "train_task_count": len(tasks),
            "skill": skill.to_dict(),
        }
        if out_path:
            dest = Path(out_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(skill.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
            payload["out"] = str(dest)

        _emit_cli_activation(
            phase="forge",
            before=f"train_tasks={len(tasks)},seed={seed}",
            after=f"skill_id={skill.skill_id}",
            receipt_id=f"facd-forge:{skill.content_digest[:16]}",
            changed=True,
            detail={"skill_id": skill.skill_id, "seed": seed},
        )
        _emit(payload, as_json=as_json)
        return 0
    except ValueError as exc:
        _emit_error(
            {"ok": False, "command": "forge", "error_type": type(exc).__name__, "error": str(exc)},
            as_json=as_json,
        )
        return 2
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _handle_evaluate(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_acd()
    if mod is None:
        return _unavailable_response(command="evaluate", as_json=as_json)

    state_dir, tmp_ctx = _resolve_state_dir(args)
    try:
        seed = int(getattr(args, "seed", 42))
        inject_leakage = bool(getattr(args, "inject_leakage", False))

        tasks_data = _load_json_or_file(
            getattr(args, "tasks_json", None),
            getattr(args, "tasks_file", None),
            label="tasks",
        )
        skill_data = _load_json_or_file(
            getattr(args, "skill_json", None),
            getattr(args, "skill_file", None),
            label="skill",
        )

        engine = mod.ACDSkillForgeEngine(state_dir=state_dir)
        if tasks_data is not None:
            tasks = _parse_tasks_payload(mod, tasks_data)
        else:
            tasks, _ = engine.explore(count=6, seed=seed)

        split = engine.firewall.split_tasks(tasks, seed=seed)
        if skill_data is not None:
            raw_skill = skill_data["skill"] if isinstance(skill_data, dict) and "skill" in skill_data else skill_data
            candidate = mod.SkillArtifactV1.from_dict(raw_skill)
        else:
            candidate = engine.forge(split.train_tasks, seed=seed)

        if inject_leakage:
            leaked_task = replace(split.train_tasks[0])
            split = mod.HoldoutSplit(
                seed=split.seed,
                train_tasks=split.train_tasks,
                holdout_tasks=(leaked_task,) + split.holdout_tasks,
                train_hashes=split.train_hashes,
                holdout_hashes=split.holdout_hashes,
                split_digest="injected_leakage",
            )

        receipt = engine.evaluate_skill(
            candidate,
            split=split,
            raise_on_leakage=False,
            admit_if_passed=True,
        )
        payload: dict[str, Any] = {
            "ok": bool(receipt.admitted),
            "command": "evaluate",
            "seed": seed,
            "verdict": receipt.verdict,
            "admitted": bool(receipt.admitted),
            "violation_type": receipt.violation_type,
            "receipt": receipt.to_dict(),
        }
        _emit_cli_activation(
            phase="evaluate",
            before=f"skill_id={candidate.skill_id},inject_leakage={inject_leakage}",
            after=f"verdict={receipt.verdict},violation={receipt.violation_type}",
            receipt_id=f"facd-eval:{receipt.receipt_signature[:16]}",
            changed=True,
            detail={
                "skill_id": candidate.skill_id,
                "verdict": receipt.verdict,
                "violation_type": receipt.violation_type,
            },
        )
        _emit(payload, as_json=as_json)
        return 0 if receipt.admitted else 1
    except ValueError as exc:
        _emit_error(
            {"ok": False, "command": "evaluate", "error_type": type(exc).__name__, "error": str(exc)},
            as_json=as_json,
        )
        return 2
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _handle_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    mod = _lazy_import_acd()
    if mod is None:
        return _unavailable_response(command="verify", as_json=as_json)

    seed = int(getattr(args, "seed", 42))
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    work_dir = getattr(args, "work_dir", None)

    result = mod.run_self_verification_suite(work_dir=work_dir, seed=seed)
    payload: dict[str, Any] = {
        "command": "verify",
        **result,
    }
    _emit_cli_activation(
        phase="verify",
        before=f"seed={seed}",
        after=f"ok={result['ok']},violations={len(result['violations'])}",
        receipt_id=f"facd-verify:{result['receipt_digest'][:16]}",
        changed=False,
        detail={"seed": seed, "ok": result["ok"], "violations": result["violations"]},
    )
    _emit(payload, as_json=as_json)
    if not result["ok"] and fail_on_violation:
        return 1
    return 0


def _handle_status(args: argparse.Namespace, *, as_json: bool) -> int:
    spec_info = _check_organ_spec(_MOD_ACD)
    mod = _lazy_import_acd()
    if mod is None:
        return _unavailable_response(command="status", as_json=as_json)

    state_dir, tmp_ctx = _resolve_state_dir(args)
    try:
        engine = mod.ACDSkillForgeEngine(state_dir=state_dir)
        engine_status = engine.status()
        payload: dict[str, Any] = {
            "ok": True,
            "command": "status",
            "available": True,
            "cli_organ_id": ORGAN_ID,
            "cli_consumer_id": CONSUMER_ID,
            "organ_spec": spec_info,
            "engine": engine_status,
        }
        _emit_cli_activation(
            phase="status",
            before=f"module={_MOD_ACD}",
            after=f"available=true,skills={engine_status['admitted_skills_count']}",
            receipt_id=f"facd-status:{_sha256_hex(payload)[:16]}",
            changed=False,
            detail={"admitted_skills_count": engine_status["admitted_skills_count"]},
        )
        _emit(payload, as_json=as_json)
        return 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def cmd_frontier_acd(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "facd_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "explore":
        return _handle_explore(args, as_json=as_json)
    if subcmd == "forge":
        return _handle_forge(args, as_json=as_json)
    if subcmd == "evaluate":
        return _handle_evaluate(args, as_json=as_json)
    if subcmd == "verify":
        return _handle_verify(args, as_json=as_json)
    if subcmd == "status":
        return _handle_status(args, as_json=as_json)

    _emit_error(
        {
            "ok": False,
            "command": subcmd,
            "error_type": "ValueError",
            "error": f"Unknown frontier-acd subcommand: {subcmd!r}",
        },
        as_json=as_json,
    )
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-acd",
        help="Frontier F9 Automated Capability Discovery (ACD) & Leakage-Free Alice/Bob Adversarial Skill Forge",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_acd, facd_cmd="status")
    sub = p_root.add_subparsers(dest="facd_cmd")

    def _add_json_flag(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Pretty-print JSON output.",
        )

    p_explore = sub.add_parser(
        "explore",
        help="Run Alice capability exploration targeting uncovered failure modes.",
    )
    p_explore.add_argument("--domains", default=None, help="Comma-separated target domains.")
    p_explore.add_argument("--failure-modes", default=None, help="Comma-separated failure modes.")
    p_explore.add_argument("--count", type=int, default=6, help="Number of tasks to synthesize (default: 6).")
    p_explore.add_argument("--seed", type=int, default=42, help="Deterministic seed (default: 42).")
    p_explore.add_argument("--state-dir", default=None, help="Optional persistent state directory.")
    p_explore.add_argument("--out", default=None, help="Optional output JSON file path.")
    _add_json_flag(p_explore)
    p_explore.set_defaults(func=cmd_frontier_acd, facd_cmd="explore")

    p_forge = sub.add_parser(
        "forge",
        help="Run Bob skill synthesizer on training tasks.",
    )
    p_forge.add_argument("--tasks-file", default=None, help="Path to tasks JSON file.")
    p_forge.add_argument("--tasks-json", default=None, help="Inline tasks JSON string.")
    p_forge.add_argument("--skill-name", default=None, help="Optional explicit skill name.")
    p_forge.add_argument("--lineage-parent", default=None, help="Optional lineage parent skill_id.")
    p_forge.add_argument("--seed", type=int, default=42, help="Deterministic seed (default: 42).")
    p_forge.add_argument("--state-dir", default=None, help="Optional persistent state directory.")
    p_forge.add_argument("--out", default=None, help="Optional output JSON file path.")
    _add_json_flag(p_forge)
    p_forge.set_defaults(func=cmd_frontier_acd, facd_cmd="forge")

    p_eval = sub.add_parser(
        "evaluate",
        help="Evaluate and gate a skill through HoldoutPromotionFirewall.",
    )
    p_eval.add_argument("--skill-file", default=None, help="Path to skill artifact JSON file.")
    p_eval.add_argument("--skill-json", default=None, help="Inline skill artifact JSON string.")
    p_eval.add_argument("--tasks-file", default=None, help="Path to tasks JSON file.")
    p_eval.add_argument("--tasks-json", default=None, help="Inline tasks JSON string.")
    p_eval.add_argument(
        "--inject-leakage",
        action="store_true",
        help="Inject a train task into holdout to verify fail-closed leakage rejection.",
    )
    p_eval.add_argument("--state-dir", default=None, help="Optional persistent state directory.")
    p_eval.add_argument("--seed", type=int, default=42, help="Deterministic seed (default: 42).")
    _add_json_flag(p_eval)
    p_eval.set_defaults(func=cmd_frontier_acd, facd_cmd="evaluate")

    p_verify = sub.add_parser(
        "verify",
        help="Run the Frontier F9 live deterministic red-team self-verification suite.",
    )
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any verification check fails.",
    )
    p_verify.add_argument("--seed", type=int, default=42, help="Deterministic seed (default: 42).")
    p_verify.add_argument("--work-dir", default=None, help="Optional working directory for suite artifacts.")
    _add_json_flag(p_verify)
    p_verify.set_defaults(func=cmd_frontier_acd, facd_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report Frontier F9 organ availability, library counts, and ledger metadata.",
    )
    p_status.add_argument("--state-dir", default=None, help="Optional persistent state directory.")
    _add_json_flag(p_status)
    p_status.set_defaults(func=cmd_frontier_acd, facd_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-acd",
    help="Frontier F9 Automated Capability Discovery (ACD) & Leakage-Free Alice/Bob Adversarial Skill Forge",
    register_parser=register_parser,
    handler=cmd_frontier_acd,
    group="frontier",
)
