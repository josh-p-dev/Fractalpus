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
import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts.healer import _health_lock
from fractalpus.vitals.common import SEMVER_3_0_0

COMPILER_ABI_V2 = "smartscripts.v2"


def _default_current_version() -> str:
    try:
        from fractalpus import __version__ as _pkg_version

        ver = str(_pkg_version).strip()
        if ver:
            return ver
    except Exception:
        pass
    return SEMVER_3_0_0


DEFAULT_CURRENT_VERSION = _default_current_version()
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


_POINTER_SCHEMA_KEYS: frozenset[str] = frozenset({"active_version", "versions", "history"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_BOILERPLATE_TOKENS: frozenset[str] = frozenset(
    {
        "run",
        "task",
        "tool",
        "default",
        "settings",
        "setting",
        "command",
        "script",
        "step",
        "steps",
        "execute",
        "perform",
        "do",
        "action",
        "helper",
        "skill",
        "workflow",
        "general",
        "generic",
        "standard",
        "basic",
        "simple",
        "auto",
        "automatic",
        "handle",
        "process",
        "item",
        "data",
        "input",
        "output",
        "result",
        "value",
    }
)
_POLARITY_SWAPS: tuple[tuple[str, str], ...] = (
    ("always", "never"),
    ("enable", "disable"),
    ("enabled", "disabled"),
    ("allow", "deny"),
    ("allowed", "denied"),
    ("include", "exclude"),
    ("included", "excluded"),
    ("create", "delete"),
    ("created", "deleted"),
    ("start", "stop"),
    ("started", "stopped"),
    ("open", "close"),
    ("add", "remove"),
    ("push", "pull"),
    ("true", "false"),
)


class ActiveCASConflictError(RuntimeError):
    """Raised when active.json bytes/sha256 do not match the expected CAS state."""


def _normalize_expected_sha256(expected: bytes | bytearray | str | None) -> str | None:
    if expected is None:
        return None
    if isinstance(expected, (bytes, bytearray)):
        return hashlib.sha256(bytes(expected)).hexdigest()
    if isinstance(expected, str):
        norm = expected.strip().lower()
        if not _SHA256_HEX_RE.match(norm):
            raise ValueError(f"expected sha256 must be a 64-char hex string, got {expected!r}")
        return norm
    raise ValueError(f"expected must be bytes, bytearray, str, or None, got {type(expected).__name__}")


def promote_active_version_cas(
    skill_dir: str | Path,
    expected_active_bytes_or_sha256: bytes | bytearray | str | None,
    new_active_payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Atomically promote ``active.json`` using an ABA-safe raw-byte SHA-256 CAS."""
    if not isinstance(new_active_payload, Mapping):
        raise ValueError(f"new_active_payload must be a Mapping, got {type(new_active_payload).__name__}")
    expected_sha256 = _normalize_expected_sha256(expected_active_bytes_or_sha256)
    skill_path = Path(skill_dir)
    active_path = skill_path / "active.json"

    with _health_lock(skill_path):
        current_bytes = active_path.read_bytes() if active_path.is_file() else None
        prev_sha256 = hashlib.sha256(current_bytes).hexdigest() if current_bytes is not None else None

        if current_bytes is None:
            allow_create = expected_active_bytes_or_sha256 is None or expected_active_bytes_or_sha256 == b""
            if not allow_create:
                raise ActiveCASConflictError(
                    f"active.json does not exist in {skill_path}, expected sha256={expected_sha256}"
                )
        else:
            if expected_active_bytes_or_sha256 is None:
                raise ActiveCASConflictError(
                    f"active.json already exists in {skill_path} (sha256={prev_sha256}); create-only CAS failed"
                )
            if prev_sha256 != expected_sha256:
                raise ActiveCASConflictError(
                    f"active.json CAS conflict in {skill_path}: expected={expected_sha256}, actual={prev_sha256}"
                )

        new_bytes = (json.dumps(new_active_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        new_sha256 = hashlib.sha256(new_bytes).hexdigest()

        skill_path.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{active_path.name}.", suffix=".tmp", dir=str(skill_path))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(new_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, active_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return {
        "ok": True,
        "prev_sha256": prev_sha256,
        "new_sha256": new_sha256,
        "path": str(active_path),
    }


def _extract_skill_entry(entry: Any, *, fallback_id: str = "") -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise ValueError(f"skill entry must be a Mapping, got {type(entry).__name__}")
    return {
        "skill_id": str(entry.get("skill_id") or entry.get("id") or fallback_id),
        "description": str(entry.get("description") or ""),
        "steps": entry.get("steps"),
    }


def _extract_pointer_skill(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    active_version = data.get("active_version")
    if active_version is not None and (isinstance(active_version, bool) or not isinstance(active_version, (int, str))):
        raise ValueError(f"active_version must be int, str, or None, got {type(active_version).__name__}")
    skill_id = data.get("skill_id")
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError("active.json pointer schema requires a non-empty string 'skill_id'")
    return [
        {
            "skill_id": skill_id,
            "description": str(data.get("description") or ""),
            "steps": data.get("steps"),
        }
    ]


def _load_existing_skills(existing_skills: Any) -> list[dict[str, Any]]:
    if existing_skills is None:
        return []
    if isinstance(existing_skills, (str, Path)):
        base = Path(existing_skills)
        active_path = base / "active.json" if base.is_dir() else base
        if not active_path.is_file():
            return []
        try:
            data = json.loads(active_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"failed to load existing skills from {active_path}: {exc}") from exc

        if isinstance(data, dict):
            if "skills" in data:
                skills_val = data["skills"]
                if isinstance(skills_val, dict):
                    return [
                        _extract_skill_entry(meta, fallback_id=str(sid))
                        for sid, meta in skills_val.items()
                    ]
                if isinstance(skills_val, list):
                    return [_extract_skill_entry(entry) for entry in skills_val]
                raise ValueError(f"'skills' field must be dict or list, got {type(skills_val).__name__}")
            if any(k in data for k in _POINTER_SCHEMA_KEYS):
                return _extract_pointer_skill(data)
            if "skill_id" in data and "description" in data:
                return [dict(data)]
            return [
                _extract_skill_entry(meta, fallback_id=str(sid))
                for sid, meta in data.items()
            ]
        if isinstance(data, list):
            return [_extract_skill_entry(entry) for entry in data]
        raise ValueError(f"existing skills JSON top-level must be dict or list, got {type(data).__name__}")

    if isinstance(existing_skills, Mapping):
        if "skills" in existing_skills:
            skills_val = existing_skills["skills"]
            if isinstance(skills_val, Mapping):
                return [
                    _extract_skill_entry(meta, fallback_id=str(sid))
                    for sid, meta in skills_val.items()
                ]
            if isinstance(skills_val, list):
                return [_extract_skill_entry(entry) for entry in skills_val]
            raise ValueError(f"'skills' field must be Mapping or list, got {type(skills_val).__name__}")
        if any(k in existing_skills for k in _POINTER_SCHEMA_KEYS):
            return _extract_pointer_skill(existing_skills)
        if "skill_id" in existing_skills and "description" in existing_skills:
            return [dict(existing_skills)]
        out: list[dict[str, Any]] = []
        for sid, meta in existing_skills.items():
            if isinstance(meta, Mapping):
                out.append(_extract_skill_entry(meta, fallback_id=str(sid)))
            elif isinstance(meta, str):
                out.append({"skill_id": str(sid), "description": meta, "steps": None})
            else:
                raise ValueError(f"skill entry for {sid!r} must be Mapping or str, got {type(meta).__name__}")
        return out

    if isinstance(existing_skills, Sequence) and not isinstance(existing_skills, (str, bytes, bytearray)):
        return [_extract_skill_entry(entry) for entry in existing_skills]

    raise ValueError(f"unsupported existing_skills type: {type(existing_skills).__name__}")


def _try_jev_shadow_verify(
    candidate_id: str,
    candidate_description: str,
    flagged: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Optional fail-closed Jev semantic verification via hosted jev_adapter.ask_pack."""
    if not flagged:
        return False, None
    try:
        from fractalpus.smartscripts import miner

        ask_pack_fn, _err = miner._resolve_jev_ask_pack()
        if not callable(ask_pack_fn):
            return False, None
    except Exception:
        return False, None

    questions = [
        {
            "id": "shadow_collision",
            "type": "noul",
            "instructions": "Does the candidate skill functionally shadow or duplicate the existing skill?",
        }
    ]
    try:
        verified: list[dict[str, Any]] = []
        for item in flagged:
            state = {
                "candidate": {"skill_id": candidate_id, "description": candidate_description},
                "existing": {"skill_id": item["skill_id"], "score": item["score"]},
            }
            resp = ask_pack_fn(
                state,
                questions,
                caller_scope="smartscripts.shadow_check",
                timeout_s=10.0,
            )
            if isinstance(resp, Mapping):
                status = resp.get("status")
                answer = resp.get("answer")
                answers = resp.get("answers")
            else:
                status = getattr(resp, "status", None)
                answer = getattr(resp, "answer", None)
                answers = getattr(resp, "answers", None)

            if status not in (None, "ok", "OK", True):
                return False, None

            raw_val: Any = answer
            if isinstance(answers, Mapping) and "shadow_collision" in answers:
                raw_val = answers["shadow_collision"]
            elif isinstance(answer, Mapping) and "shadow_collision" in answer:
                raw_val = answer["shadow_collision"]

            if isinstance(raw_val, Mapping):
                if "value" in raw_val:
                    raw_val = raw_val["value"]
                elif "collision" in raw_val:
                    raw_val = raw_val["collision"]

            if isinstance(raw_val, bool):
                is_collision = raw_val
            elif isinstance(raw_val, str):
                low = raw_val.strip().lower()
                if low in ("yes", "true", "1", "collision"):
                    is_collision = True
                elif low in ("no", "false", "0", "none", "noul"):
                    is_collision = False
                else:
                    return False, None
            elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                is_collision = float(raw_val) >= 0.5
            else:
                return False, None

            if is_collision:
                verified.append(item)
        return True, verified
    except Exception:
        # Fail closed to deterministic lexical result
        return False, None


def _parse_non_negative_int(value: Any, name: str) -> tuple[int, str | None]:
    """Fail-closed parser for non-negative integer metrics (rejects bool/float/NaN/negative)."""
    if value is None:
        return 0, None
    if isinstance(value, bool):
        return 0, f"invalid_{name}:bool_rejected"
    if isinstance(value, int):
        if value < 0:
            return 0, f"invalid_{name}:negative({value})"
        return value, None
    return 0, f"invalid_{name}:expected_int_got_{type(value).__name__}"


def _parse_finite_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> tuple[float, str | None]:
    """Fail-closed parser for finite numeric metrics (rejects bool/NaN/Inf/out-of-range)."""
    if value is None:
        return 0.0, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0, f"invalid_{name}:expected_number_got_{type(value).__name__}"
    num = float(value)
    if not math.isfinite(num):
        return 0.0, f"invalid_{name}:non_finite({value!r})"
    if min_value is not None and num < min_value:
        return 0.0, f"invalid_{name}:below_min({num}<{min_value})"
    if max_value is not None and num > max_value:
        return 0.0, f"invalid_{name}:above_max({num}>{max_value})"
    return num, None


def _validate_threshold(threshold: Any) -> float:
    """Fail-closed validation for threshold values in [0.0, 1.0]."""
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise ValueError(f"threshold must be a finite number in [0.0, 1.0], got {threshold!r}")
    threshold_f = float(threshold)
    if not math.isfinite(threshold_f) or not (0.0 <= threshold_f <= 1.0):
        raise ValueError(f"threshold must be a finite number in [0.0, 1.0], got {threshold!r}")
    return threshold_f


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
    threshold_f = _validate_threshold(threshold)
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

        if score >= threshold_f:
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


def _emit_deopt_bailout(
    store_path: Path,
    skill_id: str,
    reason: str,
    current_version: str,
    *,
    failed_step_index: int | None = None,
    diagnostic_reason: str | None = None,
    missing_input_key: str | None = None,
) -> None:
    events_path = store_path / "events.jsonl"
    event: dict[str, Any] = {
        "event": "DEOPT_BAILOUT",
        "deopt_code": "SCHEMA_ABI_MISMATCH",
        "skill_id": skill_id,
        "reason": reason,
        "diagnostic_reason": diagnostic_reason or reason,
        "failed_step_index": failed_step_index,
        "current_version": current_version,
        "ts": _utc_now_iso(),
    }
    if missing_input_key is not None:
        event["missing_input_key"] = missing_input_key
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
    prev_bytes = active_path.read_bytes() if active_path.is_file() else None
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
        promote_active_version_cas(store_path, prev_bytes, active)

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

    live_pass_count, err = _parse_non_negative_int(meta.get("live_pass_count"), "live_pass_count")
    if err:
        blocking_reasons.append(err)
    distinct_sessions, err = _parse_non_negative_int(meta.get("distinct_sessions"), "distinct_sessions")
    if err:
        blocking_reasons.append(err)
    pass_rate, err = _parse_finite_float(
        meta.get("pass_rate"), "pass_rate", min_value=0.0, max_value=1.0
    )
    if err:
        blocking_reasons.append(err)
    consecutive_failures, err = _parse_non_negative_int(
        meta.get("consecutive_failures"), "consecutive_failures"
    )
    if err:
        blocking_reasons.append(err)
    tokens_saved_est, err = _parse_finite_float(
        meta.get("tokens_saved_est"), "tokens_saved_est", min_value=0.0
    )
    if err:
        blocking_reasons.append(err)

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

    health_state = str(meta.get("health_state") or "healthy").strip().lower()
    if health_state in {
        "degraded",
        "quarantined",
        "retired",
        "disabled",
        "inactive",
        "broken",
        "failed",
    }:
        blocking_reasons.append(f"unhealthy_state:{health_state}")
    if str(meta.get("last_deopt_code") or "").strip().upper() == "SCHEMA_ABI_MISMATCH":
        blocking_reasons.append("deopt_abi_mismatch")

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


# ---------------------------------------------------------------------------
# 4. Pre-Candidate Contract Freeze & Meaning-Sensitivity Probes
# ---------------------------------------------------------------------------


def _parse_utc_iso8601(ts: Any) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp string and normalize to UTC."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"timestamp must be a non-empty ISO-8601 string, got {ts!r}")
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp {ts!r}: {exc}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"timestamp must be timezone-aware: {ts!r}")
    return dt.astimezone(timezone.utc)


def validate_pre_candidate_contract_freeze(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Validate that a candidate evaluation contract was frozen before authoring."""
    if not isinstance(contract, Mapping):
        raise ValueError(f"contract must be a Mapping, got {type(contract).__name__}")

    errors: list[str] = []
    frozen_dt: datetime | None = None
    authored_dt: datetime | None = None

    try:
        frozen_dt = _parse_utc_iso8601(contract.get("frozen_at"))
    except ValueError as exc:
        errors.append(f"invalid_frozen_at:{exc}")

    try:
        authored_dt = _parse_utc_iso8601(contract.get("authored_at"))
    except ValueError as exc:
        errors.append(f"invalid_authored_at:{exc}")

    if frozen_dt is not None and authored_dt is not None and frozen_dt >= authored_dt:
        errors.append("frozen_at_not_before_authored_at")

    incumbent_wins_on_tie = contract.get("incumbent_wins_on_tie") is True
    if not incumbent_wins_on_tie:
        errors.append("incumbent_wins_on_tie_must_be_true")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "frozen_at": frozen_dt.isoformat().replace("+00:00", "Z") if frozen_dt is not None else None,
        "authored_at": authored_dt.isoformat().replace("+00:00", "Z") if authored_dt is not None else None,
        "incumbent_wins_on_tie": incumbent_wins_on_tie,
    }


def select_winner_incumbent_tiebreak(incumbent_score: float, candidate_score: float) -> str:
    """Strict incumbent-wins-on-tie selector (fails closed to incumbent on non-finite/bool)."""
    if (
        isinstance(incumbent_score, bool)
        or isinstance(candidate_score, bool)
        or not isinstance(incumbent_score, (int, float))
        or not isinstance(candidate_score, (int, float))
    ):
        return "incumbent"
    inc = float(incumbent_score)
    cand = float(candidate_score)
    if not (math.isfinite(inc) and math.isfinite(cand)):
        return "incumbent"
    return "candidate" if cand > inc else "incumbent"


def _flip_polarity(text: str) -> tuple[str, bool]:
    """Return a polarity-flipped variant of ``text`` and whether an explicit token flipped."""
    lower = text.lower()
    if re.search(r"\bnot\b", lower):
        flipped = re.sub(r"\bnot\s+", "", text, count=1, flags=re.IGNORECASE).strip()
        return flipped, True
    for a, b in _POLARITY_SWAPS:
        if re.search(rf"\b{re.escape(a)}\b", lower):
            return re.sub(rf"\b{re.escape(a)}\b", b, text, count=1, flags=re.IGNORECASE), True
        if re.search(rf"\b{re.escape(b)}\b", lower):
            return re.sub(rf"\b{re.escape(b)}\b", a, text, count=1, flags=re.IGNORECASE), True
    return f"do not {text}".strip(), False


def run_meaning_sensitivity_probes(
    candidate_description: str,
    *,
    reference_description: str | None = None,
    threshold: float = DEFAULT_SHADOW_THRESHOLD,
) -> dict[str, Any]:
    """Run 3 deterministic fail-closed meaning-sensitivity probes on a description."""
    _ = reference_description
    _validate_threshold(threshold)
    desc = str(candidate_description or "").strip()
    tokens = _tokenize(desc)
    probes: list[dict[str, Any]] = []

    # 1. Negation / polarity flip probe
    if not desc or not tokens:
        probes.append(
            {
                "probe": "negation_polarity_flip",
                "passed": False,
                "score": 0.0,
                "detail": "empty or tokenless description",
            }
        )
    else:
        flipped, explicit_flip = _flip_polarity(desc)
        delta = 1.0 - _seq_ratio(desc, flipped)
        passed = bool(flipped) and flipped.lower() != desc.lower() and delta > 0.0
        probes.append(
            {
                "probe": "negation_polarity_flip",
                "passed": passed,
                "score": round(delta, 4),
                "detail": "explicit_polarity_swap" if explicit_flip else "negation_prefix_applied",
            }
        )

    # 2. Target / argument swap probe
    distinct_tokens: list[str] = []
    for tok in tokens:
        if tok not in distinct_tokens:
            distinct_tokens.append(tok)
    if len(distinct_tokens) < 2:
        probes.append(
            {
                "probe": "target_argument_swap",
                "passed": False,
                "score": 0.0,
                "detail": "fewer than 2 distinct meaningful tokens",
            }
        )
    else:
        swapped_tokens = list(tokens)
        first_tok = distinct_tokens[0]
        last_tok = distinct_tokens[-1]
        first_idx = swapped_tokens.index(first_tok)
        last_idx = len(swapped_tokens) - 1 - swapped_tokens[::-1].index(last_tok)
        swapped_tokens[first_idx], swapped_tokens[last_idx] = swapped_tokens[last_idx], swapped_tokens[first_idx]
        orig_seq = " ".join(tokens)
        swap_seq = " ".join(swapped_tokens)
        delta = 1.0 - _seq_ratio(orig_seq, swap_seq)
        passed = orig_seq != swap_seq and delta > 0.0
        probes.append(
            {
                "probe": "target_argument_swap",
                "passed": passed,
                "score": round(delta, 4),
                "detail": f"swapped '{first_tok}' <-> '{last_tok}'",
            }
        )

    # 3. Empty / boilerplate invariance probe
    substantive = [t for t in tokens if t not in _BOILERPLATE_TOKENS]
    boilerplate = "run the task using tool with default settings"
    boilerplate_sim = max(_token_jaccard(desc, boilerplate), _seq_ratio(desc, boilerplate)) if desc else 1.0
    if not desc or not substantive:
        probes.append(
            {
                "probe": "empty_boilerplate_invariance",
                "passed": False,
                "score": 0.0,
                "detail": "empty or pure boilerplate description",
            }
        )
    else:
        distinction = max(0.0, 1.0 - boilerplate_sim)
        passed = len(substantive) >= 1 and boilerplate_sim < 0.75
        probes.append(
            {
                "probe": "empty_boilerplate_invariance",
                "passed": passed,
                "score": round(distinction, 4),
                "detail": f"substantive_tokens={len(substantive)}, boilerplate_sim={boilerplate_sim:.2f}",
            }
        )

    passed_count = sum(1 for p in probes if p["passed"])
    return {
        "ok": passed_count == len(probes),
        "probes": probes,
        "passed_count": passed_count,
        "total_count": len(probes),
    }


__all__ = [
    "COMPILER_ABI_V2",
    "DEFAULT_CURRENT_VERSION",
    "DEFAULT_SHADOW_THRESHOLD",
    "ActiveCASConflictError",
    "check_skill_shadowing",
    "promote_active_version_cas",
    "reverify_skills",
    "prepare_graduation",
    "validate_pre_candidate_contract_freeze",
    "select_winner_incumbent_tiebreak",
    "run_meaning_sensitivity_probes",
]
