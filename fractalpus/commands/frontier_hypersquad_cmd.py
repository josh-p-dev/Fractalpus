"""Cellular CLI command: ``fractalpus frontier-hypersquad``.

Provides lazy-loaded CLI access to the Wave-4B #9 Post-Agent 1,000-Mind HyperSquad organ:
- ``fractalpus.frontier.hypersquad``
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_MOD_AIMD = "fractalpus.frontier.hypersquad.aimd_governor"
_MOD_CRYSTALLIZER = "fractalpus.frontier.hypersquad.crystallizer_rung34"
_MOD_JAIL = "fractalpus.frontier.hypersquad.repo_sandbox_jail"
_MOD_LIAISONS = "fractalpus.frontier.hypersquad.specialist_liaisons"


def _load_aimd() -> Any:
    return importlib.import_module(_MOD_AIMD)


def _load_crystallizer() -> Any:
    return importlib.import_module(_MOD_CRYSTALLIZER)


def _load_jail() -> Any:
    return importlib.import_module(_MOD_JAIL)


def _load_liaisons() -> Any:
    return importlib.import_module(_MOD_LIAISONS)


def _load_json_input(raw: str | None) -> Any:
    """Parse inline JSON or a JSON file path safely across Linux and Windows."""
    if raw is None:
        return None
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(raw)
    try:
        candidate = Path(raw)
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    except OSError:
        pass
    return json.loads(raw)


def _emit(payload: dict[str, Any], *, as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _cmd_aimd_step(args: argparse.Namespace) -> int:
    mod = _load_aimd()
    data = _load_json_input(args.input_json) if args.input_json else {}
    if not isinstance(data, dict):
        data = {}

    initial_concurrency = int(data.get("initial_concurrency", args.initial_concurrency))
    additive_step = int(data.get("additive_step", args.additive_step))
    ram_ratio = float(data.get("ram_available_ratio", args.ram_available_ratio))
    cpu_ratio = float(data.get("cpu_load_ratio", args.cpu_load_ratio))
    http_429 = bool(data.get("http_429", args.http_429))
    retry_after = float(data.get("retry_after_seconds", args.retry_after_seconds))

    gov = mod.AIMDBackpressureGovernor(
        initial_concurrency=initial_concurrency,
        additive_step=additive_step,
    )
    decision = gov.step(
        mod.ResourceTelemetry(
            ram_available_ratio=ram_ratio,
            cpu_load_ratio=cpu_ratio,
            http_429=http_429,
            retry_after_seconds=retry_after,
        )
    )
    _emit({"ok": True, "decision": decision.to_dict()}, as_json=True)
    return 0


def _cmd_benchmark_1000(args: argparse.Namespace) -> int:
    mod = _load_aimd()
    receipt = mod.run_1000_mind_benchmark(
        total_minds=int(args.total_minds),
        initial_concurrency=int(args.initial_concurrency),
        additive_step=int(args.additive_step),
    )
    ok = (
        receipt.total_spawned == int(args.total_minds)
        and receipt.total_dissolved == int(args.total_minds)
        and receipt.leaked_handles == 0
    )
    _emit({"ok": ok, "benchmark": receipt.to_dict()}, as_json=True)
    return 0 if ok else 1


def _cmd_crystallize(args: argparse.Namespace) -> int:
    mod = _load_crystallizer()
    data = _load_json_input(args.input_json) if args.input_json else {}
    if not isinstance(data, dict):
        _emit({"ok": False, "error": "input_json must be a JSON object"}, as_json=True)
        return 1

    workflow_id = str(data.get("workflow_id", "wf-default"))
    steps = list(data.get("steps", ["inspect", "patch", "verify"]))
    observations = int(data.get("observations", 3))
    template_schema = dict(data.get("template_schema", {"inputs": ["target"], "deterministic": True}))
    canary_cfg = dict(data.get("canary", {}))
    do_rollback = bool(data.get("rollback", False))

    engine = mod.CrystallizerEngine(recurrence_threshold=int(data.get("recurrence_threshold", 3)))
    verdict = None
    for _ in range(max(1, observations)):
        verdict = engine.observe(workflow_id, steps)

    param_verdict = engine.parameterize(workflow_id, template_schema=template_schema)
    canary = mod.ShadowCanaryResult(
        total_runs=int(canary_cfg.get("total_runs", 20)),
        passed_runs=int(canary_cfg.get("passed_runs", 20)),
        baseline_pass_rate=float(canary_cfg.get("baseline_pass_rate", 0.95)),
        min_pass_rate=float(canary_cfg.get("min_pass_rate", 0.95)),
        verified=bool(canary_cfg.get("verified", True)),
    )
    grad_verdict = engine.graduate_to_rung4(workflow_id, canary)
    rollback_receipt = None
    if do_rollback and grad_verdict.promoted:
        rollback_receipt = engine.rollback(workflow_id, reason="requested_rollback").to_dict()

    payload: dict[str, Any] = {
        "ok": True,
        "observe": verdict.to_dict() if verdict is not None else None,
        "parameterize": param_verdict.to_dict(),
        "graduate_rung4": grad_verdict.to_dict(),
        "rollback": rollback_receipt,
    }
    _emit(payload, as_json=True)
    return 0


def _cmd_jail_check(args: argparse.Namespace) -> int:
    mod = _load_jail()
    data = _load_json_input(args.input_json) if args.input_json else {}
    if not isinstance(data, dict):
        data = {}

    repo_root = str(data.get("repo_root", args.repo_root))
    target_path = str(data.get("path", args.path))
    mode = str(data.get("mode", args.mode))
    allowed_prefixes = tuple(data.get("allowed_prefixes", ()))

    jail = mod.RepoSandboxJail(repo_root, allowed_prefixes=allowed_prefixes)
    verdict = jail.check_path(target_path, mode=mode)
    _emit({"ok": verdict.allowed, "verdict": verdict.to_dict()}, as_json=True)
    if args.fail_on_violation and not verdict.allowed:
        return 1
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    aimd_mod = _load_aimd()
    crys_mod = _load_crystallizer()
    liaison_mod = _load_liaisons()
    jail_mod = _load_jail()
    extra = _load_json_input(args.input_json) if args.input_json else {}
    if not isinstance(extra, dict):
        extra = {}

    violations: list[str] = []

    # 1. AIMD expansion + 429 halving + Retry-After cooldown
    now_ref = [100.0]
    gov = aimd_mod.AIMDBackpressureGovernor(
        initial_concurrency=64,
        additive_step=32,
        clock=lambda: now_ref[0],
    )
    for _ in range(8):
        now_ref[0] += 1.0
        gov.step(aimd_mod.ResourceTelemetry(ram_available_ratio=0.70, cpu_load_ratio=0.25))
    expanded_concurrency = gov.concurrency
    if expanded_concurrency <= 256:
        violations.append(f"aimd_failed_to_scale_past_256:{expanded_concurrency}")
    dec_429 = gov.step(
        aimd_mod.ResourceTelemetry(
            ram_available_ratio=0.70,
            cpu_load_ratio=0.25,
            http_429=True,
            retry_after_seconds=30.0,
        )
    )
    if dec_429.new_concurrency != expanded_concurrency // 2:
        violations.append("aimd_did_not_halve_on_429")

    # 2. Real 1,000-mind benchmark
    bench = aimd_mod.run_1000_mind_benchmark(total_minds=1000)
    if bench.total_spawned != 1000 or bench.total_dissolved != 1000 or bench.leaked_handles != 0:
        violations.append("benchmark_1000_leak_or_incomplete")

    # 3. 4-Rung Crystallizer promote, regression block, and N-1 rollback
    eng = crys_mod.CrystallizerEngine(recurrence_threshold=2)
    eng.observe("self-verify-wf", ["scan", "triage"])
    eng.observe("self-verify-wf", ["scan", "triage"])
    eng.parameterize("self-verify-wf", template_schema={"inputs": ["repo"]})
    blocked = eng.graduate_to_rung4(
        "self-verify-wf",
        crys_mod.ShadowCanaryResult(total_runs=20, passed_runs=15, baseline_pass_rate=0.95),
    )
    if blocked.promoted:
        violations.append("crystallizer_failed_to_block_regression")
    promoted = eng.graduate_to_rung4(
        "self-verify-wf",
        crys_mod.ShadowCanaryResult(total_runs=20, passed_runs=20, baseline_pass_rate=0.95),
    )
    if not promoted.promoted or promoted.current_rung != 4:
        violations.append("crystallizer_failed_valid_rung4_promotion")
    rb = eng.rollback("self-verify-wf", reason="self_verify_rollback")
    if rb.restored_rung != 3:
        violations.append("crystallizer_rollback_did_not_restore_rung3")

    # 4. SpecialistLiaison trio
    pr_v = liaison_mod.PRForensicsLiaison().analyze(
        changed_files=["fractalpus/security/jail.py"],
        diff_lines_changed=300,
    )
    if pr_v.risk_level != "high" or not pr_v.coverage_gaps:
        violations.append("pr_forensics_failed_high_risk_detection")
    disc_v = liaison_mod.DiscrepancyAuditor().audit(
        claimed={"exit_codes": {"pytest": 0}},
        observed={"exit_codes": {"pytest": 1}},
    )
    if disc_v.verified or disc_v.overclaim_count < 1:
        violations.append("discrepancy_auditor_missed_overclaim")
    cve_v = liaison_mod.CVETriageMind().triage(
        manifest={"requests": "2.28.0", "unusedpkg": "1.0.0"},
        advisories=[
            {"cve_id": "CVE-2026-0001", "package": "requests", "severity": "critical"},
            {"cve_id": "CVE-2026-0002", "package": "unusedpkg", "severity": "critical"},
        ],
        reachable_packages={"requests"},
    )
    if len(cve_v.items) != 2 or cve_v.items[0].package != "requests":
        violations.append("cve_triage_reachability_ordering_failed")

    # 5. RepoSandboxJail
    with tempfile.TemporaryDirectory() as tmp_dir:
        jail = jail_mod.RepoSandboxJail(tmp_dir)
        v_trav = jail.check_path("../escape.txt", mode="write")
        v_env = jail.check_path(".env", mode="read")
        v_ok = jail.check_path("src/app.py", mode="write")
        if v_trav.allowed or v_env.allowed or not v_ok.allowed:
            violations.append("repo_sandbox_jail_boundary_check_failed")

    ok = len(violations) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "violations": violations,
        "input_keys": sorted(extra.keys()),
        "checks": {
            "aimd_expanded_concurrency": expanded_concurrency,
            "aimd_halved_concurrency": dec_429.new_concurrency,
            "benchmark_1000": bench.to_dict(),
            "crystallizer_rollback_restored_rung": rb.restored_rung,
            "pr_forensics_risk_level": pr_v.risk_level,
            "discrepancy_overclaim_count": disc_v.overclaim_count,
            "cve_top_priority": cve_v.items[0].priority if cve_v.items else "",
        },
    }
    _emit(payload, as_json=bool(args.json))
    if args.fail_on_violation and not ok:
        return 1
    return 0


def cmd_frontier_hypersquad(args: argparse.Namespace) -> int:
    sub = getattr(args, "hs_subcommand", None)
    if sub == "aimd-step":
        return _cmd_aimd_step(args)
    if sub == "benchmark-1000":
        return _cmd_benchmark_1000(args)
    if sub == "crystallize":
        return _cmd_crystallize(args)
    if sub == "jail-check":
        return _cmd_jail_check(args)
    if sub == "verify":
        return _cmd_verify(args)
    print("Usage: fractalpus frontier-hypersquad {aimd-step,benchmark-1000,crystallize,jail-check,verify}", file=sys.stderr)
    return 2


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "frontier-hypersquad",
        help="Wave-4B #9 Post-Agent 1,000-Mind HyperSquad CLI",
    )
    sub = parser.add_subparsers(dest="hs_subcommand")

    p_aimd = sub.add_parser("aimd-step", help="Evaluate one AIMD backpressure governor step")
    p_aimd.add_argument("--input-json", default=None)
    p_aimd.add_argument("--initial-concurrency", type=int, default=8)
    p_aimd.add_argument("--additive-step", type=int, default=4)
    p_aimd.add_argument("--ram-available-ratio", type=float, default=0.70)
    p_aimd.add_argument("--cpu-load-ratio", type=float, default=0.30)
    p_aimd.add_argument("--http-429", action="store_true")
    p_aimd.add_argument("--retry-after-seconds", type=float, default=0.0)
    p_aimd.set_defaults(func=cmd_frontier_hypersquad)

    p_bench = sub.add_parser("benchmark-1000", help="Run the 1,000-ephemeral-mind benchmark")
    p_bench.add_argument("--total-minds", type=int, default=1000)
    p_bench.add_argument("--initial-concurrency", type=int, default=8)
    p_bench.add_argument("--additive-step", type=int, default=4)
    p_bench.set_defaults(func=cmd_frontier_hypersquad)

    p_crys = sub.add_parser("crystallize", help="Evaluate/promote/rollback a workflow across Rungs 1..4")
    p_crys.add_argument("--input-json", default=None)
    p_crys.set_defaults(func=cmd_frontier_hypersquad)

    p_jail = sub.add_parser("jail-check", help="Check a path against RepoSandboxJail")
    p_jail.add_argument("--input-json", default=None)
    p_jail.add_argument("--repo-root", default=".")
    p_jail.add_argument("--path", default="")
    p_jail.add_argument("--mode", default="write")
    p_jail.add_argument("--fail-on-violation", action="store_true")
    p_jail.set_defaults(func=cmd_frontier_hypersquad)

    p_verify = sub.add_parser("verify", help="Run end-to-end HyperSquad live self-verification")
    p_verify.add_argument("--json", action="store_true")
    p_verify.add_argument("--fail-on-violation", action="store_true")
    p_verify.add_argument("--input-json", default=None)
    p_verify.set_defaults(func=cmd_frontier_hypersquad)

    parser.set_defaults(func=cmd_frontier_hypersquad)
    return parser


COMMAND_SPEC = CommandSpec(
    name="frontier-hypersquad",
    help="Wave-4B #9 Post-Agent 1,000-Mind HyperSquad CLI",
    register_parser=register_parser,
    handler=cmd_frontier_hypersquad,
    group="frontier",
)
