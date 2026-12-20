"""Live Jev System-1 gates with dry-run defaults, anchored rubrics, and Brier logging.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.
Defaults to dry-run (zero network, zero key reads); pass ``--live`` (or
``live=True``) to query the API via ``scripts/jev_adapter.py``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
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
) -> dict[str, Any]:
    """Build a minimal sufficient evidence slice for System-1 evaluation."""
    bounded_diff = diff_chunk[:max(0, max_diff_chars)]
    bounded_contract = issue_contract[:max(0, max_contract_chars)]
    state: dict[str, Any] = {
        "task": str(task).strip(),
        "files": [str(f).replace("\\", "/") for f in files][:50],
    }
    if bounded_contract:
        state["issue_contract"] = bounded_contract
    if bounded_diff:
        state["diff_chunk"] = bounded_diff
        state["diff_truncated"] = len(diff_chunk) > len(bounded_diff)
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
        return {
            "gate": "pr_gate",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "state_digest": jev_adapter.compute_state_digest(state),
            "verdicts": heuristic,
            "needs_astra_sniper": heuristic["needs_astra_sniper"] >= 0.70,
            "has_secret_or_leak": heuristic["has_secret_or_leak"] >= 0.70,
        }

    decision = jev_adapter.ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        opener=transport,
    )
    invoked = decision.attempts > 0
    if decision.status != "ok" or decision.answer is None:
        return {
            "gate": "pr_gate",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "state_digest": decision.state_digest,
            "verdicts": heuristic,
            "needs_astra_sniper": heuristic["needs_astra_sniper"] >= 0.70,
            "has_secret_or_leak": heuristic["has_secret_or_leak"] >= 0.70,
        }

    answers = _extract_answer_map(decision.answer)
    verdicts = {
        "has_secret_or_leak": float(answers.get("has_secret_or_leak", {}).get("noul", heuristic["has_secret_or_leak"])),
        "matches_issue_contract": float(answers.get("matches_issue_contract", {}).get("noul", heuristic["matches_issue_contract"])),
        "slop_or_bloat_score": float(answers.get("slop_or_bloat_score", {}).get("score", heuristic["slop_or_bloat_score"])),
        "needs_astra_sniper": float(answers.get("needs_astra_sniper", {}).get("noul", heuristic["needs_astra_sniper"])),
    }
    return {
        "gate": "pr_gate",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "needs_astra_sniper": verdicts["needs_astra_sniper"] >= 0.70,
        "has_secret_or_leak": verdicts["has_secret_or_leak"] >= 0.70,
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
) -> dict[str, Any]:
    """Audit a DONE.json receipt payload (dry-run by default)."""
    state = build_evidence_slice(
        task="done_receipt_audit",
        receipts=done_payload,
    )
    questions = build_done_audit_questions()
    heuristic = _local_done_audit_heuristic(done_payload)

    if not live and transport is None:
        return {
            "gate": "done_audit",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "state_digest": jev_adapter.compute_state_digest(state),
            "verdicts": heuristic,
            "claims_match_receipts": heuristic["claims_match_receipts"] >= 0.70,
            "unit_only_claiming_live": heuristic["unit_only_claiming_live"] >= 0.70,
        }

    decision = jev_adapter.ask_pack(
        state,
        questions,
        model=model,
        base_url=base_url,
        opener=transport,
    )
    invoked = decision.attempts > 0
    if decision.status != "ok" or decision.answer is None:
        return {
            "gate": "done_audit",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "state_digest": decision.state_digest,
            "verdicts": heuristic,
            "claims_match_receipts": heuristic["claims_match_receipts"] >= 0.70,
            "unit_only_claiming_live": heuristic["unit_only_claiming_live"] >= 0.70,
        }

    answers = _extract_answer_map(decision.answer)
    verdicts = {
        "claims_match_receipts": float(answers.get("claims_match_receipts", {}).get("noul", heuristic["claims_match_receipts"])),
        "unit_only_claiming_live": float(answers.get("unit_only_claiming_live", {}).get("noul", heuristic["unit_only_claiming_live"])),
    }
    return {
        "gate": "done_audit",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "claims_match_receipts": verdicts["claims_match_receipts"] >= 0.70,
        "unit_only_claiming_live": verdicts["unit_only_claiming_live"] >= 0.70,
    }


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
