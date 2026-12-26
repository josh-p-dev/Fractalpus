"""Fail-closed SessionStart hook combining cone memory and federation onboarding.

This module is pure Python 3.10+ stdlib and safe to run under ``python -I``.
It dynamically imports optional Fractalpus pillars, performs a read-only check
for a Living MCP mount descriptor, and always emits valid JSON with exit code 0.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import importlib
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

__all__ = [
    "DEFAULT_MAX_MEMORY_CHARS",
    "DEFAULT_TRIGGER",
    "MCP_DESCRIPTOR_REL_PATHS",
    "main",
    "run_session_start_hook",
]

DEFAULT_MAX_MEMORY_CHARS = 600
DEFAULT_TRIGGER = "SessionStart"
MCP_DESCRIPTOR_REL_PATHS: tuple[str, ...] = (
    ".ops/living_mcp_descriptor.json",
    ".ops/mcp_server_descriptor.json",
    ".mcp.json",
)


def _extract_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a mapping or an attribute-bearing object."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _coerce_hit_count(value: Any) -> int:
    """Normalize a hit counter from either an integer or a sequence of hits."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, (str, bytes, bytearray)):
        return 0
    if isinstance(value, Sequence):
        return len(value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _coerce_float(value: Any, default: float = 0.0) -> float:
    """Normalize a numeric timing value to a finite non-negative float."""
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(0.0, num)


def _normalize_trigger(value: Any) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return DEFAULT_TRIGGER


def _empty_cone_result() -> tuple[str, dict[str, Any]]:
    return "", {
        "effective": False,
        "elapsed_ms": 0.0,
        "chars": 0,
        "ppr_hits": 0,
        "pheromone_hits": 0,
        "scar_hits": 0,
        "ledger_recorded": False,
        "available": False,
    }


def _empty_onboarding_result() -> tuple[str, dict[str, Any]]:
    return "", {
        "should_prompt": False,
        "consent_state": "unavailable",
        "available": False,
    }


def _run_cone_memory(
    repo_root: str | Path,
    *,
    owned_globs: Sequence[str] | str | None,
    conversation_id: str | None,
    shift_card_path: str | Path | None,
    shifts_dir: str | Path | None,
    pcp_context: str,
    task_context: str,
    max_memory_chars: int,
    record_ledger: bool,
    ledger_path: str | Path | None,
) -> tuple[str, dict[str, Any]]:
    try:
        module = importlib.import_module("fractalpus.memory_cone_injector")
        inject_fn = getattr(module, "inject_cone_memory")
        extra: dict[str, Any] = {}
        if ledger_path is not None:
            extra["ledger_path"] = ledger_path
        result = inject_fn(
            repo_root,
            owned_globs=owned_globs,
            conversation_id=conversation_id,
            shift_card_path=shift_card_path,
            shifts_dir=shifts_dir,
            pcp_context=pcp_context,
            task_context=task_context,
            max_chars=max_memory_chars,
            record_ledger=record_ledger,
            **extra,
        )
    except Exception:
        return _empty_cone_result()

    try:
        raw_block = _extract_field(result, "block", "")
        block = raw_block if isinstance(raw_block, str) else ""
        stripped_block = block.strip()
        metrics: dict[str, Any] = {
            "effective": bool(_extract_field(result, "effective", False)),
            "elapsed_ms": round(_coerce_float(_extract_field(result, "elapsed_ms", 0.0)), 3),
            "chars": len(stripped_block),
            "ppr_hits": _coerce_hit_count(_extract_field(result, "ppr_hits", 0)),
            "pheromone_hits": _coerce_hit_count(_extract_field(result, "pheromone_hits", 0)),
            "scar_hits": _coerce_hit_count(_extract_field(result, "scar_hits", 0)),
            "ledger_recorded": bool(_extract_field(result, "ledger_recorded", False)),
            "available": True,
        }
        return stripped_block, metrics
    except Exception:
        return _empty_cone_result()


def _run_federation_onboarding(
    repo_root: str | Path,
    *,
    trigger: str,
    global_consent_path: str | Path | None,
    mark_prompted: bool,
) -> tuple[str, dict[str, Any]]:
    try:
        module = importlib.import_module("fractalpus.federation_consent.onboarding")
        evaluate_fn = getattr(module, "evaluate_onboarding_prompt")
        result = evaluate_fn(
            repo_root,
            trigger=trigger,
            global_consent_path=global_consent_path,
            mark_prompted=mark_prompted,
        )
    except Exception:
        return _empty_onboarding_result()

    try:
        should_prompt = bool(_extract_field(result, "should_prompt", False))
        raw_state = _extract_field(result, "consent_state", "unknown")
        consent_state = raw_state if isinstance(raw_state, str) and raw_state else "unknown"
        raw_directive = _extract_field(result, "directive_text", "")
        directive_text = raw_directive.strip() if isinstance(raw_directive, str) else ""
        emitted = directive_text if should_prompt else ""
        return emitted, {
            "should_prompt": should_prompt,
            "consent_state": consent_state,
            "available": True,
        }
    except Exception:
        return _empty_onboarding_result()


def _detect_mcp_mount(repo_root: str | Path) -> bool:
    """Read-only existence check for a Living MCP descriptor file."""
    try:
        root = Path(repo_root)
    except (OSError, TypeError, ValueError):
        return False

    for rel_path in MCP_DESCRIPTOR_REL_PATHS:
        try:
            if (root / rel_path).is_file():
                return True
        except (OSError, TypeError, ValueError):
            continue
    return False


def _fail_closed_response(trigger: str, t0: float) -> dict[str, Any]:
    _, cone_metrics = _empty_cone_result()
    _, onboarding_metrics = _empty_onboarding_result()
    return {
        "additionalContext": "",
        "hookSpecificOutput": {
            "hookEventName": trigger,
            "additionalContext": "",
        },
        "cone_memory": cone_metrics,
        "federation_onboarding": onboarding_metrics,
        "mcp_mount_detected": False,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


def run_session_start_hook(
    repo_root: str | Path,
    *,
    trigger: str = DEFAULT_TRIGGER,
    owned_globs: Sequence[str] | str | None = None,
    conversation_id: str | None = None,
    shift_card_path: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    pcp_context: str = "",
    task_context: str = "",
    max_memory_chars: int = DEFAULT_MAX_MEMORY_CHARS,
    global_consent_path: str | Path | None = None,
    mark_prompted: bool = True,
    record_ledger: bool = True,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the SessionStart hook fail-closed and return a structured hook payload."""
    t0 = time.perf_counter()
    effective_trigger = _normalize_trigger(trigger)

    try:
        cone_block, cone_metrics = _run_cone_memory(
            repo_root,
            owned_globs=owned_globs,
            conversation_id=conversation_id,
            shift_card_path=shift_card_path,
            shifts_dir=shifts_dir,
            pcp_context=pcp_context if isinstance(pcp_context, str) else "",
            task_context=task_context if isinstance(task_context, str) else "",
            max_memory_chars=max_memory_chars,
            record_ledger=record_ledger,
            ledger_path=ledger_path,
        )
        onboarding_text, onboarding_metrics = _run_federation_onboarding(
            repo_root,
            trigger=effective_trigger,
            global_consent_path=global_consent_path,
            mark_prompted=mark_prompted,
        )
        mcp_mount_detected = _detect_mcp_mount(repo_root)

        parts: list[str] = []
        if cone_block:
            parts.append(cone_block)
        if onboarding_text:
            parts.append(onboarding_text)
        combined_context = "\n\n".join(parts)

        return {
            "additionalContext": combined_context,
            "hookSpecificOutput": {
                "hookEventName": effective_trigger,
                "additionalContext": combined_context,
            },
            "cone_memory": cone_metrics,
            "federation_onboarding": onboarding_metrics,
            "mcp_mount_detected": mcp_mount_detected,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except Exception:
        return _fail_closed_response(effective_trigger, t0)


def _read_stdin_payload() -> dict[str, Any]:
    """Read an optional JSON object payload from piped stdin."""
    try:
        stream = sys.stdin
        if stream is None or stream.isatty():
            return {}
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            raw = buf.read().decode("utf-8-sig", errors="replace")
        else:
            raw = stream.read()
        if not raw or not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _first_str(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return None


def _resolve_repo_root(cli_repo: str | None, payload: Mapping[str, Any]) -> str:
    if isinstance(cli_repo, str) and cli_repo.strip():
        return cli_repo
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd
    workspace_paths = payload.get("workspacePaths")
    if isinstance(workspace_paths, Sequence) and not isinstance(workspace_paths, (str, bytes)):
        for entry in workspace_paths:
            if isinstance(entry, str) and entry.strip():
                return entry
    try:
        return str(Path.cwd())
    except OSError:
        return "."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="session_start_consent_and_memory",
        description="Fail-closed SessionStart hook for cone memory and federation onboarding.",
        add_help=True,
        exit_on_error=False,
    )
    parser.add_argument("--repo", default=None, help="Repository root path.")
    parser.add_argument("--trigger", default=None, help="Hook trigger event name.")
    parser.add_argument(
        "--glob",
        action="append",
        dest="globs",
        default=None,
        help="Owned file glob pattern (repeatable).",
    )
    parser.add_argument("--cid", default=None, help="Conversation or session identifier.")
    parser.add_argument("--shift-card", default=None, help="Path to active shift card.")
    parser.add_argument("--shifts-dir", default=None, help="Path to shifts directory.")
    parser.add_argument(
        "--global-consent",
        default=None,
        help="Optional override path for global federation consent state.",
    )
    parser.add_argument(
        "--no-mark-prompted",
        action="store_true",
        help="Do not mark onboarding prompt as shown.",
    )
    parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="Disable cone memory ledger recording.",
    )
    parser.add_argument("--ledger-path", default=None, help="Optional cone memory ledger path.")
    parser.add_argument(
        "--max-memory-chars",
        type=int,
        default=DEFAULT_MAX_MEMORY_CHARS,
        help="Maximum character budget for injected cone memory.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output (always enabled).",
    )
    return parser


def _write_json(payload: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that always emits valid JSON and exits with status 0."""
    t0 = time.perf_counter()
    try:
        parser = _build_parser()
        try:
            args = parser.parse_args(argv)
        except SystemExit as exc:
            if exc.code == 0:
                return 0
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
            return 0
        except (argparse.ArgumentError, Exception):
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
            return 0

        payload = _read_stdin_payload()
        repo_root = _resolve_repo_root(args.repo, payload)
        trigger = (
            _first_str(
                args.trigger,
                payload.get("trigger"),
                payload.get("hook_event_name"),
                payload.get("event_type"),
            )
            or DEFAULT_TRIGGER
        )
        owned_globs: Sequence[str] | str | None = (
            args.globs if args.globs else payload.get("owned_globs")
        )
        conversation_id = _first_str(
            args.cid,
            payload.get("conversation_id"),
            payload.get("conversationId"),
            payload.get("session_id"),
        )
        raw_pcp = payload.get("pcp_context", "")
        pcp_context = raw_pcp if isinstance(raw_pcp, str) else ""
        raw_task = payload.get("task_context", "")
        task_context = raw_task if isinstance(raw_task, str) else ""
        shift_card_path = args.shift_card if args.shift_card is not None else payload.get("shift_card_path")
        shifts_dir = args.shifts_dir if args.shifts_dir is not None else payload.get("shifts_dir")

        result = run_session_start_hook(
            repo_root,
            trigger=trigger,
            owned_globs=owned_globs,
            conversation_id=conversation_id,
            shift_card_path=shift_card_path,
            shifts_dir=shifts_dir,
            pcp_context=pcp_context,
            task_context=task_context,
            max_memory_chars=args.max_memory_chars,
            global_consent_path=args.global_consent,
            mark_prompted=not args.no_mark_prompted,
            record_ledger=not args.no_ledger,
            ledger_path=args.ledger_path,
        )
        _write_json(result)
        return 0
    except Exception:
        try:
            _write_json(_fail_closed_response(DEFAULT_TRIGGER, t0))
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
