"""CLI operations for jev_adapter (status, configure-key, dry-run/live probe)."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Callable

from ._facade import _facade_attr
from .cache_keys import compute_state_digest
from .transport_retry import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    EXIT_BUDGET_EXCEEDED,
    LOCAL_CONFIG_PATH,
    _emit_summary,
    _read_key_file,
    resolve_api_key,
)


def _resolve_ask_pack() -> Callable[..., Any]:
    """Resolve ask_pack via facade (for monkeypatches) with lazy fallback to ask_pack_core."""
    fn = _facade_attr("ask_pack", None)
    if fn is not None:
        return fn
    from .ask_pack_core import ask_pack

    return ask_pack


def _cmd_status(
    *,
    local_config_path: str | os.PathLike[str] | None = None,
    summary: bool = False,
) -> int:
    """Print configuration status without ever revealing key contents."""
    cfg_path = (
        _facade_attr("LOCAL_CONFIG_PATH", LOCAL_CONFIG_PATH)
        if local_config_path is None
        else local_config_path
    )
    resolve_fn = _facade_attr("resolve_api_key", resolve_api_key)
    key, source = resolve_fn(local_config_path=cfg_path)
    out = {
        "configured": key is not None,
        "source": source,
        "default_model": _facade_attr("DEFAULT_MODEL", DEFAULT_MODEL),
    }
    if summary:
        _facade_attr("_emit_summary", _emit_summary)(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _update_local_config_pointer(
    key_file_path: Path,
    *,
    local_config_path: Path | None = None,
) -> None:
    """Store jev_key_file pointer in gitignored local config JSON."""
    cfg_path = (
        Path(_facade_attr("LOCAL_CONFIG_PATH", LOCAL_CONFIG_PATH))
        if local_config_path is None
        else Path(local_config_path)
    )
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, Mapping):
                data = dict(loaded)
        except (OSError, json.JSONDecodeError, ValueError):
            data = {}
    data["jev_key_file"] = str(key_file_path.resolve())
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _cmd_configure_key(
    from_file: str,
    *,
    persist_env: bool = False,
    local_config_path: str | os.PathLike[str] | None = None,
    summary: bool = False,
) -> int:
    """Validate and configure a key from a file without printing the secret."""
    key_path = Path(from_file)
    key = _facade_attr("_read_key_file", _read_key_file)(key_path)
    emit_fn = _facade_attr("_emit_summary", _emit_summary)
    if not key:
        err = {"configured": False, "error": "missing_or_empty_key_file"}
        if summary:
            emit_fn(err)
        else:
            print(json.dumps(err))
        return 1

    cfg_path = Path(
        _facade_attr("LOCAL_CONFIG_PATH", LOCAL_CONFIG_PATH)
        if local_config_path is None
        else local_config_path
    )
    _update_local_config_pointer(key_path, local_config_path=cfg_path)
    source = "local_config"

    if persist_env and os.name == "nt":
        subprocess.run(
            ["setx", "JEV_API_KEY_FILE", str(key_path.resolve())],
            check=False,
            capture_output=True,
            text=True,
        )
        source = "env_file"

    out = {
        "configured": True,
        "length": len(key),
        "source": source,
    }
    if summary:
        emit_fn(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Batched structured evaluation API adapter")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate and emit planned request without network or key access (default).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute a live API request (requires JEV_API_KEY).",
    )
    parser.add_argument(
        "--model",
        default=_facade_attr("DEFAULT_MODEL", DEFAULT_MODEL),
        help="Model identifier to request.",
    )
    parser.add_argument(
        "--base-url",
        default=_facade_attr("DEFAULT_BASE_URL", DEFAULT_BASE_URL),
        help="API base URL.",
    )
    parser.add_argument(
        "--verify-order",
        action="store_true",
        help="Re-query choice questions with rotated option order to check stability.",
    )
    parser.add_argument(
        "--long-context",
        action="store_true",
        help="Include long-context opt-in header.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="Show key configuration status without revealing secrets.")
    cfg = sub.add_parser("configure-key", help="Configure key file pointer without printing secrets.")
    cfg.add_argument("--from-file", required=True, help="Path to file containing the API key.")
    cfg.add_argument(
        "--persist-env",
        action="store_true",
        help="Also persist JEV_API_KEY_FILE in user environment on Windows.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint; defaults to --dry-run (zero network, zero key reads)."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "status":
        return _facade_attr("_cmd_status", _cmd_status)(summary=bool(args.summary))
    if args.command == "configure-key":
        return _facade_attr("_cmd_configure_key", _cmd_configure_key)(
            args.from_file,
            persist_env=bool(args.persist_env),
            summary=bool(args.summary),
        )

    sample_state: dict[str, Any] = {"task": "routing_probe"}
    sample_questions: list[dict[str, Any]] = [
        {
            "id": "route",
            "type": "choice",
            "criteria": {
                "local": "Handle locally with deterministic rules.",
                "escalate": "Escalate for deeper verification.",
            },
        }
    ]
    emit_fn = _facade_attr("_emit_summary", _emit_summary)

    if not args.live:
        summary_out = {
            "mode": "dry_run",
            "model": args.model,
            "base_url": args.base_url,
            "verify_order": bool(args.verify_order),
            "long_context": bool(args.long_context),
            "state_digest": compute_state_digest(sample_state),
            "network_called": False,
        }
        if args.summary:
            emit_fn(summary_out)
        else:
            print(json.dumps(summary_out, indent=2, sort_keys=True))
        return 0

    ask_pack_fn = _resolve_ask_pack()
    decision = ask_pack_fn(
        sample_state,
        sample_questions,
        model=args.model,
        base_url=args.base_url,
        long_context=bool(args.long_context),
        verify_order=bool(args.verify_order),
    )
    out = {
        "status": decision.status,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "fallback_reason": decision.fallback_reason,
        "answer": decision.answer,
    }
    if args.summary:
        emit_fn(out)
    else:
        print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if decision.status == "ok" else (
        EXIT_BUDGET_EXCEEDED
        if decision.error_code == "budget_exceeded" or decision.fallback_reason == "budget_exceeded"
        else 1
    )
