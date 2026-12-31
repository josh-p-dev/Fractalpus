"""Trigger D: Read-only retirement and staleness auditor.

Scans markdown Expiry markers, graveyard entries, and SmartScript activity
without mutating tracked repository files. Writes deduplicated retirement
candidates to `<ops_dir>/rsi/retire_queue.jsonl` and optional unified diff
patch proposals under `<ops_dir>/rsi/retire_patches/`.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _is_finite_number(val: Any) -> bool:
    """Return True iff val is a real int/float (not bool) and finite."""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from ._io import (
    append_jsonl_locked,
    atomic_write_text,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)
from .events import emit_event

EXPIRY_RE = re.compile(r"\bExpiry:\s*(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_TRACKED_DIR_NAMES = frozenset({"hooks", "fractalpus", "pcp", ".github"})
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_NON_INVOCATION_STATES: frozenset[str] = frozenset(
    {"discovered", "available", "enabled", "registered", "disabled", "skipped"}
)


def _emit_rsi_decision_effect(
    *,
    organ_id: str,
    surface: str,
    event: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    dry_run: bool = False,
    ops_dir: str | Path | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff_prov = "dry_run" if dry_run else "live_execution"
    eff = False if dry_run else bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": eff_prov,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(eff),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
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


def _scan_unrealized_potential_organs(ops_path: Path) -> list[str]:
    """Return sorted organ IDs with only non-invocation states and zero invoked/effective events."""
    try:
        ledger_path = ops_path / "capability_ledger.jsonl"
        if not ledger_path.is_file():
            return []
        non_invoked: set[str] = set()
        invoked: set[str] = set()
        for row in read_jsonl_safe(ledger_path):
            if not isinstance(row, dict):
                continue
            organ = str(
                row.get("organ") or row.get("capability") or row.get("capability_id") or ""
            ).strip()
            if not organ:
                continue
            state = str(row.get("state") or "").strip().lower()
            if state in _NON_INVOCATION_STATES:
                non_invoked.add(organ)
            elif (
                state in {"invoked", "effective"}
                or row.get("invoked") is True
                or row.get("effective") is True
                or bool(state)
            ):
                invoked.add(organ)
        return sorted(non_invoked - invoked)
    except Exception:
        return []


def _parse_now_utc(now_utc: str | None) -> datetime:
    if not now_utc:
        return datetime.now(timezone.utc)
    raw = now_utc.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    try:
        norm = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        m = ISO_DATE_RE.match(s)
        if not m:
            return None
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_output_paths(
    repo_root: Path,
    ops_dir: Path,
    patch_out_dir: Path | str | None,
) -> tuple[Path, Path]:
    raw_ops_parts = ops_dir.parts
    if ".." in raw_ops_parts:
        raise ValueError(f"unsafe_output_path: traversal in ops_dir '{ops_dir}'")

    resolved_repo = repo_root.resolve()
    resolved_ops = ops_dir.resolve()
    rsi_dir = (resolved_ops / "rsi").resolve()
    if not _is_relative_to(rsi_dir, resolved_ops):
        raise ValueError(f"unsafe_output_path: rsi_dir escapes ops_dir '{rsi_dir}'")

    queue_path = (rsi_dir / "retire_queue.jsonl").resolve()
    if not _is_relative_to(queue_path, rsi_dir):
        raise ValueError(f"unsafe_output_path: queue_path escapes rsi_dir '{queue_path}'")

    if patch_out_dir is None:
        patches_dir = (rsi_dir / "retire_patches").resolve()
    else:
        raw_patch = Path(patch_out_dir)
        if ".." in raw_patch.parts:
            raise ValueError(
                f"unsafe_output_path: traversal in patch_out_dir '{patch_out_dir}'"
            )
        patches_dir = raw_patch.resolve()
        if not _is_relative_to(patches_dir, resolved_ops):
            raise ValueError(
                f"unsafe_output_path: patch_out_dir '{patches_dir}' escapes ops_dir '{resolved_ops}'"
            )

    for tracked in _TRACKED_DIR_NAMES:
        tracked_dir = (resolved_repo / tracked).resolve()
        if _is_relative_to(patches_dir, tracked_dir):
            raise ValueError(
                f"unsafe_output_path: patch_out_dir '{patches_dir}' is inside tracked dir '{tracked_dir}'"
            )

    return queue_path, patches_dir


def _candidate_id(kind: str, target: str, detail: str) -> str:
    digest = sha256_canonical_json({"kind": kind, "target": target, "detail": detail})[:12]
    safe_kind = _SAFE_ID_RE.sub("-", kind).strip("-") or "cand"
    return f"{safe_kind}-{digest}"


def _scan_markdown_file(
    path: Path,
    repo_root: Path,
    now_date: Any,
    candidates: list[dict[str, Any]],
) -> None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return

    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()

    lines = text.splitlines()
    for lineno, line in enumerate(lines, start=1):
        match = EXPIRY_RE.search(line)
        if not match:
            continue
        date_str = match.group(1)
        try:
            expiry_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if expiry_date < now_date:
            cid = _candidate_id("expired_rule", rel, f"{lineno}:{date_str}")
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "expired_rule",
                    "target": rel,
                    "line": lineno,
                    "expiry_date": date_str,
                    "reason": f"Expiry {date_str} passed before {now_date.isoformat()}",
                    "excerpt": line.strip()[:240],
                }
            )


def _scan_graveyard(
    ops_dir: Path,
    now_date: Any,
    candidates: list[dict[str, Any]],
) -> None:
    gy_path = ops_dir / "graveyard.jsonl"
    if not gy_path.is_file():
        return
    records = read_jsonl_safe(gy_path)
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status in {"retired", "archived", "deleted"}:
            continue
        rec_id = str(rec.get("id") or rec.get("scar_id") or f"row-{idx}")
        expiry_val = rec.get("expiry") or rec.get("valid_to")
        date_str: str | None = None
        if isinstance(expiry_val, str) and expiry_val.strip():
            dt = _parse_date(expiry_val)
            if dt is not None:
                date_str = dt.date().isoformat()
        if date_str is None:
            reason_blob = " ".join(
                str(rec.get(k) or "") for k in ("reason", "summary", "rule", "notes")
            )
            m = EXPIRY_RE.search(reason_blob)
            if m:
                date_str = m.group(1)
        if not date_str:
            continue
        try:
            expiry_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if expiry_date < now_date:
            cid = _candidate_id("expired_graveyard", rec_id, date_str)
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "expired_graveyard",
                    "target": f"graveyard.jsonl#{rec_id}",
                    "expiry_date": date_str,
                    "reason": f"Graveyard entry expired on {date_str}",
                    "excerpt": str(rec.get("reason") or rec.get("summary") or "")[:240],
                }
            )


def _load_smartscript_last_receipt(ops_dir: Path) -> dict[str, datetime]:
    receipts_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    last_seen: dict[str, datetime] = {}
    if not receipts_path.is_file():
        return last_seen
    for rec in read_jsonl_safe(receipts_path):
        if not isinstance(rec, dict):
            continue
        script_id = str(
            rec.get("script_id")
            or rec.get("smartscript_id")
            or rec.get("skill_id")
            or rec.get("name")
            or rec.get("script")
            or ""
        ).strip()
        if not script_id:
            continue
        ts_raw = (
            rec.get("ts_utc")
            or rec.get("timestamp_utc")
            or rec.get("timestamp")
            or rec.get("ts")
        )
        dt = _parse_date(ts_raw)
        if dt is None:
            continue
        prev = last_seen.get(script_id)
        if prev is None or dt > prev:
            last_seen[script_id] = dt
    return last_seen


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(
            path.read_text(encoding="utf-8", errors="replace"),
            parse_constant=_reject_non_finite_constant,
        )
        if isinstance(loaded, dict):
            return loaded
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _scan_smartscripts(
    ops_dir: Path,
    now_dt: datetime,
    stale_days: int,
    candidates: list[dict[str, Any]],
) -> None:
    ss_dir = ops_dir / "smartscripts"
    if not ss_dir.is_dir():
        return
    last_receipts = _load_smartscript_last_receipt(ops_dir)
    cutoff = now_dt - timedelta(days=max(0, int(stale_days)))
    ts_keys = ("updated_utc", "compiled_utc", "compiled_at_utc", "created_utc", "ts_utc")

    try:
        entries = sorted(ss_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return

    for sub in entries:
        if not sub.is_dir():
            continue
        active_file = sub / "active.json"
        manifests = sorted(sub.glob("*.manifest.json"))
        meta_path: Path | None = active_file if active_file.is_file() else (manifests[0] if manifests else None)
        if meta_path is None:
            continue

        meta = _read_json_dict(meta_path)
        manifest_meta: dict[str, Any] = {}
        if meta_path == active_file and manifests:
            active_ver = meta.get("active_version")
            preferred = sub / f"v{active_ver}.manifest.json" if active_ver is not None else None
            fallback_manifest = preferred if (preferred is not None and preferred.is_file()) else manifests[0]
            manifest_meta = _read_json_dict(fallback_manifest)

        script_id = str(
            meta.get("script_id")
            or meta.get("skill_id")
            or meta.get("name")
            or manifest_meta.get("script_id")
            or manifest_meta.get("skill_id")
            or manifest_meta.get("name")
            or sub.name
        ).strip()
        last_dt = last_receipts.get(script_id) or last_receipts.get(sub.name)
        if last_dt is None:
            for source_meta in (meta, manifest_meta):
                for ts_key in ts_keys:
                    dt = _parse_date(source_meta.get(ts_key))
                    if dt is not None:
                        last_dt = dt
                        break
                if last_dt is not None:
                    break

        if last_dt is not None and last_dt < cutoff:
            age_days = (now_dt - last_dt).days
            cid = _candidate_id("stale_smartscript", script_id, last_dt.date().isoformat())
            candidates.append(
                {
                    "candidate_id": cid,
                    "idempotency_key": f"retire:{cid}",
                    "kind": "stale_smartscript",
                    "target": f"smartscripts/{sub.name}",
                    "script_id": script_id,
                    "last_activity_utc": last_dt.isoformat(),
                    "age_days": age_days,
                    "reason": f"No SmartScript activity for {age_days} days (threshold={stale_days})",
                }
            )


def _build_patch_proposal(repo_root: Path, candidate: dict[str, Any]) -> str:
    kind = candidate.get("kind", "")
    target = str(candidate.get("target", ""))
    reason = str(candidate.get("reason", ""))

    if kind == "expired_rule":
        fpath = repo_root / target
        if fpath.is_file():
            try:
                orig_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                lineno = int(candidate.get("line") or 0)
                if 1 <= lineno <= len(orig_lines):
                    new_lines = list(orig_lines)
                    del new_lines[lineno - 1]
                    diff = "".join(
                        difflib.unified_diff(
                            orig_lines,
                            new_lines,
                            fromfile=f"a/{target}",
                            tofile=f"b/{target}",
                        )
                    )
                    if diff:
                        return f"# Retirement Proposal: {candidate['candidate_id']}\n# Reason: {reason}\n{diff}"
            except OSError:
                pass

    before = [f"target: {target}\n", "status: active\n"]
    after = [f"target: {target}\n", "status: retired\n", f"reason: {reason}\n"]
    diff = "".join(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"a/{target}",
            tofile=f"b/{target}",
        )
    )
    return f"# Retirement Proposal: {candidate['candidate_id']}\n# Reason: {reason}\n{diff}"


def audit_retirements(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    emit_patches: bool = False,
    dry_run: bool = False,
    stale_days: int = 30,
    now_utc: str | None = None,
    patch_out_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Audit expired rules, graveyard entries, and stale SmartScripts."""
    if not _is_finite_number(stale_days) or float(stale_days) < 0:
        raise ValueError(f"invalid stale_days: {stale_days!r}")
    repo_path = Path(repo_root)
    ops_path = Path(ops_dir)
    queue_path, patches_dir = _validate_output_paths(repo_path, ops_path, patch_out_dir)

    now_dt = _parse_now_utc(now_utc)
    now_date = now_dt.date()
    candidates: list[dict[str, Any]] = []

    pcp_dir = repo_path / "pcp"
    if pcp_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(pcp_dir):
            for fname in sorted(filenames):
                if fname.endswith(".md"):
                    _scan_markdown_file(Path(dirpath) / fname, repo_path, now_date, candidates)

    agents_md = repo_path / "AGENTS.md"
    if agents_md.is_file():
        _scan_markdown_file(agents_md, repo_path, now_date, candidates)

    _scan_graveyard(ops_path, now_date, candidates)
    _scan_smartscripts(ops_path, now_dt, stale_days, candidates)
    unrealized_potential = _scan_unrealized_potential_organs(ops_path)

    expired_count = sum(
        1 for c in candidates if c.get("kind") in {"expired_rule", "expired_graveyard"}
    )
    stale_smartscripts_count = sum(
        1 for c in candidates if c.get("kind") == "stale_smartscript"
    )
    patches_written: list[str] = []

    if not dry_run:
        for cand in candidates:
            record = dict(cand)
            record["schema_version"] = "1.0"
            record["ts_utc"] = now_dt.isoformat()
            inserted = append_jsonl_locked(
                queue_path,
                record,
                idempotency_key=str(cand["idempotency_key"]),
            )
            if emit_patches:
                patch_path = (patches_dir / f"{cand['candidate_id']}.patch").resolve()
                if not _is_relative_to(patch_path, patches_dir):
                    raise ValueError(
                        f"unsafe_output_path: patch path escapes patches_dir '{patch_path}'"
                    )
                patch_text = _build_patch_proposal(repo_path, cand)
                atomic_write_text(patch_path, patch_text)
                patches_written.append(str(patch_path))
            if inserted:
                try:
                    emit_event(
                        ops_path,
                        "rsi.retire_candidate_found",
                        source="rsi.retire",
                        payload={
                            "candidate_id": cand["candidate_id"],
                            "kind": cand["kind"],
                            "target": cand["target"],
                            "reason": cand["reason"],
                        },
                        idempotency_key=f"event:{cand['idempotency_key']}",
                    )
                except Exception:
                    pass

    _emit_rsi_decision_effect(
        organ_id="fractalpus.rsi.retire",
        surface="stop",
        event="rsi.retire.audit_completed",
        consumer_id="fractalpus.rsi.adapter_closeout_consumer",
        activation_mechanism="fractalpus/rsi/retire.py:audit_retirements",
        before=f"stale_days={stale_days}",
        after=f"expired={expired_count}:stale_ss={stale_smartscripts_count}:unrealized={len(unrealized_potential)}",
        receipt_id=f"retire:{len(candidates)}:{len(patches_written)}",
        effective=not dry_run,
        dry_run=dry_run,
        ops_dir=ops_path,
        detail={
            "expired_count": expired_count,
            "stale_smartscripts_count": stale_smartscripts_count,
            "unrealized_potential_count": len(unrealized_potential),
            "candidates_count": len(candidates),
            "patches_written_count": len(patches_written),
        },
    )

    return {
        "schema_version": "1.0",
        "ts_utc": utc_now_iso() if not now_utc else now_dt.isoformat(),
        "expired_count": expired_count,
        "stale_smartscripts_count": stale_smartscripts_count,
        "unrealized_potential": unrealized_potential,
        "candidates": candidates,
        "patches_written": patches_written,
        "queue_path": str(queue_path),
        "dry_run": bool(dry_run),
    }


def _evaluate_negative_control_canary_result(result: Any) -> tuple[bool, dict[str, Any]]:
    """Verify whether a negative-control S0 gate canary caught a synthetic violation."""
    if isinstance(result, bool):
        return result, {"passed": result}
    if isinstance(result, Mapping):
        detail = dict(result)
        for key in ("passed", "verified", "caught_violation", "ok"):
            if key in result:
                return bool(result[key]), detail
        for code_key in ("exit_code", "returncode"):
            code = result.get(code_key)
            if isinstance(code, int) and not isinstance(code, bool):
                return code != 0, detail
        return False, detail
    return False, {"raw_result": repr(result)}


def _run_negative_control_canary(
    *,
    repo_root: Path,
    negative_control_canary: Mapping[str, Any] | Callable[[], Any] | None,
    canary_command: Sequence[str] | None,
    canary_timeout_seconds: float,
) -> tuple[bool, str, dict[str, Any]]:
    """Execute or evaluate a negative-control S0 gate canary fail-closed."""
    if not _is_finite_number(canary_timeout_seconds) or float(canary_timeout_seconds) <= 0:
        return (
            False,
            "invalid_canary_timeout",
            {"canary_timeout_seconds": repr(canary_timeout_seconds)},
        )
    if negative_control_canary is None and not canary_command:
        return False, "negative_control_canary_missing", {}

    if canary_command:
        cmd = [str(part) for part in canary_command]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=max(1.0, float(canary_timeout_seconds)),
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return (
                False,
                "negative_control_canary_failed",
                {"command": cmd, "error": str(exc)},
            )
        # Negative-control S0 gate canary passes iff the gate rejects the synthetic violation (non-zero).
        passed = int(proc.returncode) != 0
        detail = {
            "command": cmd,
            "returncode": int(proc.returncode),
            "stdout": (proc.stdout or "")[:500],
            "stderr": (proc.stderr or "")[:500],
            "caught_violation": passed,
        }
        return (
            passed,
            "verified" if passed else "negative_control_canary_failed",
            detail,
        )

    if callable(negative_control_canary):
        try:
            raw_res = negative_control_canary()
        except Exception as exc:
            return (
                False,
                "negative_control_canary_failed",
                {"error": str(exc)},
            )
        passed, detail = _evaluate_negative_control_canary_result(raw_res)
        return (
            passed,
            "verified" if passed else "negative_control_canary_failed",
            detail,
        )

    if isinstance(negative_control_canary, Mapping):
        passed, detail = _evaluate_negative_control_canary_result(negative_control_canary)
        return (
            passed,
            "verified" if passed else "negative_control_canary_failed",
            detail,
        )

    return False, "negative_control_canary_failed", {}


def execute_verified_rule_retirement(
    *,
    repo_root: Path | str,
    ops_dir: Path | str,
    target_path: Path | str,
    rule_marker: str | None = None,
    line_number: int | None = None,
    superseding_gate: str = "",
    negative_control_canary: Mapping[str, Any] | Callable[[], Any] | None = None,
    canary_command: Sequence[str] | None = None,
    canary_timeout_seconds: float = 30.0,
    dry_run: bool = False,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Retire a superseded prose rule ONLY after a verified negative-control S0 gate canary passes.

    Fails closed (`retired=False`) if the negative-control canary is missing or fails.
    """
    repo_path = Path(repo_root).resolve()
    ops_path = Path(ops_dir).resolve()
    now_dt = _parse_now_utc(now_utc)
    ts_utc = utc_now_iso() if not now_utc else now_dt.isoformat()

    raw_target = Path(target_path)
    resolved_target = (
        raw_target.resolve()
        if raw_target.is_absolute()
        else (repo_path / raw_target).resolve()
    )
    try:
        rel_target = resolved_target.relative_to(repo_path).as_posix()
    except ValueError:
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": "unsafe_target_path",
            "target": str(target_path),
            "superseding_gate": superseding_gate,
            "canary_verified": False,
            "canary_detail": {},
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    canary_ok, canary_reason, canary_detail = _run_negative_control_canary(
        repo_root=repo_path,
        negative_control_canary=negative_control_canary,
        canary_command=canary_command,
        canary_timeout_seconds=canary_timeout_seconds,
    )
    if not canary_ok:
        _emit_rsi_decision_effect(
            organ_id="fractalpus.rsi.retire",
            surface="stop",
            event="rsi.retire.rule_retirement_refused",
            consumer_id="fractalpus.rsi.adapter_closeout_consumer",
            activation_mechanism="fractalpus/rsi/retire.py:execute_verified_rule_retirement",
            before=f"target={rel_target}",
            after=f"retired=False:reason={canary_reason}",
            receipt_id=f"retire-refused:{rel_target}:{canary_reason}",
            effective=False,
            dry_run=dry_run,
            ops_dir=ops_path,
            detail={
                "target": rel_target,
                "reason": canary_reason,
                "superseding_gate": superseding_gate,
                "canary_verified": False,
            },
        )
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": canary_reason,
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": False,
            "canary_detail": canary_detail,
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    if not resolved_target.is_file():
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": "target_not_found",
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "canary_detail": canary_detail,
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    if line_number is None and not (rule_marker and str(rule_marker).strip()):
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": "rule_selector_missing",
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "canary_detail": canary_detail,
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    if line_number is not None and (isinstance(line_number, bool) or not isinstance(line_number, int) or line_number <= 0):
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": "invalid_line_number",
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "canary_detail": canary_detail,
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    orig_lines = resolved_target.read_text(encoding="utf-8", errors="replace").splitlines(
        keepends=True
    )
    removed_lines: list[str] = []
    kept_lines: list[str] = []

    if line_number is not None:
        idx = int(line_number) - 1
        if 0 <= idx < len(orig_lines):
            candidate_line = orig_lines[idx]
            if rule_marker is None or str(rule_marker) in candidate_line:
                for i, line in enumerate(orig_lines):
                    if i == idx:
                        removed_lines.append(line.rstrip("\r\n"))
                    else:
                        kept_lines.append(line)
            else:
                kept_lines = list(orig_lines)
        else:
            kept_lines = list(orig_lines)
    else:
        marker_str = str(rule_marker)
        for line in orig_lines:
            if marker_str in line:
                removed_lines.append(line.rstrip("\r\n"))
            else:
                kept_lines.append(line)

    if not removed_lines:
        return {
            "schema_version": "1.0",
            "retired": False,
            "reason": "rule_not_found",
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "canary_detail": canary_detail,
            "removed_lines": [],
            "removed_count": 0,
            "dry_run": bool(dry_run),
            "ts_utc": ts_utc,
        }

    if not dry_run:
        atomic_write_text(resolved_target, "".join(kept_lines))
        receipt_id = sha256_canonical_json(
            {
                "target": rel_target,
                "removed_lines": removed_lines,
                "superseding_gate": superseding_gate,
                "ts_utc": ts_utc,
            }
        )[:16]
        receipt = {
            "schema_version": "1.0",
            "receipt_id": f"retire-exec-{receipt_id}",
            "ts_utc": ts_utc,
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "removed_lines": removed_lines,
            "removed_count": len(removed_lines),
        }
        append_jsonl_locked(
            ops_path / "rsi" / "retired_rules.jsonl",
            receipt,
            idempotency_key=receipt["receipt_id"],
        )
        try:
            emit_event(
                ops_path,
                "rsi.rule_retired",
                source="rsi.retire",
                payload=receipt,
                idempotency_key=f"event:{receipt['receipt_id']}",
            )
        except Exception:
            pass

    _emit_rsi_decision_effect(
        organ_id="fractalpus.rsi.retire",
        surface="stop",
        event="rsi.retire.rule_retired",
        consumer_id="fractalpus.rsi.adapter_closeout_consumer",
        activation_mechanism="fractalpus/rsi/retire.py:execute_verified_rule_retirement",
        before=f"target={rel_target}:lines={len(orig_lines)}",
        after=f"retired=True:removed={len(removed_lines)}",
        receipt_id=f"retire-exec:{rel_target}:{len(removed_lines)}",
        effective=not dry_run,
        dry_run=dry_run,
        ops_dir=ops_path,
        detail={
            "target": rel_target,
            "superseding_gate": superseding_gate,
            "canary_verified": True,
            "removed_count": len(removed_lines),
        },
    )

    return {
        "schema_version": "1.0",
        "retired": True,
        "reason": "retired_after_verified_negative_control_canary",
        "target": rel_target,
        "superseding_gate": superseding_gate,
        "canary_verified": True,
        "canary_detail": canary_detail,
        "removed_lines": removed_lines,
        "removed_count": len(removed_lines),
        "dry_run": bool(dry_run),
        "ts_utc": ts_utc,
    }
