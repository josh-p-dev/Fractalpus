"""Live Jev System-1 gates with dry-run defaults, anchored rubrics, and Brier logging.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.
Defaults to dry-run (zero network, zero key reads); pass ``--live`` (or
``live=True``) to query the API via ``scripts/jev_adapter.py``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import fnmatch
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Callable

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import jev_adapter  # noqa: E402

DEFAULT_LEDGER_PATH = Path(".ops") / "routing_ledger.jsonl"
DEFAULT_INPUT_USD_PER_MTOK = 0.04


def estimate_usd_cost(
    input_tokens: int | None,
    *,
    usd_per_mtok: float = DEFAULT_INPUT_USD_PER_MTOK,
) -> float:
    """Deterministically estimate USD input cost for a Jev call."""
    if input_tokens is None or isinstance(input_tokens, bool) or input_tokens <= 0:
        return 0.0
    return round((int(input_tokens) / 1_000_000.0) * float(usd_per_mtok), 8)

VALID_EFFORT_TIERS: tuple[str, ...] = ("skip", "low", "medium", "high", "xhigh")
CONCRETE_CODEX_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
EFFORT_RANK: dict[str, int] = {"skip": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}
RISK_GLOBS: tuple[str, ...] = ("hooks/**", "*secret*", "*auth*", "scripts/org_bus*.py", "crates/**/arbiter.rs")
MECHANICAL_GLOBS: tuple[str, ...] = ("docs/**", "assets/*.svg", "README.md", "*.md")
_GEAR_MAX_EFFORT: dict[str, str] = {
    "eco": "medium",
    "cruise": "high",
    "high": "xhigh",
    "overdrive": "xhigh",
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:api_key|private_key|secret_key|password|token)\s*[:=]\s*['\"][^'\"]{8,}['\"]", re.IGNORECASE),
    re.compile(r"\b(?:sk|ghp|gho|xoxb|AIza)[-_A-Za-z0-9]{16,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_answer_map(answer_envelope: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize answers from either a dict map or a list of {id: ...} objects."""
    if not isinstance(answer_envelope, Mapping):
        return {}
    raw = answer_envelope.get("answers", answer_envelope)
    out: dict[str, Any] = {}
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            out[str(k)] = v
    elif isinstance(raw, list):
        for idx, item in enumerate(raw):
            if isinstance(item, Mapping):
                key = str(item.get("id", idx))
                out[key] = item
    return out


# ---------------------------------------------------------------------------
# 1. Context Assembly & Anchored Rubric Builder
# ---------------------------------------------------------------------------


def build_evidence_slice(
    *,
    task: str = "",
    files: Sequence[str] = (),
    diff_chunk: str = "",
    issue_contract: str = "",
    receipts: Mapping[str, Any] | None = None,
    max_diff_chars: int = 4000,
    max_contract_chars: int = 1200,
    max_files: int = 50,
) -> dict[str, Any]:
    """Build a minimal sufficient evidence slice for System-1 evaluation.

    Surfaces explicit truncation metadata for every bounded field so callers
    never experience silent drops.
    """
    diff_limit = max(0, int(max_diff_chars))
    contract_limit = max(0, int(max_contract_chars))
    files_limit = max(0, int(max_files))

    all_files = [str(f).replace("\\", "/") for f in files]
    bounded_files = all_files[:files_limit]
    files_omitted_count = max(0, len(all_files) - len(bounded_files))

    bounded_diff = diff_chunk[:diff_limit]
    diff_omitted_chars = max(0, len(diff_chunk) - len(bounded_diff))

    bounded_contract = issue_contract[:contract_limit]
    contract_omitted_chars = max(0, len(issue_contract) - len(bounded_contract))

    state: dict[str, Any] = {
        "task": str(task).strip(),
        "files": bounded_files,
        "files_truncated": files_omitted_count > 0,
        "files_omitted_count": files_omitted_count,
        "diff_truncated": diff_omitted_chars > 0,
        "diff_omitted_chars": diff_omitted_chars,
        "contract_truncated": contract_omitted_chars > 0,
        "contract_omitted_chars": contract_omitted_chars,
    }
    if bounded_contract:
        state["issue_contract"] = bounded_contract
    if bounded_diff:
        state["diff_chunk"] = bounded_diff
    if receipts is not None:
        state["receipts"] = dict(receipts)
    return state


def noul_question(qid: str, instructions: str) -> dict[str, Any]:
    """Build an anchored boolean-probability (noul) question."""
    return {"id": qid, "type": "noul", "instructions": instructions}


def choice_question(
    qid: str,
    instructions: str,
    criteria: Mapping[str, str],
) -> dict[str, Any]:
    """Build an anchored choice question with meaningful option names."""
    return {
        "id": qid,
        "type": "choice",
        "instructions": instructions,
        "criteria": {str(k): str(v) for k, v in criteria.items()},
    }


def score_question(
    qid: str,
    instructions: str,
    criteria: Sequence[str],
) -> dict[str, Any]:
    """Build an anchored ordinal score question."""
    return {
        "id": qid,
        "type": "score",
        "instructions": instructions,
        "criteria": [str(c) for c in criteria],
    }


def compose_gate_decision(
    *,
    companion_noul: float,
    choice_probabilities: Mapping[str, float] | None = None,
    score_probabilities: Mapping[str, float] | Sequence[float] | None = None,
    noul_high: float = 0.70,
    noul_low: float = 0.30,
    min_separation: float = 2.0,
    min_score_confidence: float = 0.60,
) -> dict[str, Any]:
    """Compose deterministic Python gate logic over raw Jev outputs.

    Pairs forced ``choice`` with a companion ``noul`` guard, top-to-second
    separation metric, and MAD confidence for ``score`` distributions.
    """
    noul_band = jev_adapter.check_companion_noul(companion_noul, high=noul_high, low=noul_low)
    escalate = noul_band == "uncertain"
    reasons: list[str] = []
    if noul_band == "uncertain":
        reasons.append("companion_noul_uncertain")

    p_max: float | None = None
    separation: float | None = None
    if choice_probabilities:
        p_max, separation = jev_adapter.choice_separation(choice_probabilities)
        if separation is not None and separation < min_separation:
            escalate = True
            reasons.append("low_choice_separation")

    mad_conf: float | None = None
    if score_probabilities is not None:
        mad_conf = jev_adapter.score_mad_confidence(score_probabilities)
        if mad_conf < min_score_confidence:
            escalate = True
            reasons.append("low_score_mad_confidence")

    return {
        "companion_noul": float(companion_noul),
        "companion_band": noul_band,
        "p_max": p_max,
        "separation": separation,
        "score_mad_confidence": mad_conf,
        "escalate": escalate,
        "reasons": reasons,
    }


def aggregate_chunk_scores(
    chunks: Sequence[Mapping[str, Any]],
    *,
    risk_keys: Sequence[str] = (),
    positive_keys: Sequence[str] = (),
) -> dict[str, float]:
    """Conservatively aggregate multi-chunk noul results.

    Uses ``max`` for risk checks and ``min`` for positive checks.
    """
    aggregated: dict[str, float] = {}
    for key in risk_keys:
        vals = [float(c[key]) for c in chunks if key in c and c[key] is not None]
        if vals:
            aggregated[key] = max(vals)
    for key in positive_keys:
        vals = [float(c[key]) for c in chunks if key in c and c[key] is not None]
        if vals:
            aggregated[key] = min(vals)
    return aggregated


# ---------------------------------------------------------------------------
# 2. Pre-CI / Pre-Astra PR Gate
# ---------------------------------------------------------------------------


def build_pr_gate_questions() -> list[dict[str, Any]]:
    """Return the anchored PR gate rubric."""
    return [
        noul_question(
            "has_secret_or_leak",
            "Does this diff expose any secret, API key, token, credential, or private path?",
        ),
        noul_question(
            "matches_issue_contract",
            "Does this diff strictly satisfy the stated issue contract without scope creep?",
        ),
        score_question(
            "slop_or_bloat_score",
            "Rate code slop/bloat from 0 (crisp minimal diff) to 4 (heavy bloat or dead code).",
            [
                "0: Minimal, crisp, targeted change.",
                "1: Mostly tight with minor verbosity.",
                "2: Moderate unnecessary code or repetition.",
                "3: Significant bloat or speculative abstraction.",
                "4: Severe slop, dead code, or unrequested rewrite.",
            ],
        ),
        noul_question(
            "needs_astra_sniper",
            "Does this diff warrant an independent read-only peer_sniper adversarial audit?",
        ),
    ]


def _local_pr_gate_heuristic(
    files: Sequence[str],
    diff_text: str,
) -> dict[str, Any]:
    """Offline fallback heuristic for the PR gate."""
    has_secret = any(p.search(diff_text) for p in _SECRET_PATTERNS)
    diff_lines = sum(
        1 for line in diff_text.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )
    risky_paths = any(
        token in f.lower().replace("\\", "/")
        for f in files
        for token in ("hooks/", "auth", "secret", "credential", "agents.md", "pcp/levels/")
    )
    slop_score = 0.0 if diff_lines <= 120 else (1.0 if diff_lines <= 350 else 2.5)
    return {
        "has_secret_or_leak": 0.95 if has_secret else 0.05,
        "matches_issue_contract": 0.80,
        "slop_or_bloat_score": slop_score,
        "needs_astra_sniper": 0.85 if (has_secret or risky_paths) else 0.20,
    }


def evaluate_pr_gate(
    *,
    files: Sequence[str],
    diff_text: str = "",
    issue_contract: str = "",
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str = jev_adapter.DEFAULT_MODEL,
    base_url: str = jev_adapter.DEFAULT_BASE_URL,
    ledger_path: str | Path | None = DEFAULT_LEDGER_PATH,
) -> dict[str, Any]:
    """Run the Pre-CI / Pre-Astra PR Gate (dry-run by default)."""
    state = build_evidence_slice(
        task="pre_ci_pr_gate",
        files=files,
        diff_chunk=diff_text,
        issue_contract=issue_contract,
    )
    questions = build_pr_gate_questions()
    heuristic = _local_pr_gate_heuristic(files, diff_text)

    if not live and transport is None:
        result = {
            "gate": "pr_gate",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "estimated_usd_cost": 0.0,
            "state_digest": jev_adapter.compute_state_digest(state),
            "verdicts": heuristic,
            "needs_astra_sniper": heuristic["needs_astra_sniper"] >= 0.70,
            "has_secret_or_leak": heuristic["has_secret_or_leak"] >= 0.70,
        }
        _append_routing_ledger_record(ledger_path, {
            "record_type": "jev_gate_call",
            "timestamp": _utc_now_iso(),
            "gate": "pr_gate",
            "mode": result["mode"],
            "jev_status": result["jev_status"],
            "input_tokens": result["input_tokens"],
            "latency_ms": result["latency_ms"],
            "estimated_usd_cost": result["estimated_usd_cost"],
            "model": model,
            "state_digest": result["state_digest"],
        })
        return result

    decision = jev_adapter.ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        opener=transport,
    )
    invoked = decision.attempts > 0
    usd_cost = estimate_usd_cost(decision.input_tokens)
    if decision.status != "ok" or decision.answer is None:
        result = {
            "gate": "pr_gate",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "estimated_usd_cost": usd_cost,
            "state_digest": decision.state_digest,
            "verdicts": heuristic,
            "needs_astra_sniper": heuristic["needs_astra_sniper"] >= 0.70,
            "has_secret_or_leak": heuristic["has_secret_or_leak"] >= 0.70,
        }
        _append_routing_ledger_record(ledger_path, {
            "record_type": "jev_gate_call",
            "timestamp": _utc_now_iso(),
            "gate": "pr_gate",
            "mode": result["mode"],
            "jev_status": result["jev_status"],
            "input_tokens": result["input_tokens"],
            "latency_ms": result["latency_ms"],
            "estimated_usd_cost": result["estimated_usd_cost"],
            "model": decision.answered_model or decision.requested_model,
            "state_digest": result["state_digest"],
        })
        return result

    answers = _extract_answer_map(decision.answer)
    verdicts = {
        "has_secret_or_leak": float(answers.get("has_secret_or_leak", {}).get("noul", heuristic["has_secret_or_leak"])),
        "matches_issue_contract": float(answers.get("matches_issue_contract", {}).get("noul", heuristic["matches_issue_contract"])),
        "slop_or_bloat_score": float(answers.get("slop_or_bloat_score", {}).get("score", heuristic["slop_or_bloat_score"])),
        "needs_astra_sniper": float(answers.get("needs_astra_sniper", {}).get("noul", heuristic["needs_astra_sniper"])),
    }
    result = {
        "gate": "pr_gate",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "estimated_usd_cost": usd_cost,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "needs_astra_sniper": verdicts["needs_astra_sniper"] >= 0.70,
        "has_secret_or_leak": verdicts["has_secret_or_leak"] >= 0.70,
    }
    _append_routing_ledger_record(ledger_path, {
        "record_type": "jev_gate_call",
        "timestamp": _utc_now_iso(),
        "gate": "pr_gate",
        "mode": result["mode"],
        "jev_status": result["jev_status"],
        "input_tokens": result["input_tokens"],
        "latency_ms": result["latency_ms"],
        "estimated_usd_cost": result["estimated_usd_cost"],
        "model": decision.answered_model or decision.requested_model,
        "state_digest": result["state_digest"],
    })
    return result


# ---------------------------------------------------------------------------
# 2b. Proportional Astra Effort Router
# ---------------------------------------------------------------------------


def _normalize_posix_path(path: str | Path) -> str:
    """Normalize a file path to forward-slash POSIX form without leading ``./``."""
    return str(path).replace("\\", "/").lstrip("./")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob pattern supporting ``**`` into a compiled regex."""
    i = 0
    n = len(pattern)
    parts: list[str] = ["^"]
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                    continue
                if i > 0 and pattern[i - 1] == "/":
                    # Replace trailing slash already added so ``hooks/**`` matches ``hooks`` or ``hooks/...``
                    if parts and parts[-1] == "/":
                        parts[-1] = "(?:/.*)?"
                    else:
                        parts.append(".*")
                    i += 2
                    continue
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(ch))
            i += 1
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE)


def match_glob(path: str, pattern: str) -> bool:
    """Match a POSIX path against a glob pattern supporting ``**`` and basename wildcards."""
    norm_path = _normalize_posix_path(path).lower()
    norm_pat = _normalize_posix_path(pattern).lower()
    if not norm_pat:
        return False
    if "/" not in norm_pat and "**" not in norm_pat:
        return fnmatch.fnmatchcase(norm_path, norm_pat)
    return _glob_to_regex(norm_pat).match(norm_path) is not None


def _count_diff_loc(diff_text: str) -> int:
    """Count added/removed content lines in a unified diff (excluding file headers)."""
    return sum(
        1
        for line in diff_text.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )


def _resolve_active_gear_safe(
    *,
    active_gear: str | None = None,
    cfg: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
) -> str:
    """Resolve active org gear read-only from ``gear_shifting``, falling back to ``cruise``."""
    if active_gear is not None and str(active_gear).strip():
        return str(active_gear).strip().lower()
    try:
        import gear_shifting  # type: ignore[import-not-found]

        if cfg is None:
            import config_loader  # type: ignore[import-not-found]

            cfg_dict = config_loader.load_config(Path(cwd) if cwd else Path.cwd())
        else:
            cfg_dict = dict(cfg)
        resolved = gear_shifting.resolve_gear(cfg_dict)
        gear_val = str(resolved.get("gear") or "cruise").strip().lower()
        return gear_val or "cruise"
    except Exception:
        return "cruise"


def _append_routing_ledger_record(
    ledger_path: str | Path | None,
    record: Mapping[str, Any],
) -> bool:
    """Append a compact routing receipt JSONL line; safe no-op on ``OSError``."""
    if ledger_path is None:
        return False
    target = Path(ledger_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(dict(record), allow_nan=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def resolve_proportional_sniper_effort(
    *,
    files: Sequence[str],
    diff_text: str = "",
    issue_contract: str = "",
    pass_index: int = 1,
    deterministic_green: bool = False,
    p0_rewrite: bool = False,
    active_gear: str | None = None,
    cfg: Mapping[str, Any] | None = None,
    cwd: str | Path | None = None,
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str = jev_adapter.DEFAULT_MODEL,
    base_url: str = jev_adapter.DEFAULT_BASE_URL,
    ledger_path: str | Path | None = DEFAULT_LEDGER_PATH,
    force_effort: str | None = None,
) -> dict[str, Any]:
    """Resolve proportional Codex effort for Astra peer_sniper from 5 System-1 signals.

    Signals:
      1. Jev calibrated PR-gate verdicts (``needs_astra_sniper``, ``has_secret_or_leak``,
         ``slop_or_bloat_score``) plus uncertainty band ``[0.35, 0.65]``.
      2. Blast radius & path class (``diff_loc``, ``file_count``, ``risk_hit``, ``mechanical_only``).
      3. Audit pass marginal-return decay (``pass_index >= 2``) and ``force_effort`` override.
      4. Pass 1 base effort tier mapping + read-only active org gear clamp.
      5. Compact routing ledger JSONL receipt (safe no-op on ``OSError``).
    """
    if force_effort is not None and force_effort not in CONCRETE_CODEX_EFFORTS:
        raise ValueError(
            f"Invalid force_effort {force_effort!r}; expected one of {CONCRETE_CODEX_EFFORTS}."
        )

    gear = _resolve_active_gear_safe(active_gear=active_gear, cfg=cfg, cwd=cwd)
    norm_files = [_normalize_posix_path(f) for f in files if str(f).strip()]
    file_count = len(norm_files)
    diff_loc = _count_diff_loc(diff_text)
    risk_hit = any(match_glob(p, g) for p in norm_files for g in RISK_GLOBS)
    mechanical_only = bool(norm_files) and not risk_hit and all(
        any(match_glob(p, g) for g in MECHANICAL_GLOBS) for p in norm_files
    )

    pr_result = evaluate_pr_gate(
        files=norm_files,
        diff_text=diff_text,
        issue_contract=issue_contract,
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        ledger_path=ledger_path,
    )
    verdicts = dict(pr_result.get("verdicts") or {})
    needs_astra = float(verdicts.get("needs_astra_sniper", 0.0))
    has_secret = float(verdicts.get("has_secret_or_leak", 0.0))
    slop_score = float(verdicts.get("slop_or_bloat_score", 0.0))
    uncertain_band = 0.35 <= needs_astra <= 0.65

    forced = False
    clamped_by_gear = False

    if force_effort is not None:
        base_effort = force_effort
        effort = force_effort
        should_invoke = True
        forced = True
        reason = "force_effort_override"
    elif pass_index >= 2 and deterministic_green and not p0_rewrite:
        base_effort = "skip"
        effort = "skip"
        should_invoke = False
        reason = "pass_decay_deterministic_green"
    else:
        if pass_index == 1 and (
            has_secret >= 0.70 or (needs_astra >= 0.90 and gear in {"high", "overdrive"})
        ):
            base_effort = "xhigh"
            reason = "pass1_xhigh_risk"
        elif (
            0.75 <= needs_astra < 0.90
            or risk_hit
            or (needs_astra >= 0.90 and gear not in {"high", "overdrive"})
        ):
            base_effort = "high"
            reason = "pass1_high_risk"
        elif mechanical_only and needs_astra < 0.30 and has_secret < 0.15:
            base_effort = "skip"
            reason = "mechanical_only_low_risk"
        elif (
            0.50 <= needs_astra < 0.75
            or (needs_astra < 0.50 and diff_loc > 80)
            or (uncertain_band and (slop_score >= 2.0 or file_count > 3))
        ):
            base_effort = "medium"
            reason = "pass1_medium_scope"
        else:
            base_effort = "low"
            reason = "pass1_low_default"

        effort = base_effort
        if pass_index >= 2 and p0_rewrite:
            cap = "medium" if has_secret >= 0.70 else "low"
            if EFFORT_RANK[effort] > EFFORT_RANK[cap]:
                effort = cap
            if effort == "skip":
                effort = cap
            reason = "pass_decay_p0_rewrite_cap"

        max_effort = _GEAR_MAX_EFFORT.get(gear, "high")
        if EFFORT_RANK[effort] > EFFORT_RANK[max_effort]:
            effort = max_effort
            clamped_by_gear = True

        should_invoke = True if (pass_index >= 2 and p0_rewrite) else (effort != "skip")

    ledger_record: dict[str, Any] = {
        "record_type": "astra_effort_route",
        "timestamp": _utc_now_iso(),
        "effort": effort,
        "base_effort": base_effort,
        "should_invoke": should_invoke,
        "active_gear": gear,
        "clamped_by_gear": clamped_by_gear,
        "pass_index": pass_index,
        "deterministic_green": bool(deterministic_green),
        "p0_rewrite": bool(p0_rewrite),
        "forced": forced,
        "reason": reason,
        "diff_loc": diff_loc,
        "file_count": file_count,
        "jev_status": pr_result.get("jev_status", "unavailable"),
        "input_tokens": pr_result.get("input_tokens"),
        "latency_ms": pr_result.get("latency_ms", 0),
        "estimated_usd_cost": pr_result.get("estimated_usd_cost", 0.0),
        "verdicts": verdicts,
    }
    ledger_written = _append_routing_ledger_record(ledger_path, ledger_record)

    return {
        "effort": effort,
        "base_effort": base_effort,
        "should_invoke": should_invoke,
        "active_gear": gear,
        "clamped_by_gear": clamped_by_gear,
        "pass_index": pass_index,
        "deterministic_green": bool(deterministic_green),
        "p0_rewrite": bool(p0_rewrite),
        "forced": forced,
        "reason": reason,
        "uncertain_band": uncertain_band,
        "risk_hit": risk_hit,
        "mechanical_only": mechanical_only,
        "diff_loc": diff_loc,
        "file_count": file_count,
        "jev_status": pr_result.get("jev_status", "unavailable"),
        "jev_invoked": bool(pr_result.get("jev_invoked", False)),
        "state_digest": pr_result.get("state_digest", ""),
        "verdicts": verdicts,
        "ledger_written": ledger_written,
    }


# ---------------------------------------------------------------------------
# 3. Anti-Slop DONE.json Receipt Auditor
# ---------------------------------------------------------------------------


def build_done_audit_questions() -> list[dict[str, Any]]:
    """Return the anchored DONE.json receipt auditor rubric."""
    return [
        noul_question(
            "claims_match_receipts",
            "Do all completion claims in DONE.json match the attached command/test receipts?",
        ),
        noul_question(
            "unit_only_claiming_live",
            "Does DONE.json claim live verification when only unit or mocked tests were run?",
        ),
    ]


def _local_done_audit_heuristic(done_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Offline fallback heuristic for DONE.json receipt auditing."""
    status = str(done_payload.get("status", "")).lower()
    has_receipt = bool(
        done_payload.get("pytest_exit_code") is not None
        or done_payload.get("live_smoke_receipt")
        or done_payload.get("verification_receipt")
        or done_payload.get("deliverable_path")
    )
    claims_live = bool(done_payload.get("live_verified") is True)
    has_live_receipt = bool(done_payload.get("live_smoke_receipt"))
    unit_only_claiming_live = claims_live and not has_live_receipt
    return {
        "claims_match_receipts": 0.85 if (status == "completed" and has_receipt) else 0.25,
        "unit_only_claiming_live": 0.90 if unit_only_claiming_live else 0.05,
    }


def audit_done_receipt(
    done_payload: Mapping[str, Any],
    *,
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str = jev_adapter.DEFAULT_MODEL,
    base_url: str = jev_adapter.DEFAULT_BASE_URL,
    ledger_path: str | Path | None = DEFAULT_LEDGER_PATH,
) -> dict[str, Any]:
    """Audit a DONE.json receipt payload (dry-run by default)."""
    state = build_evidence_slice(
        task="done_receipt_audit",
        receipts=done_payload,
    )
    questions = build_done_audit_questions()
    heuristic = _local_done_audit_heuristic(done_payload)

    if not live and transport is None:
        result = {
            "gate": "done_audit",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "estimated_usd_cost": 0.0,
            "state_digest": jev_adapter.compute_state_digest(state),
            "verdicts": heuristic,
            "claims_match_receipts": heuristic["claims_match_receipts"] >= 0.70,
            "unit_only_claiming_live": heuristic["unit_only_claiming_live"] >= 0.70,
        }
        _append_routing_ledger_record(ledger_path, {
            "record_type": "jev_gate_call",
            "timestamp": _utc_now_iso(),
            "gate": "done_audit",
            "mode": result["mode"],
            "jev_status": result["jev_status"],
            "input_tokens": result["input_tokens"],
            "latency_ms": result["latency_ms"],
            "estimated_usd_cost": result["estimated_usd_cost"],
            "model": model,
            "state_digest": result["state_digest"],
        })
        return result

    decision = jev_adapter.ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        opener=transport,
    )
    invoked = decision.attempts > 0
    usd_cost = estimate_usd_cost(decision.input_tokens)
    if decision.status != "ok" or decision.answer is None:
        result = {
            "gate": "done_audit",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "estimated_usd_cost": usd_cost,
            "state_digest": decision.state_digest,
            "verdicts": heuristic,
            "claims_match_receipts": heuristic["claims_match_receipts"] >= 0.70,
            "unit_only_claiming_live": heuristic["unit_only_claiming_live"] >= 0.70,
        }
        _append_routing_ledger_record(ledger_path, {
            "record_type": "jev_gate_call",
            "timestamp": _utc_now_iso(),
            "gate": "done_audit",
            "mode": result["mode"],
            "jev_status": result["jev_status"],
            "input_tokens": result["input_tokens"],
            "latency_ms": result["latency_ms"],
            "estimated_usd_cost": result["estimated_usd_cost"],
            "model": decision.answered_model or decision.requested_model,
            "state_digest": result["state_digest"],
        })
        return result

    answers = _extract_answer_map(decision.answer)
    verdicts = {
        "claims_match_receipts": float(answers.get("claims_match_receipts", {}).get("noul", heuristic["claims_match_receipts"])),
        "unit_only_claiming_live": float(answers.get("unit_only_claiming_live", {}).get("noul", heuristic["unit_only_claiming_live"])),
    }
    result = {
        "gate": "done_audit",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "estimated_usd_cost": usd_cost,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "claims_match_receipts": verdicts["claims_match_receipts"] >= 0.70,
        "unit_only_claiming_live": verdicts["unit_only_claiming_live"] >= 0.70,
    }
    _append_routing_ledger_record(ledger_path, {
        "record_type": "jev_gate_call",
        "timestamp": _utc_now_iso(),
        "gate": "done_audit",
        "mode": result["mode"],
        "jev_status": result["jev_status"],
        "input_tokens": result["input_tokens"],
        "latency_ms": result["latency_ms"],
        "estimated_usd_cost": result["estimated_usd_cost"],
        "model": decision.answered_model or decision.requested_model,
        "state_digest": result["state_digest"],
    })
    return result


# ---------------------------------------------------------------------------
# 4. Brier Calibration Logging
# ---------------------------------------------------------------------------


def compute_brier_score(predicted_prob: float, outcome: bool | int | float) -> float:
    """Compute squared Brier error ``(p - y)^2`` for a calibrated probability."""
    if isinstance(predicted_prob, bool) or not isinstance(predicted_prob, (int, float)):
        raise ValueError("predicted_prob must be numeric")
    if not math.isfinite(predicted_prob) or predicted_prob < 0.0 or predicted_prob > 1.0:
        raise ValueError("predicted_prob must be finite and in [0.0, 1.0]")
    y = 1.0 if bool(outcome) else 0.0 if isinstance(outcome, bool) else float(outcome)
    if not math.isfinite(y) or y < 0.0 or y > 1.0:
        raise ValueError("outcome must be boolean or in [0.0, 1.0]")
    return round((float(predicted_prob) - y) ** 2, 6)


def log_brier_calibration(
    ledger_path: str | Path | None,
    *,
    gate: str,
    question_id: str,
    predicted_prob: float,
    outcome: bool | int | float,
    model: str = jev_adapter.DEFAULT_MODEL,
    state_digest: str = "",
) -> dict[str, Any] | None:
    """Append a compact Brier calibration record to ``.ops/routing_ledger.jsonl``.

    Safe when offline or when the parent directory does not yet exist; returns
    ``None`` instead of raising on filesystem errors.
    """
    brier = compute_brier_score(predicted_prob, outcome)
    record: dict[str, Any] = {
        "timestamp": _utc_now_iso(),
        "record_type": "brier_calibration",
        "gate": str(gate),
        "question_id": str(question_id),
        "predicted_prob": round(float(predicted_prob), 6),
        "outcome": 1 if (bool(outcome) if isinstance(outcome, bool) else float(outcome) >= 0.5) else 0,
        "brier_score": brier,
        "model": str(model),
        "state_digest": str(state_digest),
    }
    target = Path(ledger_path) if ledger_path is not None else DEFAULT_LEDGER_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, allow_nan=False, sort_keys=True) + "\n")
        return record
    except OSError:
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Live Jev System-1 Gates (dry-run by default).")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Invoke the live Jev API (defaults to dry-run with zero network).",
    )
    parser.add_argument("--model", default=jev_adapter.DEFAULT_MODEL, help="Model identifier.")
    parser.add_argument("--base-url", default=jev_adapter.DEFAULT_BASE_URL, help="API base URL.")
    sub = parser.add_subparsers(dest="command")

    pr = sub.add_parser("pr-gate", help="Run Pre-CI / Pre-Astra PR gate.")
    pr.add_argument("--files", nargs="*", default=[], help="Changed file paths.")
    pr.add_argument("--diff-file", default="", help="Optional path to unified diff file.")
    pr.add_argument("--issue-contract", default="", help="Short issue contract summary.")

    done = sub.add_parser("audit-done", help="Audit a DONE.json file.")
    done.add_argument("--file", required=True, help="Path to DONE.json.")

    sub.add_parser("smoke", help="Run a minimal non-secret System-1 gate smoke check.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command == "pr-gate":
        diff_text = ""
        if args.diff_file:
            diff_text = Path(args.diff_file).read_text(encoding="utf-8-sig")
        result = evaluate_pr_gate(
            files=args.files,
            diff_text=diff_text,
            issue_contract=args.issue_contract,
            live=bool(args.live),
            model=args.model,
            base_url=args.base_url,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if (not args.live or result["jev_status"] == "ok") else 1

    if args.command == "audit-done":
        payload = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
        result = audit_done_receipt(
            payload,
            live=bool(args.live),
            model=args.model,
            base_url=args.base_url,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if (not args.live or result["jev_status"] == "ok") else 1

    # Default or "smoke"
    result = evaluate_pr_gate(
        files=["docs/JEV_SYSTEM1_GATES.md"],
        diff_text="+ Added concise System-1 gate documentation.\n",
        issue_contract="Smoke check for live Jev System-1 gate contract.",
        live=bool(args.live),
        model=args.model,
        base_url=args.base_url,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if (not args.live or result["jev_status"] == "ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
