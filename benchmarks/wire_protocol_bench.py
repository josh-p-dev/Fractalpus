"""5-Arm Paired Benchmark for FractalWire (FWP) Agent Communications.

Arms:
  - B0: Natural-language Markdown prose (Gen 1 baseline)
  - B1: Compact JSON
  - C1: Static FractalWire (!FWP1 / !FWP1T, Gen 2)
  - C2: Evolving FractalWire + Conceptual Vocabulary (CodebookEvolver + ConceptRegistry, Gen 2.5)
  - C3: Shared-State Differential References (!FWP3 EvidenceGraph) + Gen-4 Event-Driven
        Zero-Token Message Elimination (EventSubscriptionBus)

Usage:
  python -m benchmarks.wire_protocol_bench --out-dir <dir> \
      [--corpus-paths <p1> <p2>] [--live-llm] [--model gemini-helium-low]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.wire_protocol import (
    CodebookEvolver,
    ConceptRegistry,
    EvidenceGraph,
    EventSubscriptionBus,
    Lexicon,
    LexiconRegistry,
    SidecarDecoderSentinel,
    SubscriptionRule,
    count_tokens,
    decode_delta_ref,
    decode_frame,
    default_concept_registry,
    default_lexicon_v1,
    encode_delta_ref,
    encode_frame,
)

DEFAULT_MODEL = "gemini-helium-low"
DEFAULT_POSTHOC_RETRY_RATE = 0.25
POSTHOC_REJECT_FEEDBACK_TOKENS = 42
MEASURED_BENEFIT_MIN_REDUCTION_PCT = 40.0
ALPHA = 0.05


@dataclass(frozen=True)
class EndToEndCostBreakdown:
    """Honest end-to-end token cost accounting for a communication arm."""

    codebook_prompt_overhead_tokens: int
    sender_output_tokens: int
    retry_tokens: int
    receiver_input_tokens: int
    sidecar_decode_tokens: int
    total_tokens: int
    break_even_messages: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "codebook_prompt_overhead_tokens": self.codebook_prompt_overhead_tokens,
            "sender_output_tokens": self.sender_output_tokens,
            "retry_tokens": self.retry_tokens,
            "receiver_input_tokens": self.receiver_input_tokens,
            "sidecar_decode_tokens": self.sidecar_decode_tokens,
            "total_tokens": self.total_tokens,
            "break_even_messages": self.break_even_messages,
        }


@dataclass(frozen=True)
class AccuracyStats:
    """Multi-hop extraction accuracy with Wilson 95% CI and two-proportion z-test vs B0."""

    correct: int
    total: int
    accuracy: float
    ci_low: float
    ci_high: float
    z_stat_vs_b0: float | None
    p_value_vs_b0: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "correct": self.correct,
            "total": self.total,
            "accuracy": round(self.accuracy, 4),
            "ci_low": round(self.ci_low, 4),
            "ci_high": round(self.ci_high, 4),
            "z_stat_vs_b0": round(self.z_stat_vs_b0, 4) if self.z_stat_vs_b0 is not None else None,
            "p_value_vs_b0": round(self.p_value_vs_b0, 6) if self.p_value_vs_b0 is not None else None,
        }


@dataclass(frozen=True)
class ArmResult:
    """Per-arm benchmark metrics covering both generation-time primed and post-hoc retry costs."""

    arm: str
    label: str
    total_tokens: int
    payload_only_tokens: int
    token_reduction_pct_vs_b0: float
    e2e_token_reduction_pct_vs_b0: float
    break_even_n: float | None
    roundtrip_fidelity: float
    encode_latency_ms: float
    decode_latency_ms: float
    multi_hop_accuracy: float
    accuracy_stats: AccuracyStats
    cost_primed: EndToEndCostBreakdown
    cost_posthoc_retry: EndToEndCostBreakdown
    e2e_reduction_posthoc_retry_pct_vs_b0: float
    zero_token_eliminated_messages: int
    verdict: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm,
            "label": self.label,
            "total_tokens": self.total_tokens,
            "payload_only_tokens": self.payload_only_tokens,
            "token_reduction_pct_vs_b0": round(self.token_reduction_pct_vs_b0, 2),
            "e2e_token_reduction_pct_vs_b0": round(self.e2e_token_reduction_pct_vs_b0, 2),
            "break_even_n": self.break_even_n,
            "roundtrip_fidelity": round(self.roundtrip_fidelity, 4),
            "encode_latency_ms": round(self.encode_latency_ms, 3),
            "decode_latency_ms": round(self.decode_latency_ms, 3),
            "multi_hop_accuracy": round(self.multi_hop_accuracy, 4),
            "accuracy_stats": self.accuracy_stats.to_dict(),
            "cost_primed": self.cost_primed.to_dict(),
            "cost_posthoc_retry": self.cost_posthoc_retry.to_dict(),
            "e2e_reduction_posthoc_retry_pct_vs_b0": round(
                self.e2e_reduction_posthoc_retry_pct_vs_b0, 2
            ),
            "zero_token_eliminated_messages": self.zero_token_eliminated_messages,
            "verdict": self.verdict,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class BenchmarkReport:
    """Complete 5-arm paired benchmark report."""

    schema_version: str
    generated_at_utc: str
    model: str
    live_llm_mode: bool
    live_llm_error: str | None
    tokenizer: str
    corpus_file_count: int
    corpus_basenames: list[str]
    message_count: int
    posthoc_retry_rate: float
    arms: dict[str, ArmResult]
    overall_summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at_utc": self.generated_at_utc,
            "model": self.model,
            "live_llm_mode": self.live_llm_mode,
            "live_llm_error": self.live_llm_error,
            "tokenizer": self.tokenizer,
            "corpus_file_count": self.corpus_file_count,
            "corpus_basenames": list(self.corpus_basenames),
            "message_count": self.message_count,
            "posthoc_retry_rate": self.posthoc_retry_rate,
            "arms": {k: v.to_dict() for k, v in self.arms.items()},
            "overall_summary": dict(self.overall_summary),
        }


def wilson_ci(correct: int, total: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Return the Wilson score 95% confidence interval (low, high) for a proportion."""
    if total <= 0:
        return (0.0, 0.0)
    correct = max(0, min(correct, total))
    p_hat = correct / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p_hat + z2 / (2.0 * total)) / denom
    half_width = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total)) / denom
    return (max(0.0, center - half_width), min(1.0, center + half_width))


def two_proportion_z_test(k1: int, n1: int, k2: int, n2: int) -> tuple[float, float]:
    """Two-sided two-proportion z-test returning (z_stat, p_value)."""
    if n1 <= 0 or n2 <= 0:
        return (0.0, 1.0)
    p1 = k1 / n1
    p2 = k2 / n2
    pooled = (k1 + k2) / (n1 + n2)
    variance = pooled * (1.0 - pooled) * (1.0 / n1 + 1.0 / n2)
    if variance <= 0.0:
        return (0.0, 1.0)
    z_stat = (p1 - p2) / math.sqrt(variance)
    # Two-sided p-value using complementary error function.
    p_value = math.erfc(abs(z_stat) / math.sqrt(2.0))
    return (z_stat, max(0.0, min(1.0, p_value)))


def compute_e2e_cost(
    codebook_prompt_overhead_tokens: int,
    sender_output_tokens: int,
    receiver_input_tokens: int,
    *,
    retry_tokens: int = 0,
    sidecar_decode_tokens: int = 0,
    baseline_per_msg_tokens: float = 0.0,
    message_count: int = 1,
) -> EndToEndCostBreakdown:
    """Compute honest end-to-end token total and break-even message count N*."""
    total_tokens = (
        codebook_prompt_overhead_tokens
        + sender_output_tokens
        + retry_tokens
        + receiver_input_tokens
        + sidecar_decode_tokens
    )
    break_even: float | None = None
    if message_count > 0 and baseline_per_msg_tokens > 0.0:
        variable_per_msg = (
            sender_output_tokens + retry_tokens + receiver_input_tokens + sidecar_decode_tokens
        ) / message_count
        savings_per_msg = baseline_per_msg_tokens - variable_per_msg
        if codebook_prompt_overhead_tokens == 0:
            break_even = 0.0 if savings_per_msg >= 0.0 else None
        elif savings_per_msg > 0.0:
            break_even = round(codebook_prompt_overhead_tokens / savings_per_msg, 2)
        else:
            break_even = None
    return EndToEndCostBreakdown(
        codebook_prompt_overhead_tokens=codebook_prompt_overhead_tokens,
        sender_output_tokens=sender_output_tokens,
        retry_tokens=retry_tokens,
        receiver_input_tokens=receiver_input_tokens,
        sidecar_decode_tokens=sidecar_decode_tokens,
        total_tokens=total_tokens,
        break_even_messages=break_even,
    )


def determine_verdict(
    e2e_token_reduction_pct_vs_b0: float,
    accuracy: float,
    b0_accuracy: float,
    p_value_vs_b0: float | None,
    *,
    is_baseline: bool = False,
) -> str:
    """Apply the honest benchmark verdict rule against B0."""
    if is_baseline:
        return "BASELINE"
    sig_accuracy_drop = (
        accuracy < b0_accuracy and p_value_vs_b0 is not None and p_value_vs_b0 < ALPHA
    )
    if e2e_token_reduction_pct_vs_b0 < 0.0 or sig_accuracy_drop:
        return "NEGATIVE"
    if e2e_token_reduction_pct_vs_b0 >= MEASURED_BENEFIT_MIN_REDUCTION_PCT:
        return "MEASURED_BENEFIT"
    return "INCONCLUSIVE"


def _build_default_scenarios() -> list[dict[str, Any]]:
    """Build deterministic multi-hop agent coordination scenarios."""
    raw = [
        {
            "msg_id": "M01",
            "msg_type": "DONE",
            "entity_id": "447",
            "status": "in_review",
            "pr": 451,
            "sha": "9f3a1c2",
            "tests_passed": 42,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/wire_protocol.py",
            "next": "merge_pr",
            "note": "wire_protocol core implemented with deterministic codecs",
        },
        {
            "msg_id": "M02",
            "msg_type": "HANDOFF",
            "entity_id": "447",
            "status": "in_progress",
            "pr": 451,
            "sha": "9f3a1c2",
            "tests_passed": 38,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": False,
            "event_eliminable": False,
            "file": "hooks/wire_lexicon_guard.py",
            "next": "run_pytest",
            "note": "lexicon guard hook ready for audit mode validation",
        },
        {
            "msg_id": "M03",
            "msg_type": "DONE",
            "entity_id": "422",
            "status": "completed",
            "pr": 438,
            "sha": "a7b4d90",
            "tests_passed": 64,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/cli.py",
            "next": "close_issue",
            "note": "status rollup verified against remote branch head",
        },
        {
            "msg_id": "M04",
            "msg_type": "BLOCKED",
            "entity_id": "418",
            "status": "blocked",
            "pr": 442,
            "sha": "c3e1f84",
            "tests_passed": 19,
            "tests_failed": 2,
            "ci": "red",
            "astra_p0_p1": 1,
            "strict_done": False,
            "event_eliminable": False,
            "file": "fractalpus/cockpit.py",
            "next": "fix_sse_stream",
            "note": "sse reconnect test failing on stale receipt drift check",
        },
        {
            "msg_id": "M05",
            "msg_type": "REVIEW",
            "entity_id": "430",
            "status": "in_review",
            "pr": 445,
            "sha": "e2d0b17",
            "tests_passed": 51,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/board.py",
            "next": "merge_pr",
            "note": "board label sync verified on sub-issue graph",
        },
        {
            "msg_id": "M06",
            "msg_type": "ALERT",
            "entity_id": "451",
            "status": "blocked",
            "pr": 451,
            "sha": "1b8c4e0",
            "tests_passed": 40,
            "tests_failed": 1,
            "ci": "red",
            "astra_p0_p1": 1,
            "strict_done": False,
            "event_eliminable": False,
            "file": "fractalpus/wire_protocol.py",
            "next": "fix_token_guard",
            "note": "premature closure risk detected while tests_failed nonzero",
        },
        {
            "msg_id": "M07",
            "msg_type": "DONE",
            "entity_id": "455",
            "status": "completed",
            "pr": 459,
            "sha": "d4f9a21",
            "tests_passed": 28,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/pcp.py",
            "next": "close_issue",
            "note": "pcp layer pinning verified with deterministic checksum",
        },
        {
            "msg_id": "M08",
            "msg_type": "HANDOFF",
            "entity_id": "447",
            "status": "in_progress",
            "pr": 451,
            "sha": "9f3a1c2",
            "tests_passed": 42,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": False,
            "event_eliminable": False,
            "file": "benchmarks/wire_protocol_bench.py",
            "next": "run_bench",
            "note": "paired five arm benchmark ready for offline calibration",
        },
        {
            "msg_id": "M09",
            "msg_type": "DONE",
            "entity_id": "460",
            "status": "in_review",
            "pr": 462,
            "sha": "7a2e6c8",
            "tests_passed": 33,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/shift.py",
            "next": "merge_pr",
            "note": "shift handoff snapshot verified across restart boundary",
        },
        {
            "msg_id": "M10",
            "msg_type": "REVIEW",
            "entity_id": "418",
            "status": "in_review",
            "pr": 442,
            "sha": "f81c3a5",
            "tests_passed": 24,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/cockpit.py",
            "next": "merge_pr",
            "note": "cockpit sse alert feed passes all unit assertions",
        },
        {
            "msg_id": "M11",
            "msg_type": "HANDOFF",
            "entity_id": "422",
            "status": "in_progress",
            "pr": 438,
            "sha": "a7b4d90",
            "tests_passed": 60,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": False,
            "event_eliminable": False,
            "file": "fractalpus/cli.py",
            "next": "verify_docs",
            "note": "cli subcommand help output synced with schema contract",
        },
        {
            "msg_id": "M12",
            "msg_type": "DONE",
            "entity_id": "466",
            "status": "completed",
            "pr": 468,
            "sha": "4c9b7e1",
            "tests_passed": 17,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/models.py",
            "next": "close_issue",
            "note": "model tier validation enforces banned model list strictly",
        },
        {
            "msg_id": "M13",
            "msg_type": "BLOCKED",
            "entity_id": "470",
            "status": "blocked",
            "pr": 471,
            "sha": "0d5e2f9",
            "tests_passed": 11,
            "tests_failed": 3,
            "ci": "red",
            "astra_p0_p1": 1,
            "strict_done": False,
            "event_eliminable": False,
            "file": "fractalpus/rsi.py",
            "next": "triage_failures",
            "note": "rsi loop metric parser tripped on missing expiry field",
        },
        {
            "msg_id": "M14",
            "msg_type": "DONE",
            "entity_id": "447",
            "status": "completed",
            "pr": 451,
            "sha": "9f3a1c2",
            "tests_passed": 45,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "docs/fractalwire_agent_comms.md",
            "next": "close_issue",
            "note": "documentation updated with honest end to end token table",
        },
        {
            "msg_id": "M15",
            "msg_type": "REVIEW",
            "entity_id": "455",
            "status": "in_review",
            "pr": 459,
            "sha": "d4f9a21",
            "tests_passed": 28,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": True,
            "event_eliminable": True,
            "file": "fractalpus/pcp.py",
            "next": "merge_pr",
            "note": "pcp post compaction prompt matches frozen contract",
        },
        {
            "msg_id": "M16",
            "msg_type": "HANDOFF",
            "entity_id": "430",
            "status": "in_progress",
            "pr": 445,
            "sha": "e2d0b17",
            "tests_passed": 49,
            "tests_failed": 0,
            "ci": "green",
            "astra_p0_p1": 0,
            "strict_done": False,
            "event_eliminable": False,
            "file": "fractalpus/board.py",
            "next": "sync_labels",
            "note": "issue hierarchy ready for automated status check pass",
        },
    ]

    scenarios: list[dict[str, Any]] = []
    for item in raw:
        payload = {
            "issue": int(item["entity_id"]),
            "status": item["status"],
            "pr": item["pr"],
            "sha": item["sha"],
            "tests_passed": item["tests_passed"],
            "tests_failed": item["tests_failed"],
            "files": item["file"],
            "next": item["next"],
            "msg": item["note"],
        }
        prose = (
            f"### Status Update — {item['msg_type']} for Issue #{item['entity_id']}\n\n"
            f"I have completed this update on pull request #{item['pr']} at commit "
            f"`{item['sha']}` touching `{item['file']}`. The current status is "
            f"**{item['status']}** with CI **{item['ci']}**. Test verification "
            f"recorded {item['tests_passed']} tests passed and {item['tests_failed']} "
            f"tests failed. Context: {item['note']}. "
            f"Recommended next step: `{item['next']}`."
        )
        scenarios.append(
            {
                **item,
                "payload": payload,
                "prose": prose,
                "expected_state": {
                    "issue": int(item["entity_id"]),
                    "status": item["status"],
                    "pr": item["pr"],
                    "sha": item["sha"],
                    "tests_passed": item["tests_passed"],
                    "tests_failed": item["tests_failed"],
                },
                "transition_delta": {
                    "status": item["status"],
                    "pr": item["pr"],
                    "sha": item["sha"],
                    "tests_passed": item["tests_passed"],
                    "tests_failed": item["tests_failed"],
                    "files": item["file"],
                    "next": item["next"],
                    "msg": item["note"],
                    "ci": item["ci"].upper(),
                    "astra_p0_p1": item["astra_p0_p1"],
                    "strict_done": item["strict_done"],
                },
            }
        )
    return scenarios


def _compact_codebook_prompt(lexicon: Lexicon, *, include_concepts: bool = False) -> str:
    """Compact prompt schema string whose token count is honestly charged to C1/C2."""
    aliases = " ".join(f"{k}={v}" for k, v in sorted(lexicon.field_aliases.items()))
    enums = " ".join(f"{k}={v}" for k, v in sorted(lexicon.enum_codes.items()))
    macros = " ".join(f"{k}={v}" for k, v in sorted(lexicon.macros.items()))
    parts = [
        f"FWP1 v{lexicon.version}@{lexicon.short_hash}: !FWP1@hash|TYPE|k=v;...",
        f"K:{aliases}",
        f"E:{enums}",
    ]
    if macros:
        parts.append(f"M:{macros}")
    if include_concepts:
        parts.append("C:STALE_RECEIPT_DRIFT,PREMATURE_CLOSURE,SCHEMA_COPY_TRAP")
    return "\n".join(parts)


def _compact_fwp3_prompt() -> str:
    """Compact shared-state differential reference prompt schema charged to C3."""
    return (
        "FWP3: !FWP3|TYPE @id Δrev (resolve from EvidenceGraph); "
        "standing EventSubscriptionBus rules fire with 0 LLM tokens."
    )


def _extract_state_from_prose(prose: str) -> dict[str, Any]:
    """Deterministic multi-hop state extractor for natural-language Markdown prose (B0)."""
    out: dict[str, Any] = {}
    m_issue = re.search(r"Issue #(\d+)", prose)
    if m_issue:
        out["issue"] = int(m_issue.group(1))
    m_pr = re.search(r"pull request #(\d+)", prose)
    if m_pr:
        out["pr"] = int(m_pr.group(1))
    m_sha = re.search(r"commit `([0-9a-f]+)`", prose)
    if m_sha:
        out["sha"] = m_sha.group(1)
    m_status = re.search(r"current status is \*\*([a-z_]+)\*\*", prose)
    if m_status:
        out["status"] = m_status.group(1)
    m_pass = re.search(r"recorded (\d+) tests passed", prose)
    if m_pass:
        out["tests_passed"] = int(m_pass.group(1))
    m_fail = re.search(r"and (\d+) tests failed", prose)
    if m_fail:
        out["tests_failed"] = int(m_fail.group(1))
    return out


def _state_matches(extracted: dict[str, Any], expected: dict[str, Any]) -> bool:
    return all(extracted.get(k) == v for k, v in expected.items())


def _detect_tokenizer_name() -> str:
    try:
        import tiktoken  # noqa: F401

        return "tiktoken:cl100k_base"
    except Exception:
        return "calibrated_subword_fallback"


def _run_live_llm_probe(
    scenarios: list[dict[str, Any]],
    model: str,
) -> tuple[bool, str | None, dict[str, tuple[int, int]] | None]:
    """Optionally run live Gemini multi-hop extraction accuracy trials when GEMINI_API_KEY is set."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return (False, "GEMINI_API_KEY not set; using deterministic offline evaluator", None)
    try:
        from google import genai  # type: ignore[import-not-found]
    except Exception as exc:
        return (False, f"google.genai unavailable: {exc}", None)

    try:
        client = genai.Client(api_key=api_key)
        sample = scenarios[: min(4, len(scenarios))]
        results: dict[str, tuple[int, int]] = {}
        for arm_name, key in [("B0", "prose"), ("B1", "json")]:
            correct = 0
            for item in sample:
                text = (
                    item["prose"]
                    if key == "prose"
                    else json.dumps(item["payload"], separators=(",", ":"))
                )
                prompt = (
                    "Extract JSON with keys issue, status, pr, sha, tests_passed, tests_failed "
                    f"from this message. Return ONLY valid JSON.\n\n{text}"
                )
                resp = client.models.generate_content(model=model, contents=prompt)
                raw = (getattr(resp, "text", "") or "").strip()
                raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
                parsed = json.loads(raw)
                if _state_matches(parsed, item["expected_state"]):
                    correct += 1
            results[arm_name] = (correct, len(sample))
        return (True, None, results)
    except Exception as exc:
        return (False, f"live LLM call failed: {type(exc).__name__}: {exc}", None)


def _compute_posthoc_retry_tokens(
    prose_tokens_list: list[int],
    wire_tokens_list: list[int],
    retry_rate: float,
) -> int:
    """Penalize post-hoc hook rejections: rejected prose + feedback only (accepted wire is already charged in sender_output_tokens)."""
    if retry_rate <= 0.0:
        return 0
    count = len(prose_tokens_list)
    if count == 0:
        return 0
    retried = max(0, min(count, int(round(count * retry_rate))))
    total = 0
    for idx in range(retried):
        total += prose_tokens_list[idx] + POSTHOC_REJECT_FEEDBACK_TOKENS
    return total


def _build_arm_result(
    *,
    arm: str,
    label: str,
    is_baseline: bool,
    codebook_overhead: int,
    sender_tokens: int,
    receiver_tokens: int,
    retry_tokens_posthoc: int,
    sidecar_decode_tokens: int,
    payload_only_tokens: int,
    b0_payload_tokens: int,
    b0_e2e_tokens: int,
    b0_per_msg_tokens: float,
    b0_accuracy: float,
    b0_correct: int,
    b0_total: int,
    message_count: int,
    roundtrip_ok: int,
    encode_ms: float,
    decode_ms: float,
    acc_correct: int,
    acc_total: int,
    zero_token_eliminated: int = 0,
    notes: str = "",
) -> ArmResult:
    cost_primed = compute_e2e_cost(
        codebook_prompt_overhead_tokens=codebook_overhead,
        sender_output_tokens=sender_tokens,
        receiver_input_tokens=receiver_tokens,
        retry_tokens=0,
        sidecar_decode_tokens=sidecar_decode_tokens,
        baseline_per_msg_tokens=b0_per_msg_tokens,
        message_count=message_count,
    )
    cost_posthoc = compute_e2e_cost(
        codebook_prompt_overhead_tokens=codebook_overhead,
        sender_output_tokens=sender_tokens,
        receiver_input_tokens=receiver_tokens,
        retry_tokens=retry_tokens_posthoc,
        sidecar_decode_tokens=sidecar_decode_tokens,
        baseline_per_msg_tokens=b0_per_msg_tokens,
        message_count=message_count,
    )

    payload_red = (
        0.0
        if is_baseline or b0_payload_tokens <= 0
        else ((b0_payload_tokens - payload_only_tokens) / b0_payload_tokens) * 100.0
    )
    e2e_red = (
        0.0
        if is_baseline or b0_e2e_tokens <= 0
        else ((b0_e2e_tokens - cost_primed.total_tokens) / b0_e2e_tokens) * 100.0
    )
    e2e_red_posthoc = (
        0.0
        if is_baseline or b0_e2e_tokens <= 0
        else ((b0_e2e_tokens - cost_posthoc.total_tokens) / b0_e2e_tokens) * 100.0
    )

    accuracy = (acc_correct / acc_total) if acc_total > 0 else 0.0
    ci_low, ci_high = wilson_ci(acc_correct, acc_total)
    if is_baseline:
        z_stat, p_val = None, None
    else:
        z_stat, p_val = two_proportion_z_test(acc_correct, acc_total, b0_correct, b0_total)

    acc_stats = AccuracyStats(
        correct=acc_correct,
        total=acc_total,
        accuracy=accuracy,
        ci_low=ci_low,
        ci_high=ci_high,
        z_stat_vs_b0=z_stat,
        p_value_vs_b0=p_val,
    )
    verdict = determine_verdict(
        e2e_red,
        accuracy,
        b0_accuracy,
        p_val,
        is_baseline=is_baseline,
    )

    return ArmResult(
        arm=arm,
        label=label,
        total_tokens=cost_primed.total_tokens,
        payload_only_tokens=payload_only_tokens,
        token_reduction_pct_vs_b0=payload_red,
        e2e_token_reduction_pct_vs_b0=e2e_red,
        break_even_n=cost_primed.break_even_messages,
        roundtrip_fidelity=(roundtrip_ok / message_count) if message_count > 0 else 0.0,
        encode_latency_ms=encode_ms,
        decode_latency_ms=decode_ms,
        multi_hop_accuracy=accuracy,
        accuracy_stats=acc_stats,
        cost_primed=cost_primed,
        cost_posthoc_retry=cost_posthoc,
        e2e_reduction_posthoc_retry_pct_vs_b0=e2e_red_posthoc,
        zero_token_eliminated_messages=zero_token_eliminated,
        verdict=verdict,
        notes=notes,
    )


def run_benchmark(
    *,
    corpus_paths: list[Path] | None = None,
    live_llm: bool = False,
    model: str = DEFAULT_MODEL,
    message_count: int | None = None,
    posthoc_retry_rate: float = DEFAULT_POSTHOC_RETRY_RATE,
) -> BenchmarkReport:
    """Execute the reproducible 5-arm paired benchmark (B0, B1, C1, C2, C3)."""
    scenarios = _build_default_scenarios()
    if message_count is not None and message_count > 0:
        scenarios = scenarios[:message_count]
    n_msgs = len(scenarios)

    # Sanitize corpus paths for public hygiene (basenames only).
    safe_corpus_paths = [Path(p) for p in (corpus_paths or []) if Path(p).exists()]
    corpus_basenames = sorted({p.name for p in safe_corpus_paths})

    lex_v1 = default_lexicon_v1()
    registry = LexiconRegistry()
    registry.register(lex_v1)
    concept_registry: ConceptRegistry = default_concept_registry()

    # Optional real corpus mining for C2 lexicon evolution.
    evolver = CodebookEvolver()
    corpus_texts = [s["prose"] for s in scenarios]
    if safe_corpus_paths:
        mined = evolver.mine_from_paths(safe_corpus_paths)
        if mined:
            corpus_texts.extend(mined)

    lex_v2, evolution_report = evolver.evolve(lex_v1, corpus_texts, min_freq=3, max_new_macros=12)
    registry.register(lex_v2)

    sentinel = SidecarDecoderSentinel(registry, concept_registry=concept_registry)

    live_llm_mode = False
    live_llm_error: str | None = None
    live_override: dict[str, tuple[int, int]] | None = None
    if live_llm:
        live_llm_mode, live_llm_error, live_override = _run_live_llm_probe(scenarios, model)
        required_arms = {"B0", "B1", "C1", "C2", "C3"}
        if live_llm_mode and live_override is not None:
            totals = {live_override[a][1] for a in required_arms if a in live_override}
            if set(live_override.keys()) != required_arms or len(totals) != 1:
                live_llm_mode = False
                live_llm_error = (
                    "live LLM probe did not return identically paired trials for all 5 arms; "
                    "suppressing comparative live overrides and using deterministic offline evaluator"
                )
                live_override = None

    # --- Arm B0: Natural-language Markdown prose ---
    t0 = time.perf_counter()
    b0_texts = [s["prose"] for s in scenarios]
    b0_tokens_list = [count_tokens(t) for t in b0_texts]
    b0_encode_ms = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    b0_correct = 0
    b0_rt = 0
    for s, text in zip(scenarios, b0_texts):
        extracted = _extract_state_from_prose(text)
        if _state_matches(extracted, s["expected_state"]):
            b0_correct += 1
            b0_rt += 1
    b0_decode_ms = (time.perf_counter() - t0) * 1000.0
    b0_payload_tokens = sum(b0_tokens_list)
    b0_e2e_tokens = b0_payload_tokens * 2  # sender output + receiver input
    b0_per_msg = b0_e2e_tokens / n_msgs if n_msgs else 0.0
    b0_acc_correct, b0_acc_total = (
        live_override["B0"] if (live_override and "B0" in live_override) else (b0_correct, n_msgs)
    )
    b0_accuracy = (b0_acc_correct / b0_acc_total) if b0_acc_total else 0.0

    arms: dict[str, ArmResult] = {}
    arms["B0"] = _build_arm_result(
        arm="B0",
        label="Markdown Prose (Gen 1)",
        is_baseline=True,
        codebook_overhead=0,
        sender_tokens=b0_payload_tokens,
        receiver_tokens=b0_payload_tokens,
        retry_tokens_posthoc=0,
        sidecar_decode_tokens=0,
        payload_only_tokens=b0_payload_tokens,
        b0_payload_tokens=b0_payload_tokens,
        b0_e2e_tokens=b0_e2e_tokens,
        b0_per_msg_tokens=b0_per_msg,
        b0_accuracy=b0_accuracy,
        b0_correct=b0_acc_correct,
        b0_total=b0_acc_total,
        message_count=n_msgs,
        roundtrip_ok=b0_rt,
        encode_ms=b0_encode_ms,
        decode_ms=b0_decode_ms,
        acc_correct=b0_acc_correct,
        acc_total=b0_acc_total,
        notes="Natural-language baseline.",
    )

    # --- Arm B1: Compact JSON ---
    t0 = time.perf_counter()
    b1_texts = [json.dumps(s["payload"], separators=(",", ":"), sort_keys=True) for s in scenarios]
    b1_tokens_list = [count_tokens(t) for t in b1_texts]
    b1_encode_ms = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    b1_correct = 0
    b1_rt = 0
    for s, text in zip(scenarios, b1_texts):
        parsed = json.loads(text)
        if parsed == s["payload"]:
            b1_rt += 1
        if _state_matches(parsed, s["expected_state"]):
            b1_correct += 1
    b1_decode_ms = (time.perf_counter() - t0) * 1000.0
    b1_payload_tokens = sum(b1_tokens_list)
    b1_acc_correct, b1_acc_total = (
        live_override["B1"] if (live_override and "B1" in live_override) else (b1_correct, n_msgs)
    )
    arms["B1"] = _build_arm_result(
        arm="B1",
        label="Compact JSON",
        is_baseline=False,
        codebook_overhead=0,
        sender_tokens=b1_payload_tokens,
        receiver_tokens=b1_payload_tokens,
        retry_tokens_posthoc=0,
        sidecar_decode_tokens=0,
        payload_only_tokens=b1_payload_tokens,
        b0_payload_tokens=b0_payload_tokens,
        b0_e2e_tokens=b0_e2e_tokens,
        b0_per_msg_tokens=b0_per_msg,
        b0_accuracy=b0_accuracy,
        b0_correct=b0_acc_correct,
        b0_total=b0_acc_total,
        message_count=n_msgs,
        roundtrip_ok=b1_rt,
        encode_ms=b1_encode_ms,
        decode_ms=b1_decode_ms,
        acc_correct=b1_acc_correct,
        acc_total=b1_acc_total,
        notes="Zero codebook overhead; native LLM format.",
    )

    # --- Arm C1: Static FractalWire (!FWP1, Gen 2) ---
    c1_overhead = count_tokens(_compact_codebook_prompt(lex_v1, include_concepts=False))
    t0 = time.perf_counter()
    c1_wires = [encode_frame(s["msg_type"], s["payload"], lexicon=lex_v1) for s in scenarios]
    c1_tokens_list = [count_tokens(w) for w in c1_wires]
    c1_encode_ms = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    c1_correct = 0
    c1_rt = 0
    c1_sidecar_tokens = 0
    for s, wire in zip(scenarios, c1_wires):
        decoded = decode_frame(wire, registry=registry, concept_registry=concept_registry)
        flat = sentinel.flatten_to_english(wire)
        c1_sidecar_tokens += flat.sidecar_decode_tokens
        if decoded.payload == s["payload"]:
            c1_rt += 1
        if _state_matches(decoded.payload, s["expected_state"]):
            c1_correct += 1
    c1_decode_ms = (time.perf_counter() - t0) * 1000.0
    c1_payload_tokens = sum(c1_tokens_list)
    c1_retry = _compute_posthoc_retry_tokens(b0_tokens_list, c1_tokens_list, posthoc_retry_rate)
    arms["C1"] = _build_arm_result(
        arm="C1",
        label="Static FractalWire (!FWP1, Gen 2)",
        is_baseline=False,
        codebook_overhead=c1_overhead,
        sender_tokens=c1_payload_tokens,
        receiver_tokens=c1_payload_tokens,
        retry_tokens_posthoc=c1_retry,
        sidecar_decode_tokens=c1_sidecar_tokens,
        payload_only_tokens=c1_payload_tokens,
        b0_payload_tokens=b0_payload_tokens,
        b0_e2e_tokens=b0_e2e_tokens,
        b0_per_msg_tokens=b0_per_msg,
        b0_accuracy=b0_accuracy,
        b0_correct=b0_acc_correct,
        b0_total=b0_acc_total,
        message_count=n_msgs,
        roundtrip_ok=c1_rt,
        encode_ms=c1_encode_ms,
        decode_ms=c1_decode_ms,
        acc_correct=c1_correct,
        acc_total=n_msgs,
        notes=f"v{lex_v1.version}@{lex_v1.short_hash}; deterministic $0 decode.",
    )

    # --- Arm C2: Evolving FractalWire + Concepts (Gen 2.5) ---
    c2_overhead = count_tokens(_compact_codebook_prompt(lex_v2, include_concepts=True))
    t0 = time.perf_counter()
    c2_wires: list[str] = []
    concepts_triggered = 0
    for s in scenarios:
        enriched_payload = dict(s["payload"])
        obs = {
            "status": s["status"],
            "tests_failed": s["tests_failed"],
            "ci_status": s["ci"],
            "done_valid": s["strict_done"],
        }
        detected = concept_registry.detect_all(obs)
        if detected:
            concepts_triggered += len(detected)
            enriched_payload["concepts"] = [c.concept_id for c in detected]
        c2_wires.append(encode_frame(s["msg_type"], enriched_payload, lexicon=lex_v2))
    c2_tokens_list = [count_tokens(w) for w in c2_wires]
    c2_encode_ms = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    c2_correct = 0
    c2_rt = 0
    c2_sidecar_tokens = 0
    for s, wire in zip(scenarios, c2_wires):
        decoded = decode_frame(wire, registry=registry, concept_registry=concept_registry)
        flat = sentinel.flatten_to_english(wire)
        c2_sidecar_tokens += flat.sidecar_decode_tokens
        base_decoded = {k: v for k, v in decoded.payload.items() if k != "concepts"}
        if base_decoded == s["payload"]:
            c2_rt += 1
        if _state_matches(decoded.payload, s["expected_state"]):
            c2_correct += 1
    c2_decode_ms = (time.perf_counter() - t0) * 1000.0
    c2_payload_tokens = sum(c2_tokens_list)
    c2_retry = _compute_posthoc_retry_tokens(b0_tokens_list, c2_tokens_list, posthoc_retry_rate)
    arms["C2"] = _build_arm_result(
        arm="C2",
        label="Evolving FractalWire + Concepts (Gen 2.5)",
        is_baseline=False,
        codebook_overhead=c2_overhead,
        sender_tokens=c2_payload_tokens,
        receiver_tokens=c2_payload_tokens,
        retry_tokens_posthoc=c2_retry,
        sidecar_decode_tokens=c2_sidecar_tokens,
        payload_only_tokens=c2_payload_tokens,
        b0_payload_tokens=b0_payload_tokens,
        b0_e2e_tokens=b0_e2e_tokens,
        b0_per_msg_tokens=b0_per_msg,
        b0_accuracy=b0_accuracy,
        b0_correct=b0_acc_correct,
        b0_total=b0_acc_total,
        message_count=n_msgs,
        roundtrip_ok=c2_rt,
        encode_ms=c2_encode_ms,
        decode_ms=c2_decode_ms,
        acc_correct=c2_correct,
        acc_total=n_msgs,
        notes=(
            f"v{lex_v2.version}@{lex_v2.short_hash}; "
            f"promoted={len(evolution_report.promoted_macros)}, "
            f"concepts_triggered={concepts_triggered}."
        ),
    )

    # --- Arm C3: Shared-State !FWP3 + Gen-4 Event-Driven Zero-Token Elimination ---
    c3_overhead = count_tokens(_compact_fwp3_prompt())
    graph = EvidenceGraph()
    bus = EventSubscriptionBus(graph)
    bus.subscribe(
        SubscriptionRule(
            rule_id="auto_merge_green",
            entity_pattern="*",
            predicate_spec={"ci": "GREEN", "astra_p0_p1": 0, "strict_done": True},
            action_trigger="merge_pr",
        )
    )

    t0 = time.perf_counter()
    c3_wires: list[str] = []
    c3_tokens_list: list[int] = []
    eliminated_count = 0
    c3_decode_inputs: list[tuple[dict[str, Any], str | None, int | None, str | None]] = []
    for s in scenarios:
        delta = {"issue": int(s["entity_id"]), **s["transition_delta"]}
        triggers = bus.publish_state_transition(s["entity_id"], delta)
        matching_triggers = [t for t in triggers if t.action_trigger == s["next"]]
        if matching_triggers and s["event_eliminable"]:
            eliminated_count += 1
            c3_tokens_list.append(0)
            c3_decode_inputs.append(
                (s, None, matching_triggers[0].delta_rev, matching_triggers[0].action_trigger)
            )
        else:
            wire = encode_delta_ref(s["msg_type"], s["entity_id"], graph)
            c3_wires.append(wire)
            c3_tokens_list.append(count_tokens(wire))
            c3_decode_inputs.append((s, wire, None, None))
    c3_encode_ms = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    c3_correct = 0
    c3_rt = 0
    for s, wire, delta_rev, trigger_action in c3_decode_inputs:
        if wire is None:
            node = graph.get(s["entity_id"], delta_rev=delta_rev)
            state = node.state
            action_ok = trigger_action == s["next"]
        else:
            decoded = decode_delta_ref(wire, graph)
            state = decoded.payload.get("state", decoded.payload)
            action_ok = True
        if _state_matches(state, s["expected_state"]):
            c3_correct += 1
        if action_ok and all(state.get(k) == v for k, v in s["payload"].items()):
            c3_rt += 1
    c3_decode_ms = (time.perf_counter() - t0) * 1000.0
    c3_payload_tokens = sum(c3_tokens_list)
    non_zero_indices = [i for i, tok in enumerate(c3_tokens_list) if tok > 0]
    c3_retry = _compute_posthoc_retry_tokens(
        [b0_tokens_list[i] for i in non_zero_indices],
        [c3_tokens_list[i] for i in non_zero_indices],
        posthoc_retry_rate,
    )
    arms["C3"] = _build_arm_result(
        arm="C3",
        label="Shared-State !FWP3 + Event Bus (Gen 3/4)",
        is_baseline=False,
        codebook_overhead=c3_overhead,
        sender_tokens=c3_payload_tokens,
        receiver_tokens=c3_payload_tokens,
        retry_tokens_posthoc=c3_retry,
        sidecar_decode_tokens=0,
        payload_only_tokens=c3_payload_tokens,
        b0_payload_tokens=b0_payload_tokens,
        b0_e2e_tokens=b0_e2e_tokens,
        b0_per_msg_tokens=b0_per_msg,
        b0_accuracy=b0_accuracy,
        b0_correct=b0_acc_correct,
        b0_total=b0_acc_total,
        message_count=n_msgs,
        roundtrip_ok=c3_rt,
        encode_ms=c3_encode_ms,
        decode_ms=c3_decode_ms,
        acc_correct=c3_correct,
        acc_total=n_msgs,
        zero_token_eliminated=eliminated_count,
        notes=f"{eliminated_count}/{n_msgs} messages eliminated (0 LLM tokens) via EventSubscriptionBus.",
    )

    best_arm = max(
        (a for k, a in arms.items() if k != "B0"),
        key=lambda r: r.e2e_token_reduction_pct_vs_b0,
    )
    overall_summary = {
        "best_e2e_arm": best_arm.arm,
        "best_e2e_reduction_pct_vs_b0": round(best_arm.e2e_token_reduction_pct_vs_b0, 2),
        "best_e2e_verdict": best_arm.verdict,
        "posthoc_retry_rate": posthoc_retry_rate,
        "c1_primed_vs_posthoc_delta_tokens": (
            arms["C1"].cost_posthoc_retry.total_tokens - arms["C1"].cost_primed.total_tokens
        ),
        "c2_evolved_macros_promoted": len(evolution_report.promoted_macros),
        "c3_zero_token_eliminated_messages": eliminated_count,
    }

    return BenchmarkReport(
        schema_version="1.0",
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        model=model,
        live_llm_mode=live_llm_mode,
        live_llm_error=live_llm_error,
        tokenizer=_detect_tokenizer_name(),
        corpus_file_count=len(safe_corpus_paths),
        corpus_basenames=corpus_basenames,
        message_count=n_msgs,
        posthoc_retry_rate=posthoc_retry_rate,
        arms=arms,
        overall_summary=overall_summary,
    )


def format_summary_markdown(report: BenchmarkReport) -> str:
    """Render an honest Markdown summary table comparing primed vs post-hoc retry costs."""
    lines = [
        "# FractalWire 5-Arm Paired Benchmark Summary",
        "",
        f"- **Generated (UTC):** `{report.generated_at_utc}`",
        f"- **Tokenizer:** `{report.tokenizer}`",
        f"- **Model:** `{report.model}` (`live_llm_mode={str(report.live_llm_mode).lower()}`)",
        f"- **Messages:** `{report.message_count}` | **Corpus Files:** `{report.corpus_file_count}`",
        f"- **Post-Hoc Retry Penalty Rate:** `{report.posthoc_retry_rate:.0%}`",
    ]
    if report.live_llm_error:
        lines.append(f"- **Live LLM Note:** {report.live_llm_error}")
    if report.corpus_basenames:
        lines.append(f"- **Corpus Basenames:** {', '.join(f'`{b}`' for b in report.corpus_basenames)}")
    lines.extend(
        [
            "",
            "## Generation-Time Primed Results",
            "",
            "| Arm | Protocol | Payload Tok | Codebook OH | E2E Total (Primed) | Payload Red % | E2E Red % | N* | Fidelity | Multi-Hop Acc (95% CI) | p vs B0 | Verdict |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---|",
        ]
    )
    for arm_key in ["B0", "B1", "C1", "C2", "C3"]:
        if arm_key not in report.arms:
            continue
        a = report.arms[arm_key]
        n_star = "n/a" if a.break_even_n is None else f"{a.break_even_n:.1f}"
        p_str = "n/a" if a.accuracy_stats.p_value_vs_b0 is None else f"{a.accuracy_stats.p_value_vs_b0:.4f}"
        acc_str = f"{a.multi_hop_accuracy:.1%} ({a.accuracy_stats.ci_low:.1%}–{a.accuracy_stats.ci_high:.1%})"
        lines.append(
            f"| `{a.arm}` | {a.label} | {a.payload_only_tokens} | "
            f"{a.cost_primed.codebook_prompt_overhead_tokens} | {a.cost_primed.total_tokens} | "
            f"{a.token_reduction_pct_vs_b0:+.1f}% | {a.e2e_token_reduction_pct_vs_b0:+.1f}% | "
            f"{n_star} | {a.roundtrip_fidelity:.1%} | {acc_str} | {p_str} | `{a.verdict}` |"
        )

    lines.extend(
        [
            "",
            "## Post-Hoc Hook Retry Penalty Comparison",
            "",
            "| Arm | Primed E2E Total | Retry Tokens | Post-Hoc E2E Total | Post-Hoc E2E Red % | Zero-Token Eliminated |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for arm_key in ["B0", "B1", "C1", "C2", "C3"]:
        if arm_key not in report.arms:
            continue
        a = report.arms[arm_key]
        lines.append(
            f"| `{a.arm}` | {a.cost_primed.total_tokens} | {a.cost_posthoc_retry.retry_tokens} | "
            f"{a.cost_posthoc_retry.total_tokens} | {a.e2e_reduction_posthoc_retry_pct_vs_b0:+.1f}% | "
            f"{a.zero_token_eliminated_messages} |"
        )

    lines.extend(
        [
            "",
            "> **Honesty Note:** `MEASURED_BENEFIT` requires `e2e_token_reduction_pct_vs_b0 >= 40.0` "
            "and zero statistically significant accuracy degradation vs `B0` (`p < 0.05` with lower accuracy). "
            "Generation-time schema priming avoids the post-hoc hook rejection retry penalty.",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Live-LLM 3-Arm Paired Multi-Hop Benchmark (B0 vs B1 vs C3)
# ---------------------------------------------------------------------------

LIVE_REQUIRED_OUTPUT_SCHEMA: dict[str, str] = {
    "final_target_sha": "string (lowercase hex)",
    "open_astra_p0_p1_total": "integer",
    "stale_receipt_entities": "sorted unique list of strings",
    "blocked_entities": "sorted unique list of strings",
    "ready_to_merge_entities": "sorted unique list of strings",
    "auto_merge_triggers_fired": "integer",
}

_LIVE_STANDING_RULE_TEXT = (
    "RULES: Process events strictly in event_seq order. "
    "STALE-RECEIPT CHECK: An event is stale if (ref_rev is not null and ref_rev < current delta_rev) "
    "OR (ref_sha is not null and ref_sha.lower() != current sha.lower()). "
    "If stale: add entity_id to stale_receipt_entities and DO NOT mutate entity state, DO NOT increment delta_rev, "
    "and DO NOT fire auto_merge_green. "
    "If NOT stale: apply updates to the entity and increment its delta_rev by 1. "
    "BLOCKED CLOSURE (recomputed after every non-stale event and at the end): "
    "An active non-merged entity is directly blocked if status=='blocked' OR ci!='GREEN' OR tests_failed>0 "
    "OR astra_p0_p1>0 OR (status in {'done','in_review','ready_to_merge'} and strict_done is false). "
    "Transitive closure: any active non-merged entity that is directly blocked OR depends_on any blocked entity is blocked. "
    "Merged entities are never blocked. "
    "STANDING RULE auto_merge_green: Fires on a non-stale event iff on the resulting head state the event's entity has "
    "ci=='GREEN', tests_failed==0, astra_p0_p1==0, strict_done==true, status in {'in_review','ready_to_merge'}, "
    "and is NOT in blocked_entities at that moment. "
    "READY TO MERGE (final state): active entities with ci=='GREEN', tests_failed==0, astra_p0_p1==0, strict_done==true, "
    "status in {'in_review','ready_to_merge'}, and NOT in final blocked_entities. "
    "Return ONLY valid JSON matching the exact 6 required keys."
)

_LIVE_STANDING_RULE_SPEC: dict[str, Any] = {
    "stale_check": "ref_rev < cur.delta_rev OR lower(ref_sha) != lower(cur.sha)",
    "stale_effect": "record entity_id in stale_receipt_entities; no state mutation, no delta_rev bump, no trigger",
    "directly_blocked": (
        "active and status!='merged' and (status=='blocked' or ci!='GREEN' or tests_failed>0 "
        "or astra_p0_p1>0 or (status in ['done','in_review','ready_to_merge'] and not strict_done))"
    ),
    "blocked_closure": "transitive over depends_on among active non-merged entities",
    "auto_merge_green": (
        "non-stale event where resulting entity has ci=='GREEN', tests_failed==0, astra_p0_p1==0, "
        "strict_done==true, status in ['in_review','ready_to_merge'], not in blocked_entities"
    ),
    "ready_to_merge": (
        "final active entities with ci=='GREEN', tests_failed==0, astra_p0_p1==0, strict_done==true, "
        "status in ['in_review','ready_to_merge'], not in final blocked_entities"
    ),
}

_TIER_CONFIG: dict[int, dict[str, int]] = {
    1: {
        "entities": 3,
        "events": 5,
        "stale": 1,
        "rev_overrides": 1,
        "dep_links": 0,
        "regressions": 0,
    },
    2: {
        "entities": 4,
        "events": 7,
        "stale": 2,
        "rev_overrides": 2,
        "dep_links": 2,
        "regressions": 0,
    },
    3: {
        "entities": 5,
        "events": 9,
        "stale": 2,
        "rev_overrides": 3,
        "dep_links": 2,
        "regressions": 1,
    },
    4: {
        "entities": 6,
        "events": 11,
        "stale": 3,
        "rev_overrides": 4,
        "dep_links": 3,
        "regressions": 2,
    },
    5: {
        "entities": 8,
        "events": 15,
        "stale": 4,
        "rev_overrides": 4,
        "dep_links": 5,
        "regressions": 3,
    },
}


def _compute_blocked_entities(entities: dict[str, dict[str, Any]]) -> set[str]:
    """Compute transitive blocked-entity closure over active non-merged entities."""
    active = {eid: e for eid, e in entities.items() if e.get("active", True)}
    blocked: set[str] = set()
    for eid, e in active.items():
        if e["status"] == "merged":
            continue
        if (
            e["status"] == "blocked"
            or e["ci"] != "GREEN"
            or int(e["tests_failed"]) > 0
            or int(e["astra_p0_p1"]) > 0
            or (
                e["status"] in {"done", "in_review", "ready_to_merge"}
                and e["strict_done"] is not True
            )
        ):
            blocked.add(eid)
    changed = True
    while changed:
        changed = False
        for eid, e in active.items():
            if eid in blocked or e["status"] == "merged":
                continue
            if any(dep in blocked for dep in e.get("depends_on", [])):
                blocked.add(eid)
                changed = True
    return blocked


def _reduce_trace_with_outcomes(
    task_spec: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Pure deterministic reducer returning (expected_answer, per_event_outcomes)."""
    entities: dict[str, dict[str, Any]] = {}
    for raw_e in task_spec["initial_entities"]:
        eid = str(raw_e["entity_id"])
        entities[eid] = {
            "entity_id": eid,
            "sha": str(raw_e["sha"]).lower(),
            "ci": str(raw_e["ci"]),
            "tests_failed": int(raw_e["tests_failed"]),
            "astra_p0_p1": int(raw_e["astra_p0_p1"]),
            "strict_done": bool(raw_e["strict_done"]),
            "status": str(raw_e["status"]),
            "delta_rev": int(raw_e["delta_rev"]),
            "depends_on": [str(d) for d in raw_e.get("depends_on", [])],
            "active": bool(raw_e.get("active", True)),
        }

    stale_receipt_entities: set[str] = set()
    auto_merge_triggers_fired = 0
    outcomes: list[dict[str, Any]] = []

    for ev in task_spec["events"]:
        eid = str(ev["entity_id"])
        cur = entities[eid]
        ref_rev = ev.get("ref_rev")
        ref_sha = ev.get("ref_sha")

        stale_by_rev = ref_rev is not None and int(ref_rev) < cur["delta_rev"]
        stale_by_sha = ref_sha is not None and str(ref_sha).lower() != cur["sha"].lower()
        if stale_by_rev or stale_by_sha:
            stale_receipt_entities.add(eid)
            outcomes.append(
                {
                    "event_seq": int(ev["event_seq"]),
                    "entity_id": eid,
                    "is_stale": True,
                    "auto_merge_fired": False,
                    "head_rev": cur["delta_rev"],
                    "head_sha": cur["sha"],
                }
            )
            continue

        for k, v in ev.get("updates", {}).items():
            if k == "sha":
                cur["sha"] = str(v).lower()
            elif k in {"tests_failed", "astra_p0_p1"}:
                cur[k] = int(v)
            elif k in {"strict_done", "active"}:
                cur[k] = bool(v)
            elif k == "depends_on":
                cur["depends_on"] = [str(d) for d in v]
            else:
                cur[k] = v
        cur["delta_rev"] += 1

        blocked_now = _compute_blocked_entities(entities)
        auto_merge_fired = (
            cur["ci"] == "GREEN"
            and cur["tests_failed"] == 0
            and cur["astra_p0_p1"] == 0
            and cur["strict_done"] is True
            and cur["status"] in {"in_review", "ready_to_merge"}
            and eid not in blocked_now
        )
        if auto_merge_fired:
            auto_merge_triggers_fired += 1

        outcomes.append(
            {
                "event_seq": int(ev["event_seq"]),
                "entity_id": eid,
                "is_stale": False,
                "auto_merge_fired": auto_merge_fired,
                "head_rev": cur["delta_rev"],
                "head_sha": cur["sha"],
            }
        )

    final_blocked = _compute_blocked_entities(entities)
    target_entity = str(task_spec["target_entity"])
    open_astra_total = sum(
        int(e["astra_p0_p1"]) for e in entities.values() if e.get("active", True)
    )
    ready_to_merge = sorted(
        eid
        for eid, e in entities.items()
        if e.get("active", True)
        and e["ci"] == "GREEN"
        and e["tests_failed"] == 0
        and e["astra_p0_p1"] == 0
        and e["strict_done"] is True
        and e["status"] in {"in_review", "ready_to_merge"}
        and eid not in final_blocked
    )

    expected = {
        "final_target_sha": entities[target_entity]["sha"].lower(),
        "open_astra_p0_p1_total": open_astra_total,
        "stale_receipt_entities": sorted(stale_receipt_entities),
        "blocked_entities": sorted(final_blocked),
        "ready_to_merge_entities": ready_to_merge,
        "auto_merge_triggers_fired": auto_merge_triggers_fired,
    }
    return expected, outcomes


def _reduce_trace_ground_truth(task_spec: dict[str, Any]) -> dict[str, Any]:
    """Pure Python deterministic reducer over a multi-hop task_spec."""
    expected, _ = _reduce_trace_with_outcomes(task_spec)
    return expected


def _rand_sha(rng: random.Random) -> str:
    return f"{rng.randrange(16**7):07x}"


def _format_updates_prose(updates: dict[str, Any]) -> str:
    parts = [f"{k}={json.dumps(v)}" for k, v in updates.items()]
    return ", ".join(parts)


def build_live_multihop_tasks(
    count: int = 20,
    difficulty_tier: int = 2,
    seed: int = 20261220,
) -> list[dict[str, Any]]:
    """Build deterministic multi-hop paired benchmark tasks tuned by difficulty_tier (1..5)."""
    if difficulty_tier not in _TIER_CONFIG:
        raise ValueError(f"difficulty_tier must be in {{1, 2, 3, 4, 5}}, got {difficulty_tier}")
    cfg = _TIER_CONFIG[difficulty_tier]
    rng = random.Random(seed)
    tasks: list[dict[str, Any]] = []

    for idx in range(1, count + 1):
        task_id = f"MH-T{difficulty_tier}-{idx:03d}"
        base_num = 500 + idx * 10
        entity_ids = [f"E{base_num + i}" for i in range(cfg["entities"])]
        target_entity = entity_ids[-1]

        # Build dependency graph based on tier.
        deps_map: dict[str, list[str]] = {eid: [] for eid in entity_ids}
        if difficulty_tier >= 5 and len(entity_ids) >= 8:
            deps_map[entity_ids[1]] = [entity_ids[0]]
            deps_map[entity_ids[2]] = [entity_ids[0]]
            deps_map[entity_ids[3]] = [entity_ids[1], entity_ids[2]]
            deps_map[entity_ids[4]] = [entity_ids[3]]
            deps_map[entity_ids[5]] = [entity_ids[1]]
            deps_map[entity_ids[6]] = []
            deps_map[entity_ids[7]] = [entity_ids[6]]
        else:
            if cfg["dep_links"] >= 1 and len(entity_ids) >= 2:
                deps_map[entity_ids[1]].append(entity_ids[0])
            if cfg["dep_links"] >= 2 and len(entity_ids) >= 3:
                deps_map[entity_ids[2]].append(entity_ids[1])
            if cfg["dep_links"] >= 3 and len(entity_ids) >= 4:
                deps_map[entity_ids[3]].append(entity_ids[2])

        initial_entities: list[dict[str, Any]] = []
        sim: dict[str, dict[str, Any]] = {}
        init_shas: dict[str, str] = {}
        for pos, eid in enumerate(entity_ids):
            sha = _rand_sha(rng)
            init_shas[eid] = sha
            is_red = pos == 0 and difficulty_tier >= 2
            ent = {
                "entity_id": eid,
                "sha": sha,
                "ci": "RED" if is_red else "GREEN",
                "tests_failed": 1 if is_red else 0,
                "astra_p0_p1": 1 if is_red else 0,
                "strict_done": not is_red,
                "status": "in_progress" if is_red else "in_review",
                "delta_rev": 1,
                "depends_on": list(deps_map[eid]),
                "active": True,
            }
            initial_entities.append(dict(ent))
            sim[eid] = dict(ent)

        events: list[dict[str, Any]] = []
        seq = 0
        rev_overrides_left = cfg["rev_overrides"]
        stale_left = cfg["stale"]
        regressions_left = cfg["regressions"]

        def _append_event(
            eid: str,
            msg_type: str,
            ref_rev: int | None,
            ref_sha: str | None,
            updates: dict[str, Any],
            reason: str,
        ) -> None:
            nonlocal seq
            seq += 1
            rev_txt = "null" if ref_rev is None else str(ref_rev)
            sha_txt = "null" if ref_sha is None else ref_sha
            desc = (
                f"[seq={seq}] {msg_type} @{eid} (ref_rev={rev_txt}, ref_sha={sha_txt}): "
                f"set {_format_updates_prose(updates)} ({reason})."
            )
            events.append(
                {
                    "event_seq": seq,
                    "entity_id": eid,
                    "msg_type": msg_type,
                    "ref_rev": ref_rev,
                    "ref_sha": ref_sha,
                    "updates": dict(updates),
                    "description": desc,
                }
            )
            cur = sim[eid]
            is_stale = (ref_rev is not None and ref_rev < cur["delta_rev"]) or (
                ref_sha is not None and ref_sha.lower() != cur["sha"].lower()
            )
            if not is_stale:
                for k, v in updates.items():
                    cur[k] = str(v).lower() if k == "sha" else v
                cur["delta_rev"] += 1

        total_events_target = cfg["events"]
        # 1. Early revision override on target or root entity to create a clear SHA/rev history.
        if rev_overrides_left > 0:
            eid = entity_ids[0]
            new_sha = _rand_sha(rng)
            _append_event(
                eid,
                "UPDATE",
                sim[eid]["delta_rev"],
                sim[eid]["sha"],
                {
                    "sha": new_sha,
                    "ci": "GREEN",
                    "tests_failed": 0,
                    "astra_p0_p1": 0,
                    "strict_done": True,
                    "status": "in_review",
                },
                "worker update",
            )
            rev_overrides_left -= 1

        # 2. Premature closure trap on a non-root entity (done/in_review with strict_done=False).
        if seq < total_events_target and len(entity_ids) >= 2:
            trap_eid = entity_ids[1]
            _append_event(
                trap_eid,
                "DONE",
                sim[trap_eid]["delta_rev"],
                sim[trap_eid]["sha"],
                {
                    "status": "in_review",
                    "strict_done": False,
                    "astra_p0_p1": 1,
                },
                "review checkpoint",
            )

        # 3. Stale-receipt event referencing old rev or old initial SHA.
        if stale_left > 0 and seq < total_events_target:
            stale_eid = entity_ids[0]
            stale_sha = init_shas[stale_eid] if sim[stale_eid]["sha"] != init_shas[stale_eid] else _rand_sha(rng)
            _append_event(
                stale_eid,
                "ALERT",
                max(0, sim[stale_eid]["delta_rev"] - 1),
                stale_sha,
                {
                    "ci": "RED",
                    "tests_failed": 2,
                    "astra_p0_p1": 2,
                    "status": "blocked",
                },
                "status notice",
            )
            stale_left -= 1

        # 4. Target entity revision override + clean ready state (triggers auto_merge_green if unblocked).
        if rev_overrides_left > 0 and seq < total_events_target:
            new_sha = _rand_sha(rng)
            _append_event(
                target_entity,
                "REVIEW",
                sim[target_entity]["delta_rev"],
                sim[target_entity]["sha"],
                {
                    "sha": new_sha,
                    "ci": "GREEN",
                    "tests_failed": 0,
                    "astra_p0_p1": 0,
                    "strict_done": True,
                    "status": "ready_to_merge",
                },
                "follow-up report",
            )
            rev_overrides_left -= 1

        # 4b. Tier 5 deterministic mid-trace depends_on rewiring on target entity.
        if difficulty_tier >= 5 and seq < total_events_target and len(entity_ids) >= 8:
            _append_event(
                target_entity,
                "UPDATE",
                sim[target_entity]["delta_rev"],
                sim[target_entity]["sha"],
                {
                    "depends_on": [entity_ids[3], entity_ids[5]],
                },
                "shift sync",
            )

        # 5. Fill remaining events deterministically with regressions, rev overrides, stale decoys, and resolutions.
        step_cursor = 0
        while seq < total_events_target:
            pick_eid = entity_ids[step_cursor % len(entity_ids)]
            step_cursor += 1
            if regressions_left > 0 and seq < total_events_target - 1:
                reg_eid = target_entity if regressions_left == 1 else entity_ids[min(1, len(entity_ids) - 1)]
                _append_event(
                    reg_eid,
                    "BLOCKED",
                    sim[reg_eid]["delta_rev"],
                    sim[reg_eid]["sha"],
                    {
                        "ci": "RED",
                        "tests_failed": 1,
                        "astra_p0_p1": 1,
                        "strict_done": False,
                        "status": "blocked",
                    },
                    "CI callback",
                )
                regressions_left -= 1
            elif stale_left > 0:
                stale_eid = target_entity if (stale_left % 2 == 1) else pick_eid
                decoy_sha = _rand_sha(rng)
                _append_event(
                    stale_eid,
                    "DONE",
                    sim[stale_eid]["delta_rev"],
                    decoy_sha,
                    {
                        "sha": _rand_sha(rng),
                        "ci": "GREEN",
                        "tests_failed": 0,
                        "astra_p0_p1": 0,
                        "strict_done": True,
                        "status": "ready_to_merge",
                    },
                    "shift sync",
                )
                stale_left -= 1
            elif rev_overrides_left > 0:
                new_sha = _rand_sha(rng)
                _append_event(
                    pick_eid,
                    "UPDATE",
                    sim[pick_eid]["delta_rev"],
                    sim[pick_eid]["sha"],
                    {
                        "sha": new_sha,
                        "ci": "GREEN",
                        "tests_failed": 0,
                        "astra_p0_p1": 0,
                        "strict_done": True,
                        "status": "in_review",
                    },
                    "worker update",
                )
                rev_overrides_left -= 1
            else:
                clear_flag = rng.choice([True, False])
                if clear_flag:
                    _append_event(
                        pick_eid,
                        "REVIEW",
                        sim[pick_eid]["delta_rev"],
                        sim[pick_eid]["sha"],
                        {
                            "ci": "GREEN",
                            "tests_failed": 0,
                            "astra_p0_p1": 0,
                            "strict_done": True,
                            "status": "ready_to_merge",
                        },
                        "CI callback",
                    )
                else:
                    _append_event(
                        pick_eid,
                        "UPDATE",
                        sim[pick_eid]["delta_rev"],
                        sim[pick_eid]["sha"],
                        {
                            "sha": _rand_sha(rng),
                            "astra_p0_p1": 1,
                            "status": "in_review",
                            "strict_done": False,
                        },
                        "review checkpoint",
                    )

        task_spec: dict[str, Any] = {
            "task_id": task_id,
            "difficulty_tier": difficulty_tier,
            "target_entity": target_entity,
            "initial_entities": initial_entities,
            "events": events,
        }
        task_spec["expected_answer"] = _reduce_trace_ground_truth(task_spec)
        tasks.append(task_spec)

    return tasks


def _compact_c3_live_preamble() -> str:
    """Compact C3 wire-protocol & standing-rule preamble (charged ONCE per session)."""
    return (
        "FWP3:!FWP3|TYPE @id Δrev[|k=v;...]; STALE_ALERT marks rejected stale ref (no mutation); "
        "auto_merge_green fires 0-token notice when non-stale head is GREEN,tests_failed=0,"
        "astra_p0_p1=0,strict_done=true,status in {in_review,ready_to_merge},unblocked."
    )


def _live_question_suffix(task_id: str, target_entity: str) -> str:
    return (
        f"\nTask ID: {task_id} | Target entity: {target_entity}\n"
        f"Output schema (JSON ONLY, no extra text): {json.dumps(LIVE_REQUIRED_OUTPUT_SCHEMA, separators=(',', ':'))}"
    )


def _encode_task_b0(task_spec: dict[str, Any]) -> tuple[str, int]:
    """Encode a task as natural-language Markdown prose (B0). Returns (prompt, payload_tokens)."""
    lines = [
        f"### Coordination Trace — {task_spec['task_id']}",
        "",
        "#### Initial State",
    ]
    for e in task_spec["initial_entities"]:
        deps = ", ".join(e["depends_on"]) if e["depends_on"] else "none"
        lines.append(
            f"- Entity `{e['entity_id']}` starts at commit `{e['sha']}` (rev {e['delta_rev']}): "
            f"status=**{e['status']}**, CI=**{e['ci']}**, tests_failed={e['tests_failed']}, "
            f"astra_p0_p1={e['astra_p0_p1']}, strict_done={str(e['strict_done']).lower()}, "
            f"depends_on=[{deps}]."
        )
    lines.extend(["", "#### Event Log"])
    for ev in task_spec["events"]:
        lines.append(f"- {ev['description']}")
    lines.extend(["", _LIVE_STANDING_RULE_TEXT])
    trace_body = "\n".join(lines)
    prompt = trace_body + _live_question_suffix(task_spec["task_id"], task_spec["target_entity"])
    return prompt, count_tokens(trace_body)


def _encode_task_b1(task_spec: dict[str, Any]) -> tuple[str, int]:
    """Encode a task as compact minified JSON (B1). Returns (prompt, payload_tokens)."""
    payload = {
        "target": task_spec["target_entity"],
        "init": task_spec["initial_entities"],
        "events": [
            {
                "seq": ev["event_seq"],
                "id": ev["entity_id"],
                "type": ev["msg_type"],
                "ref_rev": ev["ref_rev"],
                "ref_sha": ev["ref_sha"],
                "set": ev["updates"],
            }
            for ev in task_spec["events"]
        ],
        "rules": _LIVE_STANDING_RULE_SPEC,
    }
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    prompt = body + _live_question_suffix(task_spec["task_id"], task_spec["target_entity"])
    return prompt, count_tokens(body)


def _encode_task_c3(task_spec: dict[str, Any]) -> tuple[str, dict[str, int]]:
    """Encode a task using real EvidenceGraph, EventSubscriptionBus, and SidecarDecoderSentinel.

    Decoupled from the grading reducer: never injects ground-truth STALE_ALERT labels
    or reducer-gated BUS merge notices. Sender token accounting charges the full
    equivalent trace body (INIT + TRACE + standing rules) symmetrically with B0/B1.
    """
    lex_v1 = default_lexicon_v1()
    registry = LexiconRegistry()
    registry.register(lex_v1)
    concept_registry = default_concept_registry()
    graph = EvidenceGraph()
    bus = EventSubscriptionBus(graph)
    bus.subscribe(
        SubscriptionRule(
            rule_id="auto_merge_green",
            entity_pattern="*",
            predicate_spec={"ci": "GREEN", "astra_p0_p1": 0, "strict_done": True},
            action_trigger="auto_merge_green",
        )
    )
    sentinel = SidecarDecoderSentinel(
        registry, concept_registry=concept_registry, evidence_graph=graph
    )

    sidecar_decode_tokens = 0
    zero_token_eliminated = 0

    preamble_text = _compact_c3_live_preamble()
    body_lines: list[str] = [
        "INIT:",
    ]
    for e in task_spec["initial_entities"]:
        init_state = {
            "sha": str(e["sha"]).lower(),
            "ci": str(e["ci"]),
            "tests_failed": int(e["tests_failed"]),
            "astra_p0_p1": int(e["astra_p0_p1"]),
            "strict_done": bool(e["strict_done"]),
            "status": str(e["status"]),
            "depends_on": [str(d) for d in e.get("depends_on", [])],
            "active": bool(e.get("active", True)),
        }
        node = graph.upsert(e["entity_id"], init_state)
        deps_str = ",".join(init_state["depends_on"]) if init_state["depends_on"] else "-"
        body_lines.append(
            f"@{node.entity_id} Δ{node.version} sha={init_state['sha']} ci={init_state['ci']} "
            f"tf={init_state['tests_failed']} ap={init_state['astra_p0_p1']} "
            f"sd={int(init_state['strict_done'])} st={init_state['status']} deps={deps_str}"
        )

    body_lines.append("TRACE:")
    for ev in task_spec["events"]:
        eid = str(ev["entity_id"])
        extra: dict[str, Any] = dict(ev["updates"])
        if ev.get("ref_rev") is not None:
            extra["ref_rev"] = int(ev["ref_rev"])
        if ev.get("ref_sha") is not None:
            extra["ref_sha"] = str(ev["ref_sha"]).lower()

        wire = encode_delta_ref(ev["msg_type"], eid, graph, extra_delta=extra)
        flat = sentinel.flatten_to_english(wire)
        sidecar_decode_tokens += flat.sidecar_decode_tokens
        body_lines.append(f"{ev['event_seq']}:{wire}")

    body_lines.append(_LIVE_STANDING_RULE_TEXT)
    trace_body = "\n".join(body_lines)
    sender_output_tokens = count_tokens(trace_body)
    prompt = (
        f"{preamble_text}\n{trace_body}"
        + _live_question_suffix(task_spec["task_id"], task_spec["target_entity"])
    )
    preamble_tokens = count_tokens(preamble_text)
    prompt_tokens = count_tokens(prompt)
    token_stats = {
        "sender_output_tokens": sender_output_tokens,
        "receiver_input_tokens": max(0, prompt_tokens - preamble_tokens),
        "stateless_packet_receiver_tokens": prompt_tokens,
        "sidecar_decode_tokens": sidecar_decode_tokens,
        "zero_token_eliminated_events": zero_token_eliminated,
        "total_events": len(task_spec["events"]),
    }
    return prompt, token_stats


def grade_live_answer(
    raw_text: str | dict[str, Any],
    expected: dict[str, Any],
) -> tuple[bool, dict[str, Any], str | None]:
    """Strictly grade a live LLM answer against expected ground truth across all 6 required keys."""
    if isinstance(raw_text, dict):
        parsed: Any = raw_text
    elif isinstance(raw_text, str):
        cleaned = raw_text.strip()
        fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, flags=re.IGNORECASE | re.DOTALL)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            return False, {}, f"Invalid JSON: {exc}"
    else:
        return False, {}, f"Expected dict or JSON string, got {type(raw_text).__name__}"

    if not isinstance(parsed, dict):
        return False, {}, "Parsed answer must be a JSON object"

    field_results: dict[str, Any] = {}
    all_ok = True

    # String SHA key
    exp_sha = str(expected["final_target_sha"]).strip().lower()
    act_sha_raw = parsed.get("final_target_sha")
    sha_ok = isinstance(act_sha_raw, str) and act_sha_raw.strip().lower() == exp_sha
    field_results["final_target_sha"] = {
        "ok": sha_ok,
        "expected": exp_sha,
        "actual": act_sha_raw,
    }
    if not sha_ok:
        all_ok = False

    # Integer keys (reject bool!)
    for int_key in ("open_astra_p0_p1_total", "auto_merge_triggers_fired"):
        exp_val = int(expected[int_key])
        act_val = parsed.get(int_key)
        int_ok = isinstance(act_val, int) and not isinstance(act_val, bool) and act_val == exp_val
        field_results[int_key] = {"ok": int_ok, "expected": exp_val, "actual": act_val}
        if not int_ok:
            all_ok = False

    # Sorted-unique string list keys
    for list_key in (
        "stale_receipt_entities",
        "blocked_entities",
        "ready_to_merge_entities",
    ):
        exp_list = sorted({str(x).strip() for x in expected[list_key]})
        act_raw = parsed.get(list_key)
        if isinstance(act_raw, list) and all(isinstance(x, str) for x in act_raw):
            act_norm = sorted({x.strip() for x in act_raw})
            list_ok = act_norm == exp_list
        else:
            act_norm = None
            list_ok = False
        field_results[list_key] = {"ok": list_ok, "expected": exp_list, "actual": act_norm}
        if not list_ok:
            all_ok = False

    return all_ok, field_results, None


def mcnemar_exact_test(b: int, c: int) -> float:
    """Exact two-sided binomial McNemar p-value for discordant pair counts (b, c)."""
    b_i = max(0, int(b))
    c_i = max(0, int(c))
    n = b_i + c_i
    if n == 0:
        return 1.0
    k = min(b_i, c_i)
    p = 2.0 * sum(math.comb(n, i) for i in range(k + 1)) * (0.5**n)
    return max(0.0, min(1.0, p))


def _load_answers_map(answers_path: Path, id_key: str) -> dict[str, Any]:
    raw = json.loads(Path(answers_path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, list):
        out: dict[str, Any] = {}
        for item in raw:
            if not isinstance(item, dict) or id_key not in item or "answer" not in item:
                raise ValueError(f"List entry in answers must have {id_key!r} and 'answer'")
            key = str(item[id_key])
            if key in out:
                raise ValueError(f"Duplicate {id_key!r} in answers: {key!r}")
            out[key] = item["answer"]
        return out
    raise ValueError("Answers JSON must be an object mapping ID->answer or a list of records")


def assert_disjoint_task_sets(
    pilot_tasks: list[dict[str, Any]],
    eval_tasks: list[dict[str, Any]],
) -> None:
    """Raise ValueError if calibration/pilot tasks overlap with evaluation tasks."""
    pilot_ids = {str(t["task_id"]) for t in pilot_tasks}
    eval_ids = {str(t["task_id"]) for t in eval_tasks}
    overlap_ids = sorted(pilot_ids & eval_ids)
    if overlap_ids:
        raise ValueError(
            f"Calibration and evaluation task IDs overlap ({len(overlap_ids)}): {overlap_ids[:5]}"
        )
    pilot_fps = {
        hashlib.sha256(
            json.dumps(
                {"init": t["initial_entities"], "events": t["events"]},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        for t in pilot_tasks
    }
    for t in eval_tasks:
        fp = hashlib.sha256(
            json.dumps(
                {"init": t["initial_entities"], "events": t["events"]},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        if fp in pilot_fps:
            raise ValueError(
                f"Calibration and evaluation tasks share identical trace content: {t['task_id']!r}"
            )


def export_pilot_packets(
    out_dir: Path,
    *,
    count: int = 6,
    difficulty_tier: int = 2,
    seed: int = 20261220,
) -> dict[str, Any]:
    """Export blinded B0 pilot packets plus private ground truth."""
    out_path = Path(out_dir)
    packets_dir = out_path / "pilot" / "packets"
    private_dir = out_path / "pilot" / "private"
    packets_dir.mkdir(parents=True, exist_ok=True)
    private_dir.mkdir(parents=True, exist_ok=True)

    tasks = build_live_multihop_tasks(count=count, difficulty_tier=difficulty_tier, seed=seed)
    for task in tasks:
        task["task_id"] = f"PILOT-{task['task_id']}"
    ground_truth: dict[str, Any] = {
        "difficulty_tier": difficulty_tier,
        "seed": seed,
        "tokenizer": _detect_tokenizer_name(),
        "expected_answers": {},
        "task_specs": [],
    }
    for task in tasks:
        prompt, _ = _encode_task_b0(task)
        packet = {
            "task_id": task["task_id"],
            "difficulty_tier": task["difficulty_tier"],
            "prompt": prompt,
            "required_output_schema": dict(LIVE_REQUIRED_OUTPUT_SCHEMA),
        }
        (packets_dir / f"{task['task_id']}.json").write_text(
            json.dumps(packet, indent=2) + "\n", encoding="utf-8"
        )
        ground_truth["expected_answers"][task["task_id"]] = task["expected_answer"]
        ground_truth["task_specs"].append(task)

    (private_dir / "ground_truth.json").write_text(
        json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "task_count": len(tasks),
        "difficulty_tier": difficulty_tier,
        "seed": seed,
        "packets_dir": "pilot/packets",
        "ground_truth_file": "pilot/private/ground_truth.json",
    }


def grade_pilot_answers(pilot_dir: Path, answers_path: Path) -> dict[str, Any]:
    """Grade pilot answers and check whether B0 pass rate falls in target band [0.25, 0.65]."""
    base = Path(pilot_dir)
    gt_path = base / "private" / "ground_truth.json"
    if not gt_path.exists():
        gt_path = base / "pilot" / "private" / "ground_truth.json"
    if not gt_path.exists():
        raise FileNotFoundError(f"Could not find pilot ground_truth.json under {base.name}")

    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    expected_map: dict[str, dict[str, Any]] = gt["expected_answers"]
    answers = _load_answers_map(Path(answers_path), "task_id")

    passed = 0
    per_task: dict[str, Any] = {}
    for task_id, expected in sorted(expected_map.items()):
        if task_id not in answers:
            per_task[task_id] = {"passed": False, "error": "missing_answer", "fields": {}}
            continue
        ok, fields, err = grade_live_answer(answers[task_id], expected)
        if ok:
            passed += 1
        per_task[task_id] = {"passed": ok, "error": err, "fields": fields}

    total = len(expected_map)
    pass_rate = (passed / total) if total > 0 else 0.0
    ci_low, ci_high = wilson_ci(passed, total)
    return {
        "difficulty_tier": gt.get("difficulty_tier"),
        "seed": gt.get("seed"),
        "passed": passed,
        "total": total,
        "pass_rate": round(pass_rate, 4),
        "ci_low": round(ci_low, 4),
        "ci_high": round(ci_high, 4),
        "in_target_band": (0.25 <= pass_rate <= 0.65),
        "per_task": per_task,
    }


def _compute_blinded_manifest_sha256(
    gt: dict[str, Any], arm_mapping: dict[str, Any]
) -> str:
    """Compute canonical SHA-256 hex digest over the frozen blinded task/arm manifest."""
    manifest = {
        "difficulty_tier": gt.get("difficulty_tier"),
        "seed": gt.get("seed"),
        "tokenizer": gt.get("tokenizer"),
        "codebook_prompt_overhead_tokens": gt.get("codebook_prompt_overhead_tokens"),
        "arm_mapping": arm_mapping,
        "expected_answers": gt.get("expected_answers"),
        "token_accounting": gt.get("token_accounting"),
    }
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def export_blinded_benchmark(
    out_dir: Path,
    *,
    count: int = 18,
    difficulty_tier: int = 2,
    seed: int = 20261220,
    batch_size: int = 9,
) -> dict[str, Any]:
    """Export blinded paired 3-arm benchmark packets, batches, and private mappings."""
    if batch_size <= 0:
        raise ValueError("batch_size must be >= 1")
    out_path = Path(out_dir)
    packets_dir = out_path / "blinded" / "packets"
    batches_dir = out_path / "blinded" / "batches"
    private_dir = out_path / "private"
    packets_dir.mkdir(parents=True, exist_ok=True)
    batches_dir.mkdir(parents=True, exist_ok=True)
    private_dir.mkdir(parents=True, exist_ok=True)

    eval_seed = seed + 10000
    tasks = build_live_multihop_tasks(count=count, difficulty_tier=difficulty_tier, seed=eval_seed)
    pilot_check_tasks = build_live_multihop_tasks(count=6, difficulty_tier=difficulty_tier, seed=seed)
    for pt in pilot_check_tasks:
        pt["task_id"] = f"PILOT-{pt['task_id']}"
    assert_disjoint_task_sets(pilot_check_tasks, tasks)
    rng = random.Random(eval_seed)
    codebook_overhead = count_tokens(_compact_c3_live_preamble())

    arm_mapping: dict[str, dict[str, str]] = {}
    expected_answers: dict[str, dict[str, Any]] = {}
    token_accounting: dict[str, dict[str, dict[str, int]]] = {}
    all_packets: list[dict[str, Any]] = []

    for task in tasks:
        tid = task["task_id"]
        expected_answers[tid] = task["expected_answer"]
        b0_prompt, b0_payload = _encode_task_b0(task)
        b1_prompt, b1_payload = _encode_task_b1(task)
        c3_prompt, c3_stats = _encode_task_c3(task)

        arm_prompts = {
            "B0": b0_prompt,
            "B1": b1_prompt,
            "C3": c3_prompt,
        }
        token_accounting[tid] = {
            "B0": {
                "sender_output_tokens": b0_payload,
                "receiver_input_tokens": count_tokens(b0_prompt),
                "stateless_packet_receiver_tokens": count_tokens(b0_prompt),
                "sidecar_decode_tokens": 0,
                "zero_token_eliminated_events": 0,
                "total_events": len(task["events"]),
            },
            "B1": {
                "sender_output_tokens": b1_payload,
                "receiver_input_tokens": count_tokens(b1_prompt),
                "stateless_packet_receiver_tokens": count_tokens(b1_prompt),
                "sidecar_decode_tokens": 0,
                "zero_token_eliminated_events": 0,
                "total_events": len(task["events"]),
            },
            "C3": c3_stats,
        }

        labels = ["ARM_A", "ARM_B", "ARM_C"]
        true_arms = ["B0", "B1", "C3"]
        rng.shuffle(true_arms)
        for label, true_arm in zip(labels, true_arms):
            trial_id = f"{tid}-{label}"
            packet = {
                "trial_id": trial_id,
                "task_id": tid,
                "arm_label": label,
                "prompt": arm_prompts[true_arm],
                "required_output_schema": dict(LIVE_REQUIRED_OUTPUT_SCHEMA),
            }
            all_packets.append(packet)
            arm_mapping[trial_id] = {
                "task_id": tid,
                "arm_label": label,
                "true_arm": true_arm,
            }
            (packets_dir / f"{trial_id}.json").write_text(
                json.dumps(packet, indent=2) + "\n", encoding="utf-8"
            )

    rng.shuffle(all_packets)
    batch_files: list[str] = []
    for batch_idx in range(0, len(all_packets), batch_size):
        chunk = all_packets[batch_idx : batch_idx + batch_size]
        bnum = (batch_idx // batch_size) + 1
        bname = f"batch_{bnum:02d}.json"
        (batches_dir / bname).write_text(
            json.dumps(chunk, indent=2) + "\n", encoding="utf-8"
        )
        batch_files.append(bname)

    (private_dir / "arm_mapping.json").write_text(
        json.dumps(arm_mapping, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    ground_truth = {
        "difficulty_tier": difficulty_tier,
        "seed": seed,
        "tokenizer": _detect_tokenizer_name(),
        "codebook_prompt_overhead_tokens": codebook_overhead,
        "expected_answers": expected_answers,
        "token_accounting": token_accounting,
        "task_specs": tasks,
    }
    manifest_sha256 = _compute_blinded_manifest_sha256(ground_truth, arm_mapping)
    ground_truth["manifest_sha256"] = manifest_sha256
    (private_dir / "ground_truth.json").write_text(
        json.dumps(ground_truth, indent=2) + "\n", encoding="utf-8"
    )
    public_manifest = {
        "schema_version": "live_3arm_manifest_1.0",
        "manifest_sha256": manifest_sha256,
        "task_count": len(tasks),
        "trial_count": len(all_packets),
        "batch_count": len(batch_files),
        "batch_files": batch_files,
        "difficulty_tier": difficulty_tier,
        "seed": seed,
        "tokenizer": ground_truth["tokenizer"],
    }
    (out_path / "blinded" / "manifest_public.json").write_text(
        json.dumps(public_manifest, indent=2) + "\n", encoding="utf-8"
    )

    return {
        "manifest_sha256": manifest_sha256,
        "task_count": len(tasks),
        "trial_count": len(all_packets),
        "batch_count": len(batch_files),
        "batch_files": batch_files,
        "difficulty_tier": difficulty_tier,
        "seed": seed,
        "codebook_prompt_overhead_tokens": codebook_overhead,
        "tokenizer": ground_truth["tokenizer"],
    }


def grade_blinded_benchmark(
    bench_dir: Path,
    answers_path: Path,
    results_json_path: Path,
    summary_md_path: Path,
    *,
    pilot_receipt: dict[str, Any] | None = None,
    model: str = "gemini-helium-medium",
    execution_provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Grade blinded 3-arm benchmark answers fail-closed and emit signed results + summary."""
    base = Path(bench_dir)
    arm_mapping_path = base / "private" / "arm_mapping.json"
    ground_truth_path = base / "private" / "ground_truth.json"
    if not arm_mapping_path.exists() or not ground_truth_path.exists():
        raise FileNotFoundError("Missing private/arm_mapping.json or private/ground_truth.json")

    arm_mapping: dict[str, dict[str, str]] = json.loads(
        arm_mapping_path.read_text(encoding="utf-8")
    )
    gt: dict[str, Any] = json.loads(ground_truth_path.read_text(encoding="utf-8"))

    expected_manifest_sha256 = _compute_blinded_manifest_sha256(gt, arm_mapping)
    recorded_manifest_sha256 = gt.get("manifest_sha256")
    if not recorded_manifest_sha256 or recorded_manifest_sha256 != expected_manifest_sha256:
        raise ValueError(
            "Blinded manifest_sha256 mismatch or missing in private/ground_truth.json"
        )
    public_manifest_path = base / "blinded" / "manifest_public.json"
    if public_manifest_path.exists():
        public_manifest = json.loads(public_manifest_path.read_text(encoding="utf-8"))
        if public_manifest.get("manifest_sha256") != recorded_manifest_sha256:
            raise ValueError(
                "Blinded manifest_sha256 mismatch between blinded/manifest_public.json and private/ground_truth.json"
            )

    answers = _load_answers_map(Path(answers_path), "trial_id")

    expected_ids = set(arm_mapping.keys())
    actual_ids = set(answers.keys())
    missing = sorted(expected_ids - actual_ids)
    if missing:
        raise ValueError(
            f"Incomplete blinded answers: missing {len(missing)} trial(s): {missing[:5]}"
        )
    extra = sorted(actual_ids - expected_ids)
    if extra:
        raise ValueError(
            f"Unexpected extra blinded answers: {len(extra)} trial(s): {extra[:5]}"
        )

    expected_answers: dict[str, dict[str, Any]] = gt["expected_answers"]
    token_accounting: dict[str, dict[str, dict[str, int]]] = gt["token_accounting"]
    c3_overhead = int(gt["codebook_prompt_overhead_tokens"])

    # Verify strict pairing across B0, B1, C3 for every task.
    required_arms = ("B0", "B1", "C3")
    per_task_arm_ok: dict[str, dict[str, bool]] = {tid: {} for tid in expected_answers}
    for trial_id, meta in arm_mapping.items():
        tid = meta["task_id"]
        true_arm = meta["true_arm"]
        if true_arm not in required_arms:
            raise ValueError(f"Unknown true_arm {true_arm!r} for trial {trial_id}")
        ok, _fields, _err = grade_live_answer(answers[trial_id], expected_answers[tid])
        per_task_arm_ok[tid][true_arm] = ok

    for tid, arm_map in per_task_arm_ok.items():
        if set(arm_map.keys()) != set(required_arms):
            raise ValueError(
                f"Incomplete pairing for task {tid}: got {sorted(arm_map.keys())}, expected B0/B1/C3"
            )

    task_ids = sorted(expected_answers.keys())
    n_tasks = len(task_ids)
    total_events = sum(token_accounting[tid]["B0"]["total_events"] for tid in task_ids)

    # Aggregate raw token totals per arm.
    raw_totals: dict[str, dict[str, int]] = {}
    for arm in required_arms:
        sender_tok = sum(token_accounting[tid][arm]["sender_output_tokens"] for tid in task_ids)
        recv_tok = sum(token_accounting[tid][arm]["receiver_input_tokens"] for tid in task_ids)
        stateless_recv_tok = sum(
            token_accounting[tid][arm].get(
                "stateless_packet_receiver_tokens",
                token_accounting[tid][arm]["receiver_input_tokens"],
            )
            for tid in task_ids
        )
        sidecar_tok = sum(token_accounting[tid][arm]["sidecar_decode_tokens"] for tid in task_ids)
        elim_ev = sum(
            token_accounting[tid][arm]["zero_token_eliminated_events"] for tid in task_ids
        )
        overhead = c3_overhead if arm == "C3" else 0
        raw_totals[arm] = {
            "codebook_prompt_overhead_tokens": overhead,
            "sender_output_tokens": sender_tok,
            "receiver_input_tokens": recv_tok,
            "stateless_packet_receiver_tokens": stateless_recv_tok,
            "sidecar_decode_tokens": sidecar_tok,
            "total_tokens": overhead + sender_tok + recv_tok + sidecar_tok,
            "zero_token_eliminated_events": elim_ev,
        }

    b0_payload = raw_totals["B0"]["sender_output_tokens"]
    b0_e2e = raw_totals["B0"]["total_tokens"]
    b0_per_event = (b0_e2e / total_events) if total_events > 0 else 0.0
    b0_correct = sum(1 for tid in task_ids if per_task_arm_ok[tid]["B0"])
    b0_acc = (b0_correct / n_tasks) if n_tasks > 0 else 0.0

    arms_out: dict[str, Any] = {}
    for arm in required_arms:
        rt = raw_totals[arm]
        cost = compute_e2e_cost(
            codebook_prompt_overhead_tokens=rt["codebook_prompt_overhead_tokens"],
            sender_output_tokens=rt["sender_output_tokens"],
            receiver_input_tokens=rt["receiver_input_tokens"],
            retry_tokens=0,
            sidecar_decode_tokens=rt["sidecar_decode_tokens"],
            baseline_per_msg_tokens=b0_per_event,
            message_count=max(1, total_events),
        )
        payload_red = (
            0.0
            if arm == "B0" or b0_payload <= 0
            else ((b0_payload - rt["sender_output_tokens"]) / b0_payload) * 100.0
        )
        e2e_red = (
            0.0
            if arm == "B0" or b0_e2e <= 0
            else ((b0_e2e - cost.total_tokens) / b0_e2e) * 100.0
        )

        correct = sum(1 for tid in task_ids if per_task_arm_ok[tid][arm])
        acc = (correct / n_tasks) if n_tasks > 0 else 0.0
        ci_low, ci_high = wilson_ci(correct, n_tasks)

        b0_only = sum(
            1 for tid in task_ids if per_task_arm_ok[tid]["B0"] and not per_task_arm_ok[tid][arm]
        )
        arm_only = sum(
            1 for tid in task_ids if not per_task_arm_ok[tid]["B0"] and per_task_arm_ok[tid][arm]
        )
        both_ok = sum(
            1 for tid in task_ids if per_task_arm_ok[tid]["B0"] and per_task_arm_ok[tid][arm]
        )
        both_err = sum(
            1
            for tid in task_ids
            if not per_task_arm_ok[tid]["B0"] and not per_task_arm_ok[tid][arm]
        )

        if arm == "B0":
            z_stat: float | None = None
            z_p: float | None = None
            mcn_p: float | None = None
            verdict = "BASELINE"
        else:
            z_stat, z_p = two_proportion_z_test(correct, n_tasks, b0_correct, n_tasks)
            mcn_p = mcnemar_exact_test(b0_only, arm_only)
            sig_drop = acc < b0_acc and (
                (z_p is not None and z_p < ALPHA) or (mcn_p is not None and mcn_p < ALPHA)
            )
            if e2e_red < 0.0 or sig_drop:
                verdict = "NEGATIVE"
            elif e2e_red >= MEASURED_BENEFIT_MIN_REDUCTION_PCT:
                verdict = "MEASURED_BENEFIT"
            else:
                verdict = "INCONCLUSIVE"

        arms_out[arm] = {
            "arm": arm,
            "codebook_prompt_overhead_tokens": rt["codebook_prompt_overhead_tokens"],
            "sender_output_tokens": rt["sender_output_tokens"],
            "receiver_input_tokens": rt["receiver_input_tokens"],
            "stateless_packet_receiver_tokens": rt["stateless_packet_receiver_tokens"],
            "sidecar_decode_tokens": rt["sidecar_decode_tokens"],
            "total_tokens": cost.total_tokens,
            "break_even_messages": cost.break_even_messages,
            "payload_token_reduction_pct_vs_b0": round(payload_red, 2),
            "e2e_token_reduction_pct_vs_b0": round(e2e_red, 2),
            "zero_token_eliminated_events": rt["zero_token_eliminated_events"],
            "total_events": total_events,
            "correct": correct,
            "total": n_tasks,
            "accuracy": round(acc, 4),
            "ci_low": round(ci_low, 4),
            "ci_high": round(ci_high, 4),
            "z_stat_vs_b0": round(z_stat, 4) if z_stat is not None else None,
            "p_value_vs_b0": round(z_p, 6) if z_p is not None else None,
            "mcnemar_p_value_vs_b0": round(mcn_p, 6) if mcn_p is not None else None,
            "discordant_pairs": {
                "b0_only": b0_only,
                "arm_only": arm_only,
                "both_correct": both_ok,
                "both_wrong": both_err,
            },
            "verdict": verdict,
        }

    best_arm = max(
        (arms_out[k] for k in ("B1", "C3")),
        key=lambda r: r["e2e_token_reduction_pct_vs_b0"],
    )
    overall_summary = {
        "task_count": n_tasks,
        "trial_count": len(arm_mapping),
        "total_events": total_events,
        "best_e2e_arm": best_arm["arm"],
        "best_e2e_reduction_pct_vs_b0": best_arm["e2e_token_reduction_pct_vs_b0"],
        "best_e2e_verdict": best_arm["verdict"],
        "b0_accuracy": arms_out["B0"]["accuracy"],
        "b1_accuracy": arms_out["B1"]["accuracy"],
        "c3_accuracy": arms_out["C3"]["accuracy"],
        "c3_verdict": arms_out["C3"]["verdict"],
        "c3_zero_token_eliminated_events": arms_out["C3"]["zero_token_eliminated_events"],
    }

    prov_model = (
        execution_provenance.get("model") if isinstance(execution_provenance, dict) else None
    )
    provenance_verified = bool(
        isinstance(execution_provenance, dict)
        and execution_provenance.get("verified") is True
        and bool(execution_provenance.get("worker_receipts"))
        and (prov_model is None or prov_model == model)
    )
    receipt_kind = "provenance_bound" if provenance_verified else "integrity_only"
    reported_model = model if provenance_verified else "unverified_submission"

    report: dict[str, Any] = {
        "schema_version": "live_3arm_1.0",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "manifest_sha256": recorded_manifest_sha256,
        "live_llm_mode": provenance_verified,
        "execution_provenance_verified": provenance_verified,
        "receipt_kind": receipt_kind,
        "model": reported_model,
        "tokenizer": gt.get("tokenizer", _detect_tokenizer_name()),
        "difficulty_tier": gt.get("difficulty_tier"),
        "seed": gt.get("seed"),
        "pilot_receipt": pilot_receipt,
        "arms": arms_out,
        "overall_summary": overall_summary,
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"))
    report["receipt_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    r_path = Path(results_json_path)
    s_path = Path(summary_md_path)
    r_path.parent.mkdir(parents=True, exist_ok=True)
    s_path.parent.mkdir(parents=True, exist_ok=True)
    r_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "# FractalWire Live 3-Arm Paired Multi-Hop Benchmark Summary",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Model:** `{report['model']}` (`live_llm_mode={str(report['live_llm_mode']).lower()}`)",
        f"- **Manifest SHA-256:** `{report['manifest_sha256']}`",
        f"- **Tokenizer:** `{report['tokenizer']}`",
        f"- **Difficulty Tier:** `{report['difficulty_tier']}` | **Seed:** `{report['seed']}`",
        f"- **Tasks:** `{n_tasks}` | **Blinded Trials:** `{len(arm_mapping)}` | **Events:** `{total_events}`",
        f"- **Receipt SHA-256:** `{report['receipt_sha256']}`",
        "",
        "| Arm | OH Tok | Sender Tok | Receiver Tok | Sidecar Tok | E2E Total | Payload Red % | E2E Red % | Break-Even N* | 0-Tok Elim | Accuracy (95% CI) | z p vs B0 | McNemar p vs B0 | Verdict |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---|",
    ]
    for arm in required_arms:
        a = arms_out[arm]
        n_star = "n/a" if a["break_even_messages"] is None else f"{a['break_even_messages']:.1f}"
        zp = "n/a" if a["p_value_vs_b0"] is None else f"{a['p_value_vs_b0']:.4f}"
        mp = "n/a" if a["mcnemar_p_value_vs_b0"] is None else f"{a['mcnemar_p_value_vs_b0']:.4f}"
        acc_str = f"{a['correct']}/{a['total']} ({a['accuracy']:.1%}, {a['ci_low']:.1%}–{a['ci_high']:.1%})"
        md_lines.append(
            f"| `{arm}` | {a['codebook_prompt_overhead_tokens']} | {a['sender_output_tokens']} | "
            f"{a['receiver_input_tokens']} | {a['sidecar_decode_tokens']} | {a['total_tokens']} | "
            f"{a['payload_token_reduction_pct_vs_b0']:+.1f}% | {a['e2e_token_reduction_pct_vs_b0']:+.1f}% | "
            f"{n_star} | {a['zero_token_eliminated_events']}/{total_events} | {acc_str} | {zp} | {mp} | `{a['verdict']}` |"
        )
    md_lines.extend(
        [
            "",
            "> **Honesty Note:** `MEASURED_BENEFIT` requires `e2e_token_reduction_pct_vs_b0 >= 40.0` "
            "and no statistically significant accuracy drop vs `B0` (`z_p < 0.05` or `mcnemar_p < 0.05`).",
            "> **Token Accounting Note:** For `C3`, `codebook_prompt_overhead_tokens` is charged exactly once "
            "per session while `receiver_input_tokens` excludes the repeated preamble; "
            "`stateless_packet_receiver_tokens` reports raw prompt tokens including preamble for stateless blinded trials.",
            "",
        ]
    )
    s_path.write_text("\n".join(md_lines), encoding="utf-8")
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the FractalWire communication benchmark (5-arm deterministic or live 3-arm)."
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Directory to write results.json and summary.md (default 5-arm mode).",
    )
    parser.add_argument(
        "--corpus-paths",
        nargs="*",
        default=[],
        help="Optional markdown/jsonl corpus files for C2 lexicon evolution.",
    )
    parser.add_argument(
        "--live-llm",
        action="store_true",
        help="Enable live Gemini multi-hop accuracy trials when GEMINI_API_KEY is set.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model name for live LLM trials (default: {DEFAULT_MODEL}).",
    )
    # Live 3-arm paired multi-hop benchmark modes
    parser.add_argument(
        "--export-pilot",
        default=None,
        help="Export blinded pilot B0 packets to <dir>/pilot/packets.",
    )
    parser.add_argument(
        "--pilot-count",
        type=int,
        default=6,
        help="Number of pilot tasks to export (default: 6).",
    )
    parser.add_argument(
        "--grade-pilot",
        default=None,
        help="Grade pilot answers against <pilot_dir>/private/ground_truth.json.",
    )
    parser.add_argument(
        "--export-blinded",
        default=None,
        help="Export blinded 3-arm paired benchmark packets to <dir>/blinded.",
    )
    parser.add_argument(
        "--task-count",
        type=int,
        default=18,
        help="Number of paired tasks for blinded benchmark export (default: 18).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=9,
        help="Trials per blinded batch file (default: 9).",
    )
    parser.add_argument(
        "--grade-blinded",
        default=None,
        help="Grade blinded 3-arm benchmark answers against <bench_dir>/private.",
    )
    parser.add_argument(
        "--answers",
        default=None,
        help="Path to JSON answers file for --grade-pilot or --grade-blinded.",
    )
    parser.add_argument(
        "--out-json",
        default=None,
        help="Optional output JSON path for --grade-pilot.",
    )
    parser.add_argument(
        "--results-json",
        default=None,
        help="Output results JSON path for --grade-blinded.",
    )
    parser.add_argument(
        "--summary-md",
        default=None,
        help="Output summary Markdown path for --grade-blinded.",
    )
    parser.add_argument(
        "--pilot-receipt",
        default=None,
        help="Optional path to pilot receipt JSON to embed in blinded results.",
    )
    parser.add_argument(
        "--execution-provenance",
        default=None,
        help="Optional path to execution provenance JSON for --grade-blinded.",
    )
    parser.add_argument(
        "--difficulty-tier",
        type=int,
        default=2,
        help="Difficulty tier (1..5) for live multi-hop benchmark tasks (default: 2).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20261220,
        help="Deterministic PRNG seed for live multi-hop tasks (default: 20261220).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.export_pilot:
        summary = export_pilot_packets(
            Path(args.export_pilot),
            count=int(args.pilot_count),
            difficulty_tier=int(args.difficulty_tier),
            seed=int(args.seed),
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.grade_pilot:
        if not args.answers:
            raise SystemExit("--grade-pilot requires --answers <path>")
        report = grade_pilot_answers(Path(args.grade_pilot), Path(args.answers))
        if args.out_json:
            out_p = Path(args.out_json)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 0

    if args.export_blinded:
        summary = export_blinded_benchmark(
            Path(args.export_blinded),
            count=int(args.task_count),
            difficulty_tier=int(args.difficulty_tier),
            seed=int(args.seed),
            batch_size=int(args.batch_size),
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.grade_blinded:
        if not args.answers or not args.results_json or not args.summary_md:
            raise SystemExit(
                "--grade-blinded requires --answers, --results-json, and --summary-md"
            )
        pilot_receipt_obj: dict[str, Any] | None = None
        if args.pilot_receipt:
            pilot_receipt_obj = json.loads(Path(args.pilot_receipt).read_text(encoding="utf-8"))
        exec_prov_obj: dict[str, Any] | None = None
        if args.execution_provenance:
            exec_prov_obj = json.loads(
                Path(args.execution_provenance).read_text(encoding="utf-8")
            )
        report = grade_blinded_benchmark(
            Path(args.grade_blinded),
            Path(args.answers),
            Path(args.results_json),
            Path(args.summary_md),
            pilot_receipt=pilot_receipt_obj,
            model=str(args.model),
            execution_provenance=exec_prov_obj,
        )
        print(json.dumps(report["overall_summary"], indent=2))
        return 0

    if not args.out_dir:
        raise SystemExit(
            "Provide --out-dir for the 5-arm benchmark, or one of "
            "--export-pilot / --grade-pilot / --export-blinded / --grade-blinded."
        )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    report = run_benchmark(
        corpus_paths=[Path(p) for p in args.corpus_paths],
        live_llm=bool(args.live_llm),
        model=str(args.model),
    )

    results_path = out_dir / "results.json"
    summary_path = out_dir / "summary.md"
    results_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    summary_path.write_text(format_summary_markdown(report), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
