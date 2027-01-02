"""Graveyard scar store: path resolution, cleaners, fingerprinting, materialization, and recording.

Pure-stdlib Python 3.10+ module extracted from `scripts/graveyard_graph.py`.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import pathlib
import re
import sys
from typing import Any, Sequence

_BUCKET_A_LEAK_RE = re.compile(
    r"(?:"
    r"[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\\/\s]+|"
    r"(?<![\w.])/(?:Users|home)/[^/\s]+/|"
    r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|xoxb-[A-Za-z0-9-]{16,}|AIza[0-9A-Za-z_-]{20,})"
    r")",
    re.IGNORECASE,
)


def _has_bucket_a_leak(value: Any) -> bool:
    """Return True if *value* contains a machine-local home path or secret token prefix."""
    if not isinstance(value, str) or not value:
        return False
    return bool(_BUCKET_A_LEAK_RE.search(value))


_PS_SET_LOCATION_BOILERPLATE_RE = re.compile(
    r"(?i)(?:\b(?:Set-Location|sl)\s+(?:-(?:LiteralPath|Path)\s+)?)"
    r"(?:'[^']*'|\"[^\"]*\"|\S+)"
    r"(?:\s+-ErrorAction\s+\w+)?\s*;?",
)
_PS_ENV_PYTHONPATH_RE = re.compile(
    r"(?i)\$env:PYTHONPATH\s*=\s*(?:\(Get-Location\)\.Path|'[^']*'|\"[^\"]*\"|[^\s;]+)\s*;?",
)
_PS_ERROR_ACTION_RE = re.compile(r"(?i)\s*-ErrorAction\s+(?:Stop|SilentlyContinue|Continue)\b")
_EPHEMERAL_WIN_WT_RE = re.compile(
    r"(?i)[A-Za-z]:[\\/][^\s'\"`;]*-wt-[^\\/\s'\"`;]*",
)
_EPHEMERAL_POSIX_WT_RE = re.compile(
    r"(?<![\w.-])/(?:[^\s'\"`;]+/)*[^\s'\"`;]*-wt-[^\\/\s'\"`;]*",
)
_EPHEMERAL_REL_WT_RE = re.compile(
    r"(?i)\b[\w.-]+-wt-[\w.-]+\b",
)
_MULTI_WORKTREE_TOKEN_RE = re.compile(r"(?:<worktree>\s*)+")

_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pytest", re.compile(r"(?i)\bpytest\b|===\s*failures\s*===|\bassertionerror\b|\btest_\w+\b.*(?:\bfailed\b|\berror\b)")),
    ("ruff", re.compile(r"(?i)\bruff\b")),
    ("gh", re.compile(r"(?i)\bgh\s+(?:pr|issue|run|api|release|repo|workflow|auth|label|gist)\b|\bgh\b")),
    ("git", re.compile(r"(?i)\bgit\s+(?:push|pull|fetch|merge|rebase|commit|checkout|switch|worktree|branch|status|diff|reset|stash|clone|add|cherry-pick|log|rev-parse)\b|\bfatal:\s+not a git repository\b|\bnon-fast-forward\b")),
    ("compile", re.compile(r"(?i)\bsyntaxerror\b|\bindentationerror\b|\btaberror\b|\bpy_compile\b|\bcargo\s+(?:build|check)\b|\bblood\s+(?:build|check|compile)\b|\bmypy\b|\btsc\b|\bcompile\s+(?:error|failed)\b|\bcompilation\s+failed\b")),
    ("import", re.compile(r"(?i)\bmodulenotfounderror\b|\bimporterror\b|\bcircular import\b|\bno module named\b|\bcannot import name\b")),
    ("runtime", re.compile(r"(?i)\btraceback\b|\bruntimeerror\b|\bvalueerror\b|\btypeerror\b|\bkeyerror\b|\battributeerror\b|\boserror\b|\bpermissionerror\b|\bfilenotfounderror\b|\btimeout(?:error|expired)?\b|\bzerodivisionerror\b|\bindexerror\b|\bnameerror\b|\bexception\b|\bpanic\b|\bexit(?:\s+code)?\s*[=:]?\s*[1-9]\d*\b|\bstatus=error\b")),
)


def normalize_scar_text(text: str) -> str:
    """Scrub ephemeral worktree paths and PowerShell boilerplate into clean normalized text."""
    raw = _collapse_ws(text)
    if not raw:
        return ""
    s = _PS_SET_LOCATION_BOILERPLATE_RE.sub(" ", raw)
    s = _PS_ENV_PYTHONPATH_RE.sub(" ", s)
    s = _PS_ERROR_ACTION_RE.sub(" ", s)
    s = _EPHEMERAL_WIN_WT_RE.sub("<worktree>", s)
    s = _EPHEMERAL_POSIX_WT_RE.sub("<worktree>", s)
    s = _EPHEMERAL_REL_WT_RE.sub("<worktree>", s)
    s = _MULTI_WORKTREE_TOKEN_RE.sub("<worktree> ", s)
    s = _collapse_ws(s).strip(" ;")
    if not s:
        if any(
            pat.search(raw)
            for pat in (_EPHEMERAL_WIN_WT_RE, _EPHEMERAL_POSIX_WT_RE, _EPHEMERAL_REL_WT_RE)
        ):
            return "<worktree>"
        return raw
    return s


def classify_scar_category(text: str, *, existing_category: str = "") -> str:
    """Classify a scar failure category when missing or ``unknown``."""
    existing = str(existing_category or "").strip().lower()
    if existing and existing != "unknown":
        return existing
    sample = str(text or "")
    for category, pattern in _CATEGORY_PATTERNS:
        if pattern.search(sample):
            return category
    return "unknown"

from .file_lock import (
    GRAVEYARD_SCHEMA_VERSION, MAX_ANTIBODY_ADVICE_CHARS, TREG_MAX_OVERRIDE_RATIO, TREG_MIN_FIRINGS,
    VALID_ANTIBODY_STATES, VALID_GRAVEYARD_SOURCES, VALID_GRAVEYARD_TRUST_TIERS, VALID_SEVERITIES,
    _DIGITS_4PLUS_RE, _GRAVEYARD_APPEND_LOCK, _HEX_PREFIX_RE, _LINE_COLON_RE, _LINE_WORD_RE,
    _LONG_HEX_RE, _append_jsonl_line_unlocked, _collapse_ws, _graveyard_file_lock,
    _graveyard_lock_path, _has_graveyard_receipt, _has_invalid_receipt_sha256, _is_nonempty_str,
    _is_valid_receipt_value, _is_valid_sha256_digest, _normalize_glob_pattern,
    _normalize_sha256_digest, _parse_iso_utc, _sha256_file, _stamp_now, _truncate_text,
    _validate_falsifying_receipt_sha256, config_loader,
)


def resolve_graveyard_path(
    repo_root: str | pathlib.Path,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve append-only `.ops/graveyard.jsonl` path for a repository root."""
    if graveyard_path is not None and str(graveyard_path).strip():
        return pathlib.Path(graveyard_path).resolve()
    return config_loader.resolve_ops_root(repo_root) / "graveyard.jsonl"


def resolve_graveyard_index_path(
    repo_root: str | pathlib.Path,
    *,
    index_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
    """Resolve compiled `.ops/graveyard_scars_index.json` path for a repository root."""
    if index_path is not None and str(index_path).strip():
        return pathlib.Path(index_path).resolve()
    return config_loader.resolve_ops_root(repo_root) / "graveyard_scars_index.json"


def _clean_tags(tags: Sequence[str] | None) -> list[str]:
    if not tags:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            continue
        t = raw.strip()
        if not t:
            continue
        tl = t.lower()
        if tl not in seen:
            seen.add(tl)
            cleaned.append(t)
    return cleaned


def _clean_str_list(values: Sequence[str] | None) -> list[str]:
    if not values:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        item = raw.strip()
        if not item:
            continue
        key = item.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(item)
    return cleaned


def _clean_owned_globs(
    owned_globs: Sequence[str] | None,
    *,
    repo_root: str | pathlib.Path | None = None,
) -> list[str]:
    if not owned_globs:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in owned_globs:
        if not isinstance(raw, str):
            raise ValueError(f"owned_glob must be a string (got {type(raw).__name__}).")
        norm = _normalize_glob_pattern(raw, repo_root=repo_root)
        nl = norm.lower()
        if nl not in seen:
            seen.add(nl)
            cleaned.append(norm)
    return cleaned


def _clean_falsifying_receipt(value: str | list[str] | tuple[str, ...] | None) -> str | list[str]:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        items = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return items
    raise ValueError(
        f"falsifying_receipt must be a string or list of strings (got {type(value).__name__})."
    )


def _normalize_symptom_for_fp(text: str) -> str:
    s = normalize_scar_text(text)
    s = _HEX_PREFIX_RE.sub("<N>", s)
    s = _LONG_HEX_RE.sub("<N>", s)
    s = _LINE_WORD_RE.sub("<N>", s)
    s = _LINE_COLON_RE.sub(":<N>", s)
    s = _DIGITS_4PLUS_RE.sub("<N>", s)
    return s.lower()[:240]


def compute_scar_fingerprint(
    source: str,
    symptom_pattern: str,
    globs: Sequence[str] = (),
    tools: Sequence[str] = (),
    symbols: Sequence[str] = (),
) -> str:
    """Compute deterministic `sha256:<hex>` fingerprint with normalized volatile tokens."""
    norm_source = str(source or "manual").strip().lower()
    norm_symptom = _normalize_symptom_for_fp(symptom_pattern)
    norm_globs: list[str] = []
    for g in globs or ():
        if not isinstance(g, str) or not g.strip():
            continue
        try:
            norm_globs.append(_normalize_glob_pattern(g).lower())
        except ValueError:
            norm_globs.append(g.strip().replace("\\", "/").lower())
    norm_tools = [t.strip().lower() for t in (tools or ()) if isinstance(t, str) and t.strip()]
    norm_symbols = [y.strip().lower() for y in (symbols or ()) if isinstance(y, str) and y.strip()]
    payload = {
        "s": norm_source,
        "p": norm_symptom,
        "g": sorted(set(norm_globs)),
        "t": sorted(set(norm_tools)),
        "y": sorted(set(norm_symbols)),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"sha256:{digest}"


def derive_scar_id(fingerprint: str) -> str:
    """Derive deterministic `scar-<sha256[:12]>` from a `sha256:<hex>` or raw hex digest."""
    raw = str(fingerprint or "").strip()
    if raw.startswith("sha256:"):
        raw = raw[len("sha256:"):]
    if not raw:
        raise ValueError("Cannot derive scar_id from empty fingerprint.")
    return f"scar-{raw[:12].lower()}"


def _normalize_trigger_matcher(
    trigger_matcher: dict[str, Any] | None,
    *,
    fallback_globs: Sequence[str] = (),
    fallback_symbols: Sequence[str] = (),
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    tm = trigger_matcher if isinstance(trigger_matcher, dict) else {}
    raw_tools = tm.get("tools")
    tools = _clean_str_list(raw_tools if isinstance(raw_tools, (list, tuple)) else [])
    cmd_regex = str(tm.get("command_regex") or "").strip()
    raw_globs = tm.get("file_globs")
    if isinstance(raw_globs, (list, tuple)) and raw_globs:
        globs = _clean_owned_globs(raw_globs, repo_root=repo_root)
    else:
        globs = _clean_owned_globs(fallback_globs, repo_root=repo_root)
    raw_symbols = tm.get("symbols")
    if isinstance(raw_symbols, (list, tuple)) and raw_symbols:
        symbols = _clean_str_list(raw_symbols)
    else:
        symbols = _clean_str_list(fallback_symbols)
    return {
        "tools": tools,
        "command_regex": cmd_regex,
        "file_globs": globs,
        "symbols": symbols,
    }


def _extract_scar_id(rec: dict[str, Any]) -> str:
    return str(rec.get("scar_id") or rec.get("id") or "").strip()


def _infer_antibody_state(rec: dict[str, Any], *, now_dt: datetime) -> str:
    explicit = str(rec.get("antibody_state") or "").strip().lower()
    status = str(rec.get("status") or "").strip().lower()
    if _is_nonempty_str(rec.get("superseded_by")) or _is_nonempty_str(rec.get("invalid_at")) or status == "superseded" or explicit == "superseded":
        return "superseded"
    if explicit == "hardened_by_test" or status == "hardened_by_test":
        return "hardened_by_test"
    if explicit == "expired" or status == "expired":
        return "expired"
    raw_vt = rec.get("valid_to") or rec.get("expires_utc")
    if _is_nonempty_str(raw_vt):
        vt_dt = _parse_iso_utc(raw_vt)
        if vt_dt is None or vt_dt <= now_dt:
            return "expired"
    firing = int(rec.get("firing_count") or 0)
    overrides = int(rec.get("override_count") or 0)
    if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
        return "expired"
    if explicit in VALID_ANTIBODY_STATES:
        return explicit
    if rec.get("quarantined") is True or status == "quarantined":
        return "expired"
    if str(rec.get("trust_tier") or "").strip().lower() == "receipt_verified" and rec.get("receipt_verified") is True and _has_graveyard_receipt(rec):
        return "active"
    return "candidate"


def _is_active_verified_scar(scar: dict[str, Any], *, now_dt: datetime) -> bool:
    if str(scar.get("trust_tier") or "").strip().lower() != "receipt_verified":
        return False
    if scar.get("receipt_verified") is not True:
        return False
    if not _has_graveyard_receipt(scar):
        return False
    if _has_invalid_receipt_sha256(scar):
        return False
    if scar.get("quarantined") is True:
        return False
    status = str(scar.get("status") or "").strip().lower()
    if status in ("superseded", "quarantined", "expired", "hardened_by_test"):
        return False
    if _is_nonempty_str(scar.get("superseded_by")) or _is_nonempty_str(scar.get("invalid_at")):
        return False
    raw_vt = scar.get("valid_to") or scar.get("expires_utc")
    if _is_nonempty_str(raw_vt):
        vt_dt = _parse_iso_utc(raw_vt)
        if vt_dt is None or vt_dt <= now_dt:
            return False
    firing = int(scar.get("firing_count") or 0)
    overrides = int(scar.get("override_count") or 0)
    if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
        return False
    state = str(scar.get("antibody_state") or "").strip().lower()
    if state and state != "active":
        return False
    return True


def _load_graveyard_records(path: pathlib.Path) -> list[dict[str, Any]]:
    """Read `.ops/graveyard.jsonl` resiliently, skipping blank and corrupt lines."""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("JSONL line root is not a JSON object")
        except Exception as exc:
            print(
                f"[graveyard] warning: skipping corrupt line {path}:{line_no}: {exc}",
                file=sys.stderr,
            )
            continue
        records.append(obj)
    return records


def _materialize_graveyard_scars(
    path: pathlib.Path,
    *,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fold append-only scar and lifecycle events (`hit`, `prevented`, `harden`, `supersede`, `quarantine`, `expire`)."""
    eff_now = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)

    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    pending_events: list[dict[str, Any]] = []

    for rec in _load_graveyard_records(path):
        event = str(rec.get("event") or "").strip().lower()
        if event in ("hit", "prevented", "harden", "supersede", "quarantine", "expire"):
            pending_events.append(rec)
            continue

        rec_id = _extract_scar_id(rec)
        if not rec_id:
            continue
        scar = dict(rec)
        scar["id"] = rec_id
        scar.setdefault("scar_id", rec_id)
        if "hit_count" not in scar:
            scar["hit_count"] = 1
        if "prevented_count" not in scar:
            scar["prevented_count"] = 0
        if "override_count" not in scar:
            scar["override_count"] = 0
        if "firing_count" not in scar:
            scar["firing_count"] = 0
        if rec_id not in by_id:
            order.append(rec_id)
        by_id[rec_id] = scar

        inline_supersedes = str(scar.get("supersedes") or "").strip()
        if inline_supersedes:
            inv_at = str(scar.get("valid_from") or scar.get("created_utc") or "").strip() or None
            pending_events.append({
                "event": "supersede",
                "target_id": inline_supersedes,
                "superseded_by": rec_id,
                "invalid_at": inv_at,
            })

    for ev in pending_events:
        event = str(ev.get("event") or "").strip().lower()
        target_id = str(ev.get("target_id") or ev.get("scar_id") or "").strip()
        target = by_id.get(target_id)
        if target is None:
            continue
        if event == "supersede":
            sup_by = str(ev.get("superseded_by") or "").strip()
            inv_at = str(ev.get("invalid_at") or "").strip() or None
            if sup_by:
                target["superseded_by"] = sup_by
                if inv_at:
                    target["invalid_at"] = inv_at
                    target["valid_to"] = inv_at
                target["status"] = "superseded"
                target["antibody_state"] = "superseded"
        elif event == "quarantine":
            q_reason = str(ev.get("reason") or "").strip()
            raw_e = ev.get("e_value")
            q_e_value = float(raw_e) if raw_e is not None and not isinstance(raw_e, bool) else None
            q_utc = str(ev.get("quarantined_utc") or ev.get("created_utc") or "").strip()
            target["quarantined"] = True
            target["status"] = "quarantined"
            target["antibody_state"] = "expired"
            target["quarantine_reason"] = q_reason
            target["quarantined_utc"] = q_utc
            if q_e_value is not None:
                target["e_value"] = float(q_e_value)
        elif event == "hit":
            target["hit_count"] = int(target.get("hit_count") or 0) + 1
            seen_utc = str(ev.get("last_seen_utc") or ev.get("created_utc") or "").strip()
            if seen_utc:
                target["last_seen_utc"] = seen_utc
        elif event == "prevented":
            target["prevented_count"] = int(target.get("prevented_count") or 0) + 1
            target["firing_count"] = int(target.get("firing_count") or 0) + 1
            if ev.get("override") is True:
                target["override_count"] = int(target.get("override_count") or 0) + 1
            seen_utc = str(ev.get("last_seen_utc") or ev.get("created_utc") or "").strip()
            if seen_utc:
                target["last_seen_utc"] = seen_utc
        elif event == "harden":
            repro = str(ev.get("repro_test_path") or "").strip()
            if repro:
                target["repro_test_path"] = repro
            target["antibody_state"] = "hardened_by_test"
            target["status"] = "hardened_by_test"
        elif event == "expire":
            exp_cond = str(ev.get("expiry_condition") or ev.get("reason") or "expired").strip()
            vt = str(ev.get("valid_to") or ev.get("created_utc") or "").strip() or None
            target["antibody_state"] = "expired"
            target["status"] = "expired"
            target["expiry_condition"] = exp_cond
            if vt:
                target["valid_to"] = vt
                target["expires_utc"] = vt

    # Apply automatic Treg override decay and TTL expiry.
    result: list[dict[str, Any]] = []
    for sid in order:
        scar = by_id[sid]
        state = str(scar.get("antibody_state") or "").strip().lower()
        status = str(scar.get("status") or "").strip().lower()
        if state not in ("superseded", "hardened_by_test", "expired") and status not in ("superseded", "quarantined", "hardened_by_test", "expired"):
            firing = int(scar.get("firing_count") or 0)
            overrides = int(scar.get("override_count") or 0)
            if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
                scar["antibody_state"] = "expired"
                scar["status"] = "expired"
                scar["expiry_condition"] = "treg_override_decay"
            else:
                raw_vt = scar.get("valid_to") or scar.get("expires_utc")
                if _is_nonempty_str(raw_vt):
                    vt_dt = _parse_iso_utc(raw_vt)
                    if vt_dt is None:
                        scar["antibody_state"] = "expired"
                        scar["status"] = "expired"
                        scar["expiry_condition"] = "malformed_expiry_timestamp"
                    elif vt_dt <= eff_now:
                        scar["antibody_state"] = "expired"
                        scar["status"] = "expired"
                        if not _is_nonempty_str(scar.get("expiry_condition")):
                            scar["expiry_condition"] = "ttl_expired"
        result.append(scar)
    return result


def _scar_sort_key(scar: dict[str, Any]) -> tuple[float, int, int, str]:
    vf_dt = _parse_iso_utc(str(scar.get("valid_from") or ""))
    if vf_dt is None:
        vf_dt = _parse_iso_utc(str(scar.get("created_utc") or ""))
    vf_ts = vf_dt.timestamp() if vf_dt is not None else 0.0
    raw_ns = scar.get("created_ns")
    ns = raw_ns if isinstance(raw_ns, int) and not isinstance(raw_ns, bool) else 0
    raw_seq = scar.get("created_seq")
    seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else 0
    return (vf_ts, ns, seq, _extract_scar_id(scar))


def compute_ast_hash(file_path: pathlib.Path | str) -> str:
    """Compute a deterministic SHA-256 hash for a file (AST dump for valid Python, raw bytes otherwise)."""
    path = pathlib.Path(file_path)
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if path.suffix.lower() == ".py":
        try:
            src = raw.decode("utf-8", errors="replace")
            tree = ast.parse(src)
            return hashlib.sha256(ast.dump(tree, include_attributes=False).encode("utf-8")).hexdigest()
        except SyntaxError:
            pass
    return hashlib.sha256(raw).hexdigest()


def update_guard_e_value(
    current_e: float,
    *,
    is_false_positive: bool,
    lr_fp: float = 4.0,
    lr_tp: float = 0.75,
    threshold: float = 20.0,
) -> dict[str, Any]:
    """Update a sequential e-process value for a graveyard guard after a hit observation."""
    prev = float(current_e)
    if is_false_positive:
        next_e = prev * float(lr_fp)
    else:
        next_e = max(1.0, prev * float(lr_tp))
    return {
        "previous_e": prev,
        "e_value": next_e,
        "threshold": float(threshold),
        "quarantined": bool(next_e >= float(threshold)),
        "is_false_positive": bool(is_false_positive),
    }


def _record_graveyard_scar_unlocked(
    gy_path: pathlib.Path,
    *,
    summary: str = "",
    trust_tier: str = "receipt_verified",
    receipt_verified: bool | None = None,
    falsifying_receipt: str | list[str] | tuple[str, ...] = "",
    falsifying_receipt_sha256: str = "",
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    valid_from: str = "",
    invalid_at: str | None = None,
    valid_to: str | None = None,
    superseded_by: str | None = None,
    supersedes: str = "",
    do_instead: str = "",
    boundary_conditions: str = "",
    author: str = "",
    scar_id: str = "",
    repo_scope: str = "",
    target_ast_hash: str = "",
    reason: str = "",
    expires_utc: str | None = None,
    e_value: float = 1.0,
    quarantined: bool = False,
    source: str = "manual",
    antibody_state: str = "",
    severity: str = "P1",
    symptom_pattern: str = "",
    trigger_matcher: dict[str, Any] | None = None,
    antibody_advice: str = "",
    repro_test_path: str = "",
    expiry_condition: str = "",
    hit_count: int = 1,
    prevented_count: int = 0,
    override_count: int = 0,
    firing_count: int = 0,
    last_seen_utc: str = "",
    timestamp_utc: str = "",
    mast_code: str = "",
    category: str = "",
    ttl_days: int | float | None = None,
    fingerprint: str = "",
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    eff_symptom = str(symptom_pattern or summary or "").strip()
    if not eff_symptom:
        raise ValueError("Graveyard scar `summary` / `symptom_pattern` must be a non-empty string.")

    norm_tier = str(trust_tier or "").strip().lower()
    if norm_tier not in VALID_GRAVEYARD_TRUST_TIERS:
        raise ValueError(
            f"Invalid graveyard trust_tier {trust_tier!r}; expected one of {sorted(VALID_GRAVEYARD_TRUST_TIERS)}."
        )

    raw_receipt_sha = "" if falsifying_receipt_sha256 is None else falsifying_receipt_sha256
    if not isinstance(raw_receipt_sha, str):
        raise ValueError(
            "Invalid falsifying_receipt_sha256: expected 64-hex SHA-256 digest (optional 'sha256:' prefix)."
        )
    eff_receipt_sha256 = ""
    if raw_receipt_sha.strip():
        ok_sha, sha_or_err = _validate_falsifying_receipt_sha256(raw_receipt_sha)
        if not ok_sha:
            raise ValueError(sha_or_err)
        eff_receipt_sha256 = sha_or_err

    clean_receipt = _clean_falsifying_receipt(falsifying_receipt)
    has_receipt = _has_graveyard_receipt(
        {
            "falsifying_receipt": clean_receipt,
            "falsifying_receipt_sha256": eff_receipt_sha256 or None,
        }
    )
    if norm_tier == "receipt_verified" and not has_receipt:
        raise ValueError(
            "Graveyard scar requires non-empty `falsifying_receipt` when trust_tier='receipt_verified'."
        )
    if norm_tier == "receipt_verified" and receipt_verified is False:
        raise ValueError(
            "Conflicting provenance (NC-RSI-1): trust_tier='receipt_verified' cannot have receipt_verified=False."
        )
    if norm_tier == "receipt_verified" and not eff_receipt_sha256:
        receipt_items = [clean_receipt] if isinstance(clean_receipt, str) else list(clean_receipt)
        if not any(_is_valid_receipt_value(item) for item in receipt_items):
            raise ValueError(
                "NC-RSI-1: `falsifying_receipt` for trust_tier='receipt_verified' must be a verifiable SHA-256 digest, JSON receipt, existing file path, or structured command-exit receipt."
            )
        for item in receipt_items:
            if _is_valid_sha256_digest(item):
                eff_receipt_sha256 = _normalize_sha256_digest(item)
                break
        if not eff_receipt_sha256:
            for item in receipt_items:
                try:
                    p = pathlib.Path(item)
                    if len(item) < 1024 and p.is_file():
                        eff_receipt_sha256 = _sha256_file(p)
                        break
                except (OSError, ValueError):
                    continue

    norm_source = str(source or "manual").strip().lower()
    if norm_source not in VALID_GRAVEYARD_SOURCES:
        raise ValueError(
            f"Invalid graveyard source {source!r}; expected one of {sorted(VALID_GRAVEYARD_SOURCES)}."
        )

    norm_severity = str(severity or "P1").strip().upper()
    if norm_severity not in VALID_SEVERITIES:
        raise ValueError(
            f"Invalid graveyard severity {severity!r}; expected one of {sorted(VALID_SEVERITIES)}."
        )

    raw_state = str(antibody_state or "").strip().lower()
    if raw_state and raw_state not in VALID_ANTIBODY_STATES:
        raise ValueError(
            f"Invalid graveyard antibody_state {antibody_state!r}; expected one of {sorted(VALID_ANTIBODY_STATES)}."
        )

    raw_vf = str(valid_from or "").strip()
    if raw_vf and _parse_iso_utc(raw_vf) is None:
        raise ValueError(f"Invalid graveyard scar `valid_from` timestamp: {valid_from!r}")

    raw_ia = str(invalid_at or "").strip() if invalid_at is not None else ""
    if raw_ia and _parse_iso_utc(raw_ia) is None:
        raise ValueError(f"Invalid graveyard scar `invalid_at` timestamp: {invalid_at!r}")

    raw_vt = str(valid_to or "").strip() if valid_to is not None else ""
    if raw_vt and _parse_iso_utc(raw_vt) is None:
        raise ValueError(f"Invalid graveyard scar `valid_to` timestamp: {valid_to!r}")

    raw_exp = str(expires_utc or "").strip() if expires_utc is not None else ""
    if raw_exp and _parse_iso_utc(raw_exp) is None:
        raise ValueError(f"Invalid graveyard scar `expires_utc` timestamp: {expires_utc!r}")

    if isinstance(e_value, bool) or not math.isfinite(float(e_value)):
        raise ValueError(f"Graveyard scar `e_value` must be a finite float (got {e_value!r}).")
    eff_e_value = float(e_value)

    if ttl_days is not None:
        if isinstance(ttl_days, bool) or not math.isfinite(float(ttl_days)) or float(ttl_days) <= 0:
            raise ValueError(f"Graveyard scar `ttl_days` must be a finite positive number (got {ttl_days!r}).")

    for field_name, field_val in (
        ("summary", eff_symptom),
        ("antibody_advice", antibody_advice),
        ("do_instead", do_instead),
        ("reason", reason),
        ("boundary_conditions", boundary_conditions),
        ("author", author),
        ("repro_test_path", repro_test_path),
        ("repo_scope", repo_scope),
    ):
        if _has_bucket_a_leak(field_val):
            raise ValueError(
                f"Bucket-A leak detected in graveyard scar `{field_name}`: machine-local path or secret forbidden."
            )
    receipt_values = [clean_receipt] if isinstance(clean_receipt, str) else list(clean_receipt)
    for item in receipt_values:
        if _has_bucket_a_leak(item):
            raise ValueError(
                "Bucket-A leak detected in graveyard scar `falsifying_receipt`: machine-local path or secret forbidden."
            )

    clean_sb = str(superseded_by or "").strip() or None
    clean_supersedes = str(supersedes or "").strip()
    clean_globs = _clean_owned_globs(owned_globs, repo_root=repo_root)
    clean_tags = _clean_tags(tags)
    tm = _normalize_trigger_matcher(
        trigger_matcher,
        fallback_globs=clean_globs,
        fallback_symbols=clean_tags,
        repo_root=repo_root,
    )
    eff_globs = list(tm["file_globs"])
    eff_advice = _truncate_text(str(antibody_advice or do_instead or ""), MAX_ANTIBODY_ADVICE_CHARS)

    if clean_supersedes:
        existing_ids = {_extract_scar_id(s) for s in _materialize_graveyard_scars(gy_path)}
        if clean_supersedes not in existing_ids:
            raise ValueError(
                f"Cannot supersede missing graveyard scar {clean_supersedes!r} in {gy_path}."
            )

    created_ns, created_seq, _ts_compact, created_utc = _stamp_now()
    raw_ts_utc = str(timestamp_utc or "").strip()
    if raw_ts_utc:
        parsed_ts = _parse_iso_utc(raw_ts_utc)
        eff_timestamp_utc = (
            parsed_ts.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed_ts is not None else created_utc
        )
    else:
        eff_timestamp_utc = created_utc
    eff_vf = raw_vf or created_utc

    eff_valid_to: str | None = raw_vt or raw_exp or raw_ia or None
    eff_expires_utc: str | None = raw_exp or raw_vt or None
    if eff_valid_to is None and ttl_days is not None:
        base_dt = _parse_iso_utc(eff_vf) or datetime.now(timezone.utc)
        ttl_dt = base_dt + timedelta(days=float(ttl_days))
        eff_valid_to = ttl_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        eff_expires_utc = eff_valid_to

    eff_symptom_norm = normalize_scar_text(eff_symptom)
    eff_category = classify_scar_category(eff_symptom, existing_category=category)

    eff_fp = str(fingerprint or "").strip() or compute_scar_fingerprint(
        norm_source,
        eff_symptom_norm,
        tm["file_globs"],
        tm["tools"],
        tm["symbols"],
    )
    eff_id = str(scar_id or "").strip() or derive_scar_id(eff_fp)
    eff_receipt_verified = bool(norm_tier == "receipt_verified" and has_receipt)

    if raw_state:
        eff_state = raw_state
    elif clean_sb or raw_ia:
        eff_state = "superseded"
    elif quarantined:
        eff_state = "expired"
    elif eff_receipt_verified:
        eff_state = "active"
    else:
        eff_state = "candidate"

    eff_status = "quarantined" if quarantined else eff_state

    record: dict[str, Any] = {
        "schema_version": GRAVEYARD_SCHEMA_VERSION,
        "scar_id": eff_id,
        "id": eff_id,
        "fingerprint": eff_fp,
        "source": norm_source,
        "category": eff_category,
        "antibody_state": eff_state,
        "status": eff_status,
        "severity": norm_severity,
        "symptom_pattern": eff_symptom_norm,
        "summary": eff_symptom_norm,
        "trigger_matcher": tm,
        "owned_globs": eff_globs,
        "tags": clean_tags,
        "antibody_advice": eff_advice,
        "repro_test_path": str(repro_test_path or "").strip() or None,
        "trust_tier": norm_tier,
        "receipt_verified": eff_receipt_verified,
        "falsifying_receipt": clean_receipt if has_receipt else "",
        "valid_from": eff_vf,
        "valid_to": eff_valid_to,
        "invalid_at": raw_ia or None,
        "superseded_by": clean_sb,
        "expiry_condition": str(expiry_condition or "").strip(),
        "repo_scope": str(repo_scope or "").strip(),
        "target_ast_hash": str(target_ast_hash or "").strip(),
        "reason": str(reason or "").strip(),
        "expires_utc": eff_expires_utc,
        "hit_count": max(0, int(hit_count)),
        "prevented_count": max(0, int(prevented_count)),
        "override_count": max(0, int(override_count)),
        "firing_count": max(0, int(firing_count)),
        "last_seen_utc": str(last_seen_utc or "").strip() or created_utc,
        "e_value": eff_e_value,
        "quarantined": bool(quarantined),
        "mast_code": str(mast_code or "").strip(),
        "timestamp_utc": eff_timestamp_utc,
        "created_utc": created_utc,
        "created_ns": created_ns,
        "created_seq": created_seq,
    }
    if eff_advice:
        record["do_instead"] = eff_advice
    if eff_receipt_sha256:
        record["falsifying_receipt_sha256"] = eff_receipt_sha256
    if _is_nonempty_str(boundary_conditions):
        record["boundary_conditions"] = str(boundary_conditions).strip()
    if _is_nonempty_str(author):
        record["author"] = str(author).strip()
    if clean_supersedes:
        record["supersedes"] = clean_supersedes

    _append_jsonl_line_unlocked(gy_path, record)
    return record


def record_graveyard_scar(
    repo_root: str | pathlib.Path, *, summary: str = "", trust_tier: str = "receipt_verified",
    receipt_verified: bool | None = None, falsifying_receipt: str | list[str] | tuple[str, ...] = "",
    falsifying_receipt_sha256: str = "", owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None, valid_from: str = "", invalid_at: str | None = None,
    valid_to: str | None = None, superseded_by: str | None = None, supersedes: str = "",
    do_instead: str = "", boundary_conditions: str = "", author: str = "", scar_id: str = "",
    repo_scope: str = "", target_ast_hash: str = "", reason: str = "", expires_utc: str | None = None,
    e_value: float = 1.0, quarantined: bool = False, source: str = "manual",
    antibody_state: str = "", severity: str = "P1", symptom_pattern: str = "",
    trigger_matcher: dict[str, Any] | None = None, antibody_advice: str = "",
    repro_test_path: str = "", expiry_condition: str = "", hit_count: int = 1,
    prevented_count: int = 0, override_count: int = 0, firing_count: int = 0,
    last_seen_utc: str = "", timestamp_utc: str = "", mast_code: str = "", category: str = "",
    ttl_days: int | float | None = None, fingerprint: str = "",
    graveyard_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Validate and append a v2.0 bi-temporal scar record to `.ops/graveyard.jsonl`."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    with _GRAVEYARD_APPEND_LOCK, _graveyard_file_lock(_graveyard_lock_path(gy_path)):
        return _record_graveyard_scar_unlocked(
            gy_path, summary=summary, trust_tier=trust_tier, receipt_verified=receipt_verified,
            falsifying_receipt=falsifying_receipt, falsifying_receipt_sha256=falsifying_receipt_sha256,
            owned_globs=owned_globs, tags=tags, valid_from=valid_from, invalid_at=invalid_at,
            valid_to=valid_to, superseded_by=superseded_by, supersedes=supersedes,
            do_instead=do_instead, boundary_conditions=boundary_conditions, author=author,
            scar_id=scar_id, repo_scope=repo_scope, target_ast_hash=target_ast_hash, reason=reason,
            expires_utc=expires_utc, e_value=e_value, quarantined=quarantined, source=source,
            antibody_state=antibody_state, severity=severity, symptom_pattern=symptom_pattern,
            trigger_matcher=trigger_matcher, antibody_advice=antibody_advice,
            repro_test_path=repro_test_path, expiry_condition=expiry_condition, hit_count=hit_count,
            prevented_count=prevented_count, override_count=override_count, firing_count=firing_count,
            last_seen_utc=last_seen_utc, timestamp_utc=timestamp_utc, mast_code=mast_code,
            category=category, ttl_days=ttl_days, fingerprint=fingerprint, repo_root=repo_root,
        )
