"""Bus command cell: rebind, rotate, rotate-shift."""
from __future__ import annotations

import argparse
import errno
import inspect
import json
import logging
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus
from fractalpus.bus.rotate import cmd_atomic_rotate
from fractalpus.bus_cells.inbox_autodrain_cell import drain_bus_inbox

_logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, ValueError, TypeError) as exc:
        _logger.debug("rebind decision effect emitter unavailable: %s", exc)
        return None
    organ_id = "fractalpus.bus.rebind"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _logger.debug("rebind decision effect emission failed: %s", exc)
        return None


def _is_manifest_filename(name: str) -> bool:
    """Return True for `*_manifest.json` (case-insensitive) or exact `manifest.json`."""
    fname = pathlib.Path(name).name.lower()
    return fname == "manifest.json" or fname.endswith("_manifest.json")


def _is_staleness_filename(name: str) -> bool:
    """Return True for ``*.staleness.json`` sidecar files."""
    return pathlib.Path(name).name.lower().endswith(".staleness.json")


def _is_valid_uuid(value: str) -> bool:
    """Return True if value is a strict 8-4-4-4-12 hex UUID string."""
    return bool(_UUID_RE.match(str(value or "").strip()))


def _is_valid_shift_card_file(path: pathlib.Path) -> tuple[bool, str]:
    """Validate that a JSON file is a real shift card with a UUID conversation ID."""
    if _is_manifest_filename(path.name):
        return False, "manifest_filename"
    if _is_staleness_filename(path.name):
        return False, "staleness_sidecar"
    if path.suffix.lower() != ".json" or not path.is_file():
        return False, "not_json_file"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return False, "invalid_json"
    if not isinstance(data, dict):
        return False, "invalid_json"
    if isinstance(data.get("conversations"), list) and not str(data.get("conversation_id") or "").strip():
        return False, "manifest_schema"
    candidate_cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
    if not candidate_cid:
        return False, "missing_conversation_id"
    if not _is_valid_uuid(candidate_cid):
        return False, "invalid_uuid"
    return True, "ok"


def _quarantine_corrupt_card(path: pathlib.Path) -> pathlib.Path:
    """Move a corrupt shift card into ``path.parent / '.corrupt' / path.name``."""
    corrupt_dir = path.parent / ".corrupt"
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    dest = corrupt_dir / path.name
    if dest.exists():
        stem = path.stem
        suffix = path.suffix
        idx = 1
        while True:
            candidate = corrupt_dir / f"{stem}_{idx}{suffix}"
            if not candidate.exists():
                dest = candidate
                break
            idx += 1
    path.replace(dest)
    return dest


def _rewrite_staged_path(
    raw_path: str,
    staging_dir: pathlib.Path,
    real_dir: pathlib.Path,
) -> str:
    """Map a staged card path inside `staging_dir` back to its real path under `real_dir`."""
    cand = pathlib.Path(raw_path)
    for base in (staging_dir, staging_dir.resolve()):
        try:
            rel = cand.relative_to(base)
        except ValueError:
            try:
                rel = cand.resolve().relative_to(base.resolve())
            except Exception:
                continue
        return str(real_dir / rel)
    return raw_path


def _resolve_effective_shifts_dir(
    ob: Any,
    *,
    shifts_dir: str,
    repo_root: str,
) -> pathlib.Path | None:
    if str(shifts_dir or "").strip():
        return pathlib.Path(shifts_dir)
    try:
        cand = ob._resolve_shifts_dir_for_manifest(
            {}, shifts_dir=shifts_dir, repo_root=repo_root
        )
        if cand is not None:
            return pathlib.Path(cand)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        _logger.debug("_resolve_shifts_dir_for_manifest failed: %s", exc)
    if str(repo_root or "").strip():
        return pathlib.Path(repo_root) / ".ops" / "shifts"
    return None


def _atomic_write_json_lf(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
        tmp_path.replace(path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def rewrite_parent_references(
    *,
    from_cid: str,
    new_cid: str,
    role_key: str = "",
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rewrite BOTH ``parent_conversation_id`` and ``parent_cid`` from ``from_cid`` -> ``new_cid``.

    Scans ``shifts/active/*.json``, legacy ``shifts/*.json``, and ``runs/*/pcp_card.json``.
    Skips ``new_cid`` itself, and clears both parent fields on ``new_cid``'s card when rotating ``@l0``.
    """
    cleaned_from = str(from_cid or "").strip()
    cleaned_new = str(new_cid or "").strip()
    if not cleaned_new:
        return {
            "ok": False,
            "error": "new_cid must be non-empty",
            "dry_run": bool(dry_run),
            "from_cid": cleaned_from,
            "new_cid": cleaned_new,
            "role_key": role_key,
            "rewritten": [],
            "rewritten_count": 0,
            "cleared_new_l0_cards": [],
            "skipped_self": [],
            "errors": [{"file": "", "error": "new_cid must be non-empty"}],
        }
    norm_role = str(role_key or "").strip().lower()
    is_l0_rotation = norm_role in {"@l0", "l0"}

    effective_repo = (
        pathlib.Path(repo_root).resolve()
        if str(repo_root or "").strip()
        else pathlib.Path.cwd().resolve()
    )
    resolved_shifts = (
        pathlib.Path(shifts_dir).resolve()
        if str(shifts_dir or "").strip()
        else (effective_repo / ".ops" / "shifts")
    )
    ops_dir = (
        effective_repo / ".ops"
        if str(repo_root or "").strip()
        else resolved_shifts.parent
    )

    candidate_paths: list[pathlib.Path] = []
    seen_paths: set[pathlib.Path] = set()

    def _add_path(p: pathlib.Path) -> None:
        if not p.is_file() or _is_manifest_filename(p.name) or _is_staleness_filename(p.name):
            return
        rp = p.resolve()
        if rp not in seen_paths:
            seen_paths.add(rp)
            candidate_paths.append(p)

    active_dir = resolved_shifts / "active"
    if active_dir.is_dir():
        for p in sorted(active_dir.glob("*.json")):
            _add_path(p)
    if resolved_shifts.is_dir():
        for p in sorted(resolved_shifts.glob("*.json")):
            _add_path(p)
    for runs_root in (ops_dir / "runs", resolved_shifts / "runs"):
        if runs_root.is_dir():
            for p in sorted(runs_root.glob("*/pcp_card.json")):
                _add_path(p)

    rewritten: list[dict[str, Any]] = []
    cleared_new_l0_cards: list[dict[str, Any]] = []
    skipped_self: list[str] = []
    errors: list[dict[str, str]] = []

    for path in candidate_paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            errors.append({"file": str(path), "error": str(exc)})
            continue
        if not isinstance(data, dict):
            continue

        card_cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
        if card_cid == cleaned_new:
            if is_l0_rotation:
                old_pconv = str(data.get("parent_conversation_id") or "").strip()
                old_pcid = str(data.get("parent_cid") or "").strip()
                if old_pconv or old_pcid:
                    data["parent_conversation_id"] = ""
                    data["parent_cid"] = ""
                    if not dry_run:
                        try:
                            _atomic_write_json_lf(path, data)
                        except OSError as exc:
                            errors.append({"file": str(path), "error": str(exc)})
                            continue
                    cleared_new_l0_cards.append(
                        {
                            "file": str(path),
                            "cid": card_cid,
                            "cleared_parent_conversation_id": old_pconv,
                            "cleared_parent_cid": old_pcid,
                            "written": not dry_run,
                        }
                    )
            else:
                skipped_self.append(str(path))
            continue

        cur_pconv = str(data.get("parent_conversation_id") or "").strip()
        cur_pcid = str(data.get("parent_cid") or "").strip()
        if cleaned_from and (cur_pconv == cleaned_from or cur_pcid == cleaned_from):
            data["parent_conversation_id"] = cleaned_new
            data["parent_cid"] = cleaned_new
            if not dry_run:
                try:
                    _atomic_write_json_lf(path, data)
                except OSError as exc:
                    errors.append({"file": str(path), "error": str(exc)})
                    continue
            rewritten.append(
                {
                    "file": str(path),
                    "cid": card_cid,
                    "old_parent_conversation_id": cur_pconv,
                    "old_parent_cid": cur_pcid,
                    "new_parent": cleaned_new,
                    "written": not dry_run,
                }
            )

    return {
        "ok": not errors,
        "dry_run": bool(dry_run),
        "from_cid": cleaned_from,
        "new_cid": cleaned_new,
        "role_key": role_key,
        "rewritten": rewritten,
        "rewritten_count": len(rewritten),
        "cleared_new_l0_cards": cleared_new_l0_cards,
        "skipped_self": skipped_self,
        "errors": errors,
    }


def rebind_children(
    *,
    manifest_path: str | pathlib.Path = "",
    new_parent_cid: str = "",
    from_parent_cid: str = "",
    out_manifest_path: str | pathlib.Path = "",
    dry_run: bool = False,
    no_notify: bool = False,
    only_live: bool = False,
    include_done_active: bool = False,
    exclude_cids: list[str] | set[str] | None = None,
    shifts_dir: str = "",
    repo_root: str = "",
    slot: str = "",
    rotation_seq: int | None = None,
    expected_rotation_seq: int | None = None,
    logical_role: str = "",
    force: bool = False,
) -> tuple[dict[str, Any], int]:
    ob = resolve_org_bus()
    ops_hint = (
        pathlib.Path(repo_root) / ".ops"
        if str(repo_root or "").strip()
        else (pathlib.Path(shifts_dir).parent if str(shifts_dir or "").strip() else None)
    )
    receipts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    skipped_manifests: list[str] = []
    skipped_invalid_cards: list[dict[str, str]] = []
    quarantined_corrupt_cards: list[dict[str, Any]] = []
    fenced_rotation_seq: int | None = None
    fenced_logical_role = ""
    clean_new_parent = str(new_parent_cid or "").strip()
    if not clean_new_parent:
        return {
            "action": "rebind",
            "error": "Missing target parent conversation ID (new_parent_cid must be non-empty).",
            "rebound": [],
            "skipped_manifests": skipped_manifests,
            "skipped_invalid_cards": skipped_invalid_cards,
            "quarantined_corrupt_cards": quarantined_corrupt_cards,
        }, 2
    for target_cid in (new_parent_cid, from_parent_cid):
        if str(target_cid or "").strip():
            w = ob._warn_non_uuid_cid(target_cid, context="rebind")
            if w:
                warnings.append(w)

    raw_manifest = str(manifest_path or "").strip()
    if raw_manifest:
        mp_check = pathlib.Path(raw_manifest).resolve()
        if not mp_check.is_file():
            _emit_bus_decision_effect(
                action="rebind_children",
                consumer_id="org_bus.rebind_consumer",
                activation_mechanism="fractalpus.bus.rebind:rebind_children",
                before="rebind_requested",
                after="error:manifest_or_stage",
                receipt_id=f"rebind:{new_parent_cid or from_parent_cid or 'unknown'}",
                effective=False,
                ops_dir=ops_hint,
            )
            return {
                "action": "rebind",
                "error": f"Manifest not found: {mp_check}",
                "skipped_manifests": skipped_manifests,
                "skipped_invalid_cards": skipped_invalid_cards,
                "quarantined_corrupt_cards": quarantined_corrupt_cards,
            }, 2
        try:
            mp_data = json.loads(mp_check.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            _emit_bus_decision_effect(
                action="rebind_children",
                consumer_id="org_bus.rebind_consumer",
                activation_mechanism="fractalpus.bus.rebind:rebind_children",
                before="rebind_requested",
                after="error:manifest_or_stage",
                receipt_id=f"rebind:{new_parent_cid or from_parent_cid or 'unknown'}",
                effective=False,
                ops_dir=ops_hint,
            )
            return {
                "action": "rebind",
                "error": f"Failed to read manifest {mp_check}: {exc}",
                "skipped_manifests": skipped_manifests,
                "skipped_invalid_cards": skipped_invalid_cards,
                "quarantined_corrupt_cards": quarantined_corrupt_cards,
            }, 2
        if not isinstance(mp_data, dict) or not isinstance(mp_data.get("conversations"), list):
            _emit_bus_decision_effect(
                action="rebind_children",
                consumer_id="org_bus.rebind_consumer",
                activation_mechanism="fractalpus.bus.rebind:rebind_children",
                before="rebind_requested",
                after="error:manifest_or_stage",
                receipt_id=f"rebind:{new_parent_cid or from_parent_cid or 'unknown'}",
                effective=False,
                ops_dir=ops_hint,
            )
            return {
                "action": "rebind",
                "error": f"Manifest must be a JSON object with a 'conversations' list: {mp_check}",
                "skipped_manifests": skipped_manifests,
                "skipped_invalid_cards": skipped_invalid_cards,
                "quarantined_corrupt_cards": quarantined_corrupt_cards,
            }, 2

    # Monotonic @l0 / logical role fencing check (fail closed before touching shift cards).
    clean_logical_role = str(logical_role or "").strip()
    clean_from_cid = str(from_parent_cid or "").strip()
    clean_new_cid = str(new_parent_cid or "").strip()
    try:
        from fractalpus.comms.directory import (
            StaleFencingTokenError,
            load_directory,
            rebind_logical_role,
        )

        target_role_key = clean_logical_role
        dir_snapshot = (
            load_directory(ops_dir=ops_hint)
            if (ops_hint is not None or clean_logical_role or clean_from_cid)
            else None
        )
        l0_entry = (
            dir_snapshot.get("entries", {}).get("@l0")
            if isinstance(dir_snapshot, dict) and isinstance(dir_snapshot.get("entries"), dict)
            else None
        )
        if not target_role_key and clean_from_cid and isinstance(l0_entry, dict):
            l0_cid = str(l0_entry.get("conversation_id") or "").strip()
            l0_prev = [str(c).strip() for c in (l0_entry.get("previous_cids") or []) if str(c).strip()]
            if clean_from_cid == l0_cid or clean_from_cid in l0_prev:
                target_role_key = "@l0"

        if target_role_key and clean_new_cid:
            fenced_logical_role = target_role_key
            if dry_run:
                entries = dir_snapshot.get("entries", {}) if isinstance(dir_snapshot, dict) else {}
                cur_entry = entries.get(target_role_key) if isinstance(entries, dict) else None
                if isinstance(cur_entry, dict):
                    cur_cid = str(cur_entry.get("conversation_id") or "").strip()
                    cur_seq = int(cur_entry.get("rotation_seq") or 0)
                    cur_prev = [str(c).strip() for c in (cur_entry.get("previous_cids") or []) if str(c).strip()]
                    if expected_rotation_seq is not None and cur_seq != expected_rotation_seq and not force:
                        raise StaleFencingTokenError(
                            f"Expected rotation_seq {expected_rotation_seq} for {target_role_key}, current is {cur_seq}"
                        )
                    if rotation_seq is not None and rotation_seq <= cur_seq and not force:
                        raise StaleFencingTokenError(
                            f"Stale rotation_seq {rotation_seq} for {target_role_key} (current={cur_seq})"
                        )
                    if clean_from_cid and cur_cid and cur_cid != clean_from_cid and not force:
                        raise StaleFencingTokenError(
                            f"Active lease mismatch for {target_role_key}: from_parent={clean_from_cid!r}, current={cur_cid!r}"
                        )
                    if clean_new_cid in cur_prev and not force:
                        raise StaleFencingTokenError(
                            f"Retired/superseded CID {clean_new_cid!r} cannot reclaim {target_role_key} (active={cur_cid!r})"
                        )
                    fenced_rotation_seq = rotation_seq if rotation_seq is not None else cur_seq + 1
                else:
                    if expected_rotation_seq is not None and not force:
                        raise StaleFencingTokenError(
                            f"Expected rotation_seq {expected_rotation_seq} for {target_role_key}, entry does not exist"
                        )
                    fenced_rotation_seq = rotation_seq if rotation_seq is not None else 1
            else:
                fenced_entry = rebind_logical_role(
                    target_role_key,
                    clean_new_cid,
                    old_cid=(clean_from_cid or None),
                    slot=(str(slot or "").strip() or None),
                    rotation_seq=rotation_seq,
                    expected_rotation_seq=expected_rotation_seq,
                    force=force,
                    ops_dir=ops_hint,
                )
                raw_rot = fenced_entry.get("rotation_seq")
                if raw_rot is not None:
                    fenced_rotation_seq = int(raw_rot)
    except ValueError as exc:
        _emit_bus_decision_effect(
            action="rebind_children",
            consumer_id="org_bus.rebind_consumer",
            activation_mechanism="fractalpus.bus.rebind:rebind_children",
            before=f"from:{clean_from_cid or 'any'}",
            after="error:fencing_rejected",
            receipt_id=f"rebind:{clean_new_cid or clean_from_cid or 'unknown'}:fencing",
            effective=False,
            ops_dir=ops_hint,
        )
        return {
            "action": "rebind",
            "error": str(exc),
            "fencing_error": True,
            "logical_role": fenced_logical_role or clean_logical_role,
            "rebound": [],
            "skipped_manifests": skipped_manifests,
            "skipped_invalid_cards": skipped_invalid_cards,
            "quarantined_corrupt_cards": quarantined_corrupt_cards,
        }, 2

    def _check_done_with_active(
        dp: pathlib.Path, *, expected_cid: str, expected_slot: str
    ) -> tuple[bool, str]:
        done_ok, reason = ob._check_matching_done_sentinel(
            dp, expected_cid=expected_cid, expected_slot=expected_slot
        )
        if done_ok and include_done_active:
            state = str(ob.get_conv_state(expected_cid) or "").strip().upper()
            if state == "RUNNING" or (
                state not in {"", "ARCHIVED", "UNKNOWN", "NOT_FOUND"}
                and not state.startswith("ERR(")
            ):
                return False, f"ACTIVE_{state}"
        return done_ok, reason

    def _wrapped_send_msg(cid: str, text: str) -> dict[str, Any]:
        clean_cid = str(cid or "").strip()
        if (
            not _is_valid_uuid(clean_cid)
            or _is_manifest_filename(f"{clean_cid}.json")
            or "manifest" in clean_cid.lower()
        ):
            skipped_receipt = {
                "sent": False,
                "skipped": True,
                "reason": "non_uuid_or_manifest_cid",
                "transport": "guard:skipped",
                "http_status": None,
                "fallback_used": False,
                "queued": False,
            }
            receipts[clean_cid] = skipped_receipt
            return skipped_receipt
        try:
            receipt = ob.send_conversation_message(cid, text)
        except Exception as exc:
            receipts[clean_cid] = {
                "transport": "rpc:SendMessage",
                "http_status": ob._parse_http_status(str(exc)),
                "fallback_used": False,
                "queued": False,
                "error": str(exc),
            }
            raise
        if isinstance(receipt, dict):
            receipts[clean_cid] = receipt
            if receipt.get("sent") is False:
                if receipt.get("queued") is True and (
                    receipt.get("fallback_used") is True
                    or receipt.get("transport") == "durable_inbox"
                ):
                    return receipt
                raise RuntimeError(str(receipt.get("error") or "send failed"))
        return receipt

    resolved_shifts_dir = _resolve_effective_shifts_dir(
        ob, shifts_dir=shifts_dir, repo_root=repo_root
    )
    valid_card_paths: list[pathlib.Path] = []
    if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
        scan_dirs: list[pathlib.Path] = []
        active_dir = resolved_shifts_dir / "active"
        if active_dir.is_dir():
            scan_dirs.append(active_dir)
        scan_dirs.append(resolved_shifts_dir)
        candidate_files: list[pathlib.Path] = []
        seen_names: set[str] = set()
        for scan_dir in scan_dirs:
            try:
                files = sorted(scan_dir.glob("*.json"))
            except OSError:
                continue
            for f in files:
                if f.name in seen_names:
                    continue
                seen_names.add(f.name)
                candidate_files.append(f)
        for p in candidate_files:
            if _is_manifest_filename(p.name):
                skipped_manifests.append(p.name)
                continue
            if _is_staleness_filename(p.name):
                continue
            ok, reason = _is_valid_shift_card_file(p)
            if ok:
                valid_card_paths.append(p)
            elif reason == "manifest_schema":
                skipped_manifests.append(p.name)
            else:
                skipped_invalid_cards.append({"file": p.name, "reason": reason})
                if reason == "invalid_json":
                    if not dry_run:
                        try:
                            dest = _quarantine_corrupt_card(p)
                            quarantined_corrupt_cards.append(
                                {
                                    "file": p.name,
                                    "reason": reason,
                                    "source": str(p),
                                    "quarantined_to": str(dest),
                                    "quarantined": True,
                                }
                            )
                        except OSError as exc:
                            quarantined_corrupt_cards.append(
                                {
                                    "file": p.name,
                                    "reason": reason,
                                    "source": str(p),
                                    "quarantined_to": str(p.parent / ".corrupt" / p.name),
                                    "quarantined": False,
                                    "error": str(exc),
                                }
                            )
                    else:
                        quarantined_corrupt_cards.append(
                            {
                                "file": p.name,
                                "reason": reason,
                                "source": str(p),
                                "quarantined_to": str(p.parent / ".corrupt" / p.name),
                                "quarantined": False,
                            }
                        )

    rebind_kwargs: dict[str, Any] = {
        "manifest_path": manifest_path,
        "new_parent_cid": new_parent_cid,
        "from_parent_cid": from_parent_cid,
        "out_manifest_path": out_manifest_path,
        "dry_run": dry_run,
        "no_notify": no_notify,
        "only_live": only_live,
        "exclude_cids": exclude_cids,
        "shifts_dir": shifts_dir,
        "repo_root": repo_root,
        "slot": slot,
        "resolve_shifts_dir_fn": ob._resolve_shifts_dir_for_manifest,
        "is_retired_card_fn": ob._is_retired_card,
        "check_done_fn": _check_done_with_active if include_done_active else ob._check_matching_done_sentinel,
        "get_conv_state_fn": ob.get_conv_state,
        "send_msg_fn": _wrapped_send_msg,
        "normalize_bus_level_fn": ob.normalize_bus_level,
        "resolve_project_id_fn": ob.resolve_project_id,
        "atomic_write_json_fn": ob._atomic_write_json,
    }

    if resolved_shifts_dir is not None and resolved_shifts_dir.is_dir():
        with tempfile.TemporaryDirectory(prefix="fractalpus_rebind_stage_") as tmp_dir:
            staging_dir = pathlib.Path(tmp_dir)
            # Stage only for filtered discovery. The supervisor must transact on
            # the real cards (including aliases referenced by linked cards).
            staged_card_paths: dict[pathlib.Path, pathlib.Path] = {}
            for card_path in valid_card_paths:
                staged = staging_dir / card_path.name
                try:
                    staged.write_bytes(card_path.read_bytes())
                except OSError as exc:
                    if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
                        skipped_invalid_cards.append(
                            {"file": card_path.name, "reason": "enoent_stale_card"}
                        )
                        continue
                    _emit_bus_decision_effect(
                        action="rebind_children",
                        consumer_id="org_bus.rebind_consumer",
                        activation_mechanism="fractalpus.bus.rebind:rebind_children",
                        before="rebind_requested",
                        after="error:manifest_or_stage",
                        receipt_id=f"rebind:{new_parent_cid or from_parent_cid or 'unknown'}",
                        effective=False,
                        ops_dir=ops_hint,
                    )
                    return {
                        "action": "rebind",
                        "error": f"Failed to stage shift card {card_path}: {exc}",
                        "rebound": [],
                        "skipped_manifests": skipped_manifests,
                        "skipped_invalid_cards": skipped_invalid_cards,
                        "quarantined_corrupt_cards": quarantined_corrupt_cards,
                    }, 1
                staged_card_paths[staged.resolve()] = card_path.resolve()

            def _staged_resolve_shifts_dir(*_args: Any, **_kwargs: Any) -> pathlib.Path:
                return staging_dir

            orig_repo_root = str(repo_root or "").strip()

            def _wrapped_resolve_project_id(**kwargs: Any) -> str:
                if orig_repo_root and kwargs.get("cwd") is None:
                    kwargs["cwd"] = pathlib.Path(orig_repo_root)
                return ob.resolve_project_id(**kwargs)

            rebind_kwargs["shifts_dir"] = str(staging_dir)
            rebind_kwargs["repo_root"] = ""
            rebind_kwargs["resolve_shifts_dir_fn"] = _staged_resolve_shifts_dir
            rebind_kwargs["resolve_project_id_fn"] = _wrapped_resolve_project_id
            rebind_kwargs["staged_card_paths"] = staged_card_paths

            result, rc = ob.org_bus_supervisor.rebind_children(**rebind_kwargs)

            if isinstance(result, dict):
                staged_to_real = {str(s): str(r) for s, r in staged_card_paths.items()}
                rebound_list = result.get("rebound")
                if isinstance(rebound_list, list):
                    for rec in rebound_list:
                        if isinstance(rec, dict) and isinstance(rec.get("cards_updated"), list):
                            rec["cards_updated"] = [
                                staged_to_real.get(
                                    str(pathlib.Path(str(cp)).resolve()),
                                    _rewrite_staged_path(str(cp), staging_dir, resolved_shifts_dir),
                                )
                                for cp in rec["cards_updated"]
                            ]
    else:
        result, rc = ob.org_bus_supervisor.rebind_children(**rebind_kwargs)

    enriched = ob._enrich_rebind_receipts(result, receipts)
    durable_inbox_queued_count = sum(
        1
        for rec in receipts.values()
        if isinstance(rec, dict)
        and rec.get("queued") is True
        and rec.get("transport") == "durable_inbox"
    )
    drain_result = (
        {"drained_inbox_count": 0, "drained_messages": [], "quarantined_count": 0}
        if dry_run
        else drain_bus_inbox(ops_dir=ops_hint, recipient_cid=clean_new_parent)
    )
    if isinstance(enriched, dict):
        enriched["skipped_manifests"] = skipped_manifests
        enriched["skipped_invalid_cards"] = skipped_invalid_cards
        enriched["quarantined_corrupt_cards"] = quarantined_corrupt_cards
        enriched["durable_inbox_queued_count"] = durable_inbox_queued_count
        enriched["drained_inbox_count"] = drain_result["drained_inbox_count"]
        enriched["drained_messages"] = drain_result["drained_messages"]
        if fenced_logical_role:
            enriched["logical_role"] = fenced_logical_role
        if fenced_rotation_seq is not None:
            enriched["rotation_seq"] = fenced_rotation_seq
        if warnings:
            existing_warnings = list(enriched.get("warnings") or [])
            enriched["warnings"] = existing_warnings + warnings
    rebound_list = (
        enriched.get("rebound")
        if isinstance(enriched, dict) and isinstance(enriched.get("rebound"), list)
        else []
    )
    changed = (rc == 0) and not bool(dry_run) and (
        bool(rebound_list) or bool(str(out_manifest_path or "").strip())
    )
    _emit_bus_decision_effect(
        action="rebind_children",
        consumer_id="org_bus.rebind_consumer",
        activation_mechanism="fractalpus.bus.rebind:rebind_children",
        before=f"from:{from_parent_cid or 'any'}",
        after=f"rebound:{len(rebound_list)}:rc:{rc}",
        receipt_id=f"rebind:{new_parent_cid or from_parent_cid or 'unknown'}:{rc}",
        effective=changed,
        ops_dir=ops_hint,
        detail={"dry_run": bool(dry_run), "rc": rc, "rebound_count": len(rebound_list)},
    )
    return enriched, rc


def cmd_rebind(args: argparse.Namespace) -> int:
    to_parent = (
        str(getattr(args, "to_parent", "") or "").strip()
        or str(getattr(args, "parent_cid", "") or "").strip()
    )
    if not to_parent:
        err_payload = {
            "ok": False,
            "action": "rebind",
            "error": (
                "Missing target parent conversation ID. "
                "Provide --to-parent (or --new-cid / --cid / --parent-cid)."
            ),
        }
        print(json.dumps(err_payload, indent=2), file=sys.stderr, flush=True)
        return 2
    repo_root = str(getattr(args, "repo_root", "") or "")
    shifts_dir = str(getattr(args, "shifts_dir", "") or "")
    ops_hint = (
        pathlib.Path(repo_root) / ".ops"
        if repo_root.strip()
        else (pathlib.Path(shifts_dir).parent if shifts_dir.strip() else None)
    )
    result, rc = rebind_children(
        manifest_path=str(getattr(args, "manifest", "") or ""),
        new_parent_cid=to_parent,
        from_parent_cid=str(getattr(args, "from_parent", "") or ""),
        out_manifest_path=str(getattr(args, "out_manifest", "") or ""),
        dry_run=bool(args.dry_run),
        no_notify=bool(args.no_notify),
        only_live=bool(getattr(args, "only_live", False)),
        include_done_active=bool(getattr(args, "include_done_active", False)),
        exclude_cids=list(getattr(args, "exclude", None) or []),
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        slot=str(getattr(args, "slot", "") or ""),
        rotation_seq=getattr(args, "rotation_seq", None),
        expected_rotation_seq=getattr(args, "expected_rotation_seq", None),
        logical_role=str(getattr(args, "logical_role", "") or ""),
        force=bool(getattr(args, "force", False)),
    )
    rebound_list = (
        result.get("rebound")
        if isinstance(result, dict) and isinstance(result.get("rebound"), list)
        else []
    )
    changed = (rc == 0) and not bool(args.dry_run) and (
        bool(rebound_list) or bool(str(getattr(args, "out_manifest", "") or "").strip())
    )
    _emit_bus_decision_effect(
        action="cmd_rebind",
        consumer_id="org_bus.rebind_cli_consumer",
        activation_mechanism="fractalpus.bus.rebind:cmd_rebind",
        before="rebind_cli_requested",
        after=f"rebound:{len(rebound_list)}:rc:{rc}",
        receipt_id=f"cmd_rebind:{to_parent or 'unknown'}:{rc}",
        effective=changed,
        ops_dir=ops_hint,
        detail={"dry_run": bool(args.dry_run), "rc": rc, "rebound_count": len(rebound_list)},
    )
    payload: dict[str, Any] = (
        dict(result) if isinstance(result, dict) else {"action": "rebind", "result": result}
    )
    payload["ok"] = rc == 0
    stream = sys.stdout if rc == 0 else sys.stderr
    print(json.dumps(payload, indent=2), file=stream, flush=True)
    return rc


def cmd_inbox(args: argparse.Namespace) -> int:
    """Read or acknowledge queued durable inbox messages for a conversation."""
    ob = resolve_org_bus()
    cid = str(getattr(args, "conversation_id", "") or "").strip()
    if not cid:
        print(
            json.dumps({"error": "Provide a non-empty --conversation-id."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    ack = bool(getattr(args, "ack", False))
    full = bool(getattr(args, "full", False))
    inbox_dir = str(getattr(args, "inbox_dir", "") or "").strip() or None
    warn_msg = ob._warn_non_uuid_cid(cid, context="cmd_inbox")
    messages = ob.read_durable_inbox(
        cid,
        inbox_dir=inbox_dir,
        mark_seen=(full or ack),
        full=full,
        ack=ack,
        mark_notified=(not full and not ack),
    )
    telemetry = ob._durable_inbox_telemetry(ob._resolve_bus_inbox_dir(inbox_dir), cid)
    payload: dict[str, Any] = {
        "conversation_id": cid,
        "count": len(messages),
        "full": full,
        "acked": ack,
        "telemetry": telemetry,
        "messages": messages,
    }
    if warn_msg:
        payload["warnings"] = [warn_msg]
    print(
        json.dumps(payload),
        flush=True,
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    """Direct CLI companion to send a message to an active conversation."""
    ob = resolve_org_bus()
    pos_cid = str(getattr(args, "cid_pos", "") or "").strip()
    opt_cid = str(getattr(args, "conversation_id", "") or "").strip()
    if pos_cid and opt_cid and pos_cid != opt_cid:
        print(
            json.dumps({"error": f"Conflicting conversation IDs: {pos_cid!r} vs {opt_cid!r}"}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    cid = opt_cid or pos_cid
    if not cid:
        print(
            json.dumps({"error": "Provide a conversation ID via positional <cid> or --conversation-id."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    msg = str(getattr(args, "msg", "") or "")
    alt_msg = str(getattr(args, "message", "") or "")
    if msg and alt_msg and msg != alt_msg:
        print(
            json.dumps({"error": "Conflicting message arguments: pass either --msg or --message."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    text = msg or alt_msg
    if not ob._is_nonempty_str(text):
        print(
            json.dumps({"error": "Provide a non-empty message via --msg or --message."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if bool(getattr(args, "dry_run", False)):
        warn_msg = ob._warn_non_uuid_cid(cid, context="cmd_send")
        dry_payload: dict[str, Any] = {
            "conversation_id": cid,
            "message": text,
            "dry_run": True,
            "sent": False,
            "transport": "dry_run",
            "http_status": None,
            "fallback_used": False,
            "error": None,
        }
        if warn_msg:
            dry_payload["warnings"] = [warn_msg]
        print(
            json.dumps(dry_payload),
            flush=True,
        )
        return 0
    explicit_file_inbox = getattr(args, "file_inbox", None)
    allow_file_inbox = True if explicit_file_inbox is None else bool(explicit_file_inbox)
    try:
        sig = inspect.signature(ob.send_conversation_message)
        accepts_allow_file_inbox = (
            "allow_file_inbox" in sig.parameters
            or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
        )
        if accepts_allow_file_inbox:
            receipt = ob.send_conversation_message(
                cid,
                text,
                allow_file_inbox=allow_file_inbox,
            )
        else:
            receipt = ob.send_conversation_message(cid, text)
    except Exception as exc:
        err_text = str(exc)
        http_status = ob._parse_http_status(err_text)
        if http_status is None:
            exc_code = getattr(exc, "code", None)
            if isinstance(exc_code, int):
                http_status = exc_code
        print(
            json.dumps(
                {
                    "conversation_id": cid,
                    "sent": False,
                    "transport": "rpc:SendMessage",
                    "http_status": http_status,
                    "fallback_used": False,
                    "queued": False,
                    "error": err_text,
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 1
    if isinstance(receipt, dict) and receipt.get("sent") is True:
        print(json.dumps(receipt), flush=True)
        return 0
    if isinstance(receipt, dict) and receipt.get("sent") is False:
        if explicit_file_inbox is True and receipt.get("fallback_used") and receipt.get("queued"):
            print(json.dumps(receipt), flush=True)
            return 0
        print(json.dumps(receipt), file=sys.stderr, flush=True)
        return 1
    print(json.dumps({"conversation_id": cid, "sent": True, "response": receipt}), flush=True)
    return 0


def _cmd_rebind(args):
    return cmd_rebind(args)


def _cmd_rotate(args):
    from_cid = (
        str(getattr(args, "from_cid", "") or "").strip()
        or str(getattr(args, "conversation_id", "") or "").strip()
    )
    handoff_dir = str(getattr(args, "handoff_dir", "") or "").strip()
    use_atomic = bool(getattr(args, "atomic", False)) or not handoff_dir

    if use_atomic:
        rc = cmd_atomic_rotate(args)
    else:
        from fractalpus.bus.retire import cmd_rotate

        args.from_cid = from_cid
        if getattr(args, "recursive", None) is None:
            args.recursive = True
        if getattr(args, "archive", None) is None:
            args.archive = True
        rc = cmd_rotate(args)

    repo_root = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = str(getattr(args, "shifts_dir", "") or "").strip()
    ops_hint = (
        pathlib.Path(repo_root) / ".ops"
        if repo_root
        else (pathlib.Path(shifts_dir).parent if shifts_dir else None)
    )
    _emit_bus_decision_effect(
        action="cmd_rotate",
        consumer_id="org_bus.rotate_cli_consumer",
        activation_mechanism="fractalpus.bus.rebind:_cmd_rotate",
        before=f"from:{from_cid or 'unknown'}",
        after=f"rotate_rc:{rc}",
        receipt_id=f"rotate:{from_cid or 'unknown'}:{rc}",
        effective=(rc == 0) and not bool(getattr(args, "dry_run", False)),
        ops_dir=ops_hint,
        detail={"dry_run": bool(getattr(args, "dry_run", False)), "rc": rc, "atomic": use_atomic},
    )
    return rc


def _cmd_rotate_shift(args):
    shift_id = str(getattr(args, "shift_id", "") or "").strip()
    from_cid = (
        str(getattr(args, "from_cid", "") or "").strip()
        or str(getattr(args, "conversation_id", "") or "").strip()
    )
    if not shift_id:
        if from_cid:
            return _cmd_rotate(args)
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": (
                        "Provide --from-cid/--conversation-id for atomic rotation "
                        "(launch-one -> rebind -> retire --no-recursive) or --shift-id for shift-handoff rotation."
                    ),
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 2

    from fractalpus.bus.retire import cmd_rotate_shift

    rc = cmd_rotate_shift(args)
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip()
    repo_root = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = str(getattr(args, "shifts_dir", "") or "").strip()
    if ops_dir_arg:
        ops_hint: pathlib.Path | None = pathlib.Path(ops_dir_arg)
    elif repo_root:
        ops_hint = pathlib.Path(repo_root) / ".ops"
    elif shifts_dir:
        ops_hint = pathlib.Path(shifts_dir).parent
    else:
        ops_hint = None
    _emit_bus_decision_effect(
        action="cmd_rotate_shift",
        consumer_id="org_bus.rotate_shift_cli_consumer",
        activation_mechanism="fractalpus.bus.rebind:_cmd_rotate_shift",
        before=f"shift:{shift_id or 'unknown'}",
        after=f"rotate_shift_rc:{rc}",
        receipt_id=f"rotate_shift:{shift_id or 'unknown'}:{rc}",
        effective=(rc == 0) and not bool(getattr(args, "dry_run", False)),
        ops_dir=ops_hint,
        detail={"dry_run": bool(getattr(args, "dry_run", False)), "rc": rc},
    )
    return rc


def register_rebind_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_rotate = subparsers.add_parser(
        "rotate",
        allow_abbrev=False,
        help="Atomically rotate a coordinator shift: launch-one -> rebind -> retire --no-recursive (alias: rotate-shift)",
    )
    p_rotate.add_argument("--from-cid", "--conversation-id", dest="from_cid", default="", help="Outgoing coordinator conversation ID to rotate")
    p_rotate.add_argument("--handoff-dir", default="", help="Optional legacy handoff directory containing SHIFT_HANDOFF.json/.md")
    p_rotate.add_argument("--trigger", default="yellow", choices=["yellow", "red", "phase_boundary", "manual"], help="Rotation trigger level (default: yellow)")
    p_rotate.add_argument("--new-cid", "--new-conversation-id", dest="new_cid", default="", help="Optional pre-launched successor CID (if omitted, runs launch-one)")
    p_rotate.add_argument("--exclude-cid", action="append", default=[], help="Conversation ID to exclude from rebind/retire (repeatable)")
    p_rotate.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_rotate.add_argument("--repo-root", default="", help="Repository root directory")
    p_rotate.add_argument("--manifest", default="", help="Optional manifest JSON path")
    p_rotate.add_argument("--registry-json", default="", help="Optional registry JSON path")
    p_rotate.add_argument("--project-id", default="", help="Optional project ID")
    p_rotate.add_argument("--level", "--role-level", dest="level", default="L0", help="Coordinator level (default: L0)")
    p_rotate.add_argument("--role", default="", help="Optional coordinator role")
    p_rotate.add_argument("--slot", default="", help="Optional slot name for launched successor")
    p_rotate.add_argument("--title", default="", help="Optional title for launched successor")
    p_rotate.add_argument("--brief-file", default="", help="Optional brief file for launched successor")
    p_rotate.add_argument("--brief", default="", help="Optional inline brief for launched successor")
    p_rotate.add_argument("--model", default="", help="Optional model override for launched successor")
    p_rotate.add_argument("--epic", type=int, default=None, help="GitHub Epic issue number for launched successor")
    p_rotate.add_argument("--issue", type=int, default=None, help="GitHub ticket/sub-issue number for launched successor")
    p_rotate.add_argument("--no-gh-issue", action="store_true", help="Launch successor without GitHub issue binding")
    p_rotate.add_argument("--prefix", default="[SHIFT-ENDED]", help="Retire title prefix (default: [SHIFT-ENDED])")
    p_rotate.add_argument("--atomic", action="store_true", help="Force atomic launch-one -> rebind -> retire --no-recursive flow")
    p_rotate.add_argument("--no-retire", action="store_true", help="Skip retiring --from-cid after rebind")
    p_rotate.add_argument("--no-notify", action="store_true", help="Do not notify rebound children")
    p_rotate.add_argument("--archive", dest="archive", action="store_true", help="Archive retired outgoing CID (default)")
    p_rotate.add_argument("--no-archive", dest="archive", action="store_false", help="Do not archive retired outgoing CID")
    p_rotate.add_argument("--recursive", dest="recursive", action="store_true", help="Recursively retire descendants")
    p_rotate.add_argument("--no-recursive", dest="recursive", action="store_false", help="Retire only outgoing CID without killing rebound children (default in atomic mode)")
    p_rotate.add_argument("--dry-run", action="store_true", help="Plan launch-one -> rebind -> retire without mutating live conversations")
    p_rotate.set_defaults(func=_cmd_rotate, archive=None, recursive=None)

    p_rebind = subparsers.add_parser(
        "rebind",
        allow_abbrev=False,
        help="Atomically rebind active child conversations and shift cards to a new parent CID",
    )
    p_rebind.add_argument("--manifest", "--registry-json", dest="manifest", action=org_bus._ManifestCompatAction, default="")
    p_rebind.add_argument("--all-active", action="store_true", help="Include all active shift cards (including standalone launch-sniper chats)")
    p_rebind.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="")
    p_rebind.add_argument("--from-parent", default="", help="Old parent CID whose live active children should be discovered and rebound")
    p_rebind.add_argument("--to-parent", "--new-cid", "--cid", dest="to_parent", default="", help="New parent CID (takes precedence over --parent-cid)")
    p_rebind.add_argument("--out-manifest", default="", help="Write a clean ready-to-watch manifest JSON containing surviving live children")
    p_rebind.add_argument("--dry-run", action="store_true")
    p_rebind.add_argument("--no-notify", action="store_true")
    p_rebind.add_argument("--only-live", action="store_true", help="Query ConversationService and exclude non-live conversations")
    p_rebind.add_argument("--include-done-active", action="store_true", help="Do not skip cards solely for done_sentinel if ConversationService shows the conversation is still active")
    p_rebind.add_argument("--exclude", action="append", default=[], help="Conversation ID to exclude from rebind (repeatable)")
    p_rebind.add_argument("--shifts-dir", default="")
    p_rebind.add_argument("--repo-root", default="")
    p_rebind.add_argument("--slot", default="")
    p_rebind.add_argument("--rotation-seq", type=int, default=None, help="Explicit monotonic fencing token (>= 1) for logical role rebind")
    p_rebind.add_argument("--expected-rotation-seq", type=int, default=None, help="CAS expected current rotation_seq for logical role rebind")
    p_rebind.add_argument("--logical-role", "--role-key", dest="logical_role", default="", help="Optional logical directory role key (e.g. @l0) to fence atomically during rebind")
    p_rebind.add_argument("--force", action="store_true", help="Override fencing token checks during emergency recovery")
    p_rebind.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_rebind.set_defaults(func=_cmd_rebind)

    p_rs = subparsers.add_parser(
        "rotate-shift",
        allow_abbrev=False,
        help="Alias for atomic bus rotate (supports --from-cid launch-one -> rebind -> retire --no-recursive and legacy --shift-id handoff)",
    )
    p_rs.add_argument("--shift-id", default="", help="Shift ID for legacy handoff rotation (omit to use atomic --from-cid rotation)")
    p_rs.add_argument("--from-cid", default="", help="Outgoing coordinator CID for atomic rotation (alias for --conversation-id)")
    p_rs.add_argument("--role-level", "--level", dest="role_level", choices=["L0", "L1", "L2", "L3"], default="L0")
    p_rs.add_argument("--conversation-id", default="")
    p_rs.add_argument("--new-conversation-id", "--new-cid", dest="new_conversation_id", default="")
    p_rs.add_argument("--parent-cid", default="")
    p_rs.add_argument("--role", default="", help="Optional role for atomic successor launch")
    p_rs.add_argument("--slot", default="", help="Optional slot name for atomic successor launch")
    p_rs.add_argument("--title", default="", help="Optional title for atomic successor launch")
    p_rs.add_argument("--brief-file", default="", help="Optional brief file for atomic successor launch")
    p_rs.add_argument("--brief", default="", help="Optional inline brief for atomic successor launch")
    p_rs.add_argument("--model", default="", help="Optional model override for atomic successor launch")
    p_rs.add_argument("--epic", type=int, default=None, help="GitHub Epic issue number for atomic successor launch")
    p_rs.add_argument("--issue", type=int, default=None, help="GitHub ticket/sub-issue number for atomic successor launch")
    p_rs.add_argument("--no-gh-issue", action="store_true", help="Launch atomic successor without GitHub issue binding")
    p_rs.add_argument("--handoff-dir", default="", help="Optional handoff directory")
    p_rs.add_argument("--trigger", default="", help="Alias for --trigger-level in atomic mode")
    p_rs.add_argument("--trigger-level", choices=sorted(org_bus.VALID_TRIGGER_LEVELS), default="yellow")
    p_rs.add_argument("--trigger-reason", action="append", default=[])
    p_rs.add_argument("--intent", default="")
    p_rs.add_argument("--next-move", action="append", default=[])
    p_rs.add_argument("--manifest", default="")
    p_rs.add_argument("--repo-root", default="")
    p_rs.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_rs.add_argument("--ops-dir", default="")
    p_rs.add_argument("--current-md", default="")
    p_rs.add_argument("--handoff-out", default="")
    p_rs.add_argument("--atomic", action="store_true", help="Force atomic launch-one -> rebind -> retire --no-recursive flow")
    p_rs.add_argument("--no-retire", action="store_true")
    p_rs.add_argument("--no-notify", action="store_true")
    p_rs.add_argument("--auto-archive", action="store_true", help="Non-recursively retire & archive the previous shift conversation_id after rotation succeeds")
    p_rs.add_argument("--dry-run", action="store_true")
    p_rs.add_argument("--archive", dest="archive", action="store_true")
    p_rs.add_argument("--no-archive", dest="archive", action="store_false")
    p_rs.add_argument("--recursive", dest="recursive", action="store_true")
    p_rs.add_argument("--no-recursive", dest="recursive", action="store_false")
    p_rs.add_argument("--blind-excerpt-queue", default="", help="Optional JSON queue path for emitting a redacted blind excerpt packet on rotation")
    p_rs.add_argument("--rollup-dir", default="", help="Optional override directory for O(1) memory rollup storage")
    org_bus._add_telemetry_cli_args(p_rs)
    p_rs.set_defaults(func=_cmd_rotate_shift, archive=None, recursive=None)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("rebind", "rotate", "rotate-shift"),
    register=register_rebind_commands,
    help="Rebind children and rotate shifts/coordinators",
)
