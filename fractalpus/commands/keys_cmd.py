"""Self-registering cellular CLI for unified downstream API keys & routing.

Exposes ``fractalpus keys`` with subcommands:
- ``status``: show non-sensitive key configuration status
- ``set``: store OpenRouter and/or Jev keys echo-free
- ``verify``: run minimal live API verification
- ``clear``: remove stored keys
- ``whitelist``: whitelist recommended DeepSeek v4.1 Flash 1214 models
- ``route``: preview task- & cost-aware OpenRouter 59-provider routing
"""

from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
from typing import Any
import warnings

from fractalpus.commands import CommandSpec
from fractalpus.intel.provider_router import (
    RECOMMENDED_MODEL,
    select_provider_route,
    why_recommended_deepseek_v41_1214,
)
from fractalpus.keys_setup import (
    DEFAULT_WHITELIST_MODELS,
    clear_key,
    configure_model_whitelist,
    keys_status,
    set_key,
    set_keys,
    verify_live,
)
from fractalpus.smartscripts.model_autoroute_pack import (
    materialize_model_autoroute_smartscript,
)

__all__ = ["COMMAND_SPEC", "cmd_keys", "register_keys_parser"]


def _emit(payload: dict[str, Any], *, as_json: bool, lines: list[str] | None = None) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    if lines:
        for line in lines:
            print(line)
    else:
        print(json.dumps(payload, indent=2))


def _handle_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root) if getattr(args, "repo_root", None) else Path.cwd()
    status = keys_status(repo_root=repo_root)
    lines = [f"Secrets store: {status['store_path']} (exists={status['store_exists']})"]
    for prov, info in status["providers"].items():
        state = f"configured ({info['source']})" if info["configured"] else "not configured"
        lines.append(f"  - {prov} ({info['env_var']}): {state}")
    _emit(status, as_json=bool(args.json), lines=lines)
    return 0


def _redact_secrets(text: str, secrets: list[str]) -> str:
    candidates: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        candidates.add(secret)
        repr_val = repr(secret)
        if repr_val:
            candidates.add(repr_val)
        if len(repr_val) >= 2:
            inner = repr_val[1:-1]
            if inner:
                candidates.add(inner)
        stripped = secret.strip()
        if stripped:
            candidates.add(stripped)
        for line in secret.splitlines():
            line_s = line.strip()
            if len(line_s) >= 3:
                candidates.add(line_s)
    redacted = text
    for cand in sorted(candidates, key=len, reverse=True):
        if cand:
            redacted = redacted.replace(cand, "[REDACTED]")
    return redacted


def _has_disallowed_control_chars(value: str) -> bool:
    return any(ch in value for ch in ("\r", "\n", "\x00"))


def _prompt_secret_hidden(provider: str) -> str:
    prompt_label = f"Enter {provider.upper()} API key (input hidden): "
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            raw = getpass.getpass(prompt_label)
        except getpass.GetPassWarning:
            raise ValueError(
                f"Refusing to prompt for {provider} API key: terminal cannot suppress echo. "
                "Use --from-file or --stdin instead."
            ) from None
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"No key entered for {provider}.")
    if _has_disallowed_control_chars(cleaned):
        raise ValueError("Invalid API key format: contains disallowed control characters")
    return cleaned


def _read_secret_from_input(args: argparse.Namespace, provider: str) -> str:
    if getattr(args, "from_file", None):
        try:
            raw = Path(args.from_file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ValueError(f"Key file is unreadable or not valid UTF-8: {args.from_file}") from None
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"Key file is empty: {args.from_file}")
        if _has_disallowed_control_chars(cleaned):
            raise ValueError("Invalid API key format: contains disallowed control characters")
        return cleaned
    if getattr(args, "stdin", False):
        try:
            raw = sys.stdin.read()
        except (OSError, UnicodeError):
            raise ValueError("Failed to read valid UTF-8 key from stdin.") from None
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError("No key received on stdin.")
        if _has_disallowed_control_chars(cleaned):
            raise ValueError("Invalid API key format: contains disallowed control characters")
        return cleaned
    return _prompt_secret_hidden(provider)


def _handle_set(args: argparse.Namespace) -> int:
    multi = bool(getattr(args, "both", False) or getattr(args, "all", False))
    if multi:
        targets: tuple[str, ...] = ("openrouter", "jev")
        single_provider: str | None = None
    elif args.openrouter:
        targets = ("openrouter",)
        single_provider = "openrouter"
    elif args.jev:
        targets = ("jev",)
        single_provider = "jev"
    else:
        msg = "Specify --openrouter, --jev, --both, or --all."
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    if multi and (getattr(args, "from_file", None) or getattr(args, "stdin", False)):
        msg = (
            "--both/--all cannot be combined with --from-file or --stdin. "
            "Use --prompt to enter both keys interactively, or set each provider "
            "individually with --openrouter/--jev and --from-file/--stdin."
        )
        if args.json:
            print(json.dumps({"ok": False, "providers": list(targets), "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    secrets_to_set: list[tuple[str, str]] = []
    registry_errors: dict[str, str] = {}
    batch_results: dict[str, dict[str, Any]] = {}
    try:
        if multi:
            for prov in targets:
                secrets_to_set.append((prov, _prompt_secret_hidden(prov)))
            batch = set_keys(
                dict(secrets_to_set),
                persist_user_env=bool(args.persist_user_env),
            )
            batch_results = dict(batch["results"])
            saved_results = list(batch_results.values())
            registry_errors = dict(batch.get("registry_errors") or {})
        else:
            assert single_provider is not None
            secrets_to_set.append((single_provider, _read_secret_from_input(args, single_provider)))
            prov, secret_value = secrets_to_set[0]
            saved_results = [
                set_key(
                    prov,
                    secret_value,
                    persist_user_env=bool(args.persist_user_env),
                )
            ]
    except Exception as exc:
        err_msg = _redact_secrets(str(exc), [val for _prov, val in secrets_to_set])
        if args.json:
            err_payload: dict[str, Any] = {"ok": False, "error": err_msg}
            if multi:
                err_payload["providers"] = list(targets)
            else:
                err_payload["provider"] = single_provider
            print(json.dumps(err_payload))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1

    if multi:
        output: dict[str, Any] = {
            "ok": True,
            "set": saved_results,
            "results": batch_results,
        }
        if registry_errors:
            output["registry_errors"] = registry_errors
    else:
        output = {"ok": True, "set": saved_results[0]}

    lines = [
        f"Saved {r['provider']} key to {r['store_path']}"
        + (" (and Windows HKCU\\Environment)" if r.get("persisted_user_env") else "")
        for r in saved_results
    ]
    for prov, reg_err in registry_errors.items():
        lines.append(
            f"  [WARN] {prov}: saved to secrets store, but Windows HKCU\\Environment update failed ({reg_err})."
        )

    if args.whitelist_recommended:
        wl = configure_model_whitelist(repo_root=Path.cwd())
        output["whitelist"] = wl
        lines.append(
            f"Whitelisted recommended model {wl['default_model']} "
            f"({len(wl['updated_paths'])} config(s) updated)."
        )

    if args.verify_live:
        verify_target = "all" if multi else (single_provider or "all")
        ver = verify_live(
            provider=verify_target,
            repo_root=Path.cwd(),
            explicit_keys={prov: secret_value for prov, secret_value in secrets_to_set},
        )
        output["verify"] = ver
        output["ok"] = bool(ver.get("ok"))
        if multi:
            for prov, prov_res in ver["results"].items():
                if prov_res.get("ok"):
                    lines.append(
                        f"  [PASS] {prov} ({prov_res.get('model')}) via {prov_res.get('source')}"
                    )
                else:
                    lines.append(f"  [FAIL] {prov}: {prov_res.get('error')}")
        else:
            assert single_provider is not None
            prov_res = ver["results"].get(single_provider, {})
            if prov_res.get("ok"):
                lines.append(
                    f"Live verification PASSED for {single_provider} ({prov_res.get('model')})."
                )
            else:
                lines.append(
                    f"Live verification FAILED for {single_provider}: {prov_res.get('error')}"
                )

    _emit(output, as_json=bool(args.json), lines=lines)
    return 0 if output["ok"] else 1


def _handle_verify(args: argparse.Namespace) -> int:
    res = verify_live(provider=args.provider, repo_root=Path.cwd())
    lines = []
    for prov, info in res["results"].items():
        if info.get("ok"):
            lines.append(f"  [PASS] {prov} ({info.get('model')}) via {info.get('source')}")
        else:
            lines.append(f"  [FAIL] {prov}: {info.get('error')}")
    _emit(res, as_json=bool(args.json), lines=lines)
    return 0 if res["ok"] else 1


def _handle_clear(args: argparse.Namespace) -> int:
    if args.all:
        target = "all"
    elif args.openrouter:
        target = "openrouter"
    elif args.jev:
        target = "jev"
    else:
        msg = "Specify --openrouter, --jev, or --all."
        if args.json:
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2

    res = clear_key(target)
    lines = [
        f"Cleared {', '.join(res['providers'])} from {res['store_path']}.",
    ]
    _emit(res, as_json=bool(args.json), lines=lines)
    return 0


def _handle_whitelist(args: argparse.Namespace) -> int:
    models = list(args.model or [])
    if args.recommended or not models:
        models = list(DEFAULT_WHITELIST_MODELS) + models
    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    res = configure_model_whitelist(
        repo_root=repo_root,
        models=models,
        default_model=RECOMMENDED_MODEL,
        default_routing_mode=args.routing_mode,
        write_global=True,
    )
    if (repo_root / ".ops").is_dir():
        res["smartscript"] = materialize_model_autoroute_smartscript(
            repo_root / ".ops" / "smartscripts",
            overwrite=False,
        )
    lines = [
        f"Whitelisted {len(res['whitelisted_models'])} model(s); default={res['default_model']} "
        f"(routing_mode={res['default_routing_mode']}).",
        *[f"  updated: {p}" for p in res["updated_paths"]],
    ]
    _emit(res, as_json=bool(args.json), lines=lines)
    return 0


def _handle_route(args: argparse.Namespace) -> int:
    route = select_provider_route(
        task_kind=args.task,
        token_estimate=args.tokens,
        latency_budget_ms=args.latency_ms,
        needs_reasoning=bool(args.reasoning),
        privacy_mode=args.privacy,
    )
    payload: dict[str, Any] = dict(route)
    lines = [
        f"Mode: {route['mode']} | Model: {route['model']}",
        f"Base URL: {route['base_url']}",
        f"Provider: {json.dumps(route['provider'])}",
        f"Reasoning: {json.dumps(route['reasoning'])}",
        f"Rationale: {route['rationale']}",
    ]
    if args.explain:
        why = why_recommended_deepseek_v41_1214()
        payload["why_recommended"] = why
        lines.append("")
        lines.append(f"Why {why['recommended_model']} (Recommended):")
        for bullet in why["summary_bullets"]:
            lines.append(f"  - {bullet}")
    _emit(payload, as_json=bool(args.json), lines=lines)
    return 0


def cmd_keys(args: argparse.Namespace) -> int:
    action = getattr(args, "keys_action", None)
    if action == "status":
        return _handle_status(args)
    if action == "set":
        return _handle_set(args)
    if action == "verify":
        return _handle_verify(args)
    if action == "clear":
        return _handle_clear(args)
    if action == "whitelist":
        return _handle_whitelist(args)
    if action == "route":
        return _handle_route(args)
    print("Usage: fractalpus keys {status,set,verify,clear,whitelist,route}", file=sys.stderr)
    return 2


def register_keys_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_keys = subparsers.add_parser(
        "keys",
        help="Manage OpenRouter & Jev API keys, model whitelisting, and provider auto-routing.",
    )
    p_keys.set_defaults(func=cmd_keys)
    sub = p_keys.add_subparsers(dest="keys_action", metavar="<action>")

    # status
    p_status = sub.add_parser("status", help="Show non-sensitive OpenRouter & Jev key status.")
    p_status.add_argument("--repo-root", default=None, help="Optional repository root path.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_keys)

    # set
    p_set = sub.add_parser("set", help="Store OpenRouter and/or Jev API key(s) echo-free.")
    prov_group = p_set.add_mutually_exclusive_group(required=True)
    prov_group.add_argument("--openrouter", action="store_true", help="Set OPENROUTER_API_KEY.")
    prov_group.add_argument("--jev", action="store_true", help="Set JEV_API_KEY.")
    prov_group.add_argument("--both", action="store_true", help="Set both OPENROUTER_API_KEY and JEV_API_KEY interactively.")
    prov_group.add_argument("--all", action="store_true", help="Alias for --both (set both OpenRouter and Jev keys interactively).")
    src_group = p_set.add_mutually_exclusive_group()
    src_group.add_argument("--from-file", default=None, help="Read key from a local file.")
    src_group.add_argument("--stdin", action="store_true", help="Read key from stdin.")
    src_group.add_argument("--prompt", action="store_true", help="Prompt interactively (hidden).")
    p_set.add_argument(
        "--persist-user-env",
        action="store_true",
        help="Also persist to Windows HKCU\\Environment via winreg.",
    )
    p_set.add_argument("--verify-live", action="store_true", help="Verify key live after saving.")
    p_set.add_argument(
        "--whitelist-recommended",
        action="store_true",
        help="Also whitelist recommended deepseek/deepseek-v4.1-flash-1214 models.",
    )
    p_set.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_set.set_defaults(func=cmd_keys)

    # verify
    p_verify = sub.add_parser("verify", help="Verify OpenRouter and/or Jev API keys live.")
    p_verify.add_argument(
        "--provider",
        choices=("all", "openrouter", "jev"),
        default="all",
        help="Provider to verify (default: all).",
    )
    p_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_verify.set_defaults(func=cmd_keys)

    # clear
    p_clear = sub.add_parser("clear", help="Remove stored OpenRouter and/or Jev keys.")
    clr_group = p_clear.add_mutually_exclusive_group(required=True)
    clr_group.add_argument("--openrouter", action="store_true", help="Clear OpenRouter key.")
    clr_group.add_argument("--jev", action="store_true", help="Clear Jev key.")
    clr_group.add_argument("--all", action="store_true", help="Clear both keys.")
    p_clear.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_clear.set_defaults(func=cmd_keys)

    # whitelist
    p_wl = sub.add_parser(
        "whitelist",
        help="Whitelist recommended DeepSeek v4.1 Flash 1214 models in repo & global configs.",
    )
    p_wl.add_argument(
        "--recommended",
        action="store_true",
        help="Whitelist recommended deepseek/deepseek-v4.1-flash-1214 model family.",
    )
    p_wl.add_argument(
        "--model",
        action="append",
        default=[],
        help="Additional model slug(s) to whitelist (repeatable).",
    )
    p_wl.add_argument(
        "--routing-mode",
        choices=("floor", "balanced", "nitro", "deep_reasoning", "privacy_strict"),
        default="balanced",
        help="Default OpenRouter auto-routing mode (default: balanced).",
    )
    p_wl.add_argument("--repo-root", default=None, help="Repository root path (default: cwd).")
    p_wl.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_wl.set_defaults(func=cmd_keys)

    # route
    p_route = sub.add_parser(
        "route",
        help="Preview task- & cost-aware OpenRouter 59-provider routing selection.",
    )
    p_route.add_argument("--task", required=True, help="Task kind (e.g. general, bulk_logs, interactive_hook).")
    p_route.add_argument("--tokens", type=int, default=0, help="Estimated prompt+output tokens.")
    p_route.add_argument("--latency-ms", type=int, default=None, help="Latency budget in ms.")
    p_route.add_argument("--reasoning", action="store_true", help="Require deep reasoning effort.")
    p_route.add_argument(
        "--privacy",
        choices=("standard", "privacy_strict", "eu_in_region"),
        default="standard",
        help="Privacy routing policy (default: standard).",
    )
    p_route.add_argument(
        "--explain",
        action="store_true",
        help="Include why deepseek/deepseek-v4.1-flash-1214 is recommended.",
    )
    p_route.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_route.set_defaults(func=cmd_keys)

    return p_keys


COMMAND_SPEC = CommandSpec(
    name="keys",
    help="Manage OpenRouter & Jev API keys, model whitelisting, and provider auto-routing.",
    register_parser=register_keys_parser,
    handler=cmd_keys,
    group="onboarding",
)
