"""Cellular CLI command: ``fractalpus crucible-gen4-live`` (Live Gen-4 #368-v2 & Slim Membrane)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

from fractalpus.bus_cells.slim_membrane_pipeline_cell import (
    MAX_MEMBRANE_BYTES,
    prepare_slim_worker_brief,
)
from fractalpus.commands import CommandSpec
from fractalpus.crucible_gen4.slim_tablet_bon_solver import HoldoutV2SealError

CLI_CONSUMER_ID = "fractalpus.commands.crucible_gen4_live_cmd"

_HOME_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\/\s\"']+)|(?:/(?:home|Users)/[^/\s\"']+)"
)
_SECRET_FALLBACK_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


def _fallback_sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        text = value
        try:
            from fractalpus.intel.openrouter_client import redact_egress_text

            text = redact_egress_text(text)
        except Exception:
            pass
        text = _SECRET_FALLBACK_RE.sub("[REDACTED]", text)
        text = _HOME_PATH_RE.sub("<USER_HOME>", text)
        return text
    if isinstance(value, dict):
        return {str(k): _fallback_sanitize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_fallback_sanitize_value(item) for item in value]
    return value


def _sanitize_output(value: Any) -> Any:
    try:
        from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
            sanitize_receipt_for_public,
        )

        return sanitize_receipt_for_public(value)
    except Exception:
        return _fallback_sanitize_value(value)


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=False))


def _emit_error(subcommand: str, exc: BaseException, *, json_out: bool) -> int:
    safe_msg = str(_sanitize_output(str(exc)))
    if json_out:
        _emit_json(
            {
                "command": "crucible-gen4-live",
                "subcommand": subcommand,
                "error_type": type(exc).__name__,
                "error": safe_msg,
            }
        )
    else:
        print(f"crucible-gen4-live {subcommand} error: {safe_msg}", file=sys.stderr)
    return 2


def _load_text_file(raw_path: str) -> str:
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"brief file not found: {path}")
    return path.read_text(encoding="utf-8")


def _load_scars_json(raw_path: str | None) -> list[Any]:
    if not raw_path:
        return []
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"scars JSON file not found: {path}")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("scars"), list):
        return parsed["scars"]
    raise ValueError("scars JSON must be a list of scar objects/strings or {'scars': [...]}")


def _load_board_json(raw_path: str | None) -> list[Any]:
    if not raw_path:
        return []
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"board JSON file not found: {path}")
    parsed = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
        return parsed["messages"]
    raise ValueError("board JSON must be a list of board messages or {'messages': [...]}")


def _cmd_status(args: argparse.Namespace) -> int:
    json_out = bool(getattr(args, "json_out", False))
    try:
        from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
            DEFAULT_LIVE_RECEIPT_PATH,
            HoldoutGateError,
            load_receipt,
        )
    except Exception as exc:
        return _emit_error("status", exc, json_out=json_out)

    try:
        raw_receipt = getattr(args, "receipt_path", None)
        receipt_path = Path(raw_receipt) if raw_receipt else Path(DEFAULT_LIVE_RECEIPT_PATH)
        receipt = load_receipt(receipt_path)
    except (
        HoldoutGateError,
        HoldoutV2SealError,
        FileNotFoundError,
        ValueError,
        TypeError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        return _emit_error("status", exc, json_out=json_out)

    safe_receipt_path = str(_sanitize_output(str(receipt_path)))
    safe_receipt = _sanitize_output(receipt) if receipt is not None else None
    payload: dict[str, Any] = {
        "command": "crucible-gen4-live",
        "receipt_path": safe_receipt_path,
        "receipt_exists": safe_receipt is not None,
        "receipt": safe_receipt,
    }
    if json_out:
        _emit_json(payload)
    else:
        if safe_receipt is None:
            print(f"crucible-gen4-live status receipt_exists=false path={safe_receipt_path}")
        else:
            print(
                f"crucible-gen4-live status receipt_exists=true "
                f"mode={safe_receipt.get('mode')} live={safe_receipt.get('live')} "
                f"provenance={safe_receipt.get('provenance')} "
                f"clusters={safe_receipt.get('clusters_evaluated')} "
                f"train_v2_passed={safe_receipt.get('train_v2_passed')} "
                f"e_value={safe_receipt.get('e_value_gen4_vs_g0')}"
            )
    return 0


def _cmd_run_train(args: argparse.Namespace) -> int:
    json_out = bool(getattr(args, "json_out", False))
    try:
        from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
            DEFAULT_LIVE_RECEIPT_PATH,
            HoldoutGateError,
            run_368_v2_live,
        )
    except Exception as exc:
        return _emit_error("run-train", exc, json_out=json_out)

    try:
        raw_receipt = getattr(args, "receipt_path", None)
        receipt_path = Path(raw_receipt) if raw_receipt else DEFAULT_LIVE_RECEIPT_PATH
        receipt = run_368_v2_live(
            mode="train_v2",
            live=bool(getattr(args, "live", False)),
            k_branches=int(getattr(args, "k_branches", 4)),
            max_steps=int(getattr(args, "max_steps", 3)),
            seed=int(getattr(args, "seed", 42)),
            max_clusters=getattr(args, "max_clusters", None),
            budget_usd=getattr(args, "budget_usd", None),
            receipt_path=receipt_path,
        )
    except (
        HoldoutGateError,
        HoldoutV2SealError,
        FileNotFoundError,
        ValueError,
        TypeError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        return _emit_error("run-train", exc, json_out=json_out)

    safe_receipt = _sanitize_output(receipt)
    if json_out:
        _emit_json(safe_receipt)
    else:
        print(
            f"crucible-gen4-live run-train mode={safe_receipt.get('mode')} "
            f"live={safe_receipt.get('live')} provenance={safe_receipt.get('provenance')} "
            f"clusters={safe_receipt.get('clusters_evaluated')} "
            f"partial_smoke={safe_receipt.get('partial_smoke')} "
            f"train_v2_passed={safe_receipt.get('train_v2_passed')} "
            f"e_value={safe_receipt.get('e_value_gen4_vs_g0')}"
        )
    return 0


def _cmd_run_holdout(args: argparse.Namespace) -> int:
    json_out = bool(getattr(args, "json_out", False))
    try:
        from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
            DEFAULT_LIVE_RECEIPT_PATH,
            HoldoutGateError,
            run_368_v2_live,
        )
    except Exception as exc:
        return _emit_error("run-holdout", exc, json_out=json_out)

    try:
        raw_receipt = getattr(args, "receipt_path", None)
        receipt_path = Path(raw_receipt) if raw_receipt else DEFAULT_LIVE_RECEIPT_PATH
        train_receipt = getattr(args, "train_receipt", None)
        receipt = run_368_v2_live(
            mode="holdout_v2",
            expected_seal=getattr(args, "expected_seal", None),
            live=bool(getattr(args, "live", False)),
            train_receipt_path=train_receipt,
            k_branches=int(getattr(args, "k_branches", 4)),
            max_steps=int(getattr(args, "max_steps", 3)),
            seed=int(getattr(args, "seed", 42)),
            budget_usd=getattr(args, "budget_usd", None),
            receipt_path=receipt_path,
        )
    except (
        HoldoutGateError,
        HoldoutV2SealError,
        FileNotFoundError,
        ValueError,
        TypeError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        return _emit_error("run-holdout", exc, json_out=json_out)

    safe_receipt = _sanitize_output(receipt)
    if json_out:
        _emit_json(safe_receipt)
    else:
        print(
            f"crucible-gen4-live run-holdout mode={safe_receipt.get('mode')} "
            f"live={safe_receipt.get('live')} provenance={safe_receipt.get('provenance')} "
            f"clusters={safe_receipt.get('clusters_evaluated')} "
            f"e_value={safe_receipt.get('e_value_gen4_vs_g0')}"
        )
    return 0


def _cmd_compress_brief(args: argparse.Namespace) -> int:
    json_out = bool(getattr(args, "json_out", False))
    try:
        brief_file = getattr(args, "brief_file", None)
        brief_text_arg = getattr(args, "brief_text", None)
        if brief_file:
            brief_text = _load_text_file(brief_file)
        elif brief_text_arg is not None:
            brief_text = str(brief_text_arg)
        else:
            raise ValueError("one of --brief-file or --brief-text is required")

        causal_scars = _load_scars_json(getattr(args, "scars_json", None))
        board_messages = _load_board_json(getattr(args, "board_json", None))
        max_bytes = int(getattr(args, "max_bytes", MAX_MEMBRANE_BYTES))
        awake_readers = int(getattr(args, "awake_readers", 4))

        result = prepare_slim_worker_brief(
            brief_text,
            causal_scars=causal_scars,
            board_messages=board_messages,
            max_bytes=max_bytes,
            awake_readers=awake_readers,
            consumer_id=CLI_CONSUMER_ID,
        )
    except (
        HoldoutV2SealError,
        FileNotFoundError,
        ValueError,
        TypeError,
        RuntimeError,
        json.JSONDecodeError,
    ) as exc:
        return _emit_error("compress-brief", exc, json_out=json_out)

    if json_out:
        _emit_json(result.to_dict())
    else:
        print(
            f"crucible-gen4-live compress-brief "
            f"bytes={result.before_bytes}->{result.after_bytes} "
            f"saved={result.bytes_saved} "
            f"suppressed={result.dala_summary['suppressed_count']} "
            f"exempt={result.dala_summary['exempt_count']} "
            f"scars={result.membrane_summary['scars_retained_count']} "
            f"lossless={result.handoff_summary['lossless_anchors_verified']} "
            f"elapsed_ms={result.elapsed_ms:.2f}"
        )
    return 0


def _cmd_desktop_fabric_smoke(args: argparse.Namespace) -> int:
    json_out = bool(getattr(args, "json_out", False))
    try:
        from fractalpus.crucibles.live_desktop_fabric_smoke import (
            run_desktop_fabric_smoke,
        )

        synthetic = bool(getattr(args, "synthetic", False))
        prefer_live = bool(getattr(args, "live", False)) and not synthetic
        output_path = getattr(args, "output", None)
        result = run_desktop_fabric_smoke(
            prefer_live=prefer_live,
            synthetic=synthetic,
            output_path=output_path,
        )
    except Exception as exc:
        return _emit_error("desktop-fabric-smoke", exc, json_out=json_out)

    safe_result = _sanitize_output(result)
    if json_out:
        _emit_json(safe_result)
    else:
        print(
            f"crucible-gen4-live desktop-fabric-smoke ok={safe_result.get('ok')} "
            f"tier={safe_result.get('verification_tier')} "
            f"provenance={safe_result.get('provenance')} "
            f"stages={len(safe_result.get('stages', []))} "
            f"elapsed_ms={safe_result.get('elapsed_ms')}"
        )
    return 0 if bool(result.get("ok")) else 1


def cmd_crucible_gen4_live(args: argparse.Namespace) -> int:
    sub = getattr(args, "crucible_gen4_live_subcommand", None) or "status"
    if sub == "status":
        return _cmd_status(args)
    if sub == "run-train":
        return _cmd_run_train(args)
    if sub == "run-holdout":
        return _cmd_run_holdout(args)
    if sub == "compress-brief":
        return _cmd_compress_brief(args)
    if sub == "desktop-fabric-smoke":
        return _cmd_desktop_fabric_smoke(args)
    print(f"crucible-gen4-live error: unknown subcommand {sub!r}", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "crucible-gen4-live",
        help="Live Gen-4 #368-v2 LLM runner and <=4KB slim worker brief membrane.",
    )
    sub = p.add_subparsers(dest="crucible_gen4_live_subcommand")

    p_status = sub.add_parser("status", help="Inspect live Gen-4 #368-v2 receipt status.")
    p_status.add_argument("--receipt-path", default=None, help="Path to Gen-4 live receipt JSON.")
    p_status.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_status.set_defaults(func=cmd_crucible_gen4_live)

    p_train = sub.add_parser("run-train", help="Run train_v2 stage of live Gen-4 #368-v2 runner.")
    p_train.add_argument("--live", action="store_true", help="Execute real live OpenRouter calls.")
    p_train.add_argument("--k-branches", type=int, default=4, help="Number of diverse speculative branches.")
    p_train.add_argument("--max-steps", type=int, default=3, help="Max steps per branch.")
    p_train.add_argument("--seed", type=int, default=42, help="Deterministic seed.")
    p_train.add_argument("--max-clusters", type=int, default=None, help="Optional smoke bound on cluster count.")
    p_train.add_argument("--budget-usd", type=float, default=None, help="Optional USD spend cap.")
    p_train.add_argument("--receipt-path", default=None, help="Path to write receipt JSON.")
    p_train.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_train.set_defaults(func=cmd_crucible_gen4_live)

    p_holdout = sub.add_parser("run-holdout", help="Run gated holdout_v2 stage of live Gen-4 #368-v2 runner.")
    p_holdout.add_argument("--expected-seal", required=True, help="Expected HOLDOUT_V2_SEAL_SHA256 hex digest.")
    p_holdout.add_argument("--live", action="store_true", help="Execute real live OpenRouter calls.")
    p_holdout.add_argument("--train-receipt", default=None, help="Path to verified train_v2 receipt JSON.")
    p_holdout.add_argument("--k-branches", type=int, default=4, help="Number of diverse speculative branches.")
    p_holdout.add_argument("--max-steps", type=int, default=3, help="Max steps per branch.")
    p_holdout.add_argument("--seed", type=int, default=42, help="Deterministic seed.")
    p_holdout.add_argument("--budget-usd", type=float, default=None, help="Optional USD spend cap.")
    p_holdout.add_argument("--receipt-path", default=None, help="Path to write holdout receipt JSON.")
    p_holdout.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_holdout.set_defaults(func=cmd_crucible_gen4_live)

    p_compress = sub.add_parser(
        "compress-brief",
        help="Compress a worker brief through DALA, lossless handoff compression, and the <=4KB membrane.",
    )
    src_group = p_compress.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--brief-file", default=None, help="Path to raw brief text file.")
    src_group.add_argument("--brief-text", default=None, help="Inline raw brief text.")
    p_compress.add_argument("--scars-json", default=None, help="Optional path to JSON file listing causal scars.")
    p_compress.add_argument("--board-json", default=None, help="Optional path to JSON file listing board messages.")
    p_compress.add_argument(
        "--max-bytes",
        type=int,
        default=MAX_MEMBRANE_BYTES,
        help="Hard UTF-8 byte cap in [64, 4096].",
    )
    p_compress.add_argument("--awake-readers", type=int, default=4, help="Number of awake board readers for DALA.")
    p_compress.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_compress.set_defaults(func=cmd_crucible_gen4_live)

    p_smoke = sub.add_parser(
        "desktop-fabric-smoke",
        help="Run a read-only desktop frame through the merged world-fabric stages.",
    )
    p_smoke.add_argument("--synthetic", action="store_true", help="Force deterministic synthetic frame.")
    p_smoke.add_argument("--live", action="store_true", help="Attempt read-only live OS desktop capture.")
    p_smoke.add_argument("--output", default=None, help="Optional path to write smoke JSON receipt.")
    p_smoke.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON.")
    p_smoke.set_defaults(func=cmd_crucible_gen4_live)

    p.set_defaults(func=cmd_crucible_gen4_live)
    return p


COMMAND_SPEC = CommandSpec(
    name="crucible-gen4-live",
    help="Live Gen-4 #368-v2 LLM runner and <=4KB slim worker brief membrane.",
    register_parser=register_parser,
    handler=cmd_crucible_gen4_live,
    group="verification",
)
