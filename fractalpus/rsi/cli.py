"""CLI entrypoint for the Fractalpus RSI spine (`python -m fractalpus.rsi`).

Exit codes:
  0 = ok
  1 = gate / eval / IO failure
  2 = invalid args / unsafe path
  3 = immutable rail violation (`IMMUTABLE_RAIL_EXIT_CODE`)
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_BAD_ARGS = 2
EXIT_IMMUTABLE_RAIL = 3


class _CliUsageError(Exception):
    """Raised by `_RsiArgumentParser` instead of calling `sys.exit` directly."""


class _RsiArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise _CliUsageError(message)


def _wants_json(argv: Sequence[str]) -> bool:
    return "--json" in argv


def _emit_output(
    payload: Mapping[str, Any],
    *,
    as_json: bool,
    text: str | None = None,
    stream: Any = None,
) -> None:
    out = stream if stream is not None else sys.stdout
    if as_json:
        out.write(json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    else:
        out.write((text if text is not None else json.dumps(dict(payload), sort_keys=True)) + "\n")


def _parse_csv_or_list(values: Sequence[str] | str | None) -> list[str]:
    if values is None:
        return []
    raw_items = [values] if isinstance(values, str) else list(values)
    result: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _resolve_ops_dir(repo_root: str, ops_dir: str | None) -> Path:
    if ops_dir is not None:
        return Path(ops_dir)
    return Path(repo_root) / ".ops"


def _immutable_violation_payload(exc: Exception) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "immutable_rail_violation",
        "exit_code": EXIT_IMMUTABLE_RAIL,
        "violation_code": getattr(exc, "violation_code", getattr(exc, "code", "NC-RAIL-01")),
        "target": str(getattr(exc, "target", "")),
        "reason": str(getattr(exc, "reason", str(exc))),
        "details": dict(getattr(exc, "details", {}) or {}),
    }


def _count_jsonl_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    count = 0
    try:
        with path.open("rb") as fh:
            for line in fh:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


def _handle_status(args: argparse.Namespace) -> int:
    from .immutable_rails import ImmutableRailViolation, verify_sha256_manifest

    ops_dir = Path(args.ops_dir)
    repo_root = Path(args.repo_root)
    rsi_dir = ops_dir / "rsi"

    manifest_path = rsi_dir / "immutable_manifest.json"
    if not manifest_path.is_file():
        alt_manifest = ops_dir / "immutable_manifest.json"
        if alt_manifest.is_file():
            manifest_path = alt_manifest

    manifest_status: dict[str, Any] = {"present": False, "valid": None, "reasons": []}
    if manifest_path.is_file():
        manifest_status["present"] = True
        manifest_status["path"] = str(manifest_path)
        try:
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            ok, reasons = verify_sha256_manifest(repo_root, manifest_data, ops_dir=ops_dir)
            manifest_status["valid"] = bool(ok)
            manifest_status["reasons"] = list(reasons)
            if not ok:
                payload = {
                    "ok": False,
                    "error": "immutable_rail_violation",
                    "exit_code": EXIT_IMMUTABLE_RAIL,
                    "violation_code": "NC-RAIL-01",
                    "target": str(manifest_path),
                    "reason": "; ".join(reasons) or "immutable manifest verification failed",
                    "details": {"reasons": list(reasons)},
                    "manifest": manifest_status,
                }
                _emit_output(
                    payload,
                    as_json=args.json,
                    text=f"immutable rail violation: {payload['reason']}",
                    stream=sys.stderr if not args.json else sys.stdout,
                )
                return EXIT_IMMUTABLE_RAIL
        except ImmutableRailViolation as exc:
            payload = _immutable_violation_payload(exc)
            _emit_output(
                payload,
                as_json=args.json,
                text=f"immutable rail violation [{payload['violation_code']}]: {payload['reason']}",
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_IMMUTABLE_RAIL
        except (OSError, ValueError) as exc:
            manifest_status["valid"] = False
            manifest_status["reasons"] = [f"failed to read manifest: {exc}"]

    counts = {
        "events": _count_jsonl_lines(rsi_dir / "events.jsonl"),
        "lineage": _count_jsonl_lines(rsi_dir / "lineage.jsonl"),
        "snapshots": _count_jsonl_lines(rsi_dir / "wave_snapshots.jsonl"),
        "retire_queue": _count_jsonl_lines(rsi_dir / "retire_queue.jsonl"),
    }
    payload = {
        "ok": True,
        "command": "status",
        "ops_dir": str(ops_dir),
        "repo_root": str(repo_root),
        "rsi_dir_exists": rsi_dir.is_dir(),
        "counts": counts,
        "manifest": manifest_status,
    }
    text = (
        f"rsi status ok | events={counts['events']} lineage={counts['lineage']} "
        f"snapshots={counts['snapshots']} retire_queue={counts['retire_queue']} "
        f"manifest={'valid' if manifest_status['valid'] else ('absent' if not manifest_status['present'] else 'invalid')}"
    )
    _emit_output(payload, as_json=args.json, text=text)
    return EXIT_OK


def _handle_consult(args: argparse.Namespace) -> int:
    from .consult import consult_context

    ops_dir = _resolve_ops_dir(args.repo_root, args.ops_dir)
    if args.max_chars < 0 or args.budget_ms < 0:
        payload = {"ok": False, "error": "invalid_args", "reason": "max_chars and budget_ms must be >= 0"}
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    result = consult_context(
        repo_root=Path(args.repo_root),
        ops_dir=ops_dir,
        slot=args.slot,
        level=args.level,
        role=args.role,
        owned_globs=_parse_csv_or_list(args.owned_globs),
        tags=_parse_csv_or_list(args.tags),
        brief_text=args.brief,
        wave_id=args.wave_id,
        max_chars=args.max_chars,
        budget_ms=args.budget_ms,
        use_cache=not args.no_cache,
    )
    payload = {"ok": True, "command": "consult", **dict(result)}
    _emit_output(payload, as_json=args.json, text=result.get("prompt_block", ""))
    return EXIT_OK


def _handle_harvest(args: argparse.Namespace) -> int:
    from .harvest import harvest_wave

    try:
        result = harvest_wave(Path(args.ops_dir), wave_id=args.wave_id, dry_run=args.dry_run)
    except ValueError as exc:
        payload = {"ok": False, "error": "invalid_args", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=f"invalid args: {exc}", stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS
    except Exception as exc:
        payload = {"ok": False, "error": "harvest_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=f"harvest failed: {exc}", stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {"ok": True, "command": "harvest", **dict(result)}
    deltas = result.get("deltas", {}) if isinstance(result, Mapping) else {}
    text = f"harvest ok | total_new_lines={deltas.get('total_new_lines', 0)} dry_run={args.dry_run}"
    _emit_output(payload, as_json=args.json, text=text)
    return EXIT_OK


def _handle_propose(args: argparse.Namespace) -> int:
    from .immutable_rails import (
        ImmutableRailViolation,
        check_diff_immutable,
        check_path_immutable,
    )

    repo_root = Path(args.repo_root)
    ops_dir = _resolve_ops_dir(args.repo_root, args.ops_dir)
    diff_text = ""

    if args.patch_file is not None:
        patch_path = Path(args.patch_file)
        if not patch_path.is_file():
            payload = {
                "ok": False,
                "error": "invalid_args",
                "exit_code": EXIT_BAD_ARGS,
                "reason": f"patch file does not exist: {patch_path}",
            }
            _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_BAD_ARGS
        try:
            diff_text = patch_path.read_text(encoding="utf-8")
        except OSError as exc:
            payload = {"ok": False, "error": "io_error", "reason": str(exc)}
            _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_FAILURE

    try:
        if args.patch_file is not None:
            check_diff_immutable(
                args.target,
                diff_text=diff_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        else:
            check_path_immutable(
                args.target,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
    except ImmutableRailViolation as exc:
        payload = _immutable_violation_payload(exc)
        _emit_output(
            payload,
            as_json=args.json,
            text=f"immutable rail violation [{payload['violation_code']}] on {payload['target']}: {payload['reason']}",
            stream=sys.stderr if not args.json else sys.stdout,
        )
        return EXIT_IMMUTABLE_RAIL
    except ValueError as exc:
        payload = {"ok": False, "error": "invalid_args", "exit_code": EXIT_BAD_ARGS, "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    digest_input = json.dumps(
        {
            "surface": args.surface,
            "target": args.target,
            "tier": str(args.tier),
            "rationale": args.rationale,
            "diff_sha256": hashlib.sha256(diff_text.encode("utf-8")).hexdigest() if diff_text else "",
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    mutation_id = "mut-" + hashlib.sha256(digest_input).hexdigest()[:12]

    payload = {
        "ok": True,
        "command": "propose",
        "mutation_id": mutation_id,
        "surface": args.surface,
        "target": args.target,
        "tier": str(args.tier),
        "rationale": args.rationale,
        "patch_file": args.patch_file,
        "ops_dir": str(ops_dir),
        "repo_root": str(repo_root),
        "immutable_check": "allowed",
    }
    _emit_output(payload, as_json=args.json, text=f"proposal allowed | mutation_id={mutation_id} target={args.target}")
    return EXIT_OK


def _handle_retire_audit(args: argparse.Namespace) -> int:
    from .retire import audit_retirements

    ops_dir = _resolve_ops_dir(args.repo_root, args.ops_dir)
    if args.stale_days < 0:
        payload = {"ok": False, "error": "invalid_args", "reason": "stale_days must be >= 0"}
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    try:
        result = audit_retirements(
            repo_root=Path(args.repo_root),
            ops_dir=ops_dir,
            emit_patches=args.emit_patches,
            dry_run=args.dry_run,
            stale_days=args.stale_days,
            patch_out_dir=Path(args.patch_out_dir) if args.patch_out_dir else None,
        )
    except ValueError as exc:
        payload = {"ok": False, "error": "unsafe_output_path", "exit_code": EXIT_BAD_ARGS, "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS
    except Exception as exc:
        payload = {"ok": False, "error": "retire_audit_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {"ok": True, "command": "retire-audit", **dict(result)}
    text = (
        f"retire-audit ok | expired={result.get('expired_count', 0)} "
        f"stale_smartscripts={result.get('stale_smartscripts_count', 0)} dry_run={args.dry_run}"
    )
    _emit_output(payload, as_json=args.json, text=text)
    return EXIT_OK


def _try_import_optional(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name, __package__)
    except ImportError:
        return None


def _handle_shadow_eval(args: argparse.Namespace) -> int:
    from .immutable_rails import ImmutableRailViolation

    mod = _try_import_optional(".experiment") or _try_import_optional(".loop")
    if mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "shadow-eval",
            "reason": "neither fractalpus.rsi.experiment nor fractalpus.rsi.loop is available",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    fn = getattr(mod, "shadow_eval", None) or getattr(mod, "run_shadow_eval", None)
    if not callable(fn):
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "shadow-eval",
            "reason": f"{mod.__name__} does not expose shadow_eval/run_shadow_eval",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    try:
        result = fn(
            mutation_id=args.mutation_id,
            ops_dir=Path(args.ops_dir),
            holdout_pack=args.holdout_pack,
            min_effect_size=args.min_effect_size,
        )
    except ImmutableRailViolation as exc:
        payload = _immutable_violation_payload(exc)
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_IMMUTABLE_RAIL
    except Exception as exc:
        payload = {"ok": False, "error": "shadow_eval_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {"ok": True, "command": "shadow-eval", "result": result}
    _emit_output(payload, as_json=args.json)
    return EXIT_OK


def _handle_promote(args: argparse.Namespace) -> int:
    from .immutable_rails import ImmutableRailViolation

    mod = _try_import_optional(".autopr") or _try_import_optional(".loop")
    if mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "promote",
            "reason": "neither fractalpus.rsi.autopr nor fractalpus.rsi.loop is available",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    fn = getattr(mod, "promote", None) or getattr(mod, "promote_mutation", None)
    if not callable(fn):
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "promote",
            "reason": f"{mod.__name__} does not expose promote/promote_mutation",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    try:
        result = fn(
            mutation_id=args.mutation_id,
            ops_dir=Path(args.ops_dir),
            dry_run=args.dry_run,
            auto_pr=args.auto_pr,
        )
    except ImmutableRailViolation as exc:
        payload = _immutable_violation_payload(exc)
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_IMMUTABLE_RAIL
    except Exception as exc:
        payload = {"ok": False, "error": "promote_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {"ok": True, "command": "promote", "result": result}
    _emit_output(payload, as_json=args.json)
    return EXIT_OK


def _handle_rollback(args: argparse.Namespace) -> int:
    fn = None
    source_name = ""
    for mod_name, fn_names in (
        (".autopr", ("rollback", "rollback_promotion")),
        (".loop", ("rollback", "rollback_promotion")),
        (".lineage", ("rollback_promotion",)),
    ):
        mod = _try_import_optional(mod_name)
        if mod is None:
            continue
        for candidate in fn_names:
            attr = getattr(mod, candidate, None)
            if callable(attr):
                fn = attr
                source_name = f"{mod.__name__}.{candidate}"
                break
        if fn is not None:
            break

    if fn is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "rollback",
            "mutation_id": args.mutation_id,
            "reason": "no rollback handler available in autopr, loop, or lineage",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    try:
        result = fn(
            mutation_id=args.mutation_id,
            ops_dir=Path(args.ops_dir),
            dry_run=args.dry_run,
        )
    except Exception as exc:
        payload = {"ok": False, "error": "rollback_failed", "handler": source_name, "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {"ok": True, "command": "rollback", "handler": source_name, "result": result}
    _emit_output(payload, as_json=args.json)
    return EXIT_OK


def _handle_cycle(args: argparse.Namespace) -> int:
    from .harvest import harvest_wave
    from .immutable_rails import ImmutableRailViolation

    mod = _try_import_optional(".loop")
    if mod is not None:
        fn = getattr(mod, "run_cycle", None) or getattr(mod, "cycle", None)
        if callable(fn):
            try:
                result = fn(
                    ops_dir=Path(args.ops_dir),
                    repo_root=Path(args.repo_root),
                    wave_id=args.wave_id,
                    dry_run=args.dry_run,
                )
            except ImmutableRailViolation as exc:
                payload = _immutable_violation_payload(exc)
                _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_IMMUTABLE_RAIL
            except Exception as exc:
                payload = {"ok": False, "error": "cycle_failed", "reason": str(exc)}
                _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            payload = {"ok": True, "command": "cycle", "result": result}
            _emit_output(payload, as_json=args.json)
            return EXIT_OK

    harvest_result: dict[str, Any] | None = None
    harvest_error: str | None = None
    try:
        harvest_result = harvest_wave(Path(args.ops_dir), wave_id=args.wave_id, dry_run=args.dry_run)
    except Exception as exc:
        harvest_error = str(exc)

    payload = {
        "ok": False,
        "error": "module_unavailable",
        "command": "cycle",
        "reason": "fractalpus.rsi.loop is unavailable; ran harvest fallback only",
        "harvest": harvest_result,
        "harvest_error": harvest_error,
    }
    _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
    return EXIT_FAILURE


def _build_parser() -> _RsiArgumentParser:
    parser = _RsiArgumentParser(prog="python -m fractalpus.rsi", description="Fractalpus RSI spine CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect RSI spine state and immutable rail manifest.")
    p_status.add_argument("--ops-dir", default=".ops")
    p_status.add_argument("--repo-root", default=".")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(handler=_handle_status)

    p_consult = sub.add_parser("consult", help="Build pre-flight organism context (fail-open).")
    p_consult.add_argument("--repo-root", default=".")
    p_consult.add_argument("--ops-dir", default=None)
    p_consult.add_argument("--slot", default="")
    p_consult.add_argument("--level", default="")
    p_consult.add_argument("--role", default="")
    p_consult.add_argument("--owned-globs", action="append", default=[])
    p_consult.add_argument("--tags", default="")
    p_consult.add_argument("--brief", default="")
    p_consult.add_argument("--wave-id", default=None)
    p_consult.add_argument("--max-chars", type=int, default=900)
    p_consult.add_argument("--budget-ms", type=float, default=100.0)
    p_consult.add_argument("--no-cache", action="store_true")
    p_consult.add_argument("--json", action="store_true")
    p_consult.set_defaults(handler=_handle_consult)

    p_harvest = sub.add_parser("harvest", help="Harvest new telemetry lines into a wave snapshot.")
    p_harvest.add_argument("--ops-dir", default=".ops")
    p_harvest.add_argument("--wave-id", default=None)
    p_harvest.add_argument("--dry-run", action="store_true")
    p_harvest.add_argument("--json", action="store_true")
    p_harvest.set_defaults(handler=_handle_harvest)

    p_propose = sub.add_parser("propose", help="Validate a proposed mutation against immutable rails.")
    p_propose.add_argument("--surface", required=True)
    p_propose.add_argument("--target", required=True)
    p_propose.add_argument("--repo-root", default=".")
    p_propose.add_argument("--ops-dir", default=None)
    p_propose.add_argument("--patch-file", default=None)
    p_propose.add_argument("--rationale", default="")
    p_propose.add_argument("--tier", default="1")
    p_propose.add_argument("--json", action="store_true")
    p_propose.set_defaults(handler=_handle_propose)

    p_retire = sub.add_parser("retire-audit", help="Audit expired rules and stale SmartScripts.")
    p_retire.add_argument("--repo-root", default=".")
    p_retire.add_argument("--ops-dir", default=None)
    p_retire.add_argument("--patch-out-dir", default=None)
    p_retire.add_argument("--emit-patches", action="store_true")
    p_retire.add_argument("--dry-run", action="store_true")
    p_retire.add_argument("--stale-days", type=int, default=30)
    p_retire.add_argument("--json", action="store_true")
    p_retire.set_defaults(handler=_handle_retire_audit)

    p_shadow = sub.add_parser("shadow-eval", help="Run shadow evaluation for a proposed mutation.")
    p_shadow.add_argument("--mutation-id", default=None)
    p_shadow.add_argument("--ops-dir", default=".ops")
    p_shadow.add_argument("--holdout-pack", default=None)
    p_shadow.add_argument("--min-effect-size", type=float, default=0.0)
    p_shadow.add_argument("--json", action="store_true")
    p_shadow.set_defaults(handler=_handle_shadow_eval)

    p_promote = sub.add_parser("promote", help="Promote an evaluated mutation.")
    p_promote.add_argument("--mutation-id", default=None)
    p_promote.add_argument("--ops-dir", default=".ops")
    p_promote.add_argument("--dry-run", action="store_true")
    p_promote.add_argument("--auto-pr", action="store_true")
    p_promote.add_argument("--json", action="store_true")
    p_promote.set_defaults(handler=_handle_promote)

    p_rollback = sub.add_parser("rollback", help="Roll back a promoted mutation.")
    p_rollback.add_argument("--mutation-id", required=True)
    p_rollback.add_argument("--ops-dir", default=".ops")
    p_rollback.add_argument("--dry-run", action="store_true")
    p_rollback.add_argument("--json", action="store_true")
    p_rollback.set_defaults(handler=_handle_rollback)

    p_cycle = sub.add_parser("cycle", help="Run a full RSI cycle via loop module.")
    p_cycle.add_argument("--ops-dir", default=".ops")
    p_cycle.add_argument("--repo-root", default=".")
    p_cycle.add_argument("--wave-id", default=None)
    p_cycle.add_argument("--dry-run", action="store_true")
    p_cycle.add_argument("--json", action="store_true")
    p_cycle.set_defaults(handler=_handle_cycle)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    as_json = _wants_json(raw_argv)
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except _CliUsageError as exc:
        payload = {"ok": False, "error": "invalid_args", "exit_code": EXIT_BAD_ARGS, "reason": str(exc)}
        _emit_output(
            payload,
            as_json=as_json,
            text=f"error: {exc}",
            stream=sys.stderr if not as_json else sys.stdout,
        )
        return EXIT_BAD_ARGS
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_OK
        return code

    return int(args.handler(args))
