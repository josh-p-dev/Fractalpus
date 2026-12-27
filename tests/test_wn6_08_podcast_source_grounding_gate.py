"""Behavioral tests for WN6-08 podcast source-text grounding and anti-hallucination gate."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.humanizer.anti_slop_prose_gate import (
    audit_prose_slop,
    audit_source_grounding,
    repair_slop_deterministic,
)
from fractalpus.humanizer.longform_podcast_portal import (
    _build_chapter_system_prompt,
    _parse_source_sections,
    _sanitize_for_speech,
    produce_longform_podcast,
)

_EPISODE_04_BRIEFING = """# Episode 04 Briefing — Leviathan Security & Fractalpus v5.2.0

Preamble context: This episode covers the verified audit findings and local rendering stack.

```markdown
## Ignored Heading Inside Code Fence
- Do not parse this as a chapter.
```

## Proxy Storage Collisions Across EIP-1967 Deployments
- Audited 8 live contracts using Sourcify bytecode verification.
- Identified uninitialized EIP-1967 implementation slots across upgradeable proxies.

## Estimated Bounty Impact and Severity Triage
- Estimated payout range is $21,500 to $58,000 USD across the 8 verified findings.
- Every finding carries a reproducible Foundry proof of concept.

## Local Kokoro-82M Synthesis on RTX 4070
- Rendered audio locally with Kokoro on an RTX 4070 using CUDA acceleration.
- Kept EBU R128 loudness normalization deterministic across all chapters.

## Cross-Platform Parity on Apple Silicon
- Verified identical cue compilation and mastering on Apple Silicon workstations.
- Confirmed zero drift in duration verification receipts.

## Release Discipline in Fractalpus v5.2.0
- Shipped v5.2.0 with fail-closed receipts for every pipeline stage.
- Tracked the regression fix under issue #3048.

## Open Risks and Next Verification Milestones
- Next milestone extends Sourcify checks to multi-chain Diamond proxies.
- Maintain strict egress scrubbing before any OpenRouter or Jev call.
"""


def _make_grounded_dialogue(chapter_title: str, source_section: str) -> str:
    """Build clean, grounded two-host dialogue referencing the chapter's real facts."""
    lines = [ln.strip("- ").strip() for ln in source_section.splitlines() if ln.strip()]
    first = lines[0] if lines else chapter_title
    second = lines[1] if len(lines) > 1 else first
    turns = [
        f"**Maya:** In {chapter_title}, the verified briefing establishes a concrete baseline: {first}",
        f"**Leo:** Taking that further for {chapter_title}, the second key fact is equally specific: {second}",
        f"**Maya:** Keeping the numbers exact in {chapter_title}, we have {first} without inflating scope.",
        f"**Leo:** And engineers auditing {chapter_title} can directly verify {second} from the artifacts.",
    ]
    return "\n\n".join(turns * 4)


def test_episode_04_source_first_outline_llm_and_deterministic(tmp_path: Path) -> None:
    sections = _parse_source_sections(_EPISODE_04_BRIEFING)
    assert len(sections) == 6
    expected_titles = [
        "Proxy Storage Collisions Across EIP-1967 Deployments",
        "Estimated Bounty Impact and Severity Triage",
        "Local Kokoro-82M Synthesis on RTX 4070",
        "Cross-Platform Parity on Apple Silicon",
        "Release Discipline in Fractalpus v5.2.0",
        "Open Risks and Next Verification Milestones",
    ]
    assert [s["title"] for s in sections] == expected_titles
    assert all("Ignored Heading" not in s["title"] for s in sections)

    captured_calls: list[dict[str, Any]] = []

    def fake_llm(payload: dict[str, Any]) -> dict[str, Any]:
        captured_calls.append(payload)
        first_line = payload["messages"][1]["content"].splitlines()[0]
        # Match which chapter is being requested
        for sec in sections:
            if sec["title"] in first_line:
                return {
                    "choices": [
                        {
                            "message": {
                                "content": _make_grounded_dialogue(
                                    sec["title"], sec["source_section"]
                                )
                            }
                        }
                    ]
                }
        return {"choices": [{"message": {"content": "**Maya:** Grounded.\n\n**Leo:** Confirmed."}}]}

    llm_receipt = produce_longform_podcast(
        topic="Leviathan Security & Fractalpus v5.2.0",
        out_dir=tmp_path / "llm_run",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=False,
        client_fn=fake_llm,
        jev_fn=lambda script, meta: {"listenability": 0.91, "invents_unsupported_facts_or_timelines": 0.05},
    )

    assert llm_receipt["ok"] is True, llm_receipt.get("error")
    assert llm_receipt["chapters"] == 6
    assert llm_receipt["source_grounding_gate"]["ok"] is True
    assert llm_receipt["source_grounding_gate"]["ungrounded_timeline_count"] == 0
    assert llm_receipt["source_grounding_gate"]["currency_unit_distortion_count"] == 0

    plan_data = json.loads(Path(llm_receipt["episode_plan_path"]).read_text(encoding="utf-8"))
    assert [ch["title"] for ch in plan_data["outline"]] == expected_titles
    assert all(ch["title"] != "Why This Problem Refuses to Stay Quiet" for ch in plan_data["outline"])

    # Verify LLM prompts received full scrubbed source_section, source_briefing, temperature=0.35, and closed-world rule
    chapter_calls = [
        c for c in captured_calls if "CHAPTER SOURCE MATERIAL" in c["messages"][1]["content"]
    ]
    assert len(chapter_calls) >= 6
    for call in chapter_calls:
        assert call["temperature"] == 0.35
        assert "CLOSED-WORLD SOURCE GROUNDING" in call["messages"][0]["content"]
        assert "FULL EPISODE SOURCE BRIEFING" in call["messages"][1]["content"]

    # Verify deterministic mode also preserves all 6 real chapters, 0 slop, and passes grounding
    det_receipt = produce_longform_podcast(
        topic="Leviathan Security & Fractalpus v5.2.0",
        out_dir=tmp_path / "det_run",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=True,
    )
    assert det_receipt["ok"] is True, det_receipt.get("error")
    assert det_receipt["chapters"] == 6
    assert det_receipt["slop_audit"]["total_slop_findings"] == 0
    assert det_receipt["source_grounding_gate"]["ok"] is True
    det_plan = json.loads(Path(det_receipt["episode_plan_path"]).read_text(encoding="utf-8"))
    assert [ch["title"] for ch in det_plan["outline"]] == expected_titles


def test_fail_closed_timeline_hallucination_and_grounded_contrast(tmp_path: Path) -> None:
    hallucinated_script = (
        "## Proxy Storage Collisions Across EIP-1967 Deployments\n\n"
        "**Maya:** It was fine for weeks on a laptop before Sourcify caught the EIP-1967 bug.\n\n"
        "**Leo:** Think about maintenance six months out during crunch weeks.\n"
    )
    audit = audit_source_grounding(hallucinated_script, _EPISODE_04_BRIEFING)
    assert audit["ok"] is False
    assert audit["ungrounded_timeline_count"] >= 3
    assert any(f["kind"] == "ungrounded_timeline_claim" for f in audit["findings"])

    # End-to-end produce_longform_podcast must fail closed and NOT render audio
    def hallucinating_llm(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "**Maya:** It was fine for weeks running EIP-1967 Sourcify checks on an RTX 4070 "
                            "with Apple Silicon and Kokoro for v5.2.0 issue #3048 and $21,500 to $58,000 USD.\n\n"
                            "**Leo:** Six months out during crunch weeks, the same setup needed manual restarts.\n"
                        )
                        * 4
                    }
                }
            ]
        }

    receipt = produce_longform_podcast(
        topic="Leviathan Security",
        out_dir=tmp_path / "timeline_fail",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=1,
        render=True,
        deterministic=False,
        client_fn=hallucinating_llm,
    )
    assert receipt["ok"] is False
    assert receipt["rendered"] is False
    assert receipt["source_grounding_gate"]["ok"] is False
    assert receipt["source_grounding_gate"]["ungrounded_timeline_count"] >= 1
    assert str(receipt.get("error") or "").startswith("source_grounding_failed_closed:")

    # Contrast: when source_text genuinely mentions weeks, 'for weeks' does NOT false-positive
    source_with_weeks = (
        "## Soak Test\n"
        "- The Kokoro pipeline ran for 3 weeks on RTX 4070 with zero drift.\n"
    )
    grounded_script = (
        "## Soak Test\n\n"
        "**Maya:** The Kokoro pipeline ran for weeks on RTX 4070 with zero drift.\n\n"
        "**Leo:** Confirmed in the soak test receipts.\n"
    )
    contrast_audit = audit_source_grounding(grounded_script, source_with_weeks)
    assert contrast_audit["ungrounded_timeline_count"] == 0
    assert contrast_audit["ok"] is True


def test_fail_closed_currency_to_count_unit_distortion_and_valid_contrast() -> None:
    distorted_script_1 = (
        "## Estimated Bounty Impact and Severity Triage\n\n"
        "**Maya:** We jumped from 21.5K to 58K live-verified bounties in Foundry.\n\n"
        "**Leo:** That is 58,000 bounties at $0.90 per bounty across EIP-1967 and Sourcify.\n"
    )
    bad = audit_source_grounding(distorted_script_1, _EPISODE_04_BRIEFING)
    assert bad["ok"] is False
    assert bad["currency_unit_distortion_count"] >= 2
    assert any(f["kind"] == "currency_unit_distortion" for f in bad["findings"])

    valid_script = (
        "## Estimated Bounty Impact and Severity Triage\n\n"
        "**Maya:** The estimated payout is $21,500 to $58,000 USD across 8 EIP-1967 Sourcify findings "
        "verified with Foundry, Kokoro, RTX 4070, Apple Silicon, Fractalpus v5.2.0, and issue #3048.\n\n"
        "**Leo:** That $21.5K to $58K range, or 21.5K to 58K dollars, reflects $58K in estimated bounties.\n"
    )
    good = audit_source_grounding(valid_script, _EPISODE_04_BRIEFING)
    assert good["currency_unit_distortion_count"] == 0
    assert good["ok"] is True


def test_fail_closed_source_anchor_recall_topic_amnesia(tmp_path: Path) -> None:
    def amnesia_llm(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "**Maya:** Generic traffic doubled and we swapped out a noisy disk controller.\n\n"
                            "**Leo:** Swapping drives kept the queue moving without touching the schema.\n"
                        )
                        * 6
                    }
                }
            ]
        }

    receipt = produce_longform_podcast(
        topic="Leviathan Security",
        out_dir=tmp_path / "amnesia_fail",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=False,
        client_fn=amnesia_llm,
    )
    assert receipt["ok"] is False
    assert receipt["source_grounding_gate"]["ok"] is False
    assert receipt["source_grounding_gate"]["source_anchor_recall"] < 0.50
    assert any(
        f["kind"] == "low_source_anchor_recall"
        for f in receipt["source_grounding_gate"]["findings"]
    )
    assert str(receipt.get("error") or "").startswith("source_grounding_failed_closed:")


def test_hosted_jev_s1_grounding_noul_gate_flags_and_passes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    sections = _parse_source_sections(_EPISODE_04_BRIEFING)

    def grounded_llm(payload: dict[str, Any]) -> dict[str, Any]:
        first_line = payload["messages"][1]["content"].splitlines()[0]
        for sec in sections:
            if sec["title"] in first_line:
                return {
                    "choices": [
                        {
                            "message": {
                                "content": _make_grounded_dialogue(
                                    sec["title"], sec["source_section"]
                                )
                            }
                        }
                    ]
                }
        return {"choices": [{"message": {"content": "**Maya:** Ok.\n\n**Leo:** Ok."}}]}

    # 1. Custom jev_fn flagging hallucination (0.92) -> fails closed
    seen_meta: dict[str, Any] = {}

    def flagging_jev(script: str, meta: dict[str, Any]) -> dict[str, Any]:
        seen_meta.update(meta)
        return {"listenability": 0.88, "invents_unsupported_facts_or_timelines": 0.92}

    flagged_receipt = produce_longform_podcast(
        topic="Leviathan Security",
        out_dir=tmp_path / "jev_flagged",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=False,
        client_fn=grounded_llm,
        jev_fn=flagging_jev,
    )
    assert "source_excerpt" in seen_meta
    assert flagged_receipt["ok"] is False
    assert flagged_receipt["source_grounding_gate"]["ok"] is False
    assert flagged_receipt["source_grounding_gate"]["jev_grounding_checked"] is True
    assert flagged_receipt["source_grounding_gate"]["jev_invents_unsupported_facts_or_timelines"] == 0.92
    assert any(
        f["kind"] == "jev_s1_ungrounded_facts_or_timelines"
        for f in flagged_receipt["source_grounding_gate"]["findings"]
    )

    # 2. Hosted ask_s1_pack path receives source_excerpt + invents_unsupported_facts_or_timelines noul question
    captured_pack: dict[str, Any] = {}

    def fake_ask_s1_pack(state: dict[str, Any], questions: list[dict[str, Any]], **kwargs: Any) -> Any:
        captured_pack["state"] = state
        captured_pack["questions"] = questions
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            estimated_cost_usd=0.001,
            skipped_reason=None,
            answer={"listenability": 0.92, "invents_unsupported_facts_or_timelines": 0.10},
        )

    import fractalpus.smartscripts.jev_s1_adapter as jev_adapter

    monkeypatch.setattr(jev_adapter, "ask_s1_pack", fake_ask_s1_pack)

    passing_receipt = produce_longform_podcast(
        topic="Leviathan Security",
        out_dir=tmp_path / "jev_pass",
        source_text=_EPISODE_04_BRIEFING,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=False,
        client_fn=grounded_llm,
        jev_fn=None,
    )
    assert passing_receipt["ok"] is True, passing_receipt.get("error")
    assert "source_excerpt" in captured_pack["state"]
    q_ids = [q["id"] for q in captured_pack["questions"]]
    assert "invents_unsupported_facts_or_timelines" in q_ids
    noul_q = next(q for q in captured_pack["questions"] if q["id"] == "invents_unsupported_facts_or_timelines")
    assert noul_q["type"] == "noul"
    assert passing_receipt["source_grounding_gate"]["jev_grounding_checked"] is True
    assert passing_receipt["source_grounding_gate"]["ok"] is True


def test_empty_source_text_compat_and_egress_scrubbing_before_llm_and_jev(
    tmp_path: Path,
) -> None:
    # Empty source_text still works cleanly without failing grounding
    empty_receipt = produce_longform_podcast(
        topic="Deterministic Queues",
        out_dir=tmp_path / "empty_src",
        source_text="",
        min_minutes=1,
        chapters=2,
        render=False,
        deterministic=True,
    )
    assert empty_receipt["ok"] is True, empty_receipt.get("error")
    assert empty_receipt["source_grounding_gate"]["skipped"] is True
    assert empty_receipt["source_grounding_gate"]["ok"] is True

    # Secrets and local user paths in source_text are scrubbed before LLM and Jev calls
    win_user_path = "C:" + "\\Users\\" + "alice\\private\\notes.md"
    mac_user_path = "/Users/" + "alice/secret.txt"
    fake_api_key = "sk-or-" + "v1-1234567890abcdef1234567890abcdef"
    dirty_source = (
        "## Secret Scrubbing Verification\n"
        f"- Verified Kokoro on RTX 4070 from {win_user_path} and {mac_user_path}.\n"
        f"- Never leak https://internal.example.com/token?api_key={fake_api_key}.\n"
    )
    llm_prompts: list[str] = []
    jev_metas: list[dict[str, Any]] = []

    def capture_llm(payload: dict[str, Any]) -> dict[str, Any]:
        user_content = payload["messages"][1]["content"]
        if "CHAPTER SOURCE MATERIAL" in user_content:
            llm_prompts.append(user_content)
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            "**Maya:** Secret Scrubbing Verification confirmed Kokoro on RTX 4070 cleanly.\n\n"
                            "**Leo:** Every private path and token was scrubbed before outbound calls.\n"
                        )
                        * 6
                    }
                }
            ]
        }

    def capture_jev(script: str, meta: dict[str, Any]) -> dict[str, Any]:
        jev_metas.append(meta)
        return {"listenability": 0.9, "invents_unsupported_facts_or_timelines": False}

    scrub_receipt = produce_longform_podcast(
        topic="Secret Scrubbing Verification",
        out_dir=tmp_path / "scrub_run",
        source_text=dirty_source,
        min_minutes=1,
        chapters=None,
        render=False,
        deterministic=False,
        client_fn=capture_llm,
        jev_fn=capture_jev,
    )
    assert scrub_receipt["ok"] is True, scrub_receipt.get("error")
    assert llm_prompts
    for p in llm_prompts:
        assert win_user_path not in p
        assert mac_user_path not in p
        assert "https://internal.example.com" not in p
        assert "sk-or-v1-" not in p
    assert jev_metas
    src_ex = jev_metas[0].get("source_excerpt", "")
    assert win_user_path not in src_ex
    assert mac_user_path not in src_ex
    assert "https://internal.example.com" not in src_ex
    assert "sk-or-v1-" not in src_ex


def test_helicopter_over_forest_anti_tree_simulator_law_and_gate() -> None:
    prompt = _build_chapter_system_prompt("Maya", "Leo", set(), has_source_briefing=True)
    assert "helicopter ride over the forest" in prompt
    assert "NEVER a tree simulator or spoken changelog" in prompt
    assert "PR #3045" in prompt
    assert "PYTHONPATH" in prompt

    dirty_script = (
        "## Chapter 1: Changelog\n\n"
        "**Maya:** We merged PR #3045 and closed issue 3035 using --min-minutes.\n\n"
        "**Leo:** Make sure PYTHONPATH is set and check on PATH plus /opt/homebrew/bin.\n"
    )
    audit = audit_prose_slop(dirty_script, strict_zero=True)
    assert audit["ok"] is False
    assert audit["tree_simulator_minutiae_count"] >= 6
    assert any(f["kind"] == "tree_simulator_minutiae" for f in audit["findings"])

    repaired = repair_slop_deterministic(dirty_script)
    repaired_audit = audit_prose_slop(repaired, strict_zero=True)
    assert repaired_audit["tree_simulator_minutiae_count"] == 0
    assert repaired_audit["ok"] is True

    sanitized = _sanitize_for_speech(
        "Shipped PR #3045 for issue 3035 with --min-minutes using PYTHONPATH on PATH in /opt/homebrew/bin."
    )
    assert "PR #3045" not in sanitized
    assert "issue 3035" not in sanitized
    assert "--min-minutes" not in sanitized
    assert "PYTHONPATH" not in sanitized
    assert "on PATH" not in sanitized
    assert "/opt/homebrew/bin" not in sanitized

    clean_ordinary = (
        "## Tracing the Real Data Path\n\n"
        "**Maya:** Tracing the real data path shows where latency accumulates.\n\n"
        "**Leo:** Every handoff stays deterministic from start to finish.\n"
    )
    clean_audit = audit_prose_slop(clean_ordinary, strict_zero=True)
    assert clean_audit["tree_simulator_minutiae_count"] == 0
    assert clean_audit["ok"] is True
