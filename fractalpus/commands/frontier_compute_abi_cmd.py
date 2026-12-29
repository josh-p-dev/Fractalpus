"""Cellular CLI command: ``fractalpus frontier-compute-abi``.

Provides lazy-loaded CLI access to the Wave-4B SovereignKernelABI dual-native
compute substrate (`fractalpus.frontier.compute_kernel_abi`).
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_MOD_ABI = "fractalpus.frontier.compute_kernel_abi"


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
        print(f"frontier-compute-abi error ({err_type}): {err_msg}", file=sys.stderr)


def _lazy_import_abi() -> Any:
    return importlib.import_module(_MOD_ABI)


def _load_input_json(raw: str | None) -> dict[str, Any] | None:
    """Cross-OS safe loader for inline JSON or file path.

    Checks inline JSON prefix BEFORE touching the filesystem so >300-char inline
    JSON never triggers Linux ENAMETOOLONG or Windows OSError.
    """
    if raw is None:
        return None
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError("--input-json must decode to a JSON object")
        return parsed
    try:
        path = Path(raw)
        if path.is_file():
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("--input-json file must decode to a JSON object")
            return parsed
    except OSError as exc:
        raise ValueError(f"Unable to read --input-json path: {exc}") from exc
    raise ValueError("Invalid --input-json: expected inline JSON object or existing file path")


def _run_verify_suite(mod: Any, workloads: dict[str, Any] | None) -> dict[str, Any]:
    """Run live self-verification of symbol verification, parity, edge cases, and gating."""
    abi = mod.SovereignKernelABI()
    checks: dict[str, Any] = {}
    violations: list[str] = []

    # 1. Fail-closed symbol verification on missing library
    missing_receipt = mod.verify_symbols("nonexistent_sovereign_kernel_lib_9999.so")
    sym_fail_closed = (not missing_receipt.verified) and (len(missing_receipt.missing_symbols) == 4)
    checks["symbol_verification_fail_closed"] = {
        "ok": sym_fail_closed,
        "missing_count": len(missing_receipt.missing_symbols),
    }
    if not sym_fail_closed:
        violations.append("symbol_verification_did_not_fail_closed")

    # 2. Honest backend provenance (never native_c_abi when symbol verification failed)
    probe_dict = abi.probe_receipt.to_dict()
    honest_prov = (
        probe_dict["backend"] != "native_c_abi"
        or bool(probe_dict["symbol_verification"]["verified"])
    )
    checks["honest_backend_provenance"] = {
        "ok": honest_prov,
        "backend": probe_dict["backend"],
    }
    if not honest_prov:
        violations.append("fabricated_native_c_abi_provenance")

    # 3. Differential parity across all 4 kernels
    parity = abi.check_parity(workloads=workloads)
    checks["differential_parity"] = parity
    if not parity["ok"]:
        violations.append(f"differential_parity_failed:max_abs_err={parity['max_abs_err']}")

    # 4. Hostile edge cases (empty graph, zero-norm cosine, extreme brier, NaN rejection)
    edge_ok = True
    try:
        assert abi.ppr_step_f64([]) == []
        assert abi.batch_cosine_f64([0.0, 0.0], [[1.0, 2.0]]) == [0.0]
        b_res = abi.brier_evalue_f64([0.0, 1.0], [0, 1])
        assert b_res["brier_score"] == 0.0
        assert abi.fast_pattern_scan_u8(b"", [b"abc"]) == []
        nan_rejected = False
        try:
            abi.batch_cosine_f64([float("nan")], [[1.0]])
        except ValueError:
            nan_rejected = True
        if not nan_rejected:
            edge_ok = False
    except (AssertionError, ValueError, TypeError, RuntimeError):
        edge_ok = False
    checks["hostile_edge_cases"] = {"ok": edge_ok}
    if not edge_ok:
        violations.append("hostile_edge_cases_failed")

    # 5. Benchmark-gated promotion rejects inaccurate & slow candidates
    scalar = mod.ScalarReferenceBackend()

    class _InaccurateCandidate(mod.ScalarReferenceBackend):
        backend_kind = "inaccurate_candidate"

        def batch_cosine_f64(self, query: Any, candidates: Any) -> list[float]:
            res = super().batch_cosine_f64(query, candidates)
            return [v + 0.25 for v in res]

    class _SlowCandidate(mod.ScalarReferenceBackend):
        backend_kind = "slow_candidate"

        def ppr_step_f64(self, *args: Any, **kwargs: Any) -> list[float]:
            time.sleep(0.003)
            return super().ppr_step_f64(*args, **kwargs)

    inacc_gate = abi.benchmark_and_gate(candidate=_InaccurateCandidate(), workloads=workloads, iterations=1)
    slow_gate = abi.benchmark_and_gate(candidate=_SlowCandidate(), workloads=workloads, iterations=1)
    gate_ok = (
        (not inacc_gate.promoted)
        and (inacc_gate.selected_backend == scalar.backend_kind)
        and (not slow_gate.promoted)
        and (slow_gate.selected_backend == scalar.backend_kind)
    )
    checks["benchmark_gate_rejections"] = {
        "ok": gate_ok,
        "inaccurate_rejected": not inacc_gate.promoted,
        "slow_rejected": not slow_gate.promoted,
    }
    if not gate_ok:
        violations.append("benchmark_gate_failed_to_reject_bad_candidate")

    return {
        "ok": len(violations) == 0,
        "abi_version": mod.ABI_VERSION,
        "backend": abi.probe_receipt.backend,
        "violations": violations,
        "checks": checks,
    }


def cmd_frontier_compute_abi(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = getattr(args, "fcabi_cmd", None)
    try:
        mod = _lazy_import_abi()
        if subcmd == "probe":
            abi = mod.SovereignKernelABI(lib_path=getattr(args, "lib_path", None))
            payload = {"ok": True, "probe": abi.probe_receipt.to_dict()}
            _emit(payload, as_json=as_json)
            return 0

        workloads = _load_input_json(getattr(args, "input_json", None))
        if subcmd == "parity-check":
            abi = mod.SovereignKernelABI()
            parity = abi.check_parity(workloads=workloads)
            _emit(parity, as_json=as_json)
            return 0 if parity["ok"] else 1

        if subcmd == "benchmark":
            abi = mod.SovereignKernelABI()
            receipt = abi.benchmark_and_gate(
                workloads=workloads,
                iterations=int(getattr(args, "iterations", 5)),
            )
            payload = {"ok": True, "benchmark": receipt.to_dict()}
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "verify":
            result = _run_verify_suite(mod, workloads)
            _emit(result, as_json=as_json)
            if getattr(args, "fail_on_violation", False) and not result["ok"]:
                return 1
            return 0

        _emit_error({"ok": False, "error_type": "UsageError", "error": f"Unknown subcommand: {subcmd}"}, as_json=as_json)
        return 1
    except (ValueError, TypeError, OSError, RuntimeError, ImportError, json.JSONDecodeError) as exc:
        _emit_error({"ok": False, "error_type": type(exc).__name__, "error": str(exc)}, as_json=as_json)
        return 1


def register_parser(subparsers: argparse._SubParsersAction[Any]) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-compute-abi",
        help="SovereignKernelABI benchmark-gated dual-native SIMD/GPU/PPR compute substrate",
    )
    p_root.set_defaults(func=cmd_frontier_compute_abi, fcabi_cmd="probe")
    sub = p_root.add_subparsers(dest="fcabi_cmd")

    p_probe = sub.add_parser("probe", help="Probe available compute backends and verify C-ABI symbols.")
    p_probe.add_argument("--lib-path", default=None, help="Optional explicit native shared library path.")
    p_probe.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_probe.set_defaults(func=cmd_frontier_compute_abi, fcabi_cmd="probe")

    p_parity = sub.add_parser("parity-check", help="Run differential parity across all 4 compute kernels.")
    p_parity.add_argument("--input-json", default=None, help="Optional inline JSON or file path with custom workloads.")
    p_parity.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_parity.set_defaults(func=cmd_frontier_compute_abi, fcabi_cmd="parity-check")

    p_bench = sub.add_parser("benchmark", help="Run benchmark-gated promotion against scalar reference.")
    p_bench.add_argument("--input-json", default=None, help="Optional inline JSON or file path with custom workloads.")
    p_bench.add_argument("--iterations", type=int, default=5, help="Number of benchmark iterations (default: 5).")
    p_bench.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_bench.set_defaults(func=cmd_frontier_compute_abi, fcabi_cmd="benchmark")

    p_verify = sub.add_parser("verify", help="Run full live SovereignKernelABI self-verification suite.")
    p_verify.add_argument("--input-json", default=None, help="Optional inline JSON or file path with custom workloads.")
    p_verify.add_argument("--fail-on-violation", action="store_true", help="Exit 1 if any verification check fails.")
    p_verify.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_verify.set_defaults(func=cmd_frontier_compute_abi, fcabi_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-compute-abi",
    help="SovereignKernelABI benchmark-gated dual-native SIMD/GPU/PPR compute substrate",
    register_parser=register_parser,
    handler=cmd_frontier_compute_abi,
    group="frontier",
)
