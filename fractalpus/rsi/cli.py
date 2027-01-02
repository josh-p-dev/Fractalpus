# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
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
import inspect
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Mapping, Sequence
import uuid

from fractalpus.crucibles.rsi_60m_compounding_proof import (
    DEFAULT_WINDOW_MINUTES,
    evaluate_existing_proof,
    run_live_proof_crucible,
)
from fractalpus.rsi.proof_receipt import (
    render_proof_receipt_markdown,
    verify_proof_receipt_digest,
)
from fractalpus.rsi.native_scar_cluster_bridge import (
    cluster_scars as _cluster_scars_s0,
)
from fractalpus.rsi.retire_safety_verifier import (
    verify_retire_batch,
    verify_retire_candidate,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_BAD_ARGS = 2
EXIT_IMMUTABLE_RAIL = 3

_ORGAN_ID = "fractalpus.rsi.cli"
_CONSUMER_ID = "fractalpus.commands.rsi_cli_consumer"
_SURFACE = "cli"
_EVENT = "rsi.cli.command_executed"


_READ_ONLY_COMMANDS = frozenset({"status", "organs", "consult", "proof", "retire-verify"})
_MUTATING_COMMANDS = frozenset(
    {
        "propose",
        "shadow-eval",
        "promote",
        "rollback",
        "retire-audit",
    }
)


def cluster_scars_via_s0(
    scars: Sequence[Mapping[str, Any] | str],
    *,
    force_python: bool = False,
) -> dict[str, Any]:
    """Cluster RSI scar entries through the Pure-Blood S0 bridge (with fallback)."""
    return _cluster_scars_s0(scars, force_python=force_python)


def _emit_rsi_decision_effect(
    *,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    dry_run: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    if dry_run and not os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else str(provenance or "live_execution")
    eff = False if dry_run else bool(effective)
    eff_crashed = False if dry_run else bool(crashed)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": activation_mechanism,
        "surface": _SURFACE,
        "event": _EVENT,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if eff_crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"rsi:{_SURFACE}:{_EVENT}",
            invoked=True,
            effective=bool(eff),
            provenance=eff_prov,
            decision_contract=contract,
            decision_effect=effect,
            detail=detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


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


def _coerce_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _extract_shadow_eval_count(result: Any) -> int:
    if not isinstance(result, Mapping):
        return 0
    raw_results = result.get("results")
    if isinstance(raw_results, list):
        return sum(
            1
            for item in raw_results
            if isinstance(item, Mapping) and str(item.get("status") or "").strip().lower() == "evaluated"
        )
    if "candidates_evaluated" in result:
        return _coerce_nonneg_int(result.get("candidates_evaluated"))
    return 1 if str(result.get("status") or "").strip().lower() == "evaluated" else 0


def _is_rollback_effective(result: Any) -> bool:
    if not isinstance(result, Mapping) or bool(result.get("dry_run", False)):
        return False
    if result.get("rolled_back") is True:
        return True
    status = str(result.get("status") or "").strip().lower()
    event_type = str(result.get("event_type") or "").strip().lower()
    return status == "rolled_back" or event_type == "rollback"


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
        "causal_chains": _count_jsonl_lines(rsi_dir / "causal_chains.jsonl"),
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
    raw_new = deltas.get("total_new_lines", 0) if isinstance(deltas, Mapping) else 0
    try:
        total_new_lines = 0 if isinstance(raw_new, bool) else int(raw_new)
    except (TypeError, ValueError):
        total_new_lines = 0
    args._rsi_effect_meta = {"total_new_lines": total_new_lines}
    text = f"harvest ok | total_new_lines={deltas.get('total_new_lines', 0)} dry_run={args.dry_run}"
    _emit_output(payload, as_json=args.json, text=text)
    return EXIT_OK


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _load_before_text(repo_root: Path, relpath: str) -> str | None:
    if not relpath:
        return None
    candidate = repo_root / relpath
    try:
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"HEAD:{relpath}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout
    except OSError:
        pass
    return None


def _apply_unified_diff_best_effort(before_text: str | None, diff_text: str) -> str | None:
    if before_text is None or "@@ " not in diff_text:
        return None
    orig_lines = before_text.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    idx = 0
    saw_hunk = False

    while idx < len(diff_lines):
        header = diff_lines[idx]
        m = _HUNK_HEADER_RE.match(header)
        if not m:
            idx += 1
            continue
        saw_hunk = True
        old_start = int(m.group(1))
        target_pos = max(old_start - 1, 0) if old_start > 0 else 0
        if target_pos < pos or target_pos > len(orig_lines):
            return None
        out.extend(orig_lines[pos:target_pos])
        pos = target_pos
        idx += 1

        while idx < len(diff_lines):
            line = diff_lines[idx]
            if line.startswith(("@@ ", "diff --git ")):
                break
            if line.startswith("\\"):
                idx += 1
                continue
            if line.startswith(" "):
                expected = line[1:]
                if pos >= len(orig_lines) or orig_lines[pos].rstrip("\r\n") != expected.rstrip("\r\n"):
                    return None
                out.append(orig_lines[pos])
                pos += 1
            elif line.startswith("-"):
                expected = line[1:]
                if pos >= len(orig_lines) or orig_lines[pos].rstrip("\r\n") != expected.rstrip("\r\n"):
                    return None
                pos += 1
            elif line.startswith("+"):
                out.append(line[1:])
            else:
                break
            idx += 1

    if not saw_hunk:
        return None
    out.extend(orig_lines[pos:])
    return "".join(out)


def _strip_diff_path_prefix(raw: str) -> str | None:
    cleaned = raw.strip().split("\t", 1)[0].strip()
    if not cleaned or cleaned == "/dev/null":
        return None
    if cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    return cleaned or None


def _split_unified_diff_sections(diff_text: str) -> list[tuple[str | None, str | None, bool, str]]:
    """Return list of (old_relpath, new_relpath, is_deleted, section_text)."""
    lines = diff_text.splitlines(keepends=True)
    raw_sections: list[str] = []

    if any(line.startswith("diff --git ") for line in lines):
        cur: list[str] = []
        for line in lines:
            if line.startswith("diff --git ") and cur:
                raw_sections.append("".join(cur))
                cur = [line]
            else:
                cur.append(line)
        if cur:
            raw_sections.append("".join(cur))
    else:
        cur = []
        in_file = False
        for line in lines:
            if line.startswith("--- ") and in_file:
                raw_sections.append("".join(cur))
                cur = [line]
            else:
                if line.startswith("--- "):
                    in_file = True
                cur.append(line)
        if cur:
            raw_sections.append("".join(cur))

    parsed: list[tuple[str | None, str | None, bool, str]] = []
    for sec in raw_sections:
        old_path: str | None = None
        new_path: str | None = None
        is_deleted = False
        for line in sec.splitlines():
            if line.startswith("--- "):
                old_path = _strip_diff_path_prefix(line[4:])
            elif line.startswith("+++ "):
                raw_new = line[4:].strip().split("\t", 1)[0].strip()
                if raw_new == "/dev/null":
                    is_deleted = True
                    new_path = None
                else:
                    new_path = _strip_diff_path_prefix(raw_new)
        if old_path is not None or new_path is not None or is_deleted:
            parsed.append((old_path, new_path, is_deleted, sec))
    return parsed


def _handle_propose(args: argparse.Namespace) -> int:
    from .immutable_rails import (
        ImmutableRailViolation,
        check_diff_immutable,
        check_path_immutable,
        match_immutable_surface,
        normalize_repo_relpath,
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
            target_rel = normalize_repo_relpath(args.target, repo_root=repo_root)
            before_text = _load_before_text(repo_root, target_rel)
            sections = _split_unified_diff_sections(diff_text)

            matched_sec: tuple[str | None, str | None, bool, str] | None = None
            for sec in sections:
                old_rel, new_rel, sec_deleted, sec_text = sec
                norm_old = normalize_repo_relpath(old_rel, repo_root=repo_root) if old_rel else None
                norm_new = normalize_repo_relpath(new_rel, repo_root=repo_root) if new_rel else None

                if (norm_new == target_rel) or (sec_deleted and norm_old == target_rel):
                    matched_sec = sec

                if norm_old and norm_new and norm_old != norm_new:
                    old_before = _load_before_text(repo_root, norm_old)
                    check_diff_immutable(
                        norm_old,
                        sec_text,
                        before_text=old_before,
                        after_text=None,
                        deleted=True,
                        repo_root=repo_root,
                        ops_dir=ops_dir,
                    )
                    if norm_new != target_rel:
                        sec_after = _apply_unified_diff_best_effort(old_before, sec_text)
                        check_diff_immutable(
                            norm_new,
                            sec_text,
                            before_text=old_before,
                            after_text=sec_after,
                            deleted=sec_deleted,
                            repo_root=repo_root,
                            ops_dir=ops_dir,
                        )
                else:
                    sec_path = norm_old if sec_deleted else (norm_new or norm_old)
                    if sec_path and sec_path != target_rel:
                        sec_before = _load_before_text(repo_root, sec_path)
                        sec_after = None if sec_deleted else _apply_unified_diff_best_effort(sec_before, sec_text)
                        check_diff_immutable(
                            sec_path,
                            sec_text,
                            before_text=sec_before,
                            after_text=sec_after,
                            deleted=sec_deleted,
                            repo_root=repo_root,
                            ops_dir=ops_dir,
                        )

            if matched_sec is not None:
                m_old, _m_new, target_deleted, m_text = matched_sec
                norm_m_old = normalize_repo_relpath(m_old, repo_root=repo_root) if m_old else None
                if norm_m_old and norm_m_old != target_rel and before_text is None:
                    target_before = _load_before_text(repo_root, norm_m_old)
                else:
                    target_before = before_text
                target_after = None if target_deleted else _apply_unified_diff_best_effort(target_before, m_text)
            else:
                target_deleted = False
                target_before = before_text
                target_after = _apply_unified_diff_best_effort(target_before, diff_text)

            check_diff_immutable(
                args.target,
                diff_text=diff_text,
                before_text=target_before,
                after_text=target_after,
                deleted=target_deleted,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        else:
            check_path_immutable(
                args.target,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )

        matched_surface = match_immutable_surface(args.surface)
        if matched_surface is not None:
            exc = ImmutableRailViolation(
                "NC-RAIL-04",
                args.surface,
                f"Mutation surface '{args.surface}' references immutable rail '{matched_surface}'",
                details={"matched_surface_token": matched_surface},
            )
            try:
                from .events import emit_event

                emit_event(
                    ops_dir,
                    "rsi.mutation_rejected_immutable",
                    source="rsi.cli.propose",
                    payload={
                        "violation_code": exc.violation_code,
                        "target": exc.target,
                        "reason": exc.reason,
                        "details": exc.details,
                        "exit_code": EXIT_IMMUTABLE_RAIL,
                    },
                )
            except Exception:
                pass
            raise exc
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

    audit_event_emitted = False
    if args.ops_dir is not None and not args.dry_run:
        from .events import emit_event

        emit_event(
            ops_dir,
            "rsi.mutation_proposed",
            source="rsi.cli.propose",
            payload={
                "mutation_id": mutation_id,
                "surface": args.surface,
                "target": args.target,
                "tier": int(args.tier),
                "rationale": args.rationale,
                "patch_file": args.patch_file,
                "immutable_check": "allowed",
            },
        )
        audit_event_emitted = True

    args._rsi_effect_meta = {"audit_event_emitted": audit_event_emitted}
    payload = {
        "ok": True,
        "command": "propose",
        "mutation_id": mutation_id,
        "surface": args.surface,
        "target": args.target,
        "tier": int(args.tier),
        "rationale": args.rationale,
        "patch_file": args.patch_file,
        "ops_dir": str(ops_dir),
        "repo_root": str(repo_root),
        "immutable_check": "allowed",
        "dry_run": bool(args.dry_run),
        "audit_event_emitted": audit_event_emitted,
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

    raw_expired = result.get("expired_count", 0) if isinstance(result, Mapping) else 0
    raw_patches = result.get("patches_written", ()) if isinstance(result, Mapping) else ()
    args._rsi_effect_meta = {
        "expired_count": _coerce_nonneg_int(raw_expired),
        "patches_written_count": len(raw_patches) if isinstance(raw_patches, (list, tuple)) else 0,
    }
    payload = {"ok": True, "command": "retire-audit", **dict(result)}
    text = (
        f"retire-audit ok | expired={result.get('expired_count', 0)} "
        f"stale_smartscripts={result.get('stale_smartscripts_count', 0)} dry_run={args.dry_run}"
    )
    _emit_output(payload, as_json=args.json, text=text)
    return EXIT_OK


def _handle_retire_verify(args: argparse.Namespace) -> int:
    input_path = Path(args.input_file) if args.input_file else None
    if input_path is not None:
        if not input_path.is_file():
            payload = {"ok": False, "error": "input_file_missing", "reason": f"Missing file: {input_path.as_posix()}"}
            _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_BAD_ARGS
        try:
            data = json.loads(input_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            payload = {"ok": False, "error": "invalid_json", "reason": str(exc)}
            _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_BAD_ARGS
        if isinstance(data, list):
            report = verify_retire_batch(data, now_utc=args.now_utc)
        elif isinstance(data, Mapping):
            report = verify_retire_candidate(
                target=str(data.get("target") or args.target or ""),
                leases=data.get("leases") or (),
                tombstone=data.get("tombstone"),
                now_utc=data.get("now_utc", args.now_utc),
                candidate_id=str(data.get("candidate_id") or ""),
            )
        else:
            payload = {"ok": False, "error": "invalid_input", "reason": "Input JSON must be an object or array."}
            _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_BAD_ARGS
    else:
        tombstone: Any = Path(args.tombstone_file) if args.tombstone_file else None
        report = verify_retire_candidate(
            target=str(args.target or ""),
            leases=(),
            tombstone=tombstone,
            now_utc=args.now_utc,
        )

    passed = bool(report.get("passed", False))
    payload = {"ok": passed, "command": "retire-verify", **report}
    text = f"retire-verify {'ok' if passed else 'fail'} | digest={report.get('digest', '')}"
    _emit_output(payload, as_json=args.json, text=text, stream=sys.stdout if (passed or args.json) else sys.stderr)
    return EXIT_OK if passed else EXIT_FAILURE


_SAFE_MUTATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _try_import_optional(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name, __package__)
    except ImportError:
        return None


def _is_safe_mutation_id(value: str | None) -> bool:
    return bool(
        isinstance(value, str)
        and value
        and ".." not in value
        and _SAFE_MUTATION_ID_RE.match(value)
    )


def _read_json_mapping_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _collect_candidate_target_paths(candidate: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    raw_many = candidate.get("target_paths")
    if isinstance(raw_many, str) and raw_many.strip():
        paths.append(raw_many.strip())
    elif isinstance(raw_many, (list, tuple)):
        for item in raw_many:
            cleaned = str(item).strip()
            if cleaned:
                paths.append(cleaned)
    raw_one = candidate.get("target")
    if isinstance(raw_one, str) and raw_one.strip():
        cleaned_one = raw_one.strip()
        if cleaned_one not in paths:
            paths.append(cleaned_one)
    return paths


def _read_candidate_diff_text(candidate: Mapping[str, Any]) -> str:
    raw_diff = candidate.get("diff_text")
    if isinstance(raw_diff, str) and raw_diff:
        return raw_diff
    raw_patch = candidate.get("patch")
    if isinstance(raw_patch, str) and raw_patch:
        return raw_patch
    patch_file = candidate.get("patch_file")
    if isinstance(patch_file, str) and patch_file.strip():
        patch_path = Path(patch_file)
        if patch_path.is_file():
            try:
                return patch_path.read_text(encoding="utf-8")
            except OSError:
                return ""
    return ""


def _validate_candidate_rails(
    candidate: Mapping[str, Any],
    *,
    repo_root: Path,
    ops_dir: Path | None,
) -> None:
    """Enforce immutable safety rails against a loaded candidate mapping."""
    from .immutable_rails import (
        ImmutableRailViolation,
        check_config_mutation,
        check_diff_immutable,
        check_path_immutable,
        match_immutable_surface,
    )

    for surface_key in ("surface", "target_surface"):
        raw_surface = candidate.get(surface_key)
        if isinstance(raw_surface, str) and raw_surface.strip():
            matched_surface = match_immutable_surface(raw_surface)
            if matched_surface is not None:
                exc = ImmutableRailViolation(
                    "NC-RAIL-04",
                    raw_surface,
                    f"Mutation surface '{raw_surface}' references immutable rail '{matched_surface}'",
                    details={"matched_surface_token": matched_surface},
                )
                if ops_dir is not None:
                    try:
                        from .events import emit_event

                        emit_event(
                            ops_dir,
                            "rsi.mutation_rejected_immutable",
                            source="rsi.cli",
                            payload={
                                "violation_code": exc.violation_code,
                                "target": exc.target,
                                "reason": exc.reason,
                                "details": exc.details,
                                "exit_code": EXIT_IMMUTABLE_RAIL,
                            },
                        )
                    except Exception:
                        pass
                raise exc

    target_paths = _collect_candidate_target_paths(candidate)
    diff_text = _read_candidate_diff_text(candidate)

    for target_path in target_paths:
        if diff_text:
            before_text = _load_before_text(repo_root, target_path)
            after_text = _apply_unified_diff_best_effort(before_text, diff_text)
            check_diff_immutable(
                target_path,
                diff_text=diff_text,
                before_text=before_text,
                after_text=after_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        else:
            check_path_immutable(
                target_path,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )

    if diff_text and not target_paths:
        fallback_target = str(candidate.get("surface") or candidate.get("target_surface") or "proposal.diff")
        check_diff_immutable(
            fallback_target,
            diff_text=diff_text,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )

    cfg_before = candidate.get("config_before")
    cfg_after = candidate.get("config_after")
    if isinstance(cfg_before, Mapping) or isinstance(cfg_after, Mapping):
        cfg_target = target_paths[0] if target_paths else ".ops/fractalpus.json"
        check_config_mutation(
            cfg_target,
            cfg_before if isinstance(cfg_before, Mapping) else None,
            cfg_after if isinstance(cfg_after, Mapping) else None,
            ops_dir=ops_dir,
        )


def _load_candidates_from_ops(
    ops_dir: Path,
    *,
    mutation_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read mutation candidates from existing `.ops/rsi/` state without mutating disk."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _upsert(entry: Mapping[str, Any], source: str) -> None:
        raw_id = entry.get("mutation_id") or entry.get("proposal_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return
        mid = raw_id.strip()
        if mutation_id is not None and mid != mutation_id:
            return
        merged = dict(by_id.get(mid, {}))
        merged.update(dict(entry))
        merged["mutation_id"] = mid
        merged.setdefault("_source", source)
        by_id[mid] = merged
        if mid not in order:
            order.append(mid)

    rsi_dir = ops_dir / "rsi"

    # 1. Events ledger (`rsi.mutation_proposed`)
    events_mod = _try_import_optional(".events")
    if events_mod is not None and callable(getattr(events_mod, "read_events", None)):
        try:
            for evt in events_mod.read_events(ops_dir, event_filter="rsi.mutation_proposed"):
                payload = evt.get("payload")
                if isinstance(payload, Mapping):
                    _upsert(payload, "events.jsonl")
        except Exception:
            pass

    # 2. Lineage ledger (`lineage.jsonl`)
    lineage_mod = _try_import_optional(".lineage")
    if lineage_mod is not None and callable(getattr(lineage_mod, "read_lineage", None)):
        try:
            entries = lineage_mod.read_lineage(ops_dir, mutation_id=mutation_id)
            for rec in entries:
                if isinstance(rec, Mapping):
                    _upsert(rec, "lineage.jsonl")
        except Exception:
            pass

    # 3. Direct proposal JSON files (`<ops_dir>/rsi/proposals/*.json`)
    proposals_dir = rsi_dir / "proposals"
    if proposals_dir.is_dir():
        if mutation_id is not None:
            if _is_safe_mutation_id(mutation_id):
                data = _read_json_mapping_safe(proposals_dir / f"{mutation_id}.json")
                if data is not None:
                    data.setdefault("mutation_id", mutation_id)
                    _upsert(data, "proposals")
        else:
            for p_file in sorted(proposals_dir.glob("*.json")):
                data = _read_json_mapping_safe(p_file)
                if data is not None:
                    data.setdefault("mutation_id", p_file.stem)
                    _upsert(data, "proposals")

    return [by_id[mid] for mid in order]


def _load_holdout_pack_data(holdout_pack: str) -> tuple[Any, dict[str, Any]]:
    pack_path = Path(holdout_pack)
    if not pack_path.is_file():
        raise FileNotFoundError(f"holdout pack does not exist: {pack_path}")
    raw_bytes = pack_path.read_bytes()
    data = json.loads(raw_bytes.decode("utf-8"))
    info: dict[str, Any] = {
        "path": str(pack_path),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "entry_count": len(data) if isinstance(data, list) else (
            len(data.get("tasks", [])) if isinstance(data, Mapping) and isinstance(data.get("tasks"), list) else None
        ),
    }
    return data, info


def _evaluate_candidate_with_experiment(
    exp_mod: Any,
    candidate: Mapping[str, Any],
    *,
    holdout_data: Any,
    holdout_info: dict[str, Any] | None,
    min_effect_size: float,
    repo_root: Path,
    ops_dir: Path,
) -> dict[str, Any]:
    """Run fail-closed immutable checks + real ExperimentScientist / AnytimeScientist eval."""
    _validate_candidate_rails(candidate, repo_root=repo_root, ops_dir=ops_dir)

    mutation_id = str(candidate.get("mutation_id") or candidate.get("proposal_id") or "unknown")
    exp_sci_cls = getattr(exp_mod, "ExperimentScientist", None)
    anytime_cls = getattr(exp_mod, "AnytimeScientist", None)
    hyp_cls = getattr(exp_mod, "PreRegisteredHypothesis", None)

    backend_classes = [
        name
        for name, obj in (
            ("ExperimentScientist", exp_sci_cls),
            ("AnytimeScientist", anytime_cls),
            ("PreRegisteredHypothesis", hyp_cls),
        )
        if obj is not None
    ]
    backend_info: dict[str, Any] = {
        "module": exp_mod.__name__,
        "classes": backend_classes,
    }

    paired_source: Mapping[str, Any] | None = None
    if (
        isinstance(holdout_data, Mapping)
        and isinstance(holdout_data.get("baseline"), list)
        and isinstance(holdout_data.get("candidate"), list)
    ):
        paired_source = holdout_data
    elif isinstance(candidate.get("baseline"), list) and isinstance(candidate.get("candidate"), list):
        paired_source = candidate

    if paired_source is not None and exp_sci_cls is not None:
        scientist = exp_sci_cls()
        hypothesis = scientist.pre_register(
            hypothesis_id=f"shadow-{mutation_id}",
            title=str(candidate.get("title") or candidate.get("rationale") or f"Shadow eval {mutation_id}"),
            null_hypothesis="Candidate win-rate <= 0.50 against baseline.",
            alternative_hypothesis="Candidate win-rate > 0.50 against baseline.",
        )
        receipt = scientist.evaluate_paired_blind(
            hypothesis,
            paired_source["baseline"],
            paired_source["candidate"],
        )
        meets_min_effect = receipt.effect_size >= min_effect_size
        effective_verdict = receipt.verdict
        if effective_verdict == "PROMOTE" and not meets_min_effect:
            effective_verdict = "INCONCLUSIVE"
        return {
            "status": "evaluated",
            "mode": "paired_blind",
            "mutation_id": mutation_id,
            "immutable_check": "allowed",
            "verdict": effective_verdict,
            "raw_verdict": receipt.verdict,
            "meets_min_effect_size": meets_min_effect,
            "min_effect_size": min_effect_size,
            "promoted": False,
            "holdout_pack": holdout_info,
            "receipt": receipt.to_dict(),
            "backend": backend_info,
        }

    obs_source: Mapping[str, Any] | None = None
    if isinstance(holdout_data, Mapping) and isinstance(holdout_data.get("observations"), list):
        obs_source = holdout_data
    elif isinstance(candidate.get("observations"), list):
        obs_source = candidate

    if obs_source is not None and anytime_cls is not None:
        anytime = anytime_cls()
        has_ess = isinstance(obs_source.get("ess"), (int, float)) and not isinstance(obs_source.get("ess"), bool)
        has_clip = isinstance(obs_source.get("clipping_rate"), (int, float)) and not isinstance(obs_source.get("clipping_rate"), bool)
        ess_val = float(obs_source["ess"]) if has_ess else 0.0
        clip_val = float(obs_source["clipping_rate"]) if has_clip else 1.0
        stream_receipt = anytime.evaluate_stream(
            hypothesis_id=f"shadow-{mutation_id}",
            observations=obs_source["observations"],
            ess=ess_val,
            clipping_rate=clip_val,
            dry_run=True,
        )
        return {
            "status": "evaluated",
            "mode": "anytime_stream",
            "mutation_id": mutation_id,
            "immutable_check": "allowed",
            "verdict": stream_receipt.verdict,
            "e_value": stream_receipt.e_value,
            "cs_low": stream_receipt.cs_low,
            "cs_high": stream_receipt.cs_high,
            "steps_executed": stream_receipt.steps_executed,
            "ess": stream_receipt.ess,
            "clipping_rate": stream_receipt.clipping_rate,
            "reason": stream_receipt.reason,
            "provenance_sha256": stream_receipt.provenance_sha256,
            "min_effect_size": min_effect_size,
            "promoted": False,
            "holdout_pack": holdout_info,
            "backend": backend_info,
        }

    return {
        "status": "awaiting_eval_data",
        "mutation_id": mutation_id,
        "immutable_check": "allowed",
        "verdict": "INCONCLUSIVE",
        "e_value": None,
        "effect_size": None,
        "min_effect_size": min_effect_size,
        "promoted": False,
        "holdout_pack": holdout_info,
        "backend": backend_info,
        "reason": "immutable rails passed; no paired baseline/candidate data or observations supplied for evaluation",
    }


def _handle_shadow_eval(args: argparse.Namespace) -> int:
    from .immutable_rails import ImmutableRailViolation

    min_effect_size = float(args.min_effect_size)
    if not math.isfinite(min_effect_size) or min_effect_size < 0.0:
        payload = {
            "ok": False,
            "error": "invalid_args",
            "command": "shadow-eval",
            "reason": "min_effect_size must be a finite number >= 0",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    ops_dir = _resolve_ops_dir(getattr(args, "repo_root", "."), args.ops_dir)
    repo_root = Path(getattr(args, "repo_root", "."))

    # Preserve optional monkeypatch lookup priority BEFORE real class wiring.
    exp_mod = _try_import_optional(".experiment")
    loop_mod = _try_import_optional(".loop")
    for mod in (exp_mod, loop_mod):
        if mod is None:
            continue
        fn = getattr(mod, "shadow_eval", None) or getattr(mod, "run_shadow_eval", None)
        if callable(fn):
            try:
                result = fn(
                    mutation_id=args.mutation_id,
                    ops_dir=ops_dir,
                    holdout_pack=args.holdout_pack,
                    min_effect_size=min_effect_size,
                )
            except ImmutableRailViolation as exc:
                payload = _immutable_violation_payload(exc)
                _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_IMMUTABLE_RAIL
            except Exception as exc:
                payload = {"ok": False, "error": "shadow_eval_failed", "reason": str(exc)}
                _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            args._rsi_effect_meta = {"evaluated_count": _extract_shadow_eval_count(result)}
            payload = {"ok": True, "command": "shadow-eval", "result": result}
            _emit_output(payload, as_json=args.json)
            return EXIT_OK

    if exp_mod is None and loop_mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "shadow-eval",
            "reason": "neither fractalpus.rsi.experiment nor fractalpus.rsi.loop is available",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    if exp_mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "shadow-eval",
            "reason": "fractalpus.rsi.experiment is unavailable and loop does not expose shadow_eval/run_shadow_eval",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    backend_info = {
        "module": exp_mod.__name__,
        "classes": [
            name
            for name in ("ExperimentScientist", "AnytimeScientist", "PreRegisteredHypothesis")
            if getattr(exp_mod, name, None) is not None
        ],
    }

    if args.mutation_id is not None and not _is_safe_mutation_id(args.mutation_id):
        payload = {
            "ok": False,
            "error": "invalid_args",
            "command": "shadow-eval",
            "mutation_id": args.mutation_id,
            "reason": f"invalid mutation_id: {args.mutation_id!r}",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    holdout_data: Any = None
    holdout_info: dict[str, Any] | None = None
    if args.holdout_pack is not None:
        try:
            holdout_data, holdout_info = _load_holdout_pack_data(args.holdout_pack)
        except (FileNotFoundError, OSError, ValueError) as exc:
            payload = {
                "ok": False,
                "error": "invalid_holdout_pack",
                "command": "shadow-eval",
                "holdout_pack": args.holdout_pack,
                "reason": str(exc),
                "backend": backend_info,
            }
            _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_BAD_ARGS

    candidates = _load_candidates_from_ops(ops_dir, mutation_id=args.mutation_id)

    if args.mutation_id is not None and not candidates:
        result = {
            "status": "candidate_not_found",
            "mutation_id": args.mutation_id,
            "ops_dir": str(ops_dir),
            "holdout_pack": holdout_info,
            "min_effect_size": min_effect_size,
            "promoted": False,
            "verdict": "INCONCLUSIVE",
            "backend": backend_info,
            "reason": f"no proposal or lineage record found for mutation_id={args.mutation_id!r}",
        }
        payload = {
            "ok": False,
            "command": "shadow-eval",
            "error": "candidate_not_found",
            "result": result,
        }
        _emit_output(payload, as_json=args.json, text=result["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    if not candidates:
        result = {
            "status": "no_candidates",
            "mutation_id": None,
            "ops_dir": str(ops_dir),
            "holdout_pack": holdout_info,
            "min_effect_size": min_effect_size,
            "candidates_evaluated": 0,
            "promoted": False,
            "verdict": None,
            "backend": backend_info,
            "reason": "no pending mutation proposals found in ops_dir",
        }
        args._rsi_effect_meta = {"evaluated_count": 0}
        payload = {"ok": True, "command": "shadow-eval", "result": result}
        _emit_output(payload, as_json=args.json, text=f"shadow-eval no_candidates | ops_dir={ops_dir}")
        return EXIT_OK

    try:
        if args.mutation_id is not None:
            result = _evaluate_candidate_with_experiment(
                exp_mod,
                candidates[-1],
                holdout_data=holdout_data,
                holdout_info=holdout_info,
                min_effect_size=min_effect_size,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
            evaluated_count = (
                1
                if isinstance(result, Mapping) and str(result.get("status") or "").strip().lower() == "evaluated"
                else 0
            )
        else:
            eval_results = [
                _evaluate_candidate_with_experiment(
                    exp_mod,
                    cand,
                    holdout_data=holdout_data,
                    holdout_info=holdout_info,
                    min_effect_size=min_effect_size,
                    repo_root=repo_root,
                    ops_dir=ops_dir,
                )
                for cand in candidates
            ]
            evaluated_count = sum(
                1
                for r in eval_results
                if isinstance(r, Mapping) and str(r.get("status") or "").strip().lower() == "evaluated"
            )
            if len(eval_results) == 1:
                result = eval_results[0]
            else:
                result = {
                    "status": "evaluated" if evaluated_count > 0 else "awaiting_eval_data",
                    "mutation_id": None,
                    "ops_dir": str(ops_dir),
                    "holdout_pack": holdout_info,
                    "min_effect_size": min_effect_size,
                    "candidates_evaluated": len(eval_results),
                    "promoted": False,
                    "results": eval_results,
                    "backend": backend_info,
                }
    except ImmutableRailViolation as exc:
        payload = _immutable_violation_payload(exc)
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_IMMUTABLE_RAIL
    except Exception as exc:
        payload = {"ok": False, "error": "shadow_eval_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    args._rsi_effect_meta = {"evaluated_count": evaluated_count}
    payload = {"ok": True, "command": "shadow-eval", "result": result}
    _emit_output(payload, as_json=args.json, text=f"shadow-eval {result.get('status', 'ok')} | mutation_id={result.get('mutation_id')}")
    return EXIT_OK


def _handle_promote(args: argparse.Namespace) -> int:
    from .immutable_rails import ImmutableRailViolation

    ops_dir = _resolve_ops_dir(getattr(args, "repo_root", "."), args.ops_dir)
    repo_root = Path(getattr(args, "repo_root", "."))
    dry_run = bool(args.dry_run)
    auto_pr = bool(args.auto_pr)

    # Preserve optional monkeypatch lookup priority BEFORE real autopr wiring.
    autopr_mod = _try_import_optional(".autopr")
    loop_mod = _try_import_optional(".loop")
    for mod in (autopr_mod, loop_mod):
        if mod is None:
            continue
        fn = getattr(mod, "promote", None) or getattr(mod, "promote_mutation", None)
        if callable(fn):
            try:
                result = fn(
                    mutation_id=args.mutation_id,
                    ops_dir=ops_dir,
                    dry_run=dry_run,
                    auto_pr=auto_pr,
                )
            except ImmutableRailViolation as exc:
                payload = _immutable_violation_payload(exc)
                _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_IMMUTABLE_RAIL
            except Exception as exc:
                payload = {"ok": False, "error": "promote_failed", "reason": str(exc)}
                _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            if isinstance(result, Mapping):
                if "promoted_count" in result:
                    promoted_count = _coerce_nonneg_int(result.get("promoted_count"))
                else:
                    promoted_count = 1 if result.get("promoted") is True else 0
            else:
                promoted_count = 0
            args._rsi_effect_meta = {"promoted_count": promoted_count}
            payload = {"ok": True, "command": "promote", "result": result}
            _emit_output(payload, as_json=args.json)
            return EXIT_OK

    if autopr_mod is None and loop_mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "promote",
            "reason": "neither fractalpus.rsi.autopr nor fractalpus.rsi.loop is available",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    if autopr_mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "promote",
            "reason": "fractalpus.rsi.autopr is unavailable and loop does not expose promote/promote_mutation",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    backend_info = {
        "module": autopr_mod.__name__,
        "functions": [
            name
            for name in (
                "activate_tier1_overlay",
                "evaluate_tier2_autopr_gate",
                "prepare_tier2_autopr_packet",
                "execute_tier2_autopr",
            )
            if callable(getattr(autopr_mod, name, None))
        ],
    }

    if args.mutation_id is not None and not _is_safe_mutation_id(args.mutation_id):
        payload = {
            "ok": False,
            "error": "invalid_args",
            "command": "promote",
            "mutation_id": args.mutation_id,
            "reason": f"invalid mutation_id: {args.mutation_id!r}",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    candidates = _load_candidates_from_ops(ops_dir, mutation_id=args.mutation_id)

    if args.mutation_id is not None and not candidates:
        result = {
            "status": "candidate_not_found",
            "mutation_id": args.mutation_id,
            "ops_dir": str(ops_dir),
            "dry_run": dry_run,
            "auto_pr": auto_pr,
            "promoted": False,
            "tier": 2 if auto_pr else 1,
            "backend": backend_info,
            "reason": f"no proposal or lineage record found for mutation_id={args.mutation_id!r}",
        }
        payload = {
            "ok": False,
            "command": "promote",
            "error": "candidate_not_found",
            "result": result,
        }
        _emit_output(payload, as_json=args.json, text=result["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    if not candidates:
        result = {
            "status": "no_candidates",
            "mutation_id": None,
            "ops_dir": str(ops_dir),
            "dry_run": dry_run,
            "auto_pr": auto_pr,
            "promoted": False,
            "tier": 2 if auto_pr else 1,
            "backend": backend_info,
            "reason": "no evaluated promotable mutation candidates found in ops_dir",
        }
        args._rsi_effect_meta = {"promoted_count": 0}
        payload = {"ok": True, "command": "promote", "result": result}
        _emit_output(payload, as_json=args.json, text=f"promote no_candidates | ops_dir={ops_dir} dry_run={dry_run}")
        return EXIT_OK

    candidate = candidates[-1]
    eff_id = str(candidate.get("mutation_id") or args.mutation_id or "")
    target_paths = _collect_candidate_target_paths(candidate)
    diff_text = _read_candidate_diff_text(candidate)
    cfg_before = candidate.get("config_before") if isinstance(candidate.get("config_before"), Mapping) else None
    cfg_after = candidate.get("config_after") if isinstance(candidate.get("config_after"), Mapping) else None
    raw_tier = candidate.get("tier", 1)
    try:
        cand_tier = int(raw_tier)
    except (TypeError, ValueError):
        cand_tier = 1
    tier = 2 if (auto_pr or cand_tier == 2) else 1

    try:
        _validate_candidate_rails(
            candidate,
            repo_root=repo_root,
            ops_dir=None if dry_run else ops_dir,
        )

        if tier == 2:
            eval_gate = getattr(autopr_mod, "evaluate_tier2_autopr_gate")
            prepare_packet = getattr(autopr_mod, "prepare_tier2_autopr_packet")
            exec_autopr = getattr(autopr_mod, "execute_tier2_autopr")

            rollback_diff = str(candidate.get("rollback_diff") or "")
            ci_passed = candidate.get("ci_passed") is True
            eval_firewall_passed = candidate.get("eval_firewall_passed") is True
            holdout_receipt = candidate.get("holdout_receipt")
            colmad_receipt = candidate.get("colmad_receipt")
            author_id = candidate.get("author_id") if isinstance(candidate.get("author_id"), str) else None

            gate_result = eval_gate(
                target_paths,
                diff_text=diff_text,
                ci_passed=ci_passed,
                holdout_receipt=holdout_receipt,
                eval_firewall_passed=eval_firewall_passed,
                colmad_receipt=colmad_receipt,
                rollback_diff=rollback_diff,
                mutation_id=eff_id,
                repo_root=repo_root,
                ops_dir=None if dry_run else ops_dir,
                config_before=cfg_before,
                config_after=cfg_after,
                author_id=author_id,
            )
            if gate_result.get("exit_code") == EXIT_IMMUTABLE_RAIL:
                payload = {
                    "ok": False,
                    "command": "promote",
                    "error": "immutable_rail_violation",
                    "exit_code": EXIT_IMMUTABLE_RAIL,
                    "result": {
                        **dict(gate_result),
                        "mutation_id": eff_id,
                        "tier": 2,
                        "dry_run": dry_run,
                        "auto_pr": auto_pr,
                        "promoted": False,
                        "backend": backend_info,
                    },
                }
                _emit_output(payload, as_json=args.json, text=f"immutable rail violation: {gate_result.get('reasons')}", stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_IMMUTABLE_RAIL

            if not gate_result.get("allowed"):
                payload = {
                    "ok": False,
                    "command": "promote",
                    "error": "tier2_gate_blocked",
                    "result": {
                        "status": "blocked",
                        "mutation_id": eff_id,
                        "tier": 2,
                        "dry_run": dry_run,
                        "auto_pr": auto_pr,
                        "promoted": False,
                        "gate_result": gate_result,
                        "backend": backend_info,
                    },
                }
                _emit_output(payload, as_json=args.json, text=f"promote blocked | mutation_id={eff_id} reasons={gate_result.get('reasons')}", stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE

            if dry_run:
                packet = prepare_packet(
                    eff_id,
                    target_paths,
                    diff_text=diff_text,
                    rollback_diff=rollback_diff,
                    gate_result=gate_result,
                    holdout_receipt=holdout_receipt,
                    colmad_receipt=colmad_receipt,
                )
                result = {
                    "status": "dry_run_packet_prepared",
                    "mutation_id": eff_id,
                    "tier": 2,
                    "dry_run": True,
                    "auto_pr": auto_pr,
                    "promoted": False,
                    "gate_result": gate_result,
                    "packet": packet,
                    "backend": backend_info,
                }
                args._rsi_effect_meta = {"promoted_count": 0}
                payload = {"ok": True, "command": "promote", "result": result}
                _emit_output(payload, as_json=args.json, text=f"promote dry_run_packet_prepared | mutation_id={eff_id}")
                return EXIT_OK

            exec_res = exec_autopr(
                target_paths,
                mutation_id=eff_id,
                diff_text=diff_text,
                rollback_diff=rollback_diff,
                ci_passed=ci_passed,
                holdout_receipt=holdout_receipt,
                eval_firewall_passed=eval_firewall_passed,
                colmad_receipt=colmad_receipt,
                ops_dir=ops_dir,
                repo_root=repo_root,
                config_before=cfg_before,
                config_after=cfg_after,
                author_id=author_id,
            )
            exit_code = int(exec_res.get("exit_code", EXIT_OK if exec_res.get("allowed") else EXIT_FAILURE))
            promoted = exec_res.get("status") in {"merged", "verified_live"}
            result = {
                **dict(exec_res),
                "mutation_id": eff_id,
                "tier": 2,
                "dry_run": False,
                "auto_pr": auto_pr,
                "promoted": promoted,
                "backend": backend_info,
            }
            args._rsi_effect_meta = {"promoted_count": 1 if promoted else 0}
            payload = {"ok": bool(exec_res.get("allowed")), "command": "promote", "result": result}
            _emit_output(payload, as_json=args.json, stream=sys.stdout if (args.json or exit_code == EXIT_OK) else sys.stderr)
            return exit_code

        # Tier-1 local overlay activation
        raw_surface = candidate.get("surface") or candidate.get("target_surface")
        surface = raw_surface.strip() if isinstance(raw_surface, str) else ""
        raw_overlay = candidate.get("payload")
        if not isinstance(raw_overlay, Mapping):
            raw_overlay = candidate.get("diff_or_patch")
        overlay_payload = dict(raw_overlay) if isinstance(raw_overlay, Mapping) and raw_overlay else None

        if not surface or overlay_payload is None:
            result = {
                "status": "missing_overlay_payload",
                "mutation_id": eff_id,
                "tier": 1,
                "dry_run": dry_run,
                "auto_pr": False,
                "promoted": False,
                "immutable_check": "allowed",
                "backend": backend_info,
                "reason": "tier-1 promote requires non-empty surface and mapping payload/diff_or_patch",
            }
            payload = {
                "ok": False,
                "command": "promote",
                "error": "incomplete_candidate",
                "result": result,
            }
            _emit_output(payload, as_json=args.json, text=result["reason"], stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_FAILURE

        if dry_run:
            result = {
                "status": "dry_run_allowed",
                "mutation_id": eff_id,
                "tier": 1,
                "surface": surface,
                "dry_run": True,
                "auto_pr": False,
                "promoted": False,
                "immutable_check": "allowed",
                "backend": backend_info,
            }
            args._rsi_effect_meta = {"promoted_count": 0}
            payload = {"ok": True, "command": "promote", "result": result}
            _emit_output(payload, as_json=args.json, text=f"promote dry_run_allowed | mutation_id={eff_id} surface={surface}")
            return EXIT_OK

        activate_fn = getattr(autopr_mod, "activate_tier1_overlay")
        overlay_res = activate_fn(
            ops_dir,
            eff_id,
            surface,
            overlay_payload,
            repo_root=repo_root,
            target_paths=target_paths,
            config_before=cfg_before,
            config_after=cfg_after,
            diff_text=diff_text,
            parent_mutation_id=candidate.get("parent_mutation_id"),
            parent_git_sha=candidate.get("parent_git_sha"),
        )
        result = {
            "status": overlay_res.get("status", "active"),
            "mutation_id": eff_id,
            "tier": 1,
            "dry_run": False,
            "auto_pr": False,
            "promoted": True,
            "overlay": overlay_res,
            "backend": backend_info,
        }
        args._rsi_effect_meta = {"promoted_count": 1}
        payload = {"ok": True, "command": "promote", "result": result}
        _emit_output(payload, as_json=args.json, text=f"promote active | mutation_id={eff_id} surface={surface}")
        return EXIT_OK
    except ImmutableRailViolation as exc:
        payload = _immutable_violation_payload(exc)
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_IMMUTABLE_RAIL
    except Exception as exc:
        payload = {"ok": False, "error": "promote_failed", "reason": str(exc)}
        _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE


def _handle_rollback(args: argparse.Namespace) -> int:
    ops_dir = _resolve_ops_dir(getattr(args, "repo_root", "."), args.ops_dir)
    mutation_id = args.mutation_id
    dry_run = bool(args.dry_run)

    autopr_mod = _try_import_optional(".autopr")
    loop_mod = _try_import_optional(".loop")
    lineage_mod = _try_import_optional(".lineage")

    # 1. Preserve monkeypatch / custom handler priority on autopr and loop.
    for mod in (autopr_mod, loop_mod):
        if mod is None:
            continue
        for candidate in ("rollback", "rollback_promotion"):
            attr = getattr(mod, candidate, None)
            if callable(attr):
                source_name = f"{mod.__name__}.{candidate}"
                try:
                    result = attr(
                        mutation_id=mutation_id,
                        ops_dir=ops_dir,
                        dry_run=dry_run,
                    )
                except Exception as exc:
                    payload = {"ok": False, "error": "rollback_failed", "handler": source_name, "reason": str(exc)}
                    _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
                    return EXIT_FAILURE
                args._rsi_effect_meta = {"rolled_back": _is_rollback_effective(result)}
                payload = {"ok": True, "command": "rollback", "handler": source_name, "result": result}
                _emit_output(payload, as_json=args.json)
                return EXIT_OK

    if autopr_mod is None and loop_mod is None and lineage_mod is None:
        payload = {
            "ok": False,
            "error": "module_unavailable",
            "command": "rollback",
            "mutation_id": mutation_id,
            "reason": "no rollback handler available in autopr, loop, or lineage",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    if not _is_safe_mutation_id(mutation_id):
        payload = {
            "ok": False,
            "command": "rollback",
            "error": "invalid_args",
            "mutation_id": mutation_id,
            "dry_run": dry_run,
            "reason": f"invalid mutation_id: {mutation_id!r}",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_BAD_ARGS

    # 2. Check shipped Tier-1 overlay rollback (`autopr.rollback_tier1_overlay`).
    rollback_overlay_fn = getattr(autopr_mod, "rollback_tier1_overlay", None) if autopr_mod is not None else None
    overlay_path = ops_dir / "rsi" / "overlays" / f"{mutation_id}.json"
    if callable(rollback_overlay_fn) and overlay_path.is_file():
        source_name = f"{autopr_mod.__name__}.rollback_tier1_overlay"
        if dry_run:
            overlay_data = _read_json_mapping_safe(overlay_path)
            if overlay_data is None:
                payload = {
                    "ok": False,
                    "command": "rollback",
                    "error": "rollback_failed",
                    "handler": source_name,
                    "mutation_id": mutation_id,
                    "dry_run": True,
                    "reason": f"tier-1 overlay is corrupted or not a JSON object: {overlay_path}",
                }
                _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            previous_pointer = overlay_data.get("previous_pointer")
            result = {
                "mutation_id": mutation_id,
                "surface": overlay_data.get("surface"),
                "current_status": overlay_data.get("status"),
                "status": "dry_run_would_rollback",
                "would_restore_previous": previous_pointer is not None,
                "would_remove_active_pointer": previous_pointer is None,
                "dry_run": True,
            }
            args._rsi_effect_meta = {"rolled_back": False}
            payload = {"ok": True, "command": "rollback", "handler": source_name, "result": result}
            _emit_output(payload, as_json=args.json, text=f"rollback dry_run_would_rollback | mutation_id={mutation_id}")
            return EXIT_OK
        try:
            result = rollback_overlay_fn(ops_dir, mutation_id)
        except Exception as exc:
            payload = {"ok": False, "error": "rollback_failed", "handler": source_name, "reason": str(exc)}
            _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_FAILURE
        args._rsi_effect_meta = {"rolled_back": _is_rollback_effective(result)}
        payload = {"ok": True, "command": "rollback", "handler": source_name, "result": result}
        _emit_output(payload, as_json=args.json, text=f"rollback ok | mutation_id={mutation_id}")
        return EXIT_OK

    # 3. Check `lineage.rollback_promotion` (supporting both monkeypatched keyword API and real positional API).
    lineage_fn = getattr(lineage_mod, "rollback_promotion", None) if lineage_mod is not None else None
    if callable(lineage_fn):
        source_name = f"{lineage_mod.__name__}.rollback_promotion"
        try:
            sig = inspect.signature(lineage_fn)
            if "mutation_id" in sig.parameters or "ops_dir" in sig.parameters:
                result = lineage_fn(
                    mutation_id=mutation_id,
                    ops_dir=ops_dir,
                    dry_run=dry_run,
                )
            else:
                state_dir = ops_dir / "rsi" if (ops_dir / "rsi" / "promotions.jsonl").is_file() else ops_dir
                result = lineage_fn(state_dir, mutation_id, dry_run=dry_run)
        except ValueError as exc:
            msg = str(exc)
            if msg.startswith("promotion_not_found:"):
                payload = {
                    "ok": False,
                    "command": "rollback",
                    "error": "mutation_not_found",
                    "handler": source_name,
                    "mutation_id": mutation_id,
                    "dry_run": dry_run,
                    "reason": f"mutation not found in tier-1 overlays or promotions ledger: {mutation_id}",
                }
                _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            if msg.startswith("rollback_target_not_active:"):
                payload = {
                    "ok": False,
                    "command": "rollback",
                    "error": "rollback_target_not_active",
                    "handler": source_name,
                    "mutation_id": mutation_id,
                    "dry_run": dry_run,
                    "reason": msg,
                }
                _emit_output(payload, as_json=args.json, text=msg, stream=sys.stderr if not args.json else sys.stdout)
                return EXIT_FAILURE
            payload = {"ok": False, "error": "rollback_failed", "handler": source_name, "reason": msg}
            _emit_output(payload, as_json=args.json, text=msg, stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_FAILURE
        except Exception as exc:
            payload = {"ok": False, "error": "rollback_failed", "handler": source_name, "reason": str(exc)}
            _emit_output(payload, as_json=args.json, text=str(exc), stream=sys.stderr if not args.json else sys.stdout)
            return EXIT_FAILURE

        args._rsi_effect_meta = {"rolled_back": _is_rollback_effective(result)}
        payload = {"ok": True, "command": "rollback", "handler": source_name, "result": result}
        _emit_output(payload, as_json=args.json, text=f"rollback ok | mutation_id={mutation_id} dry_run={dry_run}")
        return EXIT_OK

    if callable(rollback_overlay_fn):
        source_name = f"{autopr_mod.__name__}.rollback_tier1_overlay"
        payload = {
            "ok": False,
            "command": "rollback",
            "error": "mutation_not_found",
            "handler": source_name,
            "mutation_id": mutation_id,
            "dry_run": dry_run,
            "reason": f"tier-1 overlay not found: {mutation_id}",
        }
        _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
        return EXIT_FAILURE

    payload = {
        "ok": False,
        "error": "module_unavailable",
        "command": "rollback",
        "mutation_id": mutation_id,
        "reason": "no rollback handler available in autopr, loop, or lineage",
    }
    _emit_output(payload, as_json=args.json, text=payload["reason"], stream=sys.stderr if not args.json else sys.stdout)
    return EXIT_FAILURE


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
            lane_a_backend = ""
            verdict = ""
            degraded = False
            rollback_trigger = False
            proposals_count = 0
            if isinstance(result, Mapping):
                degraded = bool(result.get("degraded", False))
                rollback_trigger = bool(result.get("rollback_trigger", False))
                report_data = result.get("report")
                if isinstance(report_data, Mapping):
                    lane_a_backend = str(report_data.get("lane_a_backend") or "")
                    verdict = str(report_data.get("scientist_verdict") or "")
                    if not rollback_trigger:
                        rollback_trigger = bool(report_data.get("rollback_trigger", False))
                if not lane_a_backend:
                    lane_a_backend = str(result.get("lane_a_backend") or "")
                if not verdict:
                    verdict = str(result.get("scientist_verdict") or "")
                if "proposals_count" in result:
                    proposals_count = _coerce_nonneg_int(result.get("proposals_count", 0))
                elif isinstance(report_data, Mapping) and report_data.get("proposal_packet") is not None:
                    proposals_count = 1
            args._rsi_effect_meta = {
                "degraded": degraded,
                "verdict": verdict,
                "lane_a_backend": lane_a_backend,
                "rollback_trigger": rollback_trigger,
                "proposals_count": proposals_count,
            }
            lane_a_unavailable = lane_a_backend == "AnchoredCoevolutionForgeUnavailable"
            is_inconclusive = verdict.upper() == "INCONCLUSIVE"
            ok = not (lane_a_unavailable and is_inconclusive)
            payload: dict[str, Any] = {"ok": ok, "command": "cycle", "result": result}
            if not ok:
                payload["error"] = "lane_a_backend_unavailable"
                payload["reason"] = (
                    "Lane A verification backend (AnchoredCoevolutionForge) is unavailable "
                    "and scientist_verdict is INCONCLUSIVE."
                )
            if isinstance(result, Mapping):
                text = (
                    f"cycle {result.get('status', 'ok')} | "
                    f"cycle_id={result.get('cycle_id', '')} "
                    f"snapshot_id={result.get('snapshot_id', '')} "
                    f"proposals={result.get('proposals_count', 0)} "
                    f"dry_run={bool(result.get('dry_run', args.dry_run))}"
                )
            else:
                text = f"cycle {'ok' if ok else 'failed'} | dry_run={bool(args.dry_run)}"
            if not ok and not args.json:
                text = f"{text} | error={payload['error']}"
            _emit_output(
                payload,
                as_json=args.json,
                text=text,
                stream=(sys.stderr if (not ok and not args.json) else sys.stdout),
            )
            return EXIT_OK if ok else EXIT_FAILURE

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


def _probe_rsi_organ(
    name: str,
    mod: Any,
    *,
    repo_root: Path,
    ops_dir: Path,
) -> dict[str, Any]:
    """Run a safe, read-only diagnostic probe for an RSI submodule."""
    if name == "adapter":
        return {
            "on_launch_brief_params": list(inspect.signature(mod.on_launch_brief).parameters),
            "on_retire_closeout_params": list(inspect.signature(mod.on_retire_closeout).parameters),
        }
    if name == "anomaly_and_synthesis":
        detector = mod.AdaptiveAnomalyDetector()
        synthesizer = mod.ProposalSynthesizer(repo_root, ops_dir=ops_dir)
        active = synthesizer.list_proposals()
        return {
            "warmup_min_samples": detector.warmup_min_samples,
            "window_seconds": detector.window_seconds,
            "active_proposals": len(active),
        }
    if name == "autopr":
        return {
            "allowlisted_exact_count": len(mod.TIER2_ALLOWLISTED_EXACT_PATHS),
            "allowlisted_prefixes": list(mod.TIER2_ALLOWLISTED_PREFIXES),
            "consult_allowlisted": bool(mod.is_tier2_allowlisted("fractalpus/rsi/consult.py")),
        }
    if name == "capability_proof":
        return {
            "certificate_type": mod.CERTIFICATE_TYPE,
            "schema_version": mod.CERTIFICATE_SCHEMA_VERSION,
            "safe_pure_module_count": len(mod.SAFE_PURE_MODULES),
        }
    if name == "causal_memory":
        graph = mod.load_causal_graph(ops_dir)
        active_nodes = graph.query(include_superseded=False, include_expired=False)
        return {
            "schema_version": mod.SCHEMA_VERSION,
            "active_nodes": len(active_nodes),
        }
    if name == "cli":
        parser = mod._build_parser()
        subcommands: list[str] = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                subcommands = sorted(action.choices.keys())
                break
        return {
            "subcommands": subcommands,
            "exit_codes": [mod.EXIT_OK, mod.EXIT_FAILURE, mod.EXIT_BAD_ARGS, mod.EXIT_IMMUTABLE_RAIL],
        }
    if name == "consult":
        return {
            "max_total_chars": mod.MAX_TOTAL_CHARS,
            "scars_char_budget": mod.SCARS_CHAR_BUDGET,
            "smartscripts_char_budget": mod.SMARTSCRIPTS_CHAR_BUDGET,
            "prior_art_char_budget": mod.PRIOR_ART_CHAR_BUDGET,
        }
    if name == "daemon":
        daemon = mod.ShadowRSIDaemon()
        parser = mod._build_parser()
        return {
            "parser_prog": parser.prog,
            "has_run_cycle": callable(getattr(daemon, "run_cycle", None)),
            "has_run_meta_rsi_cycle": callable(getattr(daemon, "run_meta_rsi_cycle", None)),
        }
    if name == "ephemeral_promoter":
        receipts = mod.load_helper_receipts(ops_dir)
        promotable = mod.detect_promotable_helpers(ops_dir)
        return {
            "receipt_count": len(receipts),
            "promotable_count": len(promotable),
            "allowlisted_dirs": list(mod.ALLOWLISTED_CORE_DIRS),
        }
    if name == "events":
        rows = mod.read_events(ops_dir)
        return {
            "schema_version": mod.EVENTS_SCHEMA_VERSION,
            "event_count": len(rows),
        }
    if name == "experiment":
        cfg = mod.AnytimeConfig()
        scientist = mod.AnytimeScientist(config=cfg)
        return {
            "alpha": scientist.config.alpha,
            "fdr_alpha": scientist.config.fdr_alpha,
            "min_ess": scientist.config.min_ess,
            "has_experiment_scientist": callable(getattr(mod, "ExperimentScientist", None)),
        }
    if name == "harvest":
        snap_path = ops_dir / mod.SNAPSHOTS_REL
        cursor_path = ops_dir / mod.CURSOR_REL
        return {
            "cursor_present": cursor_path.is_file(),
            "snapshot_count": _count_jsonl_lines(snap_path),
        }
    if name == "immutable_rails":
        return {
            "exit_code": mod.IMMUTABLE_RAIL_EXIT_CODE,
            "exact_file_count": len(mod.IMMUTABLE_EXACT_FILES),
            "surface_count": len(mod.IMMUTABLE_SURFACE_NAMES),
        }
    if name == "lineage":
        entries = mod.read_lineage(ops_dir)
        return {
            "schema_version": mod.LINEAGE_SCHEMA_VERSION,
            "entry_count": len(entries),
        }
    if name == "loop":
        cfg = mod.MetaRSIConfig()
        return {
            "auto_merge": cfg.auto_merge,
            "alpha": cfg.alpha,
            "fdr_alpha": cfg.fdr_alpha,
            "forge_generations": cfg.forge_generations,
        }
    if name == "pareto_evolver":
        bundle = mod.TraceReflectionBundle(
            repo_root=str(repo_root),
            ops_dir=str(ops_dir),
            cognitive_traces=(),
            role_outcomes=(),
            graveyard_entries=(),
            failed_holdout_diagnostics=(),
            trace_count=0,
            summary="diagnostic",
        )
        return {
            "schema_version": mod.SCHEMA_VERSION,
            "valid_artifact_kinds": list(mod.VALID_ARTIFACT_KINDS),
            "max_char_budget": mod.DEFAULT_MAX_CHAR_BUDGET,
            "bundle_trace_count": bundle.to_dict()["trace_count"],
        }
    if name == "policy_mutator":
        mutator = mod.PolicyMutator()
        baselines = mutator.default_baselines()
        return {
            "baseline_surfaces": sorted(baselines.keys()) if isinstance(baselines, Mapping) else [],
            "has_replay_policy": callable(getattr(mod, "replay_policy_on_trace", None)),
        }
    if name == "proof_receipt":
        return {
            "schema_version": mod.SCHEMA_VERSION,
            "required_window_seconds": mod.DEFAULT_REQUIRED_WINDOW_SECONDS,
            "min_distinct_scars": mod.MIN_DISTINCT_SCARS,
            "has_evaluate_proof_bundle": callable(getattr(mod, "evaluate_proof_bundle", None)),
        }
    if name == "reflective_mutator":
        frontier = mod.pareto_frontier([], max_pcp_chars=mod.DEFAULT_MAX_PCP_CHARS)
        return {
            "max_pcp_chars": mod.DEFAULT_MAX_PCP_CHARS,
            "empty_frontier_size": len(frontier),
            "has_gepa_reflect": callable(getattr(mod, "gepa_reflect", None)),
        }
    if name == "retire":
        queue_path = ops_dir / "rsi" / "retire_queue.jsonl"
        return {
            "queue_count": _count_jsonl_lines(queue_path),
            "expiry_pattern": mod.EXPIRY_RE.pattern,
            "has_audit_retirements": callable(getattr(mod, "audit_retirements", None)),
        }
    if name == "scar_compiler":
        eval_res = mod.evaluate_compiled_scar_rules([], repo_root=repo_root, emit_ledger=False)
        return {
            "schema_version": mod.SCHEMA_VERSION,
            "rules_evaluated": eval_res.get("rules_evaluated", 0),
            "passed": bool(eval_res.get("passed", True)),
        }
    if name == "telemetry_miner":
        miner = mod.TelemetryMiner(repo_root=repo_root)
        return {
            "mast_tags": [tag.value for tag in mod.MASTTag],
            "has_mine_run_dirs": callable(getattr(miner, "mine_run_dirs", None)),
        }
    if name == "wave_scorecard":
        sc = mod.compute_wave_scorecard(repo_root, ops_dir=ops_dir, emit_ledger=False)
        return {
            "schema_version": sc.get("schema_version"),
            "wave_id": sc.get("wave_id"),
            "live_effective_organs_count": sc.get("live_effective_organs_count", 0),
            "unrealized_potential_count": len(sc.get("unrealized_potential") or []),
        }
    exported = list(getattr(mod, "__all__", ()))
    if not exported:
        exported = sorted(
            attr for attr in dir(mod) if not attr.startswith("_") and callable(getattr(mod, attr, None))
        )
    return {"exports": exported}


def _handle_proof(args: argparse.Namespace) -> int:
    if (
        not math.isfinite(args.window_minutes)
        or args.window_minutes < 0
        or not math.isfinite(args.heartbeat_interval)
        or args.heartbeat_interval <= 0
    ):
        payload = {
            "ok": False,
            "command": "proof",
            "error": "invalid_args",
            "reason": "window_minutes must be >= 0 and heartbeat_interval must be > 0",
        }
        _emit_output(
            payload,
            as_json=args.json,
            text=payload["reason"],
            stream=sys.stderr if not args.json else sys.stdout,
        )
        return EXIT_BAD_ARGS

    if args.evaluate_only and args.run_live:
        payload = {
            "ok": False,
            "command": "proof",
            "error": "invalid_args",
            "reason": "--evaluate-only and --run-live cannot be used together",
        }
        _emit_output(
            payload,
            as_json=args.json,
            text=payload["reason"],
            stream=sys.stderr if not args.json else sys.stdout,
        )
        return EXIT_BAD_ARGS

    if args.run_live:
        receipt = run_live_proof_crucible(
            Path(args.repo_root),
            window_minutes=args.window_minutes,
            ops_dir=args.ops_dir,
            heartbeat_interval_s=args.heartbeat_interval,
            write_receipts=True,
        )
    else:
        receipt = evaluate_existing_proof(
            Path(args.repo_root),
            window_minutes=args.window_minutes,
            ops_dir=args.ops_dir,
            evidence_path=args.evidence_file,
            write_receipts=True,
        )

    digest_valid = verify_proof_receipt_digest(receipt)
    verdict = str(receipt.get("verdict") or "INCOMPLETE")
    ok = verdict == "PROVEN" and digest_valid
    payload = {
        "ok": ok,
        "command": "proof",
        "verdict": verdict,
        "digest_valid": digest_valid,
        "receipt": receipt,
    }
    text = render_proof_receipt_markdown(receipt)
    _emit_output(
        payload,
        as_json=args.json,
        text=text,
        stream=sys.stdout if (ok or args.json) else sys.stderr,
    )
    return EXIT_OK if ok else EXIT_FAILURE


def _handle_record_chain(args: argparse.Namespace) -> int:
    from .causal_chain_collector import record_real_causal_chain_receipt

    ops_dir = _resolve_ops_dir(args.repo_root, args.ops_dir)
    raw_payload: dict[str, Any]
    if args.receipt_file:
        receipt_path = Path(args.receipt_file)
        if not receipt_path.is_file():
            payload = {
                "ok": False,
                "command": "record-chain",
                "error": "invalid_args",
                "reason": f"receipt file not found: {receipt_path}",
            }
            _emit_output(
                payload,
                as_json=args.json,
                text=payload["reason"],
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_BAD_ARGS
        try:
            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            payload = {
                "ok": False,
                "command": "record-chain",
                "error": "invalid_receipt_json",
                "reason": str(exc),
            }
            _emit_output(
                payload,
                as_json=args.json,
                text=payload["reason"],
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_BAD_ARGS
        if not isinstance(loaded, dict):
            payload = {
                "ok": False,
                "command": "record-chain",
                "error": "invalid_receipt_json",
                "reason": "receipt JSON must be an object",
            }
            _emit_output(
                payload,
                as_json=args.json,
                text=payload["reason"],
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_BAD_ARGS
        raw_payload = loaded
    elif args.receipt_json:
        try:
            loaded = json.loads(args.receipt_json)
        except json.JSONDecodeError as exc:
            payload = {
                "ok": False,
                "command": "record-chain",
                "error": "invalid_receipt_json",
                "reason": str(exc),
            }
            _emit_output(
                payload,
                as_json=args.json,
                text=payload["reason"],
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_BAD_ARGS
        if not isinstance(loaded, dict):
            payload = {
                "ok": False,
                "command": "record-chain",
                "error": "invalid_receipt_json",
                "reason": "receipt JSON must be an object",
            }
            _emit_output(
                payload,
                as_json=args.json,
                text=payload["reason"],
                stream=sys.stderr if not args.json else sys.stdout,
            )
            return EXIT_BAD_ARGS
        raw_payload = loaded
    else:
        payload = {
            "ok": False,
            "command": "record-chain",
            "error": "invalid_args",
            "reason": "one of --receipt-file or --receipt-json is required",
        }
        _emit_output(
            payload,
            as_json=args.json,
            text=payload["reason"],
            stream=sys.stderr if not args.json else sys.stdout,
        )
        return EXIT_BAD_ARGS

    try:
        recorded = record_real_causal_chain_receipt(
            Path(args.repo_root),
            evidence_id=raw_payload.get("evidence_id", ""),
            normalized_root_cause=raw_payload.get("normalized_root_cause", ""),
            pre_fix_baseline=raw_payload.get("pre_fix_baseline"),  # type: ignore[arg-type]
            disjoint_fix_pr=raw_payload.get("disjoint_fix_pr"),  # type: ignore[arg-type]
            ci_green=raw_payload.get("ci_green"),  # type: ignore[arg-type]
            post_fix_replay=raw_payload.get("post_fix_replay"),  # type: ignore[arg-type]
            independent_regression_check=raw_payload.get("independent_regression_check"),  # type: ignore[arg-type]
            ops_dir=ops_dir,
            status=str(raw_payload.get("status") or "resolved"),
            source=str(raw_payload.get("source") or "live_incident"),
            recorded_utc=raw_payload.get("recorded_utc"),
            valid_to=raw_payload.get("valid_to"),
            extra=raw_payload.get("extra"),
            synthetic=bool(raw_payload.get("synthetic", False)),
            injected=bool(raw_payload.get("injected", False)),
            resurrected_from_expired=bool(raw_payload.get("resurrected_from_expired", False)),
            rejected_only=bool(raw_payload.get("rejected_only", False)),
            graveyard_only=bool(raw_payload.get("graveyard_only", False)),
            superseded_by=raw_payload.get("superseded_by"),
        )
    except ValueError as exc:
        payload = {
            "ok": False,
            "command": "record-chain",
            "error": "receipt_rejected",
            "reason": str(exc),
        }
        _emit_output(
            payload,
            as_json=args.json,
            text=f"record-chain rejected: {exc}",
            stream=sys.stderr if not args.json else sys.stdout,
        )
        return EXIT_FAILURE

    payload = {
        "ok": True,
        "command": "record-chain",
        "evidence_id": recorded["evidence_id"],
        "normalized_root_cause": recorded["normalized_root_cause"],
        "record": recorded,
    }
    _emit_output(
        payload,
        as_json=args.json,
        text=f"record-chain ok | evidence_id={recorded['evidence_id']}",
    )
    return EXIT_OK


def _handle_organs(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root)
    if args.ops_dir is not None:
        ops_dir = Path(args.ops_dir)
    elif os.environ.get("FRACTALPUS_OPS_DIR"):
        ops_dir = Path(os.environ["FRACTALPUS_OPS_DIR"])
    else:
        ops_dir = repo_root / ".ops"

    rsi_dir = Path(__file__).resolve().parent
    module_names = sorted(
        p.stem
        for p in rsi_dir.glob("*.py")
        if p.is_file() and not p.stem.startswith("_")
    )

    from ._io import suppress_rsi_telemetry

    organs: list[dict[str, Any]] = []
    ready_count = 0
    error_count = 0
    with suppress_rsi_telemetry():
        for name in module_names:
            mod_id = f"fractalpus.rsi.{name}"
            try:
                mod = importlib.import_module(f".{name}", __package__)
                summary = _probe_rsi_organ(name, mod, repo_root=repo_root, ops_dir=ops_dir)
                organs.append(
                    {
                        "name": name,
                        "module": mod_id,
                        "status": "ready",
                        "summary": summary,
                    }
                )
                ready_count += 1
            except Exception as exc:
                organs.append(
                    {
                        "name": name,
                        "module": mod_id,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                error_count += 1

    ok = error_count == 0
    payload = {
        "ok": ok,
        "command": "organs",
        "repo_root": str(repo_root),
        "ops_dir": str(ops_dir),
        "total": len(organs),
        "ready": ready_count,
        "errors": error_count,
        "organs": organs,
    }
    text = f"rsi organs {'ok' if ok else 'degraded'} | ready={ready_count}/{len(organs)} errors={error_count}"
    _emit_output(payload, as_json=args.json, text=text, stream=sys.stdout if (ok or args.json) else sys.stderr)
    return EXIT_OK if ok else EXIT_FAILURE


def _build_parser() -> _RsiArgumentParser:
    parser = _RsiArgumentParser(prog="fractalpus rsi", description="Fractalpus RSI spine CLI")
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
    p_propose.add_argument("--tier", type=int, default=1)
    p_propose.add_argument("--dry-run", action="store_true")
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

    p_retire_verify = sub.add_parser(
        "retire-verify",
        help="Verify retire candidate(s) against active-lease and tombstone guards.",
    )
    p_retire_verify.add_argument("--target", default="")
    p_retire_verify.add_argument("--tombstone-file", default=None)
    p_retire_verify.add_argument("--input-file", default=None)
    p_retire_verify.add_argument("--now-utc", default=None)
    p_retire_verify.add_argument("--repo-root", default=".")
    p_retire_verify.add_argument("--ops-dir", default=None)
    p_retire_verify.add_argument("--json", action="store_true")
    p_retire_verify.set_defaults(handler=_handle_retire_verify)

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

    p_organs = sub.add_parser("organs", help="Inspect RSI organ modules and run safe read-only diagnostics.")
    p_organs.add_argument("--ops-dir", default=None)
    p_organs.add_argument("--repo-root", default=".")
    p_organs.add_argument("--json", action="store_true")
    p_organs.set_defaults(handler=_handle_organs)

    p_proof = sub.add_parser("proof", help="Evaluate or run the live compounding RSI proof crucible.")
    p_proof.add_argument("--window-minutes", type=float, default=DEFAULT_WINDOW_MINUTES)
    p_proof.add_argument("--repo-root", default=".")
    p_proof.add_argument("--ops-dir", default=None)
    p_proof.add_argument("--evaluate-only", action="store_true")
    p_proof.add_argument("--run-live", action="store_true")
    p_proof.add_argument("--evidence-file", default=None)
    p_proof.add_argument("--heartbeat-interval", type=float, default=30.0)
    p_proof.add_argument("--json", action="store_true")
    p_proof.set_defaults(handler=_handle_proof)

    p_record_chain = sub.add_parser(
        "record-chain",
        help="Validate and append a real 5-rung scar causal-chain receipt to .ops/rsi/causal_chains.jsonl.",
    )
    p_record_chain.add_argument("--repo-root", default=".")
    p_record_chain.add_argument("--ops-dir", default=None)
    p_record_chain.add_argument("--receipt-file", default=None)
    p_record_chain.add_argument("--receipt-json", default=None)
    p_record_chain.add_argument("--json", action="store_true")
    p_record_chain.set_defaults(handler=_handle_record_chain)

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

    command = str(getattr(args, "command", "unknown"))
    dry_run = bool(getattr(args, "dry_run", False))
    raw_ops = getattr(args, "ops_dir", None)
    raw_repo = getattr(args, "repo_root", ".")
    if dry_run:
        ops_dir: Path | None = None
    elif raw_ops is not None:
        ops_dir = Path(raw_ops)
    elif os.environ.get("FRACTALPUS_OPS_DIR"):
        ops_dir = Path(os.environ["FRACTALPUS_OPS_DIR"])
    else:
        ops_dir = _resolve_ops_dir(str(raw_repo), None)

    provenance = "dry_run" if dry_run else "live_execution"
    try:
        exit_code = int(args.handler(args))
    except Exception:
        _emit_rsi_decision_effect(
            activation_mechanism=f"fractalpus/rsi/cli.py:main:{command}",
            before=f"command={command}:pending",
            after=f"command={command}:exception",
            receipt_id=f"rsi_cli:{command}:exc:{uuid.uuid4().hex[:8]}",
            effective=False,
            crashed=not dry_run,
            provenance=provenance,
            dry_run=dry_run,
            ops_dir=ops_dir,
            detail={
                "command": command,
                "exit_code": EXIT_FAILURE,
                "dry_run": dry_run,
            },
        )
        raise

    effect_meta = getattr(args, "_rsi_effect_meta", None)
    if not isinstance(effect_meta, Mapping):
        effect_meta = {}
    crashed = False
    if dry_run or command in _READ_ONLY_COMMANDS:
        effective = False
    elif command == "harvest":
        total_new_lines = _coerce_nonneg_int(effect_meta.get("total_new_lines", 0))
        effective = exit_code == EXIT_OK and total_new_lines > 0
    elif command == "cycle":
        degraded = bool(effect_meta.get("degraded", False))
        verdict_upper = str(effect_meta.get("verdict") or "").strip().upper()
        rollback_trigger = bool(effect_meta.get("rollback_trigger", False))
        proposals_count = _coerce_nonneg_int(effect_meta.get("proposals_count", 0))
        effective = (
            exit_code == EXIT_OK
            and not degraded
            and verdict_upper == "CONFIRMED"
            and not rollback_trigger
            and proposals_count > 0
        )
        crashed = not dry_run and verdict_upper == "ERROR"
    elif command == "shadow-eval":
        evaluated_count = _coerce_nonneg_int(effect_meta.get("evaluated_count", 0))
        effective = exit_code == EXIT_OK and not dry_run and evaluated_count > 0
    elif command == "promote":
        promoted_count = _coerce_nonneg_int(effect_meta.get("promoted_count", 0))
        effective = exit_code == EXIT_OK and not dry_run and promoted_count > 0
    elif command == "retire-audit":
        expired_count = _coerce_nonneg_int(effect_meta.get("expired_count", 0))
        patches_written_count = _coerce_nonneg_int(effect_meta.get("patches_written_count", 0))
        effective = (
            exit_code == EXIT_OK
            and not dry_run
            and (expired_count > 0 or patches_written_count > 0)
        )
    elif command == "propose":
        effective = (
            exit_code == EXIT_OK
            and not dry_run
            and bool(effect_meta.get("audit_event_emitted", False))
        )
    elif command == "rollback":
        effective = (
            exit_code == EXIT_OK
            and not dry_run
            and bool(effect_meta.get("rolled_back", False))
        )
    else:
        effective = False

    _emit_rsi_decision_effect(
        activation_mechanism=f"fractalpus/rsi/cli.py:main:{command}",
        before=f"command={command}:pending",
        after=f"command={command}:exit_code={exit_code}",
        receipt_id=f"rsi_cli:{command}:{exit_code}:{uuid.uuid4().hex[:8]}",
        effective=effective,
        crashed=crashed,
        provenance=provenance,
        dry_run=dry_run,
        ops_dir=ops_dir,
        detail={
            "command": command,
            "exit_code": exit_code,
            "dry_run": dry_run,
        },
    )
    return exit_code
