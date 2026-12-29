"""Cellular CLI command: ``fractalpus frontier-conformal-voi``."""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import importlib.util
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Callable

from fractalpus.commands import CommandSpec

_ORGAN_ID = "frontier_conformal_voi"
_CONSUMER_ID = "commands.frontier_conformal_voi_cmd"

_UNIFIED_HELP = """\
usage: fractalpus frontier-conformal-voi <subcommand> [options]

Online conformal risk control (CRC), GRAPA e-value drift detection, and
Value-of-Information (VoI) active experiment design.

subcommands:
  calibrate-online   Run online conformal CRC updates and calibrate a probability
                     (exit 0 within null, 1 GRAPA drift alarm, 2 error).
  evalue-check       Evaluate a sequence of losses with GRAPA e-process
                     (exit 0 within null, 1 alarm triggered, 2 error).
  design-experiment  Preview or simulate a sequential VoI experiment plan
                     (exit 0 ok, 2 error).
  verify             Run the 4-check live verification crucible
                     (exit 0 all pass, 1 violation, 2 error).
  status             Report peer module and CLI cell availability (exit 0 ok).

Run `fractalpus frontier-conformal-voi <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Online conformal risk control, GRAPA e-value checks, and VoI experiment design."
)


class _FrontierConformalVoIArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass whose ``.error()`` writes to stderr and exits 2."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


# ---------------------------------------------------------------------------
# Serialization & defensive field access helpers
# ---------------------------------------------------------------------------


def _to_serializable(obj: Any) -> Any:
    """Convert dataclasses, objects with ``.to_dict()``, and containers to JSON-safe values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_serializable(obj.to_dict())
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: _to_serializable(getattr(obj, f.name))
            for f in dataclasses.fields(obj)
        }
    if isinstance(obj, dict):
        return {str(k): _to_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_serializable(item) for item in obj]
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from either a dict or an attribute-bearing object."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _emit_json(payload: Any) -> None:
    print(json.dumps(_to_serializable(payload), indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Lazy peer imports (never imported at module top level)
# ---------------------------------------------------------------------------


def _lazy_import_crc() -> tuple[Any, Any]:
    mod = importlib.import_module("fractalpus.epistemic_calibration.online_conformal_crc")
    return mod.OnlineConformalCRC, mod.GRAPAEProcess


def _lazy_import_voi() -> tuple[Any, Any, Any]:
    mod = importlib.import_module("fractalpus.voi_planner.active_experiment_designer")
    return mod.ActiveExperimentDesigner, mod.VerificationProbe, mod.DEFAULT_PROBE_MENU


def _lazy_import_envelope() -> Callable[..., tuple[dict[str, Any], dict[str, Any]]]:
    mod = importlib.import_module("fractalpus.epistemic_calibration.verifier_brier_engine")
    return mod.build_decision_envelope


def _lazy_import_emitter() -> Callable[..., Any]:
    mod = importlib.import_module("fractalpus.octopus_ledger.emitter")
    return mod.record_organ_activation


def _emit_organ_envelope(
    *,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    detail: dict[str, Any],
    ops_dir: str | None,
    effective: bool = True,
    provenance: str = "live_execution",
) -> dict[str, Any] | None:
    """Build DecisionContractV1/DecisionEffectV1 and record organ activation."""
    build_decision_envelope = _lazy_import_envelope()
    record_organ_activation = _lazy_import_emitter()
    decision_contract, decision_effect = build_decision_envelope(
        _ORGAN_ID,
        _CONSUMER_ID,
        activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        provenance=provenance,
        effective=effective,
    )
    return record_organ_activation(
        _ORGAN_ID,
        phase="runtime",
        invoked=True,
        effective=effective,
        ops_dir=ops_dir,
        provenance=provenance,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Strict input validation & parsing helpers
# ---------------------------------------------------------------------------


def _validate_finite_float(
    name: str,
    value: Any,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    min_exclusive: bool = False,
    max_exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(vf):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    if min_value is not None:
        if min_exclusive and not (vf > min_value):
            raise ValueError(f"{name} must be > {min_value}, got {vf!r}.")
        if not min_exclusive and vf < min_value:
            raise ValueError(f"{name} must be >= {min_value}, got {vf!r}.")
    if max_value is not None:
        if max_exclusive and not (vf < max_value):
            raise ValueError(f"{name} must be < {max_value}, got {vf!r}.")
        if not max_exclusive and vf > max_value:
            raise ValueError(f"{name} must be <= {max_value}, got {vf!r}.")
    return vf


def _parse_float_csv(raw: str, name: str) -> list[float]:
    stripped = raw.strip()
    if not stripped:
        raise ValueError(f"{name} must be a non-empty comma-separated list of numbers.")
    values: list[float] = []
    for idx, token in enumerate(stripped.split(",")):
        tok = token.strip()
        if not tok:
            raise ValueError(f"{name}[{idx}] is empty.")
        try:
            parsed = float(tok)
        except ValueError as exc:
            raise ValueError(f"{name}[{idx}] is not a valid float: {tok!r}.") from exc
        values.append(_validate_finite_float(f"{name}[{idx}]", parsed))
    return values


def _read_json_source(source: str) -> Any:
    if source == "-":
        raw = sys.stdin.read()
    else:
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(f"JSON input file not found: {source}")
        raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        raise ValueError(f"JSON input is empty: {source}")
    return json.loads(raw)


def _load_loss_observations(
    *,
    losses_arg: str | None,
    propensities_arg: str | None,
    input_json_arg: str | None,
    domain: str,
    prob: float,
) -> tuple[list[tuple[float, float, bool]], str, float]:
    """Parse and validate (loss, propensity, observed) tuples from CLI flags or JSON."""
    if input_json_arg is not None and losses_arg is not None:
        raise ValueError("Provide either --input-json or --losses, not both.")

    resolved_domain = domain
    resolved_prob = prob
    observations: list[tuple[float, float, bool]] = []

    if input_json_arg is not None:
        data = _read_json_source(input_json_arg)
        if isinstance(data, dict):
            if "domain" in data and data["domain"] is not None:
                if not isinstance(data["domain"], str) or not data["domain"].strip():
                    raise ValueError("input JSON 'domain' must be a non-empty string.")
                resolved_domain = data["domain"].strip()
            if "prob" in data and data["prob"] is not None:
                resolved_prob = _validate_finite_float(
                    "prob", data["prob"], min_value=0.0, max_value=1.0
                )
            raw_losses = data.get("losses")
            if not isinstance(raw_losses, list) or not raw_losses:
                raise ValueError("input JSON object must contain a non-empty 'losses' list.")
            raw_props = data.get("propensities")
            if raw_props is not None:
                if not isinstance(raw_props, list) or len(raw_props) != len(raw_losses):
                    raise ValueError(
                        "'propensities' must be a list with the same length as 'losses'."
                    )
            raw_obs = data.get("observed")
            if raw_obs is not None:
                if not isinstance(raw_obs, list) or len(raw_obs) != len(raw_losses):
                    raise ValueError(
                        "'observed' must be a list with the same length as 'losses'."
                    )
            for idx, item in enumerate(raw_losses):
                if isinstance(item, dict):
                    loss = _validate_finite_float(
                        f"losses[{idx}].loss", item.get("loss"), min_value=0.0, max_value=1.0
                    )
                    prop_raw = item.get("propensity", 1.0)
                    obs_raw = item.get("observed", True)
                else:
                    loss = _validate_finite_float(
                        f"losses[{idx}]", item, min_value=0.0, max_value=1.0
                    )
                    prop_raw = raw_props[idx] if raw_props is not None else 1.0
                    obs_raw = raw_obs[idx] if raw_obs is not None else True
                prop = _validate_finite_float(
                    f"propensities[{idx}]",
                    prop_raw,
                    min_value=0.0,
                    max_value=1.0,
                    min_exclusive=True,
                )
                if not isinstance(obs_raw, bool):
                    raise ValueError(f"observed[{idx}] must be a boolean, got {obs_raw!r}.")
                observations.append((loss, prop, obs_raw))
        elif isinstance(data, list):
            if not data:
                raise ValueError("input JSON list must be non-empty.")
            for idx, item in enumerate(data):
                if isinstance(item, dict):
                    if "loss" not in item:
                        raise ValueError(f"item[{idx}] missing required 'loss' field.")
                    loss = _validate_finite_float(
                        f"item[{idx}].loss", item["loss"], min_value=0.0, max_value=1.0
                    )
                    prop = _validate_finite_float(
                        f"item[{idx}].propensity",
                        item.get("propensity", 1.0),
                        min_value=0.0,
                        max_value=1.0,
                        min_exclusive=True,
                    )
                    obs_raw = item.get("observed", True)
                    if not isinstance(obs_raw, bool):
                        raise ValueError(
                            f"item[{idx}].observed must be a boolean, got {obs_raw!r}."
                        )
                    observations.append((loss, prop, obs_raw))
                else:
                    loss = _validate_finite_float(
                        f"item[{idx}]", item, min_value=0.0, max_value=1.0
                    )
                    observations.append((loss, 1.0, True))
        else:
            raise ValueError(
                "input JSON must be a list of loss floats, a list of objects, or a dict."
            )
        if propensities_arg is not None:
            cli_props = _parse_float_csv(propensities_arg, "--propensities")
            if len(cli_props) != len(observations):
                raise ValueError(
                    f"--propensities length ({len(cli_props)}) must match losses length ({len(observations)})."
                )
            observations = [
                (
                    loss,
                    _validate_finite_float(
                        f"--propensities[{idx}]",
                        p,
                        min_value=0.0,
                        max_value=1.0,
                        min_exclusive=True,
                    ),
                    obs,
                )
                for idx, ((loss, _, obs), p) in enumerate(zip(observations, cli_props))
            ]
    elif losses_arg is not None:
        raw_loss_vals = _parse_float_csv(losses_arg, "--losses")
        if propensities_arg is not None:
            raw_prop_vals = _parse_float_csv(propensities_arg, "--propensities")
            if len(raw_prop_vals) != len(raw_loss_vals):
                raise ValueError(
                    f"--propensities length ({len(raw_prop_vals)}) must match --losses length ({len(raw_loss_vals)})."
                )
        else:
            raw_prop_vals = [1.0] * len(raw_loss_vals)
        for idx, (loss_v, prop_v) in enumerate(zip(raw_loss_vals, raw_prop_vals)):
            loss = _validate_finite_float(
                f"--losses[{idx}]", loss_v, min_value=0.0, max_value=1.0
            )
            prop = _validate_finite_float(
                f"--propensities[{idx}]",
                prop_v,
                min_value=0.0,
                max_value=1.0,
                min_exclusive=True,
            )
            observations.append((loss, prop, True))
    else:
        raise ValueError("Provide either --losses or --input-json.")

    if not observations:
        raise ValueError("At least one loss observation is required.")
    return observations, resolved_domain, resolved_prob


def _load_probes_from_json(path_str: str, probe_cls: Any) -> list[Any]:
    data = _read_json_source(path_str)
    if isinstance(data, dict):
        items = data.get("probes")
    else:
        items = data
    if not isinstance(items, list) or not items:
        raise ValueError("--probes-json must contain a non-empty list of probe definitions.")
    probes: list[Any] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"probes[{idx}] must be a JSON object.")
        probe_id = item.get("probe_id")
        if not isinstance(probe_id, str) or not probe_id.strip():
            raise ValueError(f"probes[{idx}].probe_id must be a non-empty string.")
        cost_usd = _validate_finite_float(
            f"probes[{idx}].cost_usd", item.get("cost_usd"), min_value=0.0
        )
        latency_ms = _validate_finite_float(
            f"probes[{idx}].latency_ms", item.get("latency_ms", 0.0), min_value=0.0
        )
        sensitivity = _validate_finite_float(
            f"probes[{idx}].sensitivity", item.get("sensitivity"), min_value=0.0, max_value=1.0
        )
        specificity = _validate_finite_float(
            f"probes[{idx}].specificity", item.get("specificity"), min_value=0.0, max_value=1.0
        )
        domain = str(item.get("domain", "verification")).strip() or "verification"
        probes.append(
            probe_cls(
                probe_id=probe_id.strip(),
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                sensitivity=sensitivity,
                specificity=specificity,
                domain=domain,
            )
        )
    return probes


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_calibrate_online(argv: list[str]) -> int:
    parser = _FrontierConformalVoIArgumentParser(
        prog="fractalpus frontier-conformal-voi calibrate-online",
        description=(
            "Feed observed losses through OnlineConformalCRC and calibrate a raw probability. "
            "Exit codes: 0=within null, 1=GRAPA drift alarm, 2=error."
        ),
    )
    parser.add_argument("--domain", default="routing", help="Calibration domain stratum.")
    parser.add_argument("--losses", default=None, help="Comma-separated losses in [0, 1].")
    parser.add_argument(
        "--propensities",
        default=None,
        help="Optional comma-separated propensities in (0, 1] matching --losses length.",
    )
    parser.add_argument(
        "--input-json",
        default=None,
        help="Optional JSON file path or '-' for stdin.",
    )
    parser.add_argument("--alpha", type=float, default=0.1, help="Target risk level in (0, 1).")
    parser.add_argument("--delta", type=float, default=0.05, help="Type-I error budget in (0, 1).")
    parser.add_argument("--gamma", type=float, default=0.05, help="CRC learning rate in (0, 1).")
    parser.add_argument(
        "--prob",
        type=float,
        default=0.75,
        help="Raw probability to calibrate in [0, 1] (default: 0.75).",
    )
    parser.add_argument(
        "--execution-kind",
        default="caller_supplied_prob",
        help="Execution kind label passed to calibrate_jev_outcome.",
    )
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    alpha = _validate_finite_float("--alpha", args.alpha, min_value=0.0, max_value=1.0, min_exclusive=True, max_exclusive=True)
    delta = _validate_finite_float("--delta", args.delta, min_value=0.0, max_value=1.0, min_exclusive=True, max_exclusive=True)
    gamma = _validate_finite_float("--gamma", args.gamma, min_value=0.0, max_value=1.0, min_exclusive=True, max_exclusive=True)
    prob = _validate_finite_float("--prob", args.prob, min_value=0.0, max_value=1.0)
    domain_arg = str(args.domain or "").strip()
    if not domain_arg:
        raise ValueError("--domain must be a non-empty string.")

    observations, domain, raw_prob = _load_loss_observations(
        losses_arg=args.losses,
        propensities_arg=args.propensities,
        input_json_arg=args.input_json,
        domain=domain_arg,
        prob=prob,
    )

    online_crc_cls, _ = _lazy_import_crc()
    crc = online_crc_cls(alpha=alpha, delta=delta, gamma=gamma)

    step_receipts: list[dict[str, Any]] = []
    alarm_triggered = False
    for loss, propensity, observed in observations:
        receipt = crc.update(domain, loss, propensity=propensity, observed=observed)
        serialized = _to_serializable(receipt)
        step_receipts.append(serialized)
        if bool(_get_field(receipt, "alarm_triggered", False)):
            alarm_triggered = True

    decision = crc.calibrate_jev_outcome(
        raw_prob,
        domain=domain,
        execution_kind=str(args.execution_kind),
        consumer_id=_CONSUMER_ID,
        record_activation=False,
        ops_dir=args.ops_dir,
    )
    decision_dict = _to_serializable(decision)
    stratum = _to_serializable(crc.get_stratum(domain))
    summary = _to_serializable(crc.status_summary())
    regime_receipts = _to_serializable(list(getattr(crc, "regime_receipts", []) or []))
    if regime_receipts and not alarm_triggered:
        alarm_triggered = any(
            bool(_get_field(r, "alarm_triggered", True)) for r in regime_receipts
        )

    payload: dict[str, Any] = {
        "domain": domain,
        "alpha": alpha,
        "delta": delta,
        "gamma": gamma,
        "raw_prob": raw_prob,
        "step_count": len(step_receipts),
        "alarm_triggered": alarm_triggered,
        "decision": decision_dict,
        "stratum": stratum,
        "steps": step_receipts,
        "regime_receipts": regime_receipts,
        "status_summary": summary,
    }

    tau_after = _get_field(stratum, "tau", _get_field(decision_dict, "tau"))
    _emit_organ_envelope(
        activation_mechanism="calibrate-online",
        before={"raw_prob": raw_prob, "domain": domain, "steps": 0},
        after={
            "calibrated_decision": decision_dict,
            "tau": tau_after,
            "alarm_triggered": alarm_triggered,
            "steps": len(step_receipts),
        },
        receipt_id=f"crc-online-{domain}-{len(step_receipts)}",
        detail={
            "subcommand": "calibrate-online",
            "domain": domain,
            "step_count": len(step_receipts),
            "alarm_triggered": alarm_triggered,
            "alpha": alpha,
            "delta": delta,
            "gamma": gamma,
        },
        ops_dir=args.ops_dir,
        effective=True,
    )

    if args.as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-conformal-voi calibrate-online: domain={domain} "
            f"steps={len(step_receipts)} alarm_triggered={alarm_triggered} "
            f"raw_prob={raw_prob:.4f}"
        )
        if tau_after is not None:
            print(f"  tau={tau_after}")
    return 1 if alarm_triggered else 0


def _cmd_evalue_check(argv: list[str]) -> int:
    parser = _FrontierConformalVoIArgumentParser(
        prog="fractalpus frontier-conformal-voi evalue-check",
        description=(
            "Evaluate observed losses with a GRAPA e-process. "
            "Exit codes: 0=within null, 1=alarm triggered, 2=error."
        ),
    )
    parser.add_argument("--losses", default=None, help="Comma-separated losses in [0, 1].")
    parser.add_argument("--input-json", default=None, help="Optional JSON file path or '-' for stdin.")
    parser.add_argument(
        "--propensities",
        default=None,
        help="Optional comma-separated propensities in (0, 1] matching --losses length.",
    )
    parser.add_argument("--domain", default="default", help="Domain label (default: default).")
    parser.add_argument("--alpha", type=float, default=0.1, help="Null risk threshold in (0, 1).")
    parser.add_argument("--delta", type=float, default=0.05, help="Type-I error budget in (0, 1).")
    parser.add_argument(
        "--lambda-max",
        type=float,
        default=0.5,
        help="Maximum predictable betting fraction in (0, 1] (default: 0.5).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    alpha = _validate_finite_float("--alpha", args.alpha, min_value=0.0, max_value=1.0, min_exclusive=True, max_exclusive=True)
    delta = _validate_finite_float("--delta", args.delta, min_value=0.0, max_value=1.0, min_exclusive=True, max_exclusive=True)
    lambda_max = _validate_finite_float(
        "--lambda-max", args.lambda_max, min_value=0.0, max_value=1.0, min_exclusive=True
    )
    domain_arg = str(args.domain or "").strip()
    if not domain_arg:
        raise ValueError("--domain must be a non-empty string.")

    observations, domain, _ = _load_loss_observations(
        losses_arg=args.losses,
        propensities_arg=args.propensities,
        input_json_arg=args.input_json,
        domain=domain_arg,
        prob=0.5,
    )

    _, grapa_cls = _lazy_import_crc()
    proc = grapa_cls(alpha=alpha, delta=delta, lambda_max=lambda_max, domain=domain)

    steps: list[dict[str, Any]] = []
    alarm_triggered = False
    for loss, propensity, observed in observations:
        receipt = proc.update(loss, propensity=propensity, observed=observed)
        steps.append(_to_serializable(receipt))
        if bool(_get_field(receipt, "alarm_triggered", False)):
            alarm_triggered = True

    snap = _to_serializable(proc.snapshot())
    log_wealth = float(_get_field(snap, "log_wealth", 0.0))
    threshold_log_wealth = float(
        _get_field(snap, "threshold_log_wealth", math.log(1.0 / delta))
    )
    e_value = float(_get_field(snap, "e_value", math.exp(min(log_wealth, 700.0))))
    alarm_triggered = bool(alarm_triggered or _get_field(snap, "alarm_triggered", False))
    step_count = int(_get_field(snap, "step_count", len(steps)))

    payload: dict[str, Any] = {
        "domain": domain,
        "alpha": alpha,
        "delta": delta,
        "lambda_max": lambda_max,
        "log_wealth": log_wealth,
        "e_value": e_value,
        "threshold_log_wealth": threshold_log_wealth,
        "alarm_triggered": alarm_triggered,
        "step_count": step_count,
        "steps": steps,
    }

    if args.as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-conformal-voi evalue-check: domain={domain} "
            f"steps={step_count} log_wealth={log_wealth:.4f} "
            f"threshold={threshold_log_wealth:.4f} e_value={e_value:.4f} "
            f"alarm_triggered={alarm_triggered}"
        )
    return 1 if alarm_triggered else 0


def _cmd_design_experiment(argv: list[str]) -> int:
    parser = _FrontierConformalVoIArgumentParser(
        prog="fractalpus frontier-conformal-voi design-experiment",
        description=(
            "Preview or simulate a sequential VoI verification experiment plan. "
            "Exit codes: 0=ok, 2=error."
        ),
    )
    parser.add_argument(
        "--risk-prob",
        type=float,
        required=True,
        help="Initial defect risk probability strictly in (0, 1).",
    )
    parser.add_argument(
        "--domain", default="verification", help="Domain stratum label (default: verification)."
    )
    parser.add_argument(
        "--criticality", type=float, default=1.0, help="Criticality multiplier > 0 (default: 1.0)."
    )
    parser.add_argument(
        "--irreversibility",
        type=float,
        default=1.0,
        help="Irreversibility multiplier > 0 (default: 1.0).",
    )
    parser.add_argument(
        "--failure-loss",
        type=float,
        default=100.0,
        help="Failure loss in USD > 0 (default: 100.0).",
    )
    parser.add_argument(
        "--probes-json",
        default=None,
        help="Optional path to custom probes JSON file.",
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="Simulate a latent defect draw and execute run_sequential_plan.",
    )
    parser.add_argument("--seed", type=int, default=42, help="RNG seed for --simulate (default: 42).")
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    risk_prob = _validate_finite_float(
        "--risk-prob",
        args.risk_prob,
        min_value=0.0,
        max_value=1.0,
        min_exclusive=True,
        max_exclusive=True,
    )
    criticality = _validate_finite_float(
        "--criticality", args.criticality, min_value=0.0, min_exclusive=True
    )
    irreversibility = _validate_finite_float(
        "--irreversibility", args.irreversibility, min_value=0.0, min_exclusive=True
    )
    failure_loss = _validate_finite_float(
        "--failure-loss", args.failure_loss, min_value=0.0, min_exclusive=True
    )
    domain = str(args.domain or "").strip()
    if not domain:
        raise ValueError("--domain must be a non-empty string.")

    designer_cls, probe_cls, default_probe_menu = _lazy_import_voi()
    probes = (
        _load_probes_from_json(args.probes_json, probe_cls)
        if args.probes_json is not None
        else default_probe_menu
    )

    designer = designer_cls(
        probes=probes,
        failure_loss_usd=failure_loss,
        criticality=criticality,
        irreversibility=irreversibility,
    )

    if args.simulate:
        rng = random.Random(args.seed)
        is_defect = rng.random() < risk_prob

        def observe_fn(probe: Any) -> bool:
            sens = float(_get_field(probe, "sensitivity", 0.5))
            spec = float(_get_field(probe, "specificity", 0.5))
            hit_prob = sens if is_defect else (1.0 - spec)
            return rng.random() < hit_prob

        receipt = designer.run_sequential_plan(
            risk_prob,
            observe_fn,
            domain=domain,
            record_activation=bool(args.ops_dir),
            ops_dir=args.ops_dir,
        )
        payload: dict[str, Any] = {
            "mode": "simulate",
            "domain": domain,
            "risk_prob": risk_prob,
            "seed": args.seed,
            "latent_is_defect": is_defect,
            "plan": _to_serializable(receipt),
        }
    else:
        preview = designer.design_plan_preview(risk_prob, domain=domain)
        payload = {
            "mode": "preview",
            "domain": domain,
            "risk_prob": risk_prob,
            "plan": _to_serializable(preview),
        }

    if args.as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-conformal-voi design-experiment: mode={payload['mode']} "
            f"domain={domain} risk_prob={risk_prob:.4f}"
        )
        if args.simulate:
            print(f"  latent_is_defect={payload['latent_is_defect']} seed={args.seed}")
        plan = payload["plan"]
        if isinstance(plan, dict):
            action = (
                plan.get("recommended_decision")
                or plan.get("final_action")
                or plan.get("recommended_action")
                or plan.get("action")
            )
            if action is not None:
                print(f"  action={action}")
    return 0


def _check_f_t_minus_1_no_lookahead(grapa_cls: Any) -> dict[str, Any]:
    """Verify predictable lambda depends strictly on past observations F_{t-1}."""
    proc_a = grapa_cls(alpha=0.1, delta=0.05, lambda_max=0.5, domain="lookahead_a")
    proc_b = grapa_cls(alpha=0.1, delta=0.05, lambda_max=0.5, domain="lookahead_b")
    prefix = [0.05, 0.08, 0.12, 0.20, 0.15]
    for loss in prefix:
        proc_a.update(loss, propensity=1.0, observed=True)
        proc_b.update(loss, propensity=1.0, observed=True)

    lam_a_before = float(proc_a.compute_predictable_lambda(propensity=1.0))
    lam_b_before = float(proc_b.compute_predictable_lambda(propensity=1.0))
    prefix_match = math.isclose(lam_a_before, lam_b_before, rel_tol=1e-12, abs_tol=1e-12)

    rec_a = proc_a.update(0.0, propensity=1.0, observed=True)
    rec_b = proc_b.update(1.0, propensity=1.0, observed=True)
    lam_a_used = float(_get_field(rec_a, "lambda_t", _get_field(rec_a, "predictable_lambda", lam_a_before)))
    lam_b_used = float(_get_field(rec_b, "lambda_t", _get_field(rec_b, "predictable_lambda", lam_b_before)))
    step_no_lookahead = math.isclose(lam_a_used, lam_b_used, rel_tol=1e-12, abs_tol=1e-12)

    passed = bool(prefix_match and step_no_lookahead)
    return {
        "name": "f_t_minus_1_no_lookahead",
        "passed": passed,
        "lam_a_before": lam_a_before,
        "lam_b_before": lam_b_before,
        "lam_a_used": lam_a_used,
        "lam_b_used": lam_b_used,
    }


def _check_ville_type1_bound(grapa_cls: Any, *, trials: int, seed: int) -> dict[str, Any]:
    """Monte Carlo null check: false alarm rate across trials must stay <= delta."""
    alpha = 0.1
    delta = 0.05
    horizon = 60
    rng = random.Random(seed)
    false_alarms = 0
    for idx in range(trials):
        proc = grapa_cls(alpha=alpha, delta=delta, lambda_max=0.5, domain=f"null_{idx}")
        triggered = False
        for _ in range(horizon):
            loss = 1.0 if rng.random() < alpha else 0.0
            rec = proc.update(loss, propensity=1.0, observed=True)
            if bool(_get_field(rec, "alarm_triggered", False)):
                triggered = True
                break
        if triggered:
            false_alarms += 1
    false_alarm_rate = false_alarms / trials
    passed = false_alarm_rate <= delta
    return {
        "name": "ville_type1_bound",
        "passed": passed,
        "trials": trials,
        "horizon": horizon,
        "alpha": alpha,
        "delta": delta,
        "false_alarms": false_alarms,
        "false_alarm_rate": false_alarm_rate,
    }


def _check_abrupt_shift_adaptation(online_crc_cls: Any) -> dict[str, Any]:
    """Verify OnlineConformalCRC raises an alarm, emits regime receipts, and preserves continuous log_wealth."""
    crc = online_crc_cls(alpha=0.1, delta=0.05, gamma=0.05)
    domain = "shift_check"
    for _ in range(15):
        crc.update(domain, 0.02, propensity=1.0, observed=True)
    stratum_before = crc.get_stratum(domain)
    tau_before = _get_field(stratum_before, "tau", None)
    prev_log_wealth = float(_get_field(stratum_before, "log_wealth", 0.0))

    alarm_seen = False
    post_alarm_steps = 0
    monotonic_continuous_log_wealth = True
    for _ in range(40):
        rec = crc.update(domain, 0.9, propensity=1.0, observed=True)
        lw_before = float(_get_field(rec, "log_wealth_before", prev_log_wealth))
        lw_after = float(_get_field(rec, "log_wealth_after", lw_before))
        if not math.isclose(lw_before, prev_log_wealth, rel_tol=1e-9, abs_tol=1e-9):
            monotonic_continuous_log_wealth = False
        if alarm_seen:
            post_alarm_steps += 1
            if lw_after < prev_log_wealth - 1e-12 or lw_after <= 0.0:
                monotonic_continuous_log_wealth = False
        if bool(_get_field(rec, "alarm_triggered", False)):
            alarm_seen = True
            if lw_after <= 0.0:
                monotonic_continuous_log_wealth = False
        prev_log_wealth = lw_after

    regime_receipts = list(getattr(crc, "regime_receipts", []) or [])
    regime_receipts_count = len(regime_receipts)
    if not alarm_seen and regime_receipts_count > 0:
        alarm_seen = True
    stratum_after = crc.get_stratum(domain)
    tau_after = _get_field(stratum_after, "tau", None)
    final_log_wealth = float(_get_field(stratum_after, "log_wealth", prev_log_wealth))
    if final_log_wealth <= 0.0:
        monotonic_continuous_log_wealth = False
    tau_changed = (
        tau_before is not None
        and tau_after is not None
        and not math.isclose(float(tau_before), float(tau_after), rel_tol=1e-9, abs_tol=1e-9)
    )
    passed = bool(
        alarm_seen
        and regime_receipts_count >= 1
        and monotonic_continuous_log_wealth
    )
    return {
        "name": "abrupt_shift_adaptation",
        "passed": passed,
        "alarm_triggered": alarm_seen,
        "regime_receipts_count": regime_receipts_count,
        "monotonic_continuous_log_wealth": monotonic_continuous_log_wealth,
        "post_alarm_steps": post_alarm_steps,
        "final_log_wealth": final_log_wealth,
        "tau_before": tau_before,
        "tau_after": tau_after,
        "tau_changed": tau_changed,
    }


def _realized_utility_per_dollar_ms(
    *,
    is_defect: bool,
    escalated_or_blocked: bool,
    failure_loss_usd: float,
    criticality: float,
    irreversibility: float,
    total_cost_usd: float,
    total_latency_ms: float,
    latency_weight: float = 1e-5,
) -> float:
    """Compute realized risk-adjusted utility per dollar-millisecond."""
    l_fail = failure_loss_usd * criticality * irreversibility
    l_block = min(l_fail * 0.5, failure_loss_usd * 0.25)
    avoided_defect_loss = l_fail if (is_defect and escalated_or_blocked) else 0.0
    defect_penalty = l_fail if (is_defect and not escalated_or_blocked) else 0.0
    false_positive_loss = l_block if ((not is_defect) and escalated_or_blocked) else 0.0
    latency_penalty = total_latency_ms * latency_weight
    net_utility = (
        avoided_defect_loss
        - defect_penalty
        - false_positive_loss
        - total_cost_usd
        - latency_penalty
    )
    denom = max((total_cost_usd + 1e-6) * (total_latency_ms + 1.0), 1e-12)
    return net_utility / denom


def _bayes_update_risk(prior: float, probe: Any, observed_defect: bool) -> float:
    """Exact Bayesian posterior update for a single verification probe observation."""
    p = max(1e-6, min(1.0 - 1e-6, float(prior)))
    sens = float(_get_field(probe, "sensitivity", 0.85))
    spec = float(_get_field(probe, "specificity", 0.85))
    if observed_defect:
        denom = p * sens + (1.0 - p) * (1.0 - spec)
        return max(1e-6, min(1.0 - 1e-6, (p * sens) / max(denom, 1e-12)))
    denom = p * (1.0 - sens) + (1.0 - p) * spec
    return max(1e-6, min(1.0 - 1e-6, (p * (1.0 - sens)) / max(denom, 1e-12)))


def _check_holdout_voi_dominance(
    designer_cls: Any,
    default_probe_menu: Any,
    *,
    trials: int,
    seed: int,
    online_crc_cls: Any | None = None,
) -> dict[str, Any]:
    """Verify sequential VoI planner dominates uniform-all, random-probe, and never-probe baselines."""
    failure_loss = 100.0
    latency_weight = 1e-5
    criticality = 1.0
    irreversibility = 1.0
    probes = tuple(default_probe_menu)
    rng = random.Random(seed + 17)

    voi_total_cost = 0.0
    baseline_total_cost = 0.0
    voi_utility_sum = 0.0
    uniform_utility_sum = 0.0
    random_utility_sum = 0.0
    all_propensities_valid = True
    steps_checked = 0

    for idx in range(trials):
        risk_prob = rng.uniform(0.1, 0.5)
        is_defect = rng.random() < risk_prob
        # Naive baseline: never probe, accept risk without verification.
        baseline_total_cost += failure_loss if is_defect else 0.0

        # Pre-sample paired probe outcomes so all policies face identical realizations.
        outcome_map: dict[str, bool] = {}
        for probe in probes:
            sens = float(_get_field(probe, "sensitivity", 0.85))
            spec = float(_get_field(probe, "specificity", 0.85))
            hit_prob = sens if is_defect else (1.0 - spec)
            outcome_map[str(_get_field(probe, "probe_id", ""))] = rng.random() < hit_prob

        # Fresh OnlineConformalCRC & ActiveExperimentDesigner per independent holdout scenario.
        # Hold tau at a calibrated risk-decision threshold (0.35) during single-episode
        # evaluation so IPW-weighted per-probe losses feed the GRAPA e-process without
        # saturating tau to 1.0 mid-episode.
        crc = (
            online_crc_cls(alpha=0.1, delta=0.05, gamma=0.0, initial_tau=0.35)
            if online_crc_cls is not None
            else None
        )
        designer = designer_cls(
            probes=probes,
            conformal_crc=crc,
            latency_weight_usd_per_ms=latency_weight,
            failure_loss_usd=failure_loss,
            criticality=criticality,
            irreversibility=irreversibility,
        )
        scenario_domain = f"holdout_voi_{idx}"
        tau = float(_get_field(designer.conformal_crc.get_stratum(scenario_domain), "tau", 0.5))

        def observe_fn(probe: Any, m: dict[str, bool] = outcome_map) -> bool:
            return m[str(_get_field(probe, "probe_id", ""))]

        receipt = designer.run_sequential_plan(
            risk_prob,
            observe_fn,
            domain=scenario_domain,
            record_activation=False,
        )

        # Verify every executed step logs a valid selection_propensity in (0, 1].
        steps = list(_get_field(receipt, "steps", []) or [])
        for step in steps:
            steps_checked += 1
            prop = _get_field(step, "selection_propensity", None)
            if (
                isinstance(prop, bool)
                or not isinstance(prop, (int, float))
                or not math.isfinite(float(prop))
                or not (0.0 < float(prop) <= 1.0)
            ):
                all_propensities_valid = False

        probe_cost = float(
            _get_field(receipt, "total_cost_usd", _get_field(receipt, "probe_cost_usd", 0.0))
        )
        probe_latency = float(_get_field(receipt, "total_latency_ms", 0.0))
        final_action = str(
            _get_field(
                receipt,
                "recommended_decision",
                _get_field(receipt, "final_action", _get_field(receipt, "decision", "act")),
            )
        ).lower()
        escalated_or_blocked = any(
            tok in final_action for tok in ("block", "escalat", "hold", "reject", "halt", "abort")
        )
        residual_loss = 0.0 if (not is_defect or escalated_or_blocked) else failure_loss
        voi_total_cost += probe_cost + residual_loss
        voi_utility_sum += _realized_utility_per_dollar_ms(
            is_defect=is_defect,
            escalated_or_blocked=escalated_or_blocked,
            failure_loss_usd=failure_loss,
            criticality=criticality,
            irreversibility=irreversibility,
            total_cost_usd=probe_cost,
            total_latency_ms=probe_latency,
            latency_weight=latency_weight,
        )

        # Uniform-all-verify baseline: run all probes in menu.
        u_risk = risk_prob
        u_cost = 0.0
        u_latency = 0.0
        for probe in probes:
            u_cost += float(_get_field(probe, "cost_usd", 0.0))
            u_latency += float(_get_field(probe, "latency_ms", 0.0))
            u_risk = _bayes_update_risk(u_risk, probe, outcome_map[str(_get_field(probe, "probe_id", ""))])
        u_blocked = u_risk >= tau
        uniform_utility_sum += _realized_utility_per_dollar_ms(
            is_defect=is_defect,
            escalated_or_blocked=u_blocked,
            failure_loss_usd=failure_loss,
            criticality=criticality,
            irreversibility=irreversibility,
            total_cost_usd=u_cost,
            total_latency_ms=u_latency,
            latency_weight=latency_weight,
        )

        # Random-probe baseline: run a random non-empty subset in random order.
        r_probes = list(probes)
        rng.shuffle(r_probes)
        k = rng.randint(1, len(r_probes)) if r_probes else 0
        r_risk = risk_prob
        r_cost = 0.0
        r_latency = 0.0
        for probe in r_probes[:k]:
            r_cost += float(_get_field(probe, "cost_usd", 0.0))
            r_latency += float(_get_field(probe, "latency_ms", 0.0))
            r_risk = _bayes_update_risk(r_risk, probe, outcome_map[str(_get_field(probe, "probe_id", ""))])
        r_blocked = r_risk >= tau
        random_utility_sum += _realized_utility_per_dollar_ms(
            is_defect=is_defect,
            escalated_or_blocked=r_blocked,
            failure_loss_usd=failure_loss,
            criticality=criticality,
            irreversibility=irreversibility,
            total_cost_usd=r_cost,
            total_latency_ms=r_latency,
            latency_weight=latency_weight,
        )

    mean_voi_cost = voi_total_cost / trials
    mean_baseline_cost = baseline_total_cost / trials
    voi_utility_per_dollar_ms = voi_utility_sum / trials
    uniform_all_utility_per_dollar_ms = uniform_utility_sum / trials
    random_probe_utility_per_dollar_ms = random_utility_sum / trials

    passed = bool(
        voi_utility_per_dollar_ms > uniform_all_utility_per_dollar_ms
        and voi_utility_per_dollar_ms > random_probe_utility_per_dollar_ms
        and mean_voi_cost < mean_baseline_cost
        and all_propensities_valid
    )
    return {
        "name": "holdout_voi_dominance",
        "passed": passed,
        "trials": trials,
        "mean_voi_cost_usd": mean_voi_cost,
        "mean_baseline_cost_usd": mean_baseline_cost,
        "cost_delta_usd": mean_baseline_cost - mean_voi_cost,
        "voi_utility_per_dollar_ms": voi_utility_per_dollar_ms,
        "uniform_all_utility_per_dollar_ms": uniform_all_utility_per_dollar_ms,
        "random_probe_utility_per_dollar_ms": random_probe_utility_per_dollar_ms,
        "all_propensities_valid": all_propensities_valid,
        "steps_checked": steps_checked,
    }


def _cmd_verify(argv: list[str]) -> int:
    parser = _FrontierConformalVoIArgumentParser(
        prog="fractalpus frontier-conformal-voi verify",
        description=(
            "Execute the 4-check live verification crucible. "
            "Exit codes: 0=all pass, 1=violation, 2=error."
        ),
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    parser.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Return exit code 1 when any verification check fails (always 1 on failure).",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=220,
        help="Number of Monte Carlo trials (must be >= 200, default: 220).",
    )
    parser.add_argument("--seed", type=int, default=20261228, help="Deterministic RNG seed.")
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory for ledger event.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    if isinstance(args.trials, bool) or args.trials < 200:
        raise ValueError(f"--trials must be >= 200, got {args.trials!r}.")

    online_crc_cls, grapa_cls = _lazy_import_crc()
    designer_cls, _, default_probe_menu = _lazy_import_voi()

    checks = [
        _check_f_t_minus_1_no_lookahead(grapa_cls),
        _check_ville_type1_bound(grapa_cls, trials=args.trials, seed=args.seed),
        _check_abrupt_shift_adaptation(online_crc_cls),
        _check_holdout_voi_dominance(
            designer_cls,
            default_probe_menu,
            trials=args.trials,
            seed=args.seed,
            online_crc_cls=online_crc_cls,
        ),
    ]
    all_passed = all(bool(c["passed"]) for c in checks)
    passed_count = sum(1 for c in checks if c["passed"])

    payload: dict[str, Any] = {
        "all_passed": all_passed,
        "passed_count": passed_count,
        "total_checks": len(checks),
        "trials": args.trials,
        "seed": args.seed,
        "checks": checks,
    }

    _emit_organ_envelope(
        activation_mechanism="verify",
        before={"verified": False, "trials": args.trials, "seed": args.seed},
        after={
            "verified": all_passed,
            "passed_count": passed_count,
            "total_checks": len(checks),
        },
        receipt_id=f"crc-voi-verify-{args.seed}-{args.trials}",
        detail={
            "subcommand": "verify",
            "all_passed": all_passed,
            "passed_count": passed_count,
            "total_checks": len(checks),
            "trials": args.trials,
            "seed": args.seed,
        },
        ops_dir=args.ops_dir,
        effective=all_passed,
    )

    if args.as_json:
        _emit_json(payload)
    else:
        print(
            f"frontier-conformal-voi verify: passed={passed_count}/{len(checks)} "
            f"all_passed={all_passed} trials={args.trials}"
        )
        for chk in checks:
            mark = "PASS" if chk["passed"] else "FAIL"
            print(f"  - [{mark}] {chk['name']}")
    return 0 if all_passed else 1


def _probe_module_symbols(module_name: str, symbols: tuple[str, ...]) -> dict[str, Any]:
    """Safely check module and symbol availability without crashing on missing peers."""
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError):
        spec = None
    if spec is None:
        return {
            "module": module_name,
            "available": False,
            "symbols": {sym: False for sym in symbols},
            "error": "module not found",
        }
    try:
        mod = importlib.import_module(module_name)
    except Exception as exc:
        return {
            "module": module_name,
            "available": False,
            "symbols": {sym: False for sym in symbols},
            "error": f"{type(exc).__name__}: {exc}",
        }
    sym_status = {sym: hasattr(mod, sym) for sym in symbols}
    return {
        "module": module_name,
        "available": all(sym_status.values()),
        "symbols": sym_status,
        "error": None,
    }


def _cmd_status(argv: list[str]) -> int:
    parser = _FrontierConformalVoIArgumentParser(
        prog="fractalpus frontier-conformal-voi status",
        description="Report availability of peer conformal/VoI modules and CLI self-registration.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    parser.add_argument("--ops-dir", default=None, help="Optional .ops directory path.")

    if argv and argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)

    crc_status = _probe_module_symbols(
        "fractalpus.epistemic_calibration.online_conformal_crc",
        ("OnlineConformalCRC", "GRAPAEProcess"),
    )
    voi_status = _probe_module_symbols(
        "fractalpus.voi_planner.active_experiment_designer",
        ("ActiveExperimentDesigner", "VerificationProbe", "DEFAULT_PROBE_MENU"),
    )
    verifier_hook = _probe_module_symbols(
        "fractalpus.epistemic_calibration.verifier_brier_engine",
        ("weighted_verifier_vote", "build_decision_envelope"),
    )
    scout_hook = _probe_module_symbols(
        "fractalpus.voi_planner.scout_allocator",
        ("VoIScoutAllocator",),
    )
    if not scout_hook["available"]:
        alt_scout = _probe_module_symbols(
            "fractalpus.voi_planner",
            ("VoIScoutAllocator",),
        )
        if alt_scout["available"]:
            scout_hook = alt_scout

    from fractalpus.commands import get_command_registry

    registry = get_command_registry()
    cli_registered = "frontier-conformal-voi" in registry

    payload: dict[str, Any] = {
        "command": "frontier-conformal-voi",
        "cli_registered": cli_registered,
        "ops_dir": args.ops_dir,
        "modules": {
            "online_conformal_crc": crc_status,
            "active_experiment_designer": voi_status,
        },
        "consumer_hooks": {
            "weighted_verifier_vote": verifier_hook,
            "VoIScoutAllocator": scout_hook,
        },
    }

    if args.as_json:
        _emit_json(payload)
    else:
        print(f"frontier-conformal-voi status: cli_registered={cli_registered}")
        for key, info in payload["modules"].items():
            state = "available" if info["available"] else "unavailable"
            print(f"  - module {key}: {state} ({info['module']})")
        for key, info in payload["consumer_hooks"].items():
            state = "available" if info["available"] else "unavailable"
            print(f"  - hook {key}: {state} ({info['module']})")
    return 0


_SUBCOMMAND_HANDLERS = {
    "calibrate-online": _cmd_calibrate_online,
    "evalue-check": _cmd_evalue_check,
    "design-experiment": _cmd_design_experiment,
    "verify": _cmd_verify,
    "status": _cmd_status,
}


def _dispatch_frontier_conformal_voi(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown frontier-conformal-voi subcommand: {subcmd!r}", file=sys.stderr)
        print(_UNIFIED_HELP, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2
    except (ImportError, ModuleNotFoundError) as exc:
        print(
            f"frontier-conformal-voi {subcmd} error: peer module unavailable: {exc}",
            file=sys.stderr,
        )
        return 2
    except (ValueError, OSError, json.JSONDecodeError, TypeError, KeyError, AttributeError) as exc:
        print(f"frontier-conformal-voi {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_frontier_conformal_voi(args: argparse.Namespace) -> int:
    return _dispatch_frontier_conformal_voi(
        list(getattr(args, "frontier_conformal_voi_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "frontier-conformal-voi",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("frontier_conformal_voi_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_frontier_conformal_voi)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="frontier-conformal-voi",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_frontier_conformal_voi,
    passthrough=True,
    dispatch=_dispatch_frontier_conformal_voi,
    group="epistemic",
)
