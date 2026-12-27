"""Cellular CLI command: ``fractalpus intel`` (embedded OpenRouter System-2 organ)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    BudgetLedger,
)
from fractalpus.commands import CommandSpec
from fractalpus.intel.openrouter_client import (
    DEFAULT_BUDGET_REL_PATH,
    DEFAULT_CACHE_REL_PATH,
    OpenRouterClient,
    openrouter_pricing_info,
    redact_egress_text,
    save_openrouter_key,
)
from fractalpus.intel.triad import CognitiveTriad
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)
from fractalpus.sovereign.harness_adapter import (
    detect_active_harness,
    list_harness_adapters,
)
from fractalpus.sovereign.squad_process import (
    AutonomicProcessRunner,
    SquadMemberSlot,
    SquadTopology,
)


def _read_prompt(args: argparse.Namespace) -> str:
    prompt = getattr(args, "prompt", None)
    input_path = getattr(args, "input", None)
    if prompt:
        return str(prompt)
    if input_path == "-":
        return sys.stdin.read()
    if input_path:
        return Path(input_path).read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("Provide --prompt <str>, --input <path|->, or pipe stdin.")


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _build_client(args: argparse.Namespace) -> OpenRouterClient:
    cache_path = getattr(args, "cache_path", None) or DEFAULT_CACHE_REL_PATH
    budget_path = getattr(args, "budget_path", None) or DEFAULT_BUDGET_REL_PATH
    ledger = BudgetLedger(budget_path)
    return OpenRouterClient(
        cache_path=cache_path,
        budget_ledger=ledger,
    )


def cmd_intel(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "intel_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "auth":
        if not getattr(args, "set_key_stdin", False):
            raise ValueError("Use --set-key-stdin to store the OpenRouter API key safely.")
        raw_key = sys.stdin.read().strip()
        secrets_path = getattr(args, "secrets_path", None)
        saved_path = save_openrouter_key(raw_key, secrets_path=secrets_path)
        _emit(
            {
                "command": "auth",
                "configured": True,
                "secrets_path": str(saved_path),
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "harness":
        repo_root = Path(getattr(args, "repo_root", None) or ".").resolve()
        active = detect_active_harness(repo_root=repo_root)
        handoff = active.prepare_mission_handoff(repo_root)
        mcp_spec = active.mcp_registration_spec(repo_root)
        hook_spec = active.hook_install_spec(repo_root)
        _emit(
            {
                "command": "harness",
                "active_harness": active.harness_id,
                "display_name": active.display_name,
                "available_harnesses": [a.harness_id for a in list_harness_adapters()],
                "mission_handoff": handoff.to_dict(),
                "mcp_registration": mcp_spec.to_dict(),
                "hook_install": hook_spec.to_dict(),
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "mind":
        prompt = _read_prompt(args)
        cartridge = IndividualCartridge(
            cartridge_id=str(getattr(args, "cartridge_id", None) or "cli-ephemeral-mind"),
            specialty=str(getattr(args, "specialty", None) or "general-analysis"),
            system_prompt=str(
                getattr(args, "system", None)
                or "Respond concisely with accurate, verified facts."
            ),
            routing_mode="fast" if bool(getattr(args, "fast", False)) else "standard",
        )
        spec_kwargs: dict[str, Any] = {
            "cartridge": cartridge,
            "max_turns": int(getattr(args, "max_turns", 3) or 3),
        }
        model_override = getattr(args, "model", None)
        if model_override:
            spec_kwargs["model"] = str(model_override)
        receipt = run_ephemeral_mind(EphemeralMindSpec(**spec_kwargs), {"prompt": prompt})
        _emit({"command": "mind", **receipt.to_dict()}, as_json=as_json)
        return 0 if receipt.ok else 1

    if subcmd == "squad":
        prompt = _read_prompt(args)
        inv_cart = IndividualCartridge(
            cartridge_id="cli-investigator",
            specialty="focused-investigation",
            system_prompt="Investigate the prompt and emit concise structured JSON.",
            routing_mode="fast" if bool(getattr(args, "fast", False)) else "standard",
        )
        synth_cart = IndividualCartridge(
            cartridge_id="cli-synthesizer",
            specialty="synthesis",
            system_prompt="Synthesize prior stage outputs into a concise JSON summary.",
            routing_mode="fast" if bool(getattr(args, "fast", False)) else "standard",
        )
        topology = SquadTopology(
            topology_id="cli-two-stage-squad",
            name="Investigate -> Synthesize",
            slots=(
                SquadMemberSlot(slot_id="investigator-1", role="investigator", cartridge=inv_cart, stage=0),
                SquadMemberSlot(slot_id="synthesizer-1", role="synthesizer", cartridge=synth_cart, stage=1),
            ),
        )
        runner_kwargs: dict[str, Any] = {}
        model_override = getattr(args, "model", None)
        if model_override:
            runner_kwargs["model"] = str(model_override)
        result = AutonomicProcessRunner(**runner_kwargs).run(topology, {"prompt": prompt})
        _emit({"command": "squad", **result.to_dict()}, as_json=as_json)
        return 0 if result.ok else 1

    client = _build_client(args)
    try:
        if subcmd == "status":
            budget_snap: dict[str, Any] | None = None
            if client.budget_ledger is not None:
                snap = client.budget_ledger.snapshot(DEFAULT_DAILY_EMBEDDED_LLM_SCOPE)
                budget_snap = {
                    "scope_key": snap.scope_key,
                    "cap_usd": snap.cap_usd,
                    "spent_usd": snap.spent_usd,
                    "available_usd": snap.available_usd,
                }
            payload = {
                "command": "status",
                "configured": client.has_api_key(),
                "key_present": client.has_api_key(),
                "pricing": openrouter_pricing_info(),
                "cache": client.cache_stats(),
                "budget": budget_snap,
            }
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "ask":
            prompt = _read_prompt(args)
            res = client.ask_text(
                prompt,
                system=getattr(args, "system", None),
                model=getattr(args, "model", None),
                fast=bool(getattr(args, "fast", False)),
            )
            if as_json:
                _emit({"command": "ask", **res.to_dict()}, as_json=True)
            else:
                print(res.text if res.ok else (res.error or ""))
            return 0 if res.ok else 1

        if subcmd == "json":
            prompt = _read_prompt(args)
            res = client.ask_json(
                prompt,
                system=getattr(args, "system", None),
                model=getattr(args, "model", None),
                fast=bool(getattr(args, "fast", False)),
            )
            if as_json:
                _emit({"command": "json", **res.to_dict()}, as_json=True)
            else:
                print(json.dumps(res.parsed_json, indent=2, sort_keys=True) if res.ok else (res.error or ""))
            return 0 if res.ok else 1

        if subcmd == "probe":
            fake_tok = "sk-" + "probe" + "1234567890"
            fake_home = "C:" + "\\Users\\" + "example\\secret"
            sample = f"Authorization: Bearer {fake_tok} {fake_home}"
            redacted = redact_egress_text(sample)
            redactor_ok = (fake_tok not in redacted) and ("example" not in redacted)
            triad_check = CognitiveTriad(
                openrouter_client=client,
                jev_fn=lambda _text: {"decision": "hold", "reason": "probe_dry_run"},
            ).run(sample)
            live_result: dict[str, Any] | None = None
            if getattr(args, "live", False):
                res = client.ask_text("Reply with OK.", max_tokens=8, use_cache=False)
                live_result = res.to_dict()
            payload = {
                "command": "probe",
                "configured": client.has_api_key(),
                "redactor_ok": redactor_ok,
                "triad_layers_checked": list(triad_check.layers_fired),
                "cache": client.cache_stats(),
                "pricing": openrouter_pricing_info(),
                "live_checked": bool(getattr(args, "live", False)),
                "live_result": live_result,
            }
            _emit(payload, as_json=as_json)
            return 0

        raise ValueError(f"Unknown intel subcommand: {subcmd!r}")
    finally:
        if client.budget_ledger is not None:
            client.budget_ledger.close()


def _add_prompt_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt", help="Inline prompt string.")
    parser.add_argument("--input", help="Path to prompt file, or '-' for stdin.")
    parser.add_argument("--model", help="Override OpenRouter model slug.")
    parser.add_argument("--fast", action="store_true", help="Use fast :nitro variant.")
    parser.add_argument("--system", help="Optional system prompt.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_intel = subparsers.add_parser(
        "intel",
        help="Embedded OpenRouter DeepSeek V4.1-1214 System-2 organ.",
    )
    p_intel.set_defaults(func=cmd_intel, intel_cmd="status")
    sub = p_intel.add_subparsers(dest="intel_cmd")

    p_status = sub.add_parser("status", help="Show embedded intel status, pricing, cache, and budget.")
    p_status.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_status.set_defaults(func=cmd_intel, intel_cmd="status")

    p_ask = sub.add_parser("ask", help="Send a plain-text prompt to embedded OpenRouter System-2.")
    _add_prompt_args(p_ask)
    p_ask.set_defaults(func=cmd_intel, intel_cmd="ask")

    p_json = sub.add_parser("json", help="Send a prompt and parse strict JSON output.")
    _add_prompt_args(p_json)
    p_json.set_defaults(func=cmd_intel, intel_cmd="json")

    p_auth = sub.add_parser("auth", help="Configure OpenRouter API key securely via stdin.")
    p_auth.add_argument(
        "--set-key-stdin",
        action="store_true",
        help="Read OpenRouter API key from stdin and store in ~/.fractalpus/secrets.json.",
    )
    p_auth.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_auth.set_defaults(func=cmd_intel, intel_cmd="auth")

    p_probe = sub.add_parser("probe", help="Validate config, redactor, cache, and optional live API readiness.")
    p_probe.add_argument("--live", action="store_true", help="Perform a live OpenRouter API probe.")
    p_probe.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_probe.set_defaults(func=cmd_intel, intel_cmd="probe")

    p_harness = sub.add_parser(
        "harness",
        help="Detect active portable L0/L1 executive harness and emit mission/MCP/hook specs.",
    )
    p_harness.add_argument("--repo-root", default=".", help="Repository root containing .ops/MISSION.json.")
    p_harness.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    p_harness.set_defaults(func=cmd_intel, intel_cmd="harness")

    p_mind = sub.add_parser(
        "mind",
        help="Execute a single zero-history ephemeral micro-mind and dissolve it immediately.",
    )
    _add_prompt_args(p_mind)
    p_mind.add_argument("--cartridge-id", default="cli-ephemeral-mind", help="Cartridge identifier.")
    p_mind.add_argument("--specialty", default="general-analysis", help="Cartridge specialty label.")
    p_mind.add_argument("--max-turns", type=int, default=3, help="Maximum bounded turns.")
    p_mind.set_defaults(func=cmd_intel, intel_cmd="mind")

    p_squad = sub.add_parser(
        "squad",
        help="Execute a multi-stage ephemeral micro-mind squad process with autonomic telemetry.",
    )
    _add_prompt_args(p_squad)
    p_squad.set_defaults(func=cmd_intel, intel_cmd="squad")

    return p_intel


COMMAND_SPEC = CommandSpec(
    name="intel",
    help="Embedded OpenRouter DeepSeek V4.1-1214 System-2 organ.",
    register_parser=register_parser,
    handler=cmd_intel,
    group="intel",
)
