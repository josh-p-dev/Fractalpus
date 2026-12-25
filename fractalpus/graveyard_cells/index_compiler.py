"""Atomic active-only graveyard scar index compiler and launch-brief query/formatter."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import pathlib
import time
from typing import Any, Sequence

from .file_lock import (
    DEFAULT_MAX_ACTIVE_SCARS,
    DEFAULT_MAX_INJECTED_CHARS,
    DEFAULT_MAX_INJECTED_SCARS,
    GRAVEYARD_INDEX_SCHEMA_VERSION,
    MAX_ANTIBODY_ADVICE_CHARS,
    SEVERITY_WEIGHTS,
    TREG_MAX_OVERRIDE_RATIO,
    TREG_MIN_FIRINGS,
    _GRAVEYARD_APPEND_LOCK,
    _TOKEN_SPLIT_RE,
    _TOKEN_STOPWORDS,
    _atomic_write_json,
    _collapse_ws,
    _globs_may_overlap,
    _graveyard_file_lock,
    _graveyard_lock_path,
    _has_invalid_receipt_sha256,
    _is_nonempty_str,
    _is_valid_sha256_digest,
    _parse_iso_utc,
    _truncate_text,
    _utc_now_iso,
)
from .scar_store import (
    _clean_owned_globs,
    _clean_tags,
    _extract_scar_id,
    _is_active_verified_scar,
    _materialize_graveyard_scars,
    _scar_sort_key,
    resolve_graveyard_index_path,
    resolve_graveyard_path,
)


# ---------------------------------------------------------------------------
# Index Compiler (<10ms Atomic Active-Only Index)
# ---------------------------------------------------------------------------

def _sha256_file(path: pathlib.Path) -> str:
    if not path.is_file():
        return f"sha256:{hashlib.sha256(b'').hexdigest()}"
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def _glob_prefix_key(glob_pat: str) -> str:
    norm = str(glob_pat or "").replace("\\", "/").strip().lower()
    if not norm:
        return ""
    for ch in ("*", "?", "["):
        idx = norm.find(ch)
        if idx >= 0:
            prefix = norm[:idx].rstrip("/")
            return prefix + "/" if prefix else "*"
    return norm


def _extract_tokens(scar: dict[str, Any]) -> list[str]:
    tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
    raw_parts: list[str] = []
    for sym in tm.get("symbols") or ():
        if isinstance(sym, str) and sym.strip():
            raw_parts.append(sym.strip().lower())
    for tag in scar.get("tags") or ():
        if isinstance(tag, str) and tag.strip():
            raw_parts.append(tag.strip().lower())
    symptom = str(scar.get("symptom_pattern") or scar.get("summary") or "").lower()
    for tok in _TOKEN_SPLIT_RE.split(symptom):
        if len(tok) >= 3 and tok not in _TOKEN_STOPWORDS and not tok.isdigit():
            raw_parts.append(tok)
    seen: set[str] = set()
    out: list[str] = []
    for part in raw_parts:
        if part not in seen:
            seen.add(part)
            out.append(part)
    return out[:24]


def _scar_utility(scar: dict[str, Any], *, now_dt: datetime) -> float:
    sev = str(scar.get("severity") or "P1").strip().upper()
    sev_w = SEVERITY_WEIGHTS.get(sev, 5.0)
    prevented = max(0, int(scar.get("prevented_count") or 0))
    hits = max(0, int(scar.get("hit_count") or 0))
    last_dt = _parse_iso_utc(scar.get("last_seen_utc") or scar.get("created_utc")) or now_dt
    age_days = max(0.0, (now_dt - last_dt).total_seconds() / 86400.0)
    return (sev_w + (2.0 * prevented) + hits) / (1.0 + (age_days / 30.0))


def _compile_graveyard_index_unlocked(
    gy_path: pathlib.Path,
    idx_path: pathlib.Path,
    *,
    max_active: int = DEFAULT_MAX_ACTIVE_SCARS,
    assert_under_ms: float | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    now_dt = _parse_iso_utc(now_utc) if _is_nonempty_str(now_utc) else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError(f"Invalid `now_utc` timestamp: {now_utc!r}")

    cap = max(0, int(max_active))
    materialized = _materialize_graveyard_scars(gy_path, now_dt=now_dt)
    invalid_receipt_ids: list[str] = []
    for s in materialized:
        if str(s.get("trust_tier") or "").strip().lower() != "receipt_verified":
            continue
        has_explicit_sha = "falsifying_receipt_sha256" in s and s["falsifying_receipt_sha256"] is not None
        if has_explicit_sha and not _is_valid_sha256_digest(s["falsifying_receipt_sha256"]):
            invalid_receipt_ids.append(_extract_scar_id(s))
            continue
        if _has_invalid_receipt_sha256(s):
            state = str(s.get("antibody_state") or "").strip().lower()
            status = str(s.get("status") or "").strip().lower()
            if (
                s.get("quarantined") is True
                or status in ("superseded", "quarantined", "expired", "hardened_by_test")
                or state in ("superseded", "expired", "hardened_by_test")
                or _is_nonempty_str(s.get("superseded_by"))
                or _is_nonempty_str(s.get("invalid_at"))
            ):
                continue
            raw_vt = s.get("valid_to") or s.get("expires_utc")
            if _is_nonempty_str(raw_vt):
                vt_dt = _parse_iso_utc(raw_vt)
                if vt_dt is not None and vt_dt <= now_dt:
                    continue
            firing = int(s.get("firing_count") or 0)
            overrides = int(s.get("override_count") or 0)
            if firing >= TREG_MIN_FIRINGS and (overrides / firing) > TREG_MAX_OVERRIDE_RATIO:
                continue
            invalid_receipt_ids.append(_extract_scar_id(s))

    active: list[dict[str, Any]] = [
        s for s in materialized if _is_active_verified_scar(s, now_dt=now_dt)
    ]

    evicted_ids: list[str] = []
    if len(active) > cap:
        from .promotion import _append_lifecycle_event_unlocked

        protected = [
            s for s in active
            if str(s.get("severity") or "").upper() == "P0" and int(s.get("prevented_count") or 0) > 0
        ]
        non_protected = [
            s for s in active
            if not (str(s.get("severity") or "").upper() == "P0" and int(s.get("prevented_count") or 0) > 0)
        ]
        non_protected.sort(key=lambda s: (_scar_utility(s, now_dt=now_dt), _scar_sort_key(s)))
        protected.sort(key=lambda s: (_scar_utility(s, now_dt=now_dt), _scar_sort_key(s)))
        evict_count = len(active) - cap
        evict_pool = non_protected + protected
        evicted = evict_pool[:evict_count]
        evicted_set = {_extract_scar_id(s) for s in evicted}
        evicted_ids = [_extract_scar_id(s) for s in evicted]
        active = [s for s in active if _extract_scar_id(s) not in evicted_set]
        for eid in evicted_ids:
            _append_lifecycle_event_unlocked(
                gy_path,
                event_kind="expire",
                target_id=eid,
                prefix="exp",
                fields={
                    "expiry_condition": "cap_200_eviction",
                    "valid_to": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                require_exists=False,
            )

    scars_map: dict[str, dict[str, Any]] = {}
    by_tool: dict[str, list[str]] = {}
    by_glob_prefix: dict[str, list[str]] = {}
    by_token: dict[str, list[str]] = {}
    regex_candidates: list[dict[str, str]] = []

    for scar in active:
        sid = _extract_scar_id(scar)
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        cmd_regex = str(tm.get("command_regex") or "").strip()
        advice = _truncate_text(
            str(
                scar.get("antibody_advice")
                or scar.get("do_instead")
                or scar.get("advice")
                or scar.get("symptom_pattern")
                or scar.get("summary")
                or ""
            ),
            MAX_ANTIBODY_ADVICE_CHARS,
        )
        scars_map[sid] = {
            "severity": str(scar.get("severity") or "P1").upper(),
            "source": str(scar.get("source") or "manual").lower(),
            "advice": advice,
            "antibody_advice": advice,
            "cmd_regex": cmd_regex,
            "regex": cmd_regex,
            "prevented_count": int(scar.get("prevented_count") or 0),
            "hit_count": int(scar.get("hit_count") or 0),
        }
        for tool in tm.get("tools") or ():
            if isinstance(tool, str) and tool.strip():
                tkey = tool.strip().lower()
                by_tool.setdefault(tkey, []).append(sid)
        globs = tm.get("file_globs") or scar.get("owned_globs") or ()
        for g in globs:
            if isinstance(g, str) and g.strip():
                pkey = _glob_prefix_key(g)
                if pkey:
                    by_glob_prefix.setdefault(pkey, []).append(sid)
        for tok in _extract_tokens(scar):
            by_token.setdefault(tok, []).append(sid)
        if cmd_regex:
            regex_candidates.append({"scar_id": sid, "cmd_regex": cmd_regex, "regex": cmd_regex})

    for m in (by_tool, by_glob_prefix, by_token):
        for k in list(m.keys()):
            m[k] = sorted(set(m[k]))

    build_ms = (time.perf_counter() - t0) * 1000.0
    index_obj: dict[str, Any] = {
        "schema_version": GRAVEYARD_INDEX_SCHEMA_VERSION,
        "source_jsonl_sha256": _sha256_file(gy_path),
        "built_utc": _utc_now_iso(),
        "active_count": len(scars_map),
        "max_active_cap": cap,
        "build_ms": round(build_ms, 3),
        "evicted_ids": evicted_ids,
        "invalid_receipt_ids": sorted(set(invalid_receipt_ids)),
        "scars": scars_map,
        "by_tool": dict(sorted(by_tool.items())),
        "by_glob_prefix": dict(sorted(by_glob_prefix.items())),
        "by_token": dict(sorted(by_token.items())),
        "regex_candidates": regex_candidates,
    }
    _atomic_write_json(idx_path, index_obj, indent=2)

    if assert_under_ms is not None and build_ms > float(assert_under_ms):
        raise TimeoutError(f"Index compile took {build_ms:.2f}ms > {assert_under_ms}ms")
    return index_obj


def compile_graveyard_index(
    repo_root: str | pathlib.Path,
    *,
    max_active: int = DEFAULT_MAX_ACTIVE_SCARS,
    assert_under_ms: float | None = None,
    graveyard_path: str | pathlib.Path | None = None,
    index_path: str | pathlib.Path | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Atomically compile active-only `.ops/graveyard_scars_index.json` (`<10ms`, `<200` active cap)."""
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    idx_path = resolve_graveyard_index_path(repo_root, index_path=index_path)
    with _GRAVEYARD_APPEND_LOCK:
        with _graveyard_file_lock(_graveyard_lock_path(gy_path)):
            return _compile_graveyard_index_unlocked(
                gy_path,
                idx_path,
                max_active=max_active,
                assert_under_ms=assert_under_ms,
                now_utc=now_utc,
            )


# ---------------------------------------------------------------------------
# Active Scar Query & Launch Brief Formatter
# ---------------------------------------------------------------------------

def _scar_match_score(
    scar: dict[str, Any],
    *,
    query_globs: list[str],
    query_tags: set[str],
) -> tuple[bool, int]:
    if not query_globs and not query_tags:
        return True, 0

    glob_hits = 0
    if query_globs:
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        raw_scar_globs = scar.get("owned_globs") or tm.get("file_globs")
        if isinstance(raw_scar_globs, list):
            for sg in raw_scar_globs:
                if not isinstance(sg, str) or not sg.strip():
                    continue
                try:
                    if any(_globs_may_overlap(sg, qg) for qg in query_globs):
                        glob_hits += 1
                except ValueError:
                    continue

    tag_hits = 0
    if query_tags:
        tm = scar.get("trigger_matcher") if isinstance(scar.get("trigger_matcher"), dict) else {}
        raw_scar_tags: list[str] = []
        if isinstance(scar.get("tags"), list):
            raw_scar_tags.extend(str(t) for t in scar["tags"] if isinstance(t, str))
        if isinstance(tm.get("symbols"), list):
            raw_scar_tags.extend(str(t) for t in tm["symbols"] if isinstance(t, str))
        scar_tags = {t.strip().lower() for t in raw_scar_tags if t.strip()}
        tag_hits = len(scar_tags & query_tags)

    matched = (glob_hits > 0) or (tag_hits > 0)
    return matched, (glob_hits * 2) + tag_hits


def query_active_scars(
    repo_root: str | pathlib.Path,
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    limit: int = DEFAULT_MAX_INJECTED_SCARS,
    *,
    now_utc: str | None = None,
    graveyard_path: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return active, receipt_verified scars matching `owned_globs` or `tags` (newest/best first)."""
    if _is_nonempty_str(now_utc):
        now_dt = _parse_iso_utc(now_utc)
        if now_dt is None:
            raise ValueError(f"Invalid `now_utc` timestamp: {now_utc!r}")
    else:
        now_dt = datetime.now(timezone.utc)

    if limit <= 0:
        return []

    query_globs = _clean_owned_globs(owned_globs)
    query_tags = {t.lower() for t in _clean_tags(tags)}
    gy_path = resolve_graveyard_path(repo_root, graveyard_path=graveyard_path)
    if not gy_path.is_file():
        return []

    ranked: list[tuple[tuple[int, float, int, int, str], dict[str, Any]]] = []
    for scar in _materialize_graveyard_scars(gy_path, now_dt=now_dt):
        if not _is_active_verified_scar(scar, now_dt=now_dt):
            continue
        matched, score = _scar_match_score(scar, query_globs=query_globs, query_tags=query_tags)
        if not matched:
            continue
        vf_ts, ns, seq, sid = _scar_sort_key(scar)
        ranked.append(((score, vf_ts, ns, seq, sid), scar))

    ranked.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in ranked[: int(limit)]]


def _format_receipt_preview(receipt: Any, max_len: int = 90) -> str:
    if isinstance(receipt, list):
        joined = "; ".join(str(x).strip() for x in receipt if isinstance(x, str) and str(x).strip())
        return _truncate_text(joined, max_len)
    return _truncate_text(str(receipt or ""), max_len)


def format_scars_for_launch(
    repo_root: str | pathlib.Path,
    owned_globs: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    max_scars: int = DEFAULT_MAX_INJECTED_SCARS,
    max_chars: int = DEFAULT_MAX_INJECTED_CHARS,
    *,
    graveyard_path: str | pathlib.Path | None = None,
) -> str:
    """Render `<= 3` active receipt-verified scars strictly `< max_chars` (default `< 800`) for launch briefs."""
    eff_max_scars = max(0, min(int(max_scars), DEFAULT_MAX_INJECTED_SCARS))
    eff_max_chars = int(max_chars)
    if eff_max_scars == 0 or eff_max_chars <= 1:
        return ""

    scars = query_active_scars(
        repo_root,
        owned_globs=owned_globs,
        tags=tags,
        limit=eff_max_scars,
        graveyard_path=graveyard_path,
    )
    if not scars:
        return ""

    budget = eff_max_chars - 1
    header = "## Relevant Graveyard Scars (receipt_verified)"
    if len(header) >= budget:
        return ""

    lines: list[str] = [header]
    used = len(header)
    per_scar_cap = max(1, (budget - used) // len(scars) - 1)

    for idx, scar in enumerate(scars):
        remaining = budget - used - 1
        if remaining < 16:
            break
        left = len(scars) - idx
        sid = _collapse_ws(_extract_scar_id(scar) or "scar")
        receipt_src = scar.get("falsifying_receipt") or scar.get("falsified_by") or ""
        receipt_str = _format_receipt_preview(receipt_src, max_len=80)
        do_instead = _collapse_ws(str(scar.get("do_instead") or scar.get("antibody_advice") or ""))
        prefix = f"- [{sid}] "
        suffix_parts: list[str] = []
        if do_instead:
            suffix_parts.append(f"Do instead: {_truncate_text(do_instead, 80)}")
        if receipt_str:
            suffix_parts.append(f"Receipt: {receipt_str}")
        suffix = f" ({'; '.join(suffix_parts)})" if suffix_parts else ""

        if left == 1:
            line_limit = remaining
        else:
            line_limit = min(remaining, max(per_scar_cap, (remaining - (left - 1)) // left))
        summary_text = str(scar.get("summary") or scar.get("symptom_pattern") or "")
        summary_budget = line_limit - len(prefix) - len(suffix)
        if summary_budget >= 20:
            line = prefix + _truncate_text(summary_text, summary_budget) + suffix
        else:
            core_budget = line_limit - len(prefix)
            if core_budget < 8:
                break
            line = prefix + _truncate_text(summary_text, core_budget)

        if used + 1 + len(line) > budget:
            fit = remaining - len(prefix)
            if fit < 8:
                break
            line = prefix + _truncate_text(summary_text, fit)
        lines.append(line)
        used += 1 + len(line)

    if len(lines) == 1:
        return ""
    out = "\n".join(lines)
    if len(out) >= eff_max_chars:
        out = out[: eff_max_chars - 1].rstrip()
    return out
