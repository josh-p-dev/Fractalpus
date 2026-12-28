from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation.full_session_handoff_organ import (
    harvest_session_s0,
    main,
    synthesize_lossless_shift_handoff,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SMARTSCRIPT_PATH = (
    REPO_ROOT / "smartscripts" / "shift_handoff_lossless_3gear.smartscript.json"
)

EXPECTED_SECTION_HEADINGS = (
    "## 1. Verbatim Founder Directives, Corrections & Media Ledger",
    "## 2. Predecessor Full-Session Behavioral Self-Improvement Post-Mortem",
    "## 3. Architectural Decisions, Nuance & Rejected Dead-Ends",
    "## 4. Live Fleet / PR / GitHub Board / Daemon / Commit Truth & Exact Turn-1 Execution Checklist",
    "## 5. Indexed Predecessor Transcript & Media Reference Map",
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_synthetic_transcript_dir(
    tmp_path: Path,
    *,
    include_secret: bool = False,
) -> tuple[Path, str, str, str]:
    transcript_dir = tmp_path / "logs"
    transcript_dir.mkdir(parents=True, exist_ok=True)

    tail_marker = "END_OF_LONG_FOUNDER_DIRECTIVE_987654321"
    long_directive = (
        "Preserve every requirement verbatim with zero truncation. "
        + ("Constraint block alpha-beta-gamma. " * 140)
        + tail_marker
    )
    assert len(long_directive) > 4000

    media_path = "browser_sandbox/screenshots/founder_markup_01.png"
    media_directive = (
        f"Review the attached layout screenshot at {media_path} and fix spacing."
    )
    secret_note = ""
    if include_secret:
        fake_key = "sk-" + "SyntheticRedactionTestKey998877665544"
        fake_home = "C:\\" + "Users\\" + "alice\\Documents\\private_notes.txt"
        secret_note = f" DO NOT LEAK {fake_key} or {fake_home}."
    third_directive = f"Never downgrade gate checks.{secret_note}"

    transcript_records: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-12-28T10:00:00Z",
            "content": f"<USER_REQUEST>\n{long_directive[:500]}...[truncated]\n</USER_REQUEST>",
            "truncated_fields": ["content"],
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-12-28T10:01:00Z",
            "content": "Inspecting module boundaries before editing. commit 0123456789abcdef issue #3778.",
        },
        {
            "step_index": 2,
            "type": "TOOL_RESULT",
            "source": "TOOL",
            "status": "ERROR",
            "created_at": "2026-12-28T10:02:00Z",
            "content": "Command exited with code 1: pytest failed on import edge.",
        },
        {
            "step_index": 3,
            "type": "TOOL_RESULT",
            "source": "HOOK",
            "status": "ERROR",
            "created_at": "2026-12-28T10:03:00Z",
            "content": "BLOCKED by PRE_TOOL_USE [L1-EXEC GUARD]: delegate implementation to L3.",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-12-28T10:04:00Z",
            "content": f"<USER_REQUEST>\n{media_directive}\n</USER_REQUEST>",
            "media": [media_path],
        },
        {
            "step_index": 5,
            "type": "SYSTEM_EVENT",
            "source": "MONITOR",
            "created_at": "2026-12-28T10:05:00Z",
            "content": "HUMAN_INTERVENTION_ESCAPED_DETECTION: founder caught skipped full transcript read.",
        },
        {
            "step_index": 6,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-12-28T10:06:00Z",
            "content": f"<USER_REQUEST>\n{third_directive}\n</USER_REQUEST>",
        },
    ]

    full_records: list[dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-12-28T10:00:00Z",
            "content": f"<USER_REQUEST>\n{long_directive}\n</USER_REQUEST>",
        }
    ]

    _write_jsonl(transcript_dir / "transcript.jsonl", transcript_records)
    _write_jsonl(transcript_dir / "transcript_full.jsonl", full_records)
    return transcript_dir, long_directive, media_path, third_directive


def test_smartscript_dag_contract() -> None:
    assert SMARTSCRIPT_PATH.is_file()
    data = json.loads(SMARTSCRIPT_PATH.read_text(encoding="utf-8"))

    assert data["composition_id"] == "shift-handoff-lossless-3gear"
    assert data["extends"] == "base-3gear-core"
    assert data["schema_version"] == "smartscript.v2"
    assert "model_resolution_policy" in data["metadata"]

    nodes_by_id = {node["id"]: node for node in data["nodes"]}
    expected_nodes = [
        "s0_harvest_full_session",
        "s2_synthesize_handoff_capsule",
        "s1_handoff_capsule_semantic_fidelity_gate",
        "s2_repair_handoff_capsule",
    ]
    for node_id in expected_nodes:
        assert node_id in nodes_by_id

    assert nodes_by_id["s0_harvest_full_session"]["kind"] == "det"
    assert nodes_by_id["s2_synthesize_handoff_capsule"]["kind"] == "agentic_explore"
    assert nodes_by_id["s1_handoff_capsule_semantic_fidelity_gate"]["kind"] == "jev_s1"
    assert nodes_by_id["s2_repair_handoff_capsule"]["kind"] == "agentic_explore"
    assert "s1_handoff_capsule_semantic_fidelity_gate" in nodes_by_id[
        "s2_repair_handoff_capsule"
    ]["depends_on"]

    questions_by_id = {
        q["id"]: q
        for q in nodes_by_id["s1_handoff_capsule_semantic_fidelity_gate"]["spec"][
            "questions"
        ]
    }
    assert questions_by_id["founder_directives_preserved"]["wire_type"] == "noul"
    assert questions_by_id["active_blockers_preserved"]["wire_type"] == "noul"
    assert questions_by_id["escaped_detections_addressed"]["wire_type"] == "noul"
    assert questions_by_id["semantic_fidelity_score"]["wire_type"] == "score"
    assert questions_by_id["fidelity_verdict"]["wire_type"] == "choice"
    assert questions_by_id["fidelity_verdict"]["choices"] == ["pass", "repair"]

    assert isinstance(data["decision_points"], list) and len(data["decision_points"]) >= 3
    assert data["topo_order"] == expected_nodes


def test_s0_harvest_resolves_truncated_fields_and_preserves_all_user_turns_verbatim(
    tmp_path: Path,
) -> None:
    transcript_dir, long_directive, media_path, third_directive = (
        _build_synthetic_transcript_dir(tmp_path)
    )
    cid = "11111111-2222-3333-4444-555555555555"

    harvest = harvest_session_s0(cid, transcript_dir=transcript_dir)

    user_turns = harvest["user_turns"]
    assert len(user_turns) == 3
    assert user_turns[0]["text"] == long_directive
    assert user_turns[0]["has_truncated_resolved"] is True
    assert media_path in user_turns[1]["media_attachments"]
    assert user_turns[2]["text"] == third_directive

    assert harvest["truncated_fields_resolved_count"] >= 1
    assert len(harvest["tool_errors"]) >= 1
    assert len(harvest["hook_denials"]) >= 1
    assert len(harvest["escaped_detections"]) >= 1
    assert len(harvest["step_index_map"]) == 7

    assert isinstance(harvest["anchors"], dict) and len(harvest["anchors"]) > 0
    assert isinstance(harvest["anchor_digest"], str) and len(harvest["anchor_digest"]) == 64


def test_synthesize_offline_fallback_emits_all_five_sections_and_writes_files(
    tmp_path: Path,
) -> None:
    transcript_dir, long_directive, media_path, third_directive = (
        _build_synthetic_transcript_dir(tmp_path)
    )
    out_dir = tmp_path / "handoff_out"
    cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    result = synthesize_lossless_shift_handoff(
        cid,
        out_dir,
        transcript_dir=transcript_dir,
        extra_context={"active_pr": "#3778", "branch": "feat/full-session-lossless-handoff-3778"},
        live_s2=False,
        live_s1=False,
    )

    md_path = Path(result["handoff_md_path"])
    json_path = Path(result["handoff_json_path"])
    assert md_path.name == "SHIFT_HANDOFF.md" and md_path.is_file()
    assert json_path.name == "SHIFT_HANDOFF.json" and json_path.is_file()

    markdown = result["handoff_markdown"]
    for heading in EXPECTED_SECTION_HEADINGS:
        assert heading in markdown

    assert long_directive in markdown
    assert media_path in markdown
    assert third_directive in markdown

    receipt = result["receipt"]
    assert receipt["verbatim_user_turns_total"] == 3
    assert receipt["verbatim_user_turns_preserved"] == receipt["verbatim_user_turns_total"]
    assert receipt["fidelity_passed"] is True
    assert receipt["s0_ms"] >= 0


def test_synthesize_s1_repair_pass_triggered_on_dropped_nuance(
    tmp_path: Path,
) -> None:
    transcript_dir, _long_directive, _media_path, _third_directive = (
        _build_synthetic_transcript_dir(tmp_path)
    )
    out_dir = tmp_path / "handoff_repair"
    cid = "12121212-3434-5656-7878-909090909090"

    openrouter_prompts: list[str] = []

    def fake_openrouter(**kwargs: Any) -> dict[str, Any]:
        prompt_text = str(kwargs.get("prompt") or "")
        if not prompt_text and kwargs.get("messages"):
            prompt_text = json.dumps(kwargs["messages"])
        openrouter_prompts.append(prompt_text)
        capsule = {
            "executive_summary": f"Synthesis pass {len(openrouter_prompts)} completed.",
            "behavioral_post_mortem": [
                {
                    "failure_mode": "Skipped full transcript resolution",
                    "evidence": "step_index 5 HUMAN_INTERVENTION_ESCAPED_DETECTION",
                    "turn_1_upgrade": "Always resolve truncated_fields from transcript_full.jsonl.",
                }
            ],
            "architectural_decisions": [
                {
                    "decision": "Keep S0 verbatim extraction uncapped",
                    "rationale": "Zero silent loss of Founder directives.",
                }
            ],
            "rejected_dead_ends": [
                {
                    "path": "60-line tail truncation",
                    "why_rejected": "Drops early Founder directives and hook denials.",
                }
            ],
            "live_state_and_checklist": [
                "Run S0->S2->S1 handoff gate on every shift boundary."
            ],
        }
        return {"content": json.dumps(capsule), "model": "mock-s2:floor"}

    jev_calls = 0

    def fake_jev_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal jev_calls
        jev_calls += 1
        if jev_calls == 1:
            return {
                "call_id": "jev-call-initial-001",
                "answers": {
                    "founder_directives_preserved": 0.55,
                    "active_blockers_preserved": 0.62,
                    "escaped_detections_addressed": 0.40,
                    "semantic_fidelity_score": 0.52,
                    "fidelity_verdict": "repair",
                },
            }
        return {
            "call_id": "jev-call-repair-002",
            "answers": {
                "founder_directives_preserved": 0.96,
                "active_blockers_preserved": 0.94,
                "escaped_detections_addressed": 0.95,
                "semantic_fidelity_score": 0.95,
                "fidelity_verdict": "pass",
            },
        }

    result = synthesize_lossless_shift_handoff(
        cid,
        out_dir,
        transcript_dir=transcript_dir,
        live_s2=True,
        live_s1=True,
        openrouter_fn=fake_openrouter,
        jev_ask_pack_fn=fake_jev_ask_pack,
    )

    assert len(openrouter_prompts) == 2
    assert jev_calls == 2
    repair_prompt = openrouter_prompts[1].lower()
    assert any(
        axis in repair_prompt
        for axis in (
            "founder_directives_preserved",
            "active_blockers_preserved",
            "escaped_detections_addressed",
            "repair",
        )
    )

    receipt = result["receipt"]
    assert receipt["repair_passes"] == 1
    assert receipt["jev_call_id"] == "jev-call-repair-002"
    assert receipt["fidelity_passed"] is True
    assert receipt["behavioral_upgrades_count"] >= 1


def test_synthesize_redacts_secrets_and_user_home_before_egress(
    tmp_path: Path,
) -> None:
    transcript_dir, _long_directive, _media_path, _third_directive = (
        _build_synthetic_transcript_dir(tmp_path, include_secret=True)
    )
    out_dir = tmp_path / "handoff_redacted"
    cid = "abcdefab-1234-5678-9012-abcdefabcdef"

    fake_key = "sk-" + "SyntheticRedactionTestKey998877665544"
    fake_home = "C:\\" + "Users\\" + "alice"

    captured_s2: list[str] = []
    captured_s1: list[str] = []

    def fake_openrouter(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_s2.append(json.dumps({"args": args, "kwargs": kwargs}, default=str))
        return {
            "content": json.dumps(
                {
                    "executive_summary": "Redacted synthesis.",
                    "behavioral_post_mortem": [],
                    "architectural_decisions": [],
                    "rejected_dead_ends": [],
                    "live_state_and_checklist": [],
                }
            )
        }

    def fake_jev(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured_s1.append(json.dumps({"args": args, "kwargs": kwargs}, default=str))
        return {
            "call_id": "jev-redact-001",
            "answers": {
                "founder_directives_preserved": 0.95,
                "active_blockers_preserved": 0.95,
                "escaped_detections_addressed": 0.95,
                "semantic_fidelity_score": 0.95,
                "fidelity_verdict": "pass",
            },
        }

    synthesize_lossless_shift_handoff(
        cid,
        out_dir,
        transcript_dir=transcript_dir,
        extra_context={"leak_probe_key": fake_key, "leak_probe_path": fake_home + r"\secret.txt"},
        live_s2=True,
        live_s1=True,
        openrouter_fn=fake_openrouter,
        jev_ask_pack_fn=fake_jev,
    )

    assert captured_s2 and captured_s1
    for payload in captured_s2 + captured_s1:
        assert fake_key not in payload
        assert fake_home.lower() not in payload.lower()


def test_cli_module_invocation(tmp_path: Path) -> None:
    transcript_dir, _long_directive, _media_path, _third_directive = (
        _build_synthetic_transcript_dir(tmp_path)
    )
    out_dir = tmp_path / "cli_out"
    cid = "99999999-8888-7777-6666-555555555555"

    exit_code = main(
        [
            "--cid",
            cid,
            "--transcript-dir",
            str(transcript_dir),
            "--out-dir",
            str(out_dir),
            "--no-live-s2",
            "--no-live-s1",
        ]
    )

    assert exit_code == 0
    assert (out_dir / "SHIFT_HANDOFF.md").is_file()
    assert (out_dir / "SHIFT_HANDOFF.json").is_file()
