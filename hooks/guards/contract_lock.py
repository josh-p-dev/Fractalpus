"""PreToolUse guard enforcing SHA-256 contract locks with expiring unlock tokens."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._paths import (
    _norm_path_key,
    _path_is_within,
    _resolve_target_path,
    _strip_extended_length_prefix,
)
from ._responses import _build_contract_lock_deny_message
from .lease_escalation import _deny_with_lease_escalation

_SHA256_LINE_RE = re.compile(r"^[0-9a-fA-F]{64}[ \t]+\*?(.+?)\s*$")


_UNLOCK_LEVEL_L0_L1: frozenset[str] = frozenset({
    "l0", "level-0", "level_0", "level0", "level 0", "0",
    "l1", "level-1", "level_1", "level1", "level 1", "1",
})


_CONTRACT_FILENAME = "contract.sha256"


_CONTRACT_UNLOCK_FILENAME = "contract_unlock.json"


def _find_contract_manifests(targets: list[Path], ws_root: Path | None) -> list[Path]:
    """Locate `contract.sha256` files under `ws_root`, `ws_root/.ops`, and target ancestors."""
    seen: set[str] = set()
    found: list[Path] = []

    def _check(candidate: Path) -> None:
        try:
            key = _norm_path_key(candidate)
            if key in seen:
                return
            if candidate.is_file():
                seen.add(key)
                found.append(candidate)
        except OSError:
            pass

    ws_key: str | None = None
    if ws_root is not None:
        ws_resolved = ws_root.resolve(strict=False)
        ws_key = _norm_path_key(ws_resolved)
        _check(ws_resolved / _CONTRACT_FILENAME)
        _check(ws_resolved / ".ops" / _CONTRACT_FILENAME)
        for t in targets:
            cur = t.resolve(strict=False).parent
            if not _path_is_within(cur, ws_resolved):
                continue
            for _ in range(32):
                _check(cur / _CONTRACT_FILENAME)
                if _norm_path_key(cur) == ws_key:
                    break
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
    return found


def _normalize_contract_rel(raw: str) -> str:
    """Normalize a contract path across OS separators while preserving leading dotfiles."""
    s = _strip_extended_length_prefix(raw).replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return s


def _parse_contract_sha256(manifest_path: Path, ws_root: Path | None) -> dict[str, tuple[str, Path]]:
    """Parse `<64-hex>  <relpath>` / `<64-hex> *<relpath>` entries into `{norm_key: (display_rel, manifest_path)}`."""
    pinned: dict[str, tuple[str, Path]] = {}
    try:
        content = manifest_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return pinned

    manifest_dir = manifest_path.resolve(strict=False).parent
    is_root_ops = False
    if ws_root is not None:
        ws_ops = (ws_root.resolve(strict=False) / ".ops").resolve(strict=False)
        is_root_ops = _norm_path_key(manifest_dir) == _norm_path_key(ws_ops)
    base_dir = ws_root.resolve(strict=False) if (is_root_ops and ws_root is not None) else manifest_dir

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _SHA256_LINE_RE.match(line)
        if not m:
            continue
        raw_rel = _normalize_contract_rel(m.group(1))
        if not raw_rel:
            continue
        rel_path = Path(raw_rel)
        try:
            resolved = rel_path.resolve(strict=False) if rel_path.is_absolute() else (base_dir / rel_path).resolve(strict=False)
        except (OSError, ValueError):
            continue
        display = raw_rel
        pinned[_norm_path_key(resolved)] = (display, manifest_path)
        if is_root_ops and not rel_path.is_absolute() and not display.lower().startswith(".ops/"):
            alt = (manifest_dir / rel_path).resolve(strict=False)
            try:
                if alt.is_file():
                    pinned[_norm_path_key(alt)] = (display, manifest_path)
            except OSError:
                pass
    return pinned


def _parse_utc_iso_expiry(raw: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp (supporting trailing `Z`); fail closed on invalid/naive."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _is_valid_unlock_authority(token: dict[str, Any]) -> bool:
    for key in ("unlocked_by", "level", "authorized_by"):
        val = token.get(key)
        if isinstance(val, str) and val.strip().lower() in _UNLOCK_LEVEL_L0_L1:
            return True
    return False


def _token_matches_target(
    token: dict[str, Any],
    target_key: str,
    display_rel: str,
    ws_root: Path | None,
) -> bool:
    candidates: list[str] = []
    for key in ("path", "target", "file", "contract_path"):
        val = token.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    paths_val = token.get("paths")
    if isinstance(paths_val, list):
        for item in paths_val:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    if not candidates:
        return False
    disp_norm = _normalize_contract_rel(display_rel).lower()
    for raw in candidates:
        if raw == "*":
            return True
        raw_norm = _normalize_contract_rel(raw).lower()
        if raw_norm == disp_norm:
            return True
        resolved = _resolve_target_path(raw, ws_root)
        if resolved is not None and _norm_path_key(resolved) == target_key:
            return True
    return False


def _load_unlock_tokens(payload: dict[str, Any], ws_root: Path | None) -> tuple[list[dict[str, Any]], bool]:
    """Collect unlock token dicts from payload, `.ops/contract_unlock.json`, and scratch.

    Returns `(tokens, saw_corrupt_json)`.
    """
    tokens: list[dict[str, Any]] = []
    saw_corrupt = False

    def _extend_from_obj(obj: Any) -> None:
        if isinstance(obj, dict):
            tokens.append(obj)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    tokens.append(item)

    for key in ("contractUnlock", "contract_unlock"):
        if key in payload:
            _extend_from_obj(payload.get(key))

    token_files: list[Path] = []
    if ws_root is not None:
        token_files.append(ws_root / ".ops" / _CONTRACT_UNLOCK_FILENAME)
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        token_files.append(Path(art_dir.strip()) / "scratch" / _CONTRACT_UNLOCK_FILENAME)

    for tf in token_files:
        try:
            if not tf.is_file():
                continue
            raw_text = tf.read_text(encoding="utf-8-sig")
            data = json.loads(raw_text)
        except (OSError, ValueError, TypeError):
            saw_corrupt = True
            continue
        if isinstance(data, (dict, list)):
            _extend_from_obj(data)
        else:
            saw_corrupt = True
    return tokens, saw_corrupt


def _check_contract_lock(
    target_strs: list[str],
    payload: dict[str, Any],
    ws_root: Path | None,
) -> str | None:
    """Return a denial message if any target is pinned by `contract.sha256` without a valid L1/L0 unlock."""
    if not target_strs:
        return None
    resolved_targets: list[Path] = []
    for raw in target_strs:
        p = _resolve_target_path(raw, ws_root)
        if p is not None:
            resolved_targets.append(p)
    if not resolved_targets:
        return None

    manifests = _find_contract_manifests(resolved_targets, ws_root)
    if not manifests:
        return None

    pinned: dict[str, tuple[str, Path]] = {}
    for mf in manifests:
        pinned.update(_parse_contract_sha256(mf, ws_root))
    if not pinned:
        return None

    matches: list[tuple[str, str, Path]] = []
    for t_path in resolved_targets:
        t_key = _norm_path_key(t_path)
        if t_key in pinned:
            display_rel, mf_path = pinned[t_key]
            matches.append((t_key, display_rel, mf_path))
    if not matches:
        return None

    tokens, saw_corrupt = _load_unlock_tokens(payload, ws_root)
    now_utc = datetime.now(timezone.utc)

    for t_key, display_rel, mf_path in matches:
        unlocked = False
        detail = "corrupt unlock JSON" if saw_corrupt else "no matching unlock token for target"
        for tok in tokens:
            if not _token_matches_target(tok, t_key, display_rel, ws_root):
                continue
            if not _is_valid_unlock_authority(tok):
                detail = "unlock token must be authorized by L0/L1"
                continue
            reason_val = tok.get("reason") if "reason" in tok else tok.get("Reason")
            if not isinstance(reason_val, str) or not reason_val.strip():
                detail = "unlock token missing non-empty Reason"
                continue
            expiry_raw = tok.get("expiry") if "expiry" in tok else tok.get("Expiry")
            expiry_dt = _parse_utc_iso_expiry(expiry_raw)
            if expiry_dt is None:
                detail = "unlock token missing/invalid ISO-8601 UTC Expiry"
                continue
            if expiry_dt <= now_utc:
                detail = "unlock token expired"
                continue
            unlocked = True
            break
        if not unlocked:
            return _build_contract_lock_deny_message(display_rel, mf_path, detail=detail)
    return None


@register_guard(priority=65, phases=("PreToolUse",))
def check_contract_lock_guard(ctx: GuardContext) -> dict[str, Any] | None:
    if ctx.is_direct_edit and ctx.extracted_targets:
        lock_deny = _check_contract_lock(ctx.extracted_targets, ctx.payload, ctx.ws_root)
        if lock_deny is not None:
            return _deny_with_lease_escalation(
                lock_deny,
                ctx.harness,
                ws_root=ctx.ws_root,
                payload=ctx.payload,
                level=ctx.level,
                active_leases=ctx.active_leases,
                lease_error=ctx.lease_error,
            )
    return None
