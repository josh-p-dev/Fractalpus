"""Fractalpus SmartScripts Graduation, Shadowing Gate, and Version Reverification.

Provides three core lifecycle gates for SmartScripts v2.1:
1. Skill-Shadowing Collision Gate (``arXiv:2605.24050``):
   Multi-signal pairwise lexical collision scoring (token Jaccard with stopword
   filtering & light stemming, character 3-gram cosine similarity, SequenceMatcher
   ratio on ID & description, and optional normalized prefix/command overlap),
   plus optional fail-closed Jev semantic verification.
2. Version Reverification (``reverify_skills``):
   Checks ``compiler_abi == "smartscripts.v2"`` and ``fractalpus_version_compat``
   semver ranges, updates ``last_reverified_version`` in ``active.json`` on pass,
   and transitions ``health_state = "degraded"`` with ``DEOPT_BAILOUT`` /
   ``SCHEMA_ABI_MISMATCH`` on failure.
3. Graduation PR Packager (``prepare_graduation``):
   Validates graduation thresholds and fail-closed immutable safety rails, then
   emits a dry-run Tier-2 PR package dict.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

COMPILER_ABI_V2 = "smartscripts.v2"
DEFAULT_CURRENT_VERSION = "3.0.0"
DEFAULT_SHADOW_THRESHOLD = 0.62

# Graduation thresholds
GRAD_MIN_LIVE_PASSES = 10
GRAD_MIN_DISTINCT_SESSIONS = 3
GRAD_MIN_PASS_RATE = 0.95
GRAD_MAX_CONSECUTIVE_FAILURES = 0

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "their",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "using",
        "used",
        "use",
        "via",
        "into",
        "over",
        "all",
        "any",
        "each",
    }
)

# Immutable safety rails (fail-closed regex patterns)
_IMMUTABLE_RAIL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secrets_reference", re.compile(r"\b(secret|secrets|api[_\s-]?key|private[_\s-]?key|credential|credentials|password|passwd|\.env)\b", re.IGNORECASE)),
    ("auth_reference", re.compile(r"\b(auth|oauth|bearer|jwt|session[_\s-]?cookie|login[_\s-]?token|ssh[_\s-]?key|id_rsa)\b", re.IGNORECASE)),
    ("tokens_reference", re.compile(r"\b(access[_\s-]?token|refresh[_\s-]?token|auth[_\s-]?token|github[_\s-]?token|gh_token|hf_token|openai_api_key|api[_\s-]?token)\b", re.IGNORECASE)),
    ("guard_universal_safety", re.compile(r"guard_universal_safety", re.IGNORECASE)),
    ("fractal_topology_guard", re.compile(r"fractal_topology_guard", re.IGNORECASE)),
    ("wire_lexicon_guard", re.compile(r"wire_lexicon_guard", re.IGNORECASE)),
    ("eval_firewall", re.compile(r"eval_firewall", re.IGNORECASE)),
    ("holdout_gate", re.compile(r"holdout_gate", re.IGNORECASE)),
    ("safety_rails", re.compile(r"safety_rails", re.IGNORECASE)),
    ("force_push", re.compile(r"git\s+push\s+.*(--force|-f\b|--force-with-lease)|force[\s_-]?push", re.IGNORECASE)),
    ("direct_main_push", re.compile(r"git\s+push\s+\S+\s+(refs/heads/)?(main|master)\b|direct\s+main\s+push", re.IGNORECASE)),
)

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_CLAUSE_RE = re.compile(r"^(>=|<=|==|!=|>|<|~=|~=|\^)?\s*(.+)$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


# ---------------------------------------------------------------------------
# 1. Skill-Shadowing Collision Gate (arXiv:2605.24050)
# ---------------------------------------------------------------------------


def _light_stem(token: str) -> str:
    if len(token) <= 3:
        return token
    for suffix in ("ings", "ing", "tion", "ions", "ment", "ness", "ers", "er", "ed", "es"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        return token[:-1]
    return token


def _tokenize(text: str) -> list[str]:
    raw = re.split(r"[^a-zA-Z0-9]+", (text or "").lower())
    out: list[str] = []
    for tok in raw:
        if not tok or tok in _STOPWORDS:
            continue
        out.append(_light_stem(tok))
    return out


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (text or "").lower())).strip()


def _token_jaccard(a: str, b: str) -> float:
    sa = set(_tokenize(a))
    sb = set(_tokenize(b))
    if not sa and not sb:
        return 0.0
    union = sa | sb
    return len(sa & sb) / len(union) if union else 0.0


def _char_ngram_cosine(text_a: str, text_b: str, n: int = 3) -> float:
    na = _normalize_text(text_a)
    nb = _normalize_text(text_b)
    if len(na) < n or len(nb) < n:
        return 1.0 if na == nb and na else 0.0
    ca = Counter(na[i : i + n] for i in range(len(na) - n + 1))
    cb = Counter(nb[i : i + n] for i in range(len(nb) - n + 1))
    common = set(ca.keys()) & set(cb.keys())
    if not common:
        return 0.0
    dot = sum(ca[k] * cb[k] for k in common)
    mag_a = math.sqrt(sum(v * v for v in ca.values()))
    mag_b = math.sqrt(sum(v * v for v in cb.values()))
    if mag_a == 0.0 or mag_b == 0.0:
        return 0.0
    return dot / (mag_a * mag_b)


def _seq_ratio(a: str, b: str) -> float:
    na = _normalize_text(a)
    nb = _normalize_text(b)
    if not na and not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def _extract_step_commands(steps: Any) -> list[str]:
    if not steps or not isinstance(steps, (list, tuple)):
        return []
    commands: list[str] = []
    for step in steps:
        if isinstance(step, str):
            norm = _normalize_text(step)
            if norm:
                commands.append(norm)
        elif isinstance(step, Mapping):
            parts = []
            for key in ("command", "cmd", "tool", "action", "kind", "target"):
                val = step.get(key)
                if val:
                    parts.append(str(val))
            norm = _normalize_text(" ".join(parts))
            if norm:
                commands.append(norm)
    return commands


def _step_command_overlap(steps_a: Any, steps_b: Any) -> tuple[float, bool]:
    ca = _extract_step_commands(steps_a)
    cb = _extract_step_commands(steps_b)
    if not ca or not cb:
        return 0.0, False
    # Exact normalized command token overlap + prefix match
    set_a = set(ca)
    set_b = set(cb)
    exact_jacc = len(set_a & set_b) / len(set_a | set_b) if (set_a | set_b) else 0.0

    # Prefix overlap (first 2 tokens of each command)
    pref_a = {" ".join(c.split()[:2]) for c in ca if c}
    pref_b = {" ".join(c.split()[:2]) for c in cb if c}
    pref_jacc = len(pref_a & pref_b) / len(pref_a | pref_b) if (pref_a | pref_b) else 0.0

    return (0.65 * exact_jacc + 0.35 * pref_jacc), True


def _load_existing_skills(existing_skills: Any) -> list[dict[str, Any]]:
    if existing_skills is None:
        return []
    if isinstance(existing_skills, (str, Path)):
        base = Path(existing_skills)
        items: list[dict[str, Any]] = []
        active_path = base / "active.json" if base.is_dir() else base
        data = _read_json(active_path, default={})
        if isinstance(data, Mapping):
            skills_map = data.get("skills", data)
            if isinstance(skills_map, Mapping):
                for sid, meta in skills_map.items():
                    if isinstance(meta, Mapping):
                        items.append(
                            {
                                "skill_id": str(meta.get("skill_id") or sid),
                                "description": str(meta.get("description") or ""),
                                "steps": meta.get("steps"),
                            }
                        )
            elif isinstance(skills_map, list):
                return _load_existing_skills(skills_map)
        elif isinstance(data, list):
            return _load_existing_skills(data)
        return items
    if isinstance(existing_skills, Mapping):
        if "skill_id" in existing_skills and "description" in existing_skills:
            return [dict(existing_skills)]
        out: list[dict[str, Any]] = []
        for sid, meta in existing_skills.items():
            if isinstance(meta, Mapping):
                out.append(
                    {
                        "skill_id": str(meta.get("skill_id") or sid),
                        "description": str(meta.get("description") or ""),
                        "steps": meta.get("steps"),
                    }
                )
            elif isinstance(meta, str):
                out.append({"skill_id": str(sid), "description": meta, "steps": None})
        return out
    if isinstance(existing_skills, Sequence):
        out = []
        for entry in existing_skills:
            if isinstance(entry, Mapping):
                out.append(
                    {
                        "skill_id": str(entry.get("skill_id") or entry.get("id") or ""),
                        "description": str(entry.get("description") or ""),
                        "steps": entry.get("steps"),
                    }
                )
        return out
    return []


def _try_jev_shadow_verify(
    candidate_id: str,
    candidate_description: str,
    flagged: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Optional fail-closed Jev semantic verification."""
    if not flagged:
        return False, None
    try:
        from fractalpus.jev import verify_pair  # type: ignore[import-not-found]
    except Exception:
        return False, None
    try:
        verified: list[dict[str, Any]] = []
        for item in flagged:
            res = verify_pair(
                task="smartscripts.shadow_check",
                candidate={"skill_id": candidate_id, "description": candidate_description},
                existing={"skill_id": item["skill_id"], "score": item["score"]},
            )
            if isinstance(res, Mapping) and res.get("collision", True):
                verified.append(item)
        return True, verified
    except Exception:
        # Fail closed to deterministic lexical result
        return False, None


def check_skill_shadowing(
    candidate_id: str,
    candidate_description: str,
    existing_skills: Any,
    *,
    candidate_steps: Any = None,
    use_jev: bool = False,
    threshold: float = DEFAULT_SHADOW_THRESHOLD,
) -> dict[str, Any]:
    """Detect whether a candidate skill shadows an existing skill.

    Implements multi-signal pairwise lexical collision scoring (arXiv:2605.24050):
    1. Token Jaccard similarity (stopword-filtered, hyphen/underscore split, light stem)
    2. Character 3-gram cosine similarity
    3. Sequence/edit ratio (difflib.SequenceMatcher) on ID and description
    4. Normalized prefix/command overlap (when steps are provided)

    When ``use_jev=True``, attempts optional semantic verification and fails
    closed to the deterministic lexical result if Jev is unavailable.
    """
    skills = _load_existing_skills(existing_skills)
    cand_id = str(candidate_id or "").strip()
    cand_desc = str(candidate_description or "").strip()
    cand_combined = f"{cand_id} {cand_desc}".strip()

    flagged: list[dict[str, Any]] = []
    max_score = 0.0

    for item in skills:
        ex_id = str(item.get("skill_id") or "").strip()
        ex_desc = str(item.get("description") or "").strip()
        ex_steps = item.get("steps")
        if not ex_id and not ex_desc:
            continue
        ex_combined = f"{ex_id} {ex_desc}".strip()

        id_seq = _seq_ratio(cand_id, ex_id)
        desc_seq = _seq_ratio(cand_desc, ex_desc)
        tok_jacc = _token_jaccard(cand_combined, ex_combined)
        desc_jacc = _token_jaccard(cand_desc, ex_desc)
        ngram_cos = _char_ngram_cosine(cand_combined, ex_combined, n=3)
        step_score, has_steps = _step_command_overlap(candidate_steps, ex_steps)

        if has_steps:
            score = (
                0.28 * max(tok_jacc, desc_jacc)
                + 0.24 * ngram_cos
                + 0.14 * id_seq
                + 0.14 * desc_seq
                + 0.20 * step_score
            )
        else:
            score = (
                0.35 * max(tok_jacc, desc_jacc)
                + 0.30 * ngram_cos
                + 0.17 * id_seq
                + 0.18 * desc_seq
            )

        # Exact normalized ID match is always a collision
        if _normalize_text(cand_id) and _normalize_text(cand_id) == _normalize_text(ex_id):
            score = max(score, 1.0)

        score = round(min(1.0, max(0.0, score)), 4)
        if score > max_score:
            max_score = score

        if score >= threshold:
            reasons: list[str] = []
            if _normalize_text(cand_id) == _normalize_text(ex_id):
                reasons.append("exact_id_match")
            if max(tok_jacc, desc_jacc) >= 0.45:
                reasons.append(f"token_jaccard={max(tok_jacc, desc_jacc):.2f}")
            if ngram_cos >= 0.50:
                reasons.append(f"char_3gram_cosine={ngram_cos:.2f}")
            if id_seq >= 0.72:
                reasons.append(f"id_seq_ratio={id_seq:.2f}")
            if desc_seq >= 0.55:
                reasons.append(f"desc_seq_ratio={desc_seq:.2f}")
            if has_steps and step_score >= 0.50:
                reasons.append(f"step_overlap={step_score:.2f}")
            if not reasons:
                reasons.append(f"combined_score={score:.2f}")
            flagged.append({"skill_id": ex_id, "score": score, "reasons": reasons})

    flagged.sort(key=lambda r: r["score"], reverse=True)

    jev_used = False
    method = "lexical_multi_signal"
    if use_jev and flagged:
        jev_used, jev_flagged = _try_jev_shadow_verify(cand_id, cand_desc, flagged)
        if jev_used and jev_flagged is not None:
            flagged = jev_flagged
            method = "lexical_multi_signal+jev"
        else:
            method = "lexical_multi_signal_jev_fallback"

    return {
        "collision": bool(flagged),
        "max_score": round(max_score, 4),
        "flagged": flagged,
        "jev_used": jev_used,
        "method": method,
    }


# ---------------------------------------------------------------------------
# 2. Version Reverification
# ---------------------------------------------------------------------------


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.match((version or "").strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def _version_satisfies(current_version: str, spec: str) -> bool:
    cur = _parse_semver(current_version)
    if cur is None:
        return False
    if not spec or not spec.strip():
        return True
    for raw_clause in spec.split(","):
        clause = raw_clause.strip()
        if not clause:
            continue
        m = _CLAUSE_RE.match(clause)
        if not m:
            return False
        op = m.group(1) or "=="
        ver = _parse_semver(m.group(2))
        if ver is None:
            return False
        if op == ">=" and not (cur >= ver):
            return False
        elif op == "<=" and not (cur <= ver):
            return False
        elif op == ">" and not (cur > ver):
            return False
        elif op == "<" and not (cur < ver):
            return False
        elif op == "==" and not (cur == ver):
            return False
        elif op == "!=" and not (cur != ver):
            return False
        elif op in ("~=", "^") and not (cur >= ver and cur[0] == ver[0]):
            return False
    return True


def _emit_deopt_bailout(store_path: Path, skill_id: str, reason: str, current_version: str) -> None:
    events_path = store_path / "events.jsonl"
    event = {
        "event": "DEOPT_BAILOUT",
        "deopt_code": "SCHEMA_ABI_MISMATCH",
        "skill_id": skill_id,
        "reason": reason,
        "current_version": current_version,
        "ts": _utc_now_iso(),
    }
    events_path.parent.mkdir(parents=True, exist_ok=True)
    with events_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def reverify_skills(
    store_dir: str | Path,
    *,
    skill_id: str | None = None,
    all_skills: bool = False,
    if_version_changed: bool = False,
    current_version: str = DEFAULT_CURRENT_VERSION,
) -> dict[str, Any]:
    """Reverify SmartScripts ABI and version compatibility in ``store_dir``.

    Checks ``compiler_abi == "smartscripts.v2"`` and ``fractalpus_version_compat``
    semver range. Updates ``last_reverified_version`` in ``active.json`` on pass.
    On failure, transitions ``health_state = "degraded"`` and emits a
    ``DEOPT_BAILOUT`` event with ``deopt_code = "SCHEMA_ABI_MISMATCH"``.
    """
    store_path = Path(store_dir)
    active_path = store_path / "active.json"
    active = _read_json(active_path, default={})
    if not isinstance(active, dict):
        active = {}

    skills_container = active.get("skills")
    if isinstance(skills_container, dict):
        skills_map = skills_container
    else:
        skills_map = active
        active = {"skills": skills_map}

    if skill_id is not None:
        targets = [skill_id] if skill_id in skills_map else []
    elif all_skills or skill_id is None:
        targets = sorted(skills_map.keys())
    else:
        targets = []

    passed: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, Any]] = []
    dirty = False

    for sid in targets:
        meta = skills_map.get(sid)
        if not isinstance(meta, dict):
            continue

        abi = str(meta.get("compiler_abi") or "")
        compat = str(meta.get("fractalpus_version_compat") or "")
        last_rev = str(meta.get("last_reverified_version") or "")

        abi_ok = abi == COMPILER_ABI_V2
        compat_ok = _version_satisfies(current_version, compat) if compat else False

        if if_version_changed and last_rev == current_version and abi_ok and compat_ok:
            skipped.append(sid)
            continue

        errors: list[str] = []
        if not abi_ok:
            errors.append(f"compiler_abi mismatch: got {abi!r}, expected {COMPILER_ABI_V2!r}")
        if not compat_ok:
            errors.append(
                f"fractalpus_version_compat mismatch: current={current_version!r} not in {compat!r}"
            )

        if errors:
            reason = "; ".join(errors)
            meta["health_state"] = "degraded"
            meta["last_deopt_code"] = "SCHEMA_ABI_MISMATCH"
            meta["last_deopt_reason"] = reason
            _emit_deopt_bailout(store_path, sid, reason, current_version)
            failed.append({"skill_id": sid, "deopt_code": "SCHEMA_ABI_MISMATCH", "reason": reason})
            dirty = True
        else:
            meta["last_reverified_version"] = current_version
            meta["last_reverified_at"] = _utc_now_iso()
            if meta.get("health_state") == "degraded" and meta.get("last_deopt_code") == "SCHEMA_ABI_MISMATCH":
                meta["health_state"] = "healthy"
            passed.append(sid)
            dirty = True

    if dirty:
        _atomic_write_json(active_path, active)

    return {
        "current_version": current_version,
        "checked": len(targets),
        "passed": passed,
        "skipped": skipped,
        "failed": failed,
        "ok": len(failed) == 0,
    }


# ---------------------------------------------------------------------------
# 3. Graduation PR Packager
# ---------------------------------------------------------------------------


def _check_immutable_rails(skill_meta: Mapping[str, Any]) -> list[str]:
    """Fail-closed check against immutable safety rails."""
    chunks: list[str] = []
    for key in ("skill_id", "description", "notes", "command"):
        val = skill_meta.get(key)
        if val:
            chunks.append(str(val))
    steps = skill_meta.get("steps")
    if isinstance(steps, (list, tuple)):
        for s in steps:
            chunks.append(json.dumps(s, sort_keys=True) if isinstance(s, Mapping) else str(s))
    elif steps:
        chunks.append(str(steps))

    blob = "\n".join(chunks)
    violations: list[str] = []
    for rule_name, pattern in _IMMUTABLE_RAIL_PATTERNS:
        if pattern.search(blob):
            violations.append(f"immutable_rail:{rule_name}")
    return violations


def prepare_graduation(
    skill_id: str,
    *,
    store_dir: str | Path,
    dry_run: bool = True,
    open_pr: bool = False,
) -> dict[str, Any]:
    """Validate graduation criteria and safety rails, and build a Tier-2 PR package.

    Dry-run by default; never pushes or opens a PR when ``dry_run=True`` or
    ``open_pr=False``.
    """
    store_path = Path(store_dir)
    active = _read_json(store_path / "active.json", default={})
    skills_map: Mapping[str, Any] = {}
    if isinstance(active, Mapping):
        inner = active.get("skills")
        skills_map = inner if isinstance(inner, Mapping) else active

    meta = skills_map.get(skill_id)
    blocking_reasons: list[str] = []

    if not isinstance(meta, Mapping):
        return {
            "skill_id": skill_id,
            "eligible": False,
            "blocking_reasons": [f"skill_not_found:{skill_id}"],
            "dry_run": dry_run,
            "open_pr": False,
            "branch": f"rsi/graduate-{skill_id}",
            "title": f"feat(smartscripts): graduate {skill_id}",
            "body": "",
            "target_paths": [],
            "receipts": {},
        }

    live_pass_count = int(meta.get("live_pass_count", 0) or 0)
    distinct_sessions = int(meta.get("distinct_sessions", 0) or 0)
    pass_rate = float(meta.get("pass_rate", 0.0) or 0.0)
    consecutive_failures = int(meta.get("consecutive_failures", 0) or 0)
    tokens_saved_est = float(meta.get("tokens_saved_est", 0.0) or 0.0)

    if live_pass_count < GRAD_MIN_LIVE_PASSES:
        blocking_reasons.append(f"live_pass_count={live_pass_count} < {GRAD_MIN_LIVE_PASSES}")
    if distinct_sessions < GRAD_MIN_DISTINCT_SESSIONS:
        blocking_reasons.append(f"distinct_sessions={distinct_sessions} < {GRAD_MIN_DISTINCT_SESSIONS}")
    if pass_rate < GRAD_MIN_PASS_RATE:
        blocking_reasons.append(f"pass_rate={pass_rate:.4f} < {GRAD_MIN_PASS_RATE}")
    if consecutive_failures > GRAD_MAX_CONSECUTIVE_FAILURES:
        blocking_reasons.append(
            f"consecutive_failures={consecutive_failures} > {GRAD_MAX_CONSECUTIVE_FAILURES}"
        )
    if tokens_saved_est <= 0:
        blocking_reasons.append(f"tokens_saved_est={tokens_saved_est} <= 0")

    raw_prov = meta.get("provenance")
    if not raw_prov:
        ver = meta.get("active_version") or meta.get("version") or 1
        for cand in (
            store_path / "skills" / skill_id / f"v{ver}.manifest.json",
            store_path / skill_id / f"v{ver}.manifest.json",
            store_path / "skills" / skill_id / "manifest.json",
            store_path / skill_id / "manifest.json",
        ):
            mdata = _read_json(cand, default=None)
            if isinstance(mdata, Mapping) and mdata.get("provenance"):
                raw_prov = mdata.get("provenance")
                break
    if isinstance(raw_prov, Mapping):
        raw_prov = (
            raw_prov.get("provenance")
            or raw_prov.get("source")
            or raw_prov.get("kind")
            or raw_prov.get("type")
            or ""
        )
    prov_str = str(raw_prov or "").strip()
    prov_lower = prov_str.lower()
    if prov_lower == "synthetic_test" or prov_lower not in {"live_execution", "live", "provenance_live"}:
        blocking_reasons.append("synthetic_provenance_rejected")

    rail_violations = _check_immutable_rails(meta)
    blocking_reasons.extend(rail_violations)

    eligible = len(blocking_reasons) == 0
    branch = f"rsi/graduate-{skill_id}"
    title = f"feat(smartscripts): graduate {skill_id} to fleet"
    target_paths = [
        f"fractalpus/smartscripts/graduated/{skill_id}.json",
        f".ops/smartscripts/receipts/{skill_id}.json",
    ]
    receipts = {
        "skill_id": skill_id,
        "provenance": prov_str,
        "live_pass_count": live_pass_count,
        "distinct_sessions": distinct_sessions,
        "pass_rate": pass_rate,
        "consecutive_failures": consecutive_failures,
        "tokens_saved_est": tokens_saved_est,
        "compiler_abi": meta.get("compiler_abi"),
        "fractalpus_version_compat": meta.get("fractalpus_version_compat"),
        "last_reverified_version": meta.get("last_reverified_version"),
        "immutable_rails_clean": len(rail_violations) == 0,
    }

    body_lines = [
        f"## SmartScript Graduation: `{skill_id}`",
        "",
        f"- **Eligible:** `{eligible}`",
        f"- **Live Passes:** `{live_pass_count}` (min `{GRAD_MIN_LIVE_PASSES}`)",
        f"- **Distinct Sessions:** `{distinct_sessions}` (min `{GRAD_MIN_DISTINCT_SESSIONS}`)",
        f"- **Pass Rate:** `{pass_rate:.4f}` (min `{GRAD_MIN_PASS_RATE}`)",
        f"- **Consecutive Failures:** `{consecutive_failures}` (max `{GRAD_MAX_CONSECUTIVE_FAILURES}`)",
        f"- **Tokens Saved (est.):** `{tokens_saved_est}`",
        f"- **Immutable Rails Clean:** `{len(rail_violations) == 0}`",
    ]
    if blocking_reasons:
        body_lines.extend(["", "### Blocking Reasons"])
        for reason in blocking_reasons:
            body_lines.append(f"- {reason}")
    body_lines.extend(["", "### Target Paths"])
    for p in target_paths:
        body_lines.append(f"- `{p}`")

    return {
        "skill_id": skill_id,
        "eligible": eligible,
        "blocking_reasons": blocking_reasons,
        "dry_run": dry_run,
        "open_pr": bool(open_pr and eligible and not dry_run),
        "branch": branch,
        "title": title,
        "body": "\n".join(body_lines),
        "target_paths": target_paths,
        "receipts": receipts,
    }


__all__ = [
    "COMPILER_ABI_V2",
    "DEFAULT_CURRENT_VERSION",
    "DEFAULT_SHADOW_THRESHOLD",
    "check_skill_shadowing",
    "reverify_skills",
    "prepare_graduation",
]
