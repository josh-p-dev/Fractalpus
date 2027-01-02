"""Autonomic Stop / Bus-Retire Honesty Ladder Truth-Check Hook (Wave-4A #4159).

Pure Python 3.10+ stdlib-safe at import time, LF line endings, zero import-time
side effects, 100% safe under ``python -I -S -B`` zero-site-packages isolation.

Supports:
  1. Hook stdin JSON mode (``Stop``, ``SessionEnd``, ``bus_retire``,
     ``PostToolUse`` on ``DONE.json`` writes) via ``handle_event(payload)`` / ``main()``.
  2. Direct CLI invocation:
     ``python -I -S -B hooks/stop_truth_check_hook.py --done-json <path> --deliverable <path> --json``
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import importlib.util
import json
from pathlib import Path
import sys
import time
from typing import Any

try:
    from hooks._hook_envelope import (
        HookEvent,
        emit_response,
        format_hook_response,
        parse_hook_event,
        read_json_file,
        read_stdin_json,
        redact_secret_text,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    HookEvent = _env_mod.HookEvent
    emit_response = _env_mod.emit_response
    format_hook_response = _env_mod.format_hook_response
    parse_hook_event = _env_mod.parse_hook_event
    read_json_file = _env_mod.read_json_file
    read_stdin_json = _env_mod.read_stdin_json
    redact_secret_text = _env_mod.redact_secret_text

__all__ = [
    "handle_event",
    "main",
]


def _load_honesty_ladder_evaluator() -> Any:
    """Lazy-load ``evaluate_honesty_ladder`` without mutating ``sys.path``."""
    try:
        from fractalpus.pilots.truth_check.honesty_ladder import evaluate_honesty_ladder

        return evaluate_honesty_ladder
    except ImportError:
        pass

    repo_root = Path(__file__).resolve().parent.parent
    mod_path = repo_root / "fractalpus" / "pilots" / "truth_check" / "honesty_ladder.py"
    if not mod_path.is_file():
        raise ImportError(f"Cannot locate honesty_ladder.py at {mod_path}")

    import types

    for pkg_name, pkg_rel in (
        ("fractalpus", ("fractalpus",)),
        ("fractalpus.pilots", ("fractalpus", "pilots")),
        ("fractalpus.pilots.truth_check", ("fractalpus", "pilots", "truth_check")),
    ):
        pkg_dir = str(repo_root.joinpath(*pkg_rel))
        existing = sys.modules.get(pkg_name)
        if existing is None:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [pkg_dir]  # type: ignore[attr-defined]
            pkg.__package__ = pkg_name
            sys.modules[pkg_name] = pkg
        elif hasattr(existing, "__path__") and pkg_dir not in list(existing.__path__):
            try:
                existing.__path__.insert(0, pkg_dir)
            except (AttributeError, TypeError):
                pass

    mod_name = "fractalpus.pilots.truth_check.honesty_ladder"
    spec = importlib.util.spec_from_file_location(mod_name, str(mod_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {mod_name} from {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod.evaluate_honesty_ladder


def _extract_done_and_deliverable(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None, Any]:
    """Extract ``(done_dict, deliverable_text, truth_check_receipt)`` from hook payload."""
    done_dict: dict[str, Any] | None = None
    deliverable_text: str | None = None
    tc_receipt: Any = payload.get("truth_check_receipt") or payload.get("truth_check_receipt_path")

    # 1. Explicit nested done_payload / done_json
    for key in ("done_payload", "done_json", "handoff"):
        val = payload.get(key)
        if isinstance(val, Mapping):
            done_dict = dict(val)
            break
        if isinstance(val, str) and val.strip():
            p = Path(val.strip())
            loaded = read_json_file(p, default=None)
            if isinstance(loaded, Mapping):
                done_dict = dict(loaded)
                break

    # 2. PostToolUse write to DONE.json
    if done_dict is None:
        tool_input: Mapping[str, Any] | None = None
        for key in ("tool_input", "toolInput", "input", "parameters", "args"):
            cand = payload.get(key)
            if isinstance(cand, Mapping):
                tool_input = cand
                break
        if tool_input is None and isinstance(payload.get("toolCall"), Mapping):
            tc_args = payload["toolCall"].get("args")
            if isinstance(tc_args, Mapping):
                tool_input = tc_args
        if tool_input is not None:
            target_path = ""
            for pk in ("file_path", "path", "Path", "TargetFile"):
                pv = tool_input.get(pk)
                if isinstance(pv, str) and pv.strip():
                    target_path = pv.strip()
                    break
            if target_path and target_path.replace("\\", "/").lower().endswith("done.json"):
                raw_content = tool_input.get("content") if "content" in tool_input else tool_input.get("Content")
                if isinstance(raw_content, Mapping):
                    done_dict = dict(raw_content)
                elif isinstance(raw_content, str) and raw_content.strip():
                    try:
                        parsed = json.loads(raw_content)
                        if isinstance(parsed, Mapping):
                            done_dict = dict(parsed)
                    except json.JSONDecodeError:
                        pass
                if done_dict is None:
                    p = Path(target_path)
                    if not p.is_absolute():
                        raw_cwd = payload.get("cwd")
                        if isinstance(raw_cwd, str) and raw_cwd.strip():
                            p = Path(raw_cwd.strip()) / p
                    loaded = read_json_file(p, default=None)
                    if isinstance(loaded, Mapping):
                        done_dict = dict(loaded)

    # 3. Direct payload fields (e.g. bus_retire or Stop with inline summary/receipts)
    if done_dict is None and any(
        k in payload
        for k in (
            "summary",
            "command_receipts",
            "receipts",
            "live_receipt",
            "claimed_tier",
            "live_verified",
            "exit_code",
            "objective_status",
            "unverified_remaining",
            "truth_check_receipt",
            "truth_check_receipt_path",
        )
    ):
        done_dict = dict(payload)

    # Deliverable text or path
    raw_deliv = payload.get("deliverable_text") or payload.get("deliverable")
    if isinstance(raw_deliv, str) and raw_deliv.strip():
        deliverable_text = raw_deliv.strip()
    elif isinstance(payload.get("deliverable_path"), str) and payload["deliverable_path"].strip():
        dp = Path(payload["deliverable_path"].strip())
        if dp.is_file():
            try:
                deliverable_text = dp.read_text(encoding="utf-8-sig")
            except OSError:
                deliverable_text = None

    return done_dict, deliverable_text, tc_receipt


_VALID_OBJECTIVE_STATUSES: frozenset[str] = frozenset({"complete", "partial", "blocked"})
_LIVE_CLAIMED_TIERS: frozenset[str] = frozenset(
    {"live_verified", "live-run", "experientially_evaluated", "human_accepted"}
)


def _is_operational_preflight_only(done_dict: Mapping[str, Any]) -> bool:
    if done_dict.get("outcome_verified") is True:
        return False
    receipts = done_dict.get("receipts")
    if isinstance(receipts, Mapping):
        if receipts.get("outcome_verified") is True:
            return False
        if (
            receipts.get("operational_only") is True
            or receipts.get("kind") in {"smartscript_preflight", "operational_preflight"}
            or (receipts.get("operational_ok") is True and receipts.get("outcome_verified") is False)
        ):
            return True
    elif isinstance(receipts, list) and receipts:
        all_preflight = all(
            isinstance(item, Mapping)
            and (
                item.get("outcome_verified") is False
                or item.get("operational_only") is True
                or item.get("kind") in {"smartscript_preflight", "operational_preflight"}
            )
            for item in receipts
        )
        if all_preflight:
            return True
    if done_dict.get("operational_ok") is True and done_dict.get("outcome_verified") is False:
        return True
    return False


def _apply_objective_status_check(
    done_dict: Mapping[str, Any] | None,
    verdict_dict: dict[str, Any],
) -> None:
    """Flag closeout/stop claims asserting complete/live_verified with unverified_remaining or preflight-only proof."""
    if not isinstance(done_dict, Mapping):
        return
    violations = list(verdict_dict.get("violations") or [])
    raw_os = done_dict.get("objective_status")
    obj_status: str | None = None
    if raw_os is not None:
        if isinstance(raw_os, str) and raw_os.strip().lower() in _VALID_OBJECTIVE_STATUSES:
            obj_status = raw_os.strip().lower()
        else:
            violations.append("invalid_objective_status")

    raw_ur = done_dict.get("unverified_remaining")
    unverified: list[str] = []
    if raw_ur is not None:
        if isinstance(raw_ur, list):
            unverified = [str(item).strip() for item in raw_ur if isinstance(item, str) and item.strip()]
        else:
            violations.append("invalid_unverified_remaining")

    if obj_status is not None:
        verdict_dict["objective_status"] = obj_status
    if raw_ur is not None:
        verdict_dict["unverified_remaining"] = unverified

    raw_tier = done_dict.get("verification_tier") or done_dict.get("claimed_tier") or verdict_dict.get("claimed_tier")
    tier_norm = str(raw_tier).strip().lower() if isinstance(raw_tier, str) else ""
    claims_complete_or_live = (
        obj_status == "complete"
        or tier_norm in _LIVE_CLAIMED_TIERS
        or done_dict.get("live_verified") is True
    )
    if claims_complete_or_live and unverified:
        violations.append("objective_complete_with_unverified_remaining")
    if claims_complete_or_live and _is_operational_preflight_only(done_dict):
        violations.append("objective_complete_operational_preflight_only")

    if violations != list(verdict_dict.get("violations") or []):
        verdict_dict["violations"] = violations
        verdict_dict["ok"] = False
        verdict_dict["verdict"] = "violation"


def handle_event(
    event: HookEvent | Mapping[str, Any],
    *,
    enable_jev_escalation: bool = False,
) -> dict[str, Any]:
    """Run deterministic S0 Honesty Ladder evaluation on a Stop/bus-retire/PostToolUse event."""
    t0 = time.perf_counter()
    try:
        raw_payload: Mapping[str, Any]
        if isinstance(event, HookEvent):
            raw_payload = event.raw if isinstance(event.raw, Mapping) else {}
        elif isinstance(event, Mapping):
            raw_payload = event
        else:
            raw_payload = {}

        done_dict, deliverable_text, tc_receipt = _extract_done_and_deliverable(raw_payload)
        evaluate_honesty_ladder = _load_honesty_ladder_evaluator()

        verdict = evaluate_honesty_ladder(
            done_dict,
            deliverable_text=deliverable_text,
            truth_check_receipt=tc_receipt,
            enable_jev_escalation=enable_jev_escalation,
        )
        verdict_dict = verdict.to_dict()
        _apply_objective_status_check(done_dict, verdict_dict)
        verdict_dict["hook_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        return verdict_dict
    except Exception as exc:  # noqa: BLE001
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        return {
            "schema_version": "HonestyLadderVerdictV1",
            "ok": True,
            "verdict": "fail_open_error",
            "tier_achieved": "none",
            "claimed_tier": "none",
            "violations": [],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "hook_elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "error": f"{type(exc).__name__}: {redacted}",
            "escalation_recommended": False,
            "jev_escalation": None,
        }


def _build_context_line(verdict: Mapping[str, Any]) -> str:
    status = "PASS" if verdict.get("ok") else "VIOLATION"
    claimed = verdict.get("claimed_tier", "none")
    achieved = verdict.get("tier_achieved", "none")
    elapsed = verdict.get("elapsed_ms", 0.0)
    violations = verdict.get("violations") or []
    v_str = f" violations={','.join(str(v) for v in violations)}" if violations else ""
    return (
        f"[stop_truth_check_hook] {status} "
        f"claimed={claimed} achieved={achieved} elapsed_ms={elapsed}{v_str}"
    )


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="stop_truth_check_hook",
        description="Autonomic Stop / Bus-Retire Honesty Ladder Truth-Check Hook.",
    )
    parser.add_argument("--done-json", default="", help="Path to DONE.json file.")
    parser.add_argument("--deliverable", default="", help="Path to deliverable markdown file.")
    parser.add_argument("--truth-check-receipt", default="", help="Path to TruthCheckReceiptV1 JSON file.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--enable-jev", action="store_true", help="Enable optional hosted Jev S1 escalation.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entrypoint for both hook stdin JSON mode and direct CLI invocation."""
    args = _parse_cli_args(argv)
    cli_mode = bool(args.done_json or args.deliverable or args.truth_check_receipt)

    if cli_mode:
        payload: dict[str, Any] = {}
        if args.done_json:
            loaded = read_json_file(args.done_json, default=None)
            payload["done_payload"] = loaded if isinstance(loaded, Mapping) else {}
        if args.deliverable:
            payload["deliverable_path"] = args.deliverable
        if args.truth_check_receipt:
            payload["truth_check_receipt_path"] = args.truth_check_receipt
        verdict = handle_event(payload, enable_jev_escalation=bool(args.enable_jev))
        if args.json:
            sys.stdout.write(json.dumps(verdict, sort_keys=True) + "\n")
            sys.stdout.flush()
        else:
            sys.stdout.write(_build_context_line(verdict) + "\n")
            sys.stdout.flush()
        return 0 if verdict.get("ok") else 1

    # Hook stdin JSON mode (always fail-open so host never crashes)
    harness: Any = "generic"
    event_type: Any = "PostToolUse"
    verdict: dict[str, Any] = {}
    try:
        raw = read_stdin_json(default={})
        ev = parse_hook_event(raw)
        harness = ev.harness
        event_type = ev.event_type
        verdict = handle_event(ev, enable_jev_escalation=bool(args.enable_jev))
    except Exception as exc:  # noqa: BLE001
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        verdict = {
            "schema_version": "HonestyLadderVerdictV1",
            "ok": True,
            "verdict": "fail_open_error",
            "tier_achieved": "none",
            "claimed_tier": "none",
            "violations": [],
            "elapsed_ms": 0.0,
            "error": f"{type(exc).__name__}: {redacted}",
        }

    try:
        response = format_hook_response(
            decision="allow",
            harness=harness,
            event_type=event_type,
            additional_context=_build_context_line(verdict),
        )
        response["honestyLadder"] = verdict
        emit_response(response)
    except Exception:  # noqa: BLE001
        try:
            sys.stdout.write('{"decision": "allow"}\n')
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
