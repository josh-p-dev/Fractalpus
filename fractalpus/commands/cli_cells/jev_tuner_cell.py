"""Drop-in CLI cell for the hosted jev-1.16.0 production auto-tuner (`fractalpus jev-tune`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

PRIORITY = 100


def _emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def _load_json(path_str: str) -> Any:
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def _missing_api_key_payload(command: str, model: str, endpoint: str) -> dict[str, Any]:
    return {
        "ok": False,
        "command": command,
        "error": "missing_api_key",
        "message": "JEV_API_KEY is not configured; hosted jev-1.16.0 execution fails closed.",
        "model": model,
        "endpoint": endpoint,
        "live_hosted": False,
    }


def _client_status(client: Any) -> dict[str, Any]:
    cfg = client.config
    configured = bool(client.is_configured())
    return {
        "ok": True,
        "configured": configured,
        "model": cfg.model,
        "base_url": cfg.base_url,
        "endpoint": f"{cfg.base_url.rstrip('/')}/{cfg.endpoint.lstrip('/')}",
        "api_key_env": "JEV_API_KEY|SYSTEMONE_API_KEY",
        "live_hosted_capable": configured,
    }


def cmd_jev_tune_status(args: argparse.Namespace) -> int:
    from fractalpus.jev_tuner.client import (
        DEFAULT_BASE_URL,
        DEFAULT_ENDPOINT,
        DEFAULT_MODEL,
        HostedJevClient,
    )

    model = getattr(args, "model", None) or DEFAULT_MODEL
    base_url = getattr(args, "endpoint", None) or DEFAULT_BASE_URL
    client = HostedJevClient.from_env(model=model, base_url=base_url, endpoint=DEFAULT_ENDPOINT)
    status = _client_status(client)
    text_line = (
        f"jev-tune status ok=True configured={status['configured']} "
        f"model={status['model']} endpoint={status['endpoint']} "
        f"live_hosted_capable={status['live_hosted_capable']}"
    )
    _emit(args, status, text_line)
    return 0


def cmd_jev_tune_audit(args: argparse.Namespace) -> int:
    from fractalpus.jev_tuner.client import HostedJevClient, HostedJevError
    from fractalpus.jev_tuner.perturbations import (
        check_perturbation_gates,
        run_perturbation_audits,
    )

    pack = _load_json(args.pack)
    cases = _load_json(args.cases)
    if not isinstance(pack, dict):
        payload = {"ok": False, "command": "jev-tune audit", "error": "invalid_pack", "live_hosted": False}
        _emit(args, payload, "jev-tune audit error=invalid_pack (expected JSON object)")
        return 1
    if not isinstance(cases, list):
        payload = {"ok": False, "command": "jev-tune audit", "error": "invalid_cases", "live_hosted": False}
        _emit(args, payload, "jev-tune audit error=invalid_cases (expected JSON list)")
        return 1

    client = HostedJevClient.from_env()
    if not client.is_configured():
        endpoint = f"{client.config.base_url.rstrip('/')}/{client.config.endpoint.lstrip('/')}"
        payload = _missing_api_key_payload("jev-tune audit", client.config.model, endpoint)
        _emit(args, payload, "jev-tune audit ok=False error=missing_api_key live_hosted=False")
        return 1

    max_mean_delta = float(getattr(args, "max_mean_delta", 0.15))
    max_flip_rate = float(getattr(args, "max_flip_rate", 0.10))
    try:
        audits = run_perturbation_audits(client, cases, pack)
    except HostedJevError as exc:
        payload = {
            "ok": False,
            "command": "jev-tune audit",
            "error": exc.error_code,
            "message": str(exc),
            "live_hosted": False,
            "receipt": exc.receipt.to_dict() if exc.receipt is not None else None,
        }
        _emit(args, payload, f"jev-tune audit ok=False error={exc.error_code}")
        return 1

    gate = check_perturbation_gates(
        audits,
        audits,
        max_mean_abs_delta=max_mean_delta,
        max_flip_rate=max_flip_rate,
    )
    passed = bool(gate.get("ok", False))
    payload = {
        "ok": passed,
        "command": "jev-tune audit",
        "live_hosted": True,
        "gate": gate,
        "audits": {k: v.to_dict() for k, v in audits.items()},
    }
    text_line = (
        f"jev-tune audit ok={passed} "
        f"ss09_drift={audits['SS-09'].mean_abs_delta:.4f} "
        f"ss10_drift={audits['SS-10'].mean_abs_delta:.4f} "
        f"ss11_drift={audits['SS-11'].mean_abs_delta:.4f}"
    )
    _emit(args, payload, text_line)
    return 0 if passed else 1


def cmd_jev_tune_run(args: argparse.Namespace) -> int:
    from fractalpus.jev_tuner.client import HostedJevClient, HostedJevError
    from fractalpus.jev_tuner.tuner import AutoTunerConfig, AutoTunerLoop

    baseline = _load_json(args.baseline)
    candidates = _load_json(args.candidates)
    cases = _load_json(args.cases)
    if not isinstance(baseline, dict):
        payload = {"ok": False, "command": "jev-tune run", "error": "invalid_baseline", "live_hosted": False}
        _emit(args, payload, "jev-tune run error=invalid_baseline (expected JSON object)")
        return 1
    if not isinstance(candidates, (list, dict)):
        payload = {"ok": False, "command": "jev-tune run", "error": "invalid_candidates", "live_hosted": False}
        _emit(args, payload, "jev-tune run error=invalid_candidates (expected JSON list or object)")
        return 1
    if not isinstance(cases, list):
        payload = {"ok": False, "command": "jev-tune run", "error": "invalid_cases", "live_hosted": False}
        _emit(args, payload, "jev-tune run error=invalid_cases (expected JSON list)")
        return 1

    client = HostedJevClient.from_env()
    if not client.is_configured():
        endpoint = f"{client.config.base_url.rstrip('/')}/{client.config.endpoint.lstrip('/')}"
        payload = _missing_api_key_payload("jev-tune run", client.config.model, endpoint)
        _emit(args, payload, "jev-tune run ok=False error=missing_api_key live_hosted=False")
        return 1

    e_threshold = float(getattr(args, "e_threshold", 20.0))
    brier_tol = float(getattr(args, "brier_tol", 0.0))
    cfg = AutoTunerConfig(
        promotion_threshold=e_threshold,
        brier_tol=brier_tol,
        require_live_hosted=True,
    )
    loop = AutoTunerLoop(client, config=cfg)

    if isinstance(candidates, dict):
        cand_map: dict[str, Any] = candidates
    else:
        cand_map = {
            str(pack.get("id") or f"candidate_{idx}"): pack
            for idx, pack in enumerate(candidates)
            if isinstance(pack, dict)
        }

    try:
        report = loop.run_tuning_round(baseline, cand_map, cases)
    except HostedJevError as exc:
        payload = {
            "ok": False,
            "command": "jev-tune run",
            "error": exc.error_code,
            "message": str(exc),
            "live_hosted": False,
            "receipt": exc.receipt.to_dict() if exc.receipt is not None else None,
        }
        _emit(args, payload, f"jev-tune run ok=False error={exc.error_code}")
        return 1

    ok = bool(report.get("ok", False))
    payload = {
        "ok": ok,
        "command": "jev-tune run",
        "live_hosted": bool(report.get("live_hosted_all", False)),
        "report": report,
    }
    promoted = report.get("promoted_candidate_id")
    text_line = f"jev-tune run ok={ok} promoted={promoted} n_candidates={report.get('n_candidates', 0)}"
    _emit(args, payload, text_line)
    return 0 if ok else 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    skip = set(skip_cmds or ())
    if "jev-tune" in skip:
        return

    p_tune = subparsers.add_parser(
        "jev-tune",
        help="Hosted jev-1.16.0 production auto-tuner with SS-09..SS-11 audits and e-value promotion.",
    )
    tune_sub = p_tune.add_subparsers(dest="jev_tune_command", required=True)

    p_status = tune_sub.add_parser("status", help="Inspect hosted jev-1.16.0 configuration status.")
    p_status.add_argument("--model", default=None, help="Override hosted Jev model (default: jev-1.16.0).")
    p_status.add_argument("--endpoint", default=None, help="Override hosted Jev base URL.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_jev_tune_status)

    p_audit = tune_sub.add_parser("audit", help="Run SS-09..SS-11 perturbation audits against hosted jev-1.16.0.")
    p_audit.add_argument("--pack", required=True, help="Path to pack JSON file.")
    p_audit.add_argument("--cases", required=True, help="Path to evaluation cases JSON file.")
    p_audit.add_argument("--max-mean-delta", dest="max_mean_delta", type=float, default=0.15, help="Max allowed mean absolute probability delta.")
    p_audit.add_argument("--max-flip-rate", dest="max_flip_rate", type=float, default=0.10, help="Max allowed decision flip rate.")
    p_audit.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_audit.set_defaults(func=cmd_jev_tune_audit)

    p_run = tune_sub.add_parser("run", help="Run hosted jev-1.16.0 auto-tuner promotion loop.")
    p_run.add_argument("--baseline", required=True, help="Path to baseline pack JSON file.")
    p_run.add_argument("--candidates", required=True, help="Path to JSON file containing a list or map of candidate packs.")
    p_run.add_argument("--cases", required=True, help="Path to JSON file containing a list of labeled cases.")
    p_run.add_argument("--e-threshold", dest="e_threshold", type=float, default=20.0, help="Sequential e-value promotion threshold.")
    p_run.add_argument("--brier-tol", dest="brier_tol", type=float, default=0.0, help="Allowed Brier score regression tolerance.")
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_run.set_defaults(func=cmd_jev_tune_run)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_jev_tune_status",
    "cmd_jev_tune_audit",
    "cmd_jev_tune_run",
    "register_parser",
)
