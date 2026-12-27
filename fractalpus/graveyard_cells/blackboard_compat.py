"""Blackboard validation, public APIs, CLI handlers, and ts_11 stigmergic_board compat adapter."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
import pathlib
import secrets
import sys
from typing import Any

from fractalpus.graveyard_cells.file_lock import (
    BLACKBOARD_TYPED_SCHEMAS,
    VALID_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_STATUSES,
    VALID_GRAVEYARD_TRUST_TIERS,
    _assert_within_dir,
    _atomic_write_bytes,
    _atomic_write_json,
    _canonical_path,
    _has_graveyard_receipt,
    _is_nonempty_str,
    _parse_iso_utc,
    _sanitize_scope_segment,
    _stamp_now,
    _utc_now_iso,
    config_loader,
    get_facade_module,
)

# ---------------------------------------------------------------------------
# ts_11 Stigmergic Board Compat Adapter (fail-open)
# ---------------------------------------------------------------------------

_LEGACY_KIND_TO_PHEROMONE_KIND: dict[str, str] = {
    "blocker": "repel",
    "warning": "repel",
    "graveyard": "repel",
    "discovery": "attract",
    "unblock": "attract",
    "note": "attract",
    "contract": "claim",
}


def _get_stigmergic_board(
    repo_root: str | pathlib.Path | None = None,
    *,
    board_dir: str | pathlib.Path | None = None,
) -> Any | None:
    """Return a StigmergicBoard instance when available, or None fail-open."""
    try:
        from fractalpus.stigmergic_board import StigmergicBoard
        return StigmergicBoard(board_dir=board_dir, repo_path=repo_root)
    except Exception:
        return None


def _mirror_to_stigmergic_board(
    entry: dict[str, Any],
    *,
    repo_root: str | pathlib.Path | None = None,
    board_dir: str | pathlib.Path | None = None,
    supersedes: str = "",
) -> Any | None:
    """Mirror a legacy blackboard entry to StigmergicBoard fail-open."""
    board = _get_stigmergic_board(repo_root=repo_root, board_dir=board_dir)
    if board is None:
        return None
    try:
        raw_kind = str(entry.get("kind") or "").strip().lower()
        pheromone_kind = _LEGACY_KIND_TO_PHEROMONE_KIND.get(raw_kind, "attract")
        scope = str(entry.get("scope") or "").strip() or "default"
        summary = str(entry.get("message") or "").strip()
        if not summary:
            return None
        tags = list(entry.get("tags") or [])
        if raw_kind and f"kind:{raw_kind}" not in tags:
            tags.append(f"kind:{raw_kind}")
        key = str(entry.get("key") or "").strip()
        if key and f"key:{key}" not in tags:
            tags.append(f"key:{key}")
        evidence: str | None = None
        if entry.get("payload") is not None:
            evidence = json.dumps(entry["payload"], separators=(",", ":"))
        ph = board.post(
            kind=pheromone_kind,
            scope=scope,
            summary=summary,
            evidence=evidence,
            author_cid=str(entry.get("author") or "").strip(),
            tags=tags,
            pheromone_id=str(entry.get("id") or "").strip() or None,
        )
        clean_sup = str(supersedes or "").strip()
        if clean_sup:
            board.supersede(clean_sup, ph.pheromone_id)
        return ph
    except Exception:
        return None


def _read_stigmergic_pheromones(
    *,
    scope: str = "",
    kind: str = "",
    repo_root: str | pathlib.Path | None = None,
    board_dir: str | pathlib.Path | None = None,
) -> list[Any]:
    """Recall active pheromones from StigmergicBoard fail-open."""
    board = _get_stigmergic_board(repo_root=repo_root, board_dir=board_dir)
    if board is None:
        return []
    try:
        norm_kind = str(kind or "").strip().lower()
        ph_kind = _LEGACY_KIND_TO_PHEROMONE_KIND.get(norm_kind) if norm_kind else None
        return board.recall(prefix=str(scope or "").strip(), kind=ph_kind)
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Blackboard Validation, Public APIs & CLI Handlers
# ---------------------------------------------------------------------------

def _validate_blackboard_primitive(val: Any, *, label: str) -> Any:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Blackboard payload {label} must be a finite number.")
        return val
    if isinstance(val, str):
        if not val.strip():
            raise ValueError(f"Blackboard payload {label} must be a non-empty string.")
        return val
    raise ValueError(
        f"Blackboard payload {label} must be a non-empty string, finite number, or boolean (got {type(val).__name__})."
    )


def _validate_blackboard_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"Blackboard payload must be a JSON object dict (got {type(payload).__name__}).")
    cleaned: dict[str, Any] = {}
    for raw_k, raw_v in payload.items():
        if not _is_nonempty_str(raw_k):
            raise ValueError("Blackboard payload keys must be non-empty strings.")
        key = str(raw_k).strip()
        if isinstance(raw_v, list):
            if not raw_v:
                raise ValueError(f"Blackboard payload {key!r} list must not be empty.")
            cleaned[key] = [
                _validate_blackboard_primitive(item, label=f"{key}[{idx}]")
                for idx, item in enumerate(raw_v)
            ]
        else:
            cleaned[key] = _validate_blackboard_primitive(raw_v, label=repr(key))
    return cleaned


def resolve_blackboard_dir(
    *,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> pathlib.Path:
    """Order: --blackboard-dir -> <ops_dir>/blackboard -> config ops_runtime_dir/blackboard -> resolve_ops_root(<cwd>)/blackboard."""
    if str(blackboard_dir or "").strip():
        return pathlib.Path(blackboard_dir).resolve()
    if str(ops_dir or "").strip():
        return pathlib.Path(ops_dir).resolve() / "blackboard"
    base_cwd = pathlib.Path(cwd).resolve() if cwd is not None else pathlib.Path.cwd().resolve()
    facade = get_facade_module()
    loader = getattr(facade, "config_loader", config_loader) if facade is not None else config_loader
    paths = loader.resolve_paths(base_cwd)
    runtime_dir = str(paths.get("ops_runtime_dir") or "").strip()
    if runtime_dir:
        return pathlib.Path(runtime_dir).resolve() / "blackboard"
    return loader.resolve_ops_root(base_cwd) / "blackboard"


def _blackboard_sort_key(data: dict[str, Any], filename: str) -> tuple[str, int, int, int, str]:
    raw_ns = data.get("created_ns")
    has_ns = isinstance(raw_ns, int) and not isinstance(raw_ns, bool)
    raw_seq = data.get("created_seq")
    has_seq = isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
    return (
        str(data.get("created_utc") or ""),
        1 if has_ns else 0,
        raw_ns if has_ns else 0,
        raw_seq if has_seq else 0,
        filename,
    )


def _find_blackboard_entry_file(
    scope_dir: pathlib.Path,
    bb_dir: pathlib.Path,
    entry_id: str,
) -> tuple[pathlib.Path, dict[str, Any]] | None:
    target_id = str(entry_id or "").strip()
    if not target_id or not scope_dir.exists() or not scope_dir.is_dir():
        return None
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith("."):
            continue
        try:
            resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
            if not resolved_fp.is_file():
                continue
            data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if isinstance(data, dict) and str(data.get("id") or "").strip() == target_id:
            return resolved_fp, data
    return None


def blackboard_supersede(
    *,
    scope: str,
    old_id: str,
    superseded_by: str,
    invalid_at: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Close an existing blackboard entry in-place (bi-temporal: never delete)."""
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    clean_old = str(old_id or "").strip()
    clean_new = str(superseded_by or "").strip()
    if not clean_old:
        raise ValueError("Superseded entry id (`old_id`) must be a non-empty string.")
    if not clean_new:
        raise ValueError("`superseded_by` must be a non-empty entry id string.")
    if str(invalid_at or "").strip():
        if _parse_iso_utc(invalid_at) is None:
            raise ValueError(f"Invalid `invalid_at` timestamp: {invalid_at!r}")
        eff_invalid_at = str(invalid_at).strip()
    else:
        eff_invalid_at = _utc_now_iso()

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_old)
    if found is None:
        raise ValueError(f"Blackboard entry {clean_old!r} not found in scope {safe_scope!r}.")
    fp, data = found
    data["invalid_at"] = eff_invalid_at
    data["superseded_by"] = clean_new
    data["status"] = "superseded"
    _atomic_write_json(fp, data)
    return data


def blackboard_post(
    *,
    scope: str,
    kind: str,
    message: str,
    author: str = "",
    key: str = "",
    tags: list[str] | None = None,
    status: str = "",
    payload: dict[str, Any] | None = None,
    strict_schema: bool = False,
    valid_from: str = "",
    invalid_at: str = "",
    superseded_by: str = "",
    trust_tier: str = "",
    receipt_verified: bool | None = None,
    supersedes: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
    use_stigmergic: bool = True,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    if not _is_nonempty_str(message):
        raise ValueError("Blackboard message must be a non-empty string.")

    raw_status = str(status or "").strip().lower()
    if raw_status:
        if raw_status not in VALID_BLACKBOARD_STATUSES:
            raise ValueError(
                f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
            )
        norm_status = raw_status
    elif norm_kind == "blocker":
        norm_status = "open"
    else:
        norm_status = ""

    clean_payload: dict[str, Any] | None = None
    if payload is not None:
        clean_payload = _validate_blackboard_payload(payload)

    if strict_schema and norm_kind in BLACKBOARD_TYPED_SCHEMAS:
        expected_keys = BLACKBOARD_TYPED_SCHEMAS[norm_kind]
        if not clean_payload or not (set(clean_payload.keys()) & expected_keys):
            raise ValueError(
                f"Blackboard kind {norm_kind!r} with --strict-schema requires payload containing at least one of "
                f"{sorted(expected_keys)}."
            )

    clean_supersedes = str(supersedes or "").strip()
    graveyard_meta: dict[str, Any] = {}
    if norm_kind == "graveyard":
        has_receipt = _has_graveyard_receipt(clean_payload)
        raw_tier = str(trust_tier or "").strip().lower()
        if not raw_tier and clean_payload and isinstance(clean_payload.get("trust_tier"), str):
            raw_tier = str(clean_payload["trust_tier"]).strip().lower()
        if raw_tier:
            if raw_tier not in VALID_GRAVEYARD_TRUST_TIERS:
                raise ValueError(
                    f"Invalid graveyard trust_tier {raw_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
                )
            eff_tier = raw_tier
        elif receipt_verified is True:
            eff_tier = "receipt_verified"
        elif receipt_verified is False:
            eff_tier = "unverified_note"
        else:
            eff_tier = "receipt_verified" if has_receipt else "unverified_note"

        if (eff_tier == "receipt_verified" or receipt_verified is True or strict_schema) and not has_receipt:
            raise ValueError(
                "Graveyard entry requires non-empty receipt evidence (`falsifying_receipt` or `falsified_by`) "
                "when trust_tier='receipt_verified' or --strict-schema is set."
            )
        if receipt_verified is False and eff_tier == "receipt_verified":
            raise ValueError(
                "Conflicting graveyard provenance: trust_tier='receipt_verified' cannot have receipt_verified=False."
            )
        eff_verified = bool(eff_tier == "receipt_verified" and has_receipt)

        raw_vf = str(valid_from or "").strip()
        if not raw_vf and clean_payload and isinstance(clean_payload.get("valid_from"), str):
            raw_vf = str(clean_payload["valid_from"]).strip()
        if raw_vf and _parse_iso_utc(raw_vf) is None:
            raise ValueError(f"Invalid graveyard valid_from timestamp: {raw_vf!r}")

        raw_ia = str(invalid_at or "").strip()
        if not raw_ia and clean_payload and isinstance(clean_payload.get("invalid_at"), str):
            raw_ia = str(clean_payload["invalid_at"]).strip()
        if raw_ia and _parse_iso_utc(raw_ia) is None:
            raise ValueError(f"Invalid graveyard invalid_at timestamp: {raw_ia!r}")

        raw_sb = str(superseded_by or "").strip()
        if not raw_sb and clean_payload and isinstance(clean_payload.get("superseded_by"), str):
            raw_sb = str(clean_payload["superseded_by"]).strip()

        graveyard_meta = {
            "valid_from": raw_vf,
            "invalid_at": raw_ia or None,
            "superseded_by": raw_sb or None,
            "trust_tier": eff_tier,
            "receipt_verified": eff_verified,
        }

    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")

    old_fp: pathlib.Path | None = None
    old_bytes: bytes | None = None
    if clean_supersedes:
        found = _find_blackboard_entry_file(scope_dir, bb_dir, clean_supersedes)
        if found is None:
            raise ValueError(
                f"Cannot supersede missing blackboard entry {clean_supersedes!r} in scope {safe_scope!r}."
            )
        old_fp = found[0]
        old_bytes = old_fp.read_bytes()

    created_ns, created_seq, ts_compact, created_utc = _stamp_now()
    token = secrets.token_hex(4)
    entry_id = f"bb-{ts_compact}-{token}"
    filename = f"{ts_compact}_{created_ns:020d}_{created_seq:06d}_{os.getpid()}_{token}.json"
    target = _assert_within_dir(scope_dir / filename, bb_dir, label="blackboard entry")
    clean_tags = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip()]
    entry: dict[str, Any] = {
        "id": entry_id,
        "scope": safe_scope,
        "kind": norm_kind,
        "author": str(author or "").strip(),
        "key": str(key or "").strip(),
        "message": str(message),
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
        "tags": clean_tags,
    }
    if norm_status:
        entry["status"] = norm_status
    if clean_payload is not None:
        entry["payload"] = clean_payload
    if graveyard_meta:
        graveyard_meta["valid_from"] = graveyard_meta["valid_from"] or created_utc
        entry.update(graveyard_meta)
    if clean_supersedes:
        entry["supersedes"] = clean_supersedes

    _atomic_write_json(target, entry)
    if clean_supersedes:
        facade = get_facade_module()
        supersede_fn = getattr(facade, "blackboard_supersede", blackboard_supersede) if facade is not None else blackboard_supersede
        try:
            supersede_fn(
                scope=safe_scope,
                old_id=clean_supersedes,
                superseded_by=entry_id,
                invalid_at=created_utc,
                ops_dir=ops_dir,
                blackboard_dir=blackboard_dir,
                cwd=cwd,
            )
        except BaseException:
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            if old_fp is not None and old_bytes is not None:
                try:
                    if not old_fp.exists() or old_fp.read_bytes() != old_bytes:
                        _atomic_write_bytes(old_fp, old_bytes)
                except BaseException:
                    pass
            raise
    if use_stigmergic:
        _mirror_to_stigmergic_board(
            entry,
            repo_root=cwd,
            board_dir=bb_dir / ".stigmergy",
            supersedes=clean_supersedes,
        )
    return entry


def blackboard_read(
    *,
    scope: str = "",
    kind: str = "",
    entry_type: str = "",
    status: str = "",
    key: str = "",
    since_utc: str = "",
    limit: int = 0,
    for_injection: bool = False,
    include_superseded: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
    use_stigmergic: bool = True,
) -> list[dict[str, Any]]:
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    since_dt: datetime | None = None
    if str(since_utc or "").strip():
        since_dt = _parse_iso_utc(since_utc)
        if since_dt is None:
            raise ValueError(f"Invalid --since-utc timestamp: {since_utc!r}")
    norm_kind_arg = str(kind or "").strip().lower()
    norm_type_arg = str(entry_type or "").strip().lower()
    if norm_kind_arg and norm_type_arg and norm_kind_arg != norm_type_arg:
        raise ValueError(
            f"Conflicting blackboard filters: --kind={kind!r} vs --type={entry_type!r}."
        )
    norm_kind = norm_kind_arg or norm_type_arg
    if norm_kind and norm_kind not in VALID_BLACKBOARD_KINDS:
        raise ValueError(
            f"Invalid blackboard kind {kind or entry_type!r}; expected one of {sorted(VALID_BLACKBOARD_KINDS)}."
        )
    norm_status = str(status or "").strip().lower()
    if norm_status and norm_status not in VALID_BLACKBOARD_STATUSES:
        raise ValueError(
            f"Invalid blackboard status {status!r}; expected one of {sorted(VALID_BLACKBOARD_STATUSES)}."
        )
    filter_key = str(key or "").strip()

    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope") if str(scope or "").strip() else ""
    if use_stigmergic and (bb_dir / ".stigmergy").exists():
        _read_stigmergic_pheromones(
            scope=safe_scope,
            kind=norm_kind,
            repo_root=cwd,
            board_dir=bb_dir / ".stigmergy",
        )
    if not bb_dir.exists():
        return []
    if safe_scope:
        scope_dirs = [_assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")]
    else:
        canon_bb = _canonical_path(bb_dir)
        scope_dirs = sorted(
            p for p in bb_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and _canonical_path(p).is_relative_to(canon_bb)
        )

    items: list[tuple[tuple[str, int, int, int, str], dict[str, Any]]] = []
    for sd in scope_dirs:
        if not sd.exists() or not sd.is_dir():
            continue
        for fp in sorted(sd.glob("*.json")):
            if fp.name.startswith("."):
                continue
            try:
                resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
                if not resolved_fp.is_file():
                    continue
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    raise ValueError("entry root is not a JSON object")
            except Exception as exc:
                print(f"[blackboard] warning: skipping invalid entry {fp}: {exc}", file=sys.stderr)
                continue
            data_kind = str(data.get("kind") or "").strip().lower()
            data_status = str(data.get("status") or "").strip().lower()
            has_invalid_at = _is_nonempty_str(data.get("invalid_at"))
            has_superseded_by = _is_nonempty_str(data.get("superseded_by"))
            if for_injection:
                if data_kind == "graveyard":
                    if (
                        data.get("receipt_verified") is not True
                        or str(data.get("trust_tier") or "").strip().lower() != "receipt_verified"
                        or has_invalid_at
                        or has_superseded_by
                        or data_status == "superseded"
                    ):
                        continue
            elif not include_superseded and norm_status != "superseded":
                if has_invalid_at or has_superseded_by:
                    continue
            if norm_kind and data_kind != norm_kind:
                continue
            if norm_status and data_status != norm_status:
                continue
            if filter_key and str(data.get("key") or "").strip() != filter_key:
                continue
            if since_dt is not None:
                entry_dt = _parse_iso_utc(str(data.get("created_utc") or ""))
                if entry_dt is None or entry_dt < since_dt:
                    continue
            items.append((_blackboard_sort_key(data, fp.name), data))

    items.sort(key=lambda t: t[0])
    entries = [t[1] for t in items]
    if limit and limit > 0:
        entries = entries[-limit:]
    return entries


def read_blackboard_entries(
    *,
    scope: str = "",
    kind: str = "",
    entry_type: str = "",
    status: str = "",
    key: str = "",
    since_utc: str = "",
    limit: int = 0,
    for_injection: bool = False,
    include_superseded: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
    use_stigmergic: bool = True,
) -> list[dict[str, Any]]:
    """Public alias delegating to ``blackboard_read``."""
    return blackboard_read(
        scope=scope,
        kind=kind,
        entry_type=entry_type,
        status=status,
        key=key,
        since_utc=since_utc,
        limit=limit,
        for_injection=for_injection,
        include_superseded=include_superseded,
        ops_dir=ops_dir,
        blackboard_dir=blackboard_dir,
        cwd=cwd,
        use_stigmergic=use_stigmergic,
    )


def post_blackboard_entry(
    *,
    scope: str,
    kind: str,
    message: str,
    author: str = "",
    key: str = "",
    tags: list[str] | None = None,
    status: str = "",
    payload: dict[str, Any] | None = None,
    strict_schema: bool = False,
    valid_from: str = "",
    invalid_at: str = "",
    superseded_by: str = "",
    trust_tier: str = "",
    receipt_verified: bool | None = None,
    supersedes: str = "",
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
    use_stigmergic: bool = True,
) -> dict[str, Any]:
    """Public alias delegating to ``blackboard_post``."""
    return blackboard_post(
        scope=scope,
        kind=kind,
        message=message,
        author=author,
        key=key,
        tags=tags,
        status=status,
        payload=payload,
        strict_schema=strict_schema,
        valid_from=valid_from,
        invalid_at=invalid_at,
        superseded_by=superseded_by,
        trust_tier=trust_tier,
        receipt_verified=receipt_verified,
        supersedes=supersedes,
        ops_dir=ops_dir,
        blackboard_dir=blackboard_dir,
        cwd=cwd,
        use_stigmergic=use_stigmergic,
    )


def blackboard_clear(
    *,
    scope: str,
    key: str = "",
    dry_run: bool = False,
    ops_dir: str = "",
    blackboard_dir: str = "",
    cwd: pathlib.Path | None = None,
) -> dict[str, Any]:
    safe_scope = _sanitize_scope_segment(scope, label="blackboard scope")
    bb_dir = resolve_blackboard_dir(ops_dir=ops_dir, blackboard_dir=blackboard_dir, cwd=cwd)
    scope_dir = _assert_within_dir(bb_dir / safe_scope, bb_dir, label="blackboard scope dir")
    if scope_dir == _canonical_path(bb_dir):
        raise ValueError("Refusing to clear the blackboard root directory directly.")
    if not scope_dir.exists() or not scope_dir.is_dir():
        return {"cleared": 0, "dry_run": bool(dry_run), "scope": safe_scope}
    filter_key = str(key or "").strip()
    cleared = 0
    for fp in sorted(scope_dir.glob("*.json")):
        if fp.name.startswith(".") or fp.is_symlink():
            continue
        resolved_fp = _assert_within_dir(fp, bb_dir, label="blackboard entry")
        if not resolved_fp.is_file():
            continue
        if filter_key:
            try:
                data = json.loads(resolved_fp.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(data, dict) or str(data.get("key") or "").strip() != filter_key:
                continue
        if not dry_run:
            resolved_fp.unlink()
        cleared += 1
    return {"cleared": cleared, "dry_run": bool(dry_run), "scope": safe_scope}


def cmd_board_post(args: argparse.Namespace) -> int:
    tags = [t.strip() for t in str(args.tags or "").split(",") if t.strip()]
    raw_payload = str(getattr(args, "payload_json", "") or "").strip()
    payload: dict[str, Any] | None = None
    if raw_payload:
        try:
            parsed = json.loads(raw_payload)
        except Exception as exc:
            print(json.dumps({"error": f"Invalid --payload-json: {exc}"}), file=sys.stderr, flush=True)
            return 2
        if not isinstance(parsed, dict):
            print(json.dumps({"error": "--payload-json must decode to a JSON object dict."}), file=sys.stderr, flush=True)
            return 2
        payload = parsed
    try:
        entry = blackboard_post(
            scope=args.scope,
            kind=args.kind,
            message=args.message,
            author=args.author,
            key=args.key,
            tags=tags,
            status=str(getattr(args, "status", "") or ""),
            payload=payload,
            strict_schema=bool(getattr(args, "strict_schema", False)),
            valid_from=str(getattr(args, "valid_from", "") or ""),
            invalid_at=str(getattr(args, "invalid_at", "") or ""),
            superseded_by=str(getattr(args, "superseded_by", "") or ""),
            trust_tier=str(getattr(args, "trust_tier", "") or ""),
            receipt_verified=getattr(args, "receipt_verified", None),
            supersedes=str(getattr(args, "supersedes", "") or ""),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(entry, indent=2), flush=True)
    return 0


def _format_compact_board_summary(entries: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    receipt_verified_count = 0
    superseded_count = 0
    latest_created_utc = ""
    for e in entries:
        kind = str(e.get("kind") or "").strip().lower()
        if kind:
            by_kind[kind] = by_kind.get(kind, 0) + 1
        status = str(e.get("status") or "").strip().lower()
        if status:
            by_status[status] = by_status.get(status, 0) + 1
        scope = str(e.get("scope") or "").strip()
        if scope:
            by_scope[scope] = by_scope.get(scope, 0) + 1
        if e.get("receipt_verified") is True:
            receipt_verified_count += 1
        if (
            status == "superseded"
            or _is_nonempty_str(e.get("superseded_by"))
            or _is_nonempty_str(e.get("invalid_at"))
        ):
            superseded_count += 1
        created = str(e.get("created_utc") or "").strip()
        if created and created > latest_created_utc:
            latest_created_utc = created
    return {
        "total": len(entries),
        "by_kind": dict(sorted(by_kind.items())),
        "by_status": dict(sorted(by_status.items())),
        "by_scope": dict(sorted(by_scope.items())),
        "receipt_verified_count": receipt_verified_count,
        "superseded_count": superseded_count,
        "latest_created_utc": latest_created_utc,
    }


def cmd_board_read(args: argparse.Namespace) -> int:
    try:
        entries = blackboard_read(
            scope=args.scope,
            kind=args.kind,
            entry_type=str(getattr(args, "entry_type", "") or ""),
            status=str(getattr(args, "status", "") or ""),
            key=args.key,
            since_utc=args.since_utc,
            limit=args.limit,
            for_injection=bool(getattr(args, "for_injection", False)),
            include_superseded=bool(getattr(args, "include_superseded", False)),
            ops_dir=args.ops_dir,
            blackboard_dir=args.blackboard_dir,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    if bool(getattr(args, "summary", False)):
        print(json.dumps(_format_compact_board_summary(entries), separators=(",", ":")), flush=True)
    else:
        print(json.dumps(entries, indent=2), flush=True)
    return 0


def cmd_board_clear(args: argparse.Namespace) -> int:
    res = blackboard_clear(
        scope=args.scope,
        key=args.key,
        dry_run=bool(args.dry_run),
        ops_dir=args.ops_dir,
        blackboard_dir=args.blackboard_dir,
    )
    print(json.dumps(res, indent=2), flush=True)
    return 0
