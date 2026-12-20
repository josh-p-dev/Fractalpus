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
import json
import math
import os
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


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the 5-arm paired FractalWire communication benchmark."
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        help="Directory to write results.json and summary.md.",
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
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
