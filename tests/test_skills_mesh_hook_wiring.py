"""Behavioral regression tests wiring SessionStart and PreToolUse to skills_mesh.autonomic_dispatcher."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.skills_mesh import autonomic_dispatcher
from hooks import pre_tool_use_dispatcher, session_start


def _write_active_mission(repo_root: Path, *, include_current: bool = True) -> Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    mission = {
        "schema": "fractalpus.mission.v1",
        "status": "active",
        "scope_repo": str(repo_root),
        "superseded_by": None,
        "revision": 1,
        "authorized_by": "test-suite",
        "updated_utc": "2026-12-27T00:00:00Z",
    }
    (ops_dir / "MISSION.json").write_text(json.dumps(mission), encoding="utf-8")
    # Prevent day0 auto-awakening side effects during unit test.
    (ops_dir / "day0_awakening.json").write_text(json.dumps({"awakened_now": False}), encoding="utf-8")
    if include_current:
        (ops_dir / "CURRENT.md").write_text("# Live Mission\n\nShip #3492 hook wiring.\n", encoding="utf-8")
    return ops_dir


def _write_skills_mesh_index(repo_root: Path, payload: dict[str, Any]) -> Path:
    index_path = repo_root / autonomic_dispatcher.DEFAULT_INDEX_REL_PATH
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(payload), encoding="utf-8")
    return index_path


def _extract_session_start_text(resp: dict[str, Any]) -> str:
    inject_steps = resp.get("injectSteps")
    if isinstance(inject_steps, list):
        parts: list[str] = []
        for step in inject_steps:
            if isinstance(step, dict):
                sm = step.get("systemMessage")
                if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str):
                    parts.append(sm["systemMessage"])
        if parts:
            return "\n".join(parts)
    if isinstance(resp.get("systemMessage"), str):
        return resp["systemMessage"]
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict) and isinstance(hso.get("additionalContext"), str):
        return hso["additionalContext"]
    return ""


def test_session_start_invokes_autonomic_dispatcher_and_surfaces_receipt(tmp_path: Path) -> None:
    _write_active_mission(tmp_path, include_current=True)
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "mission-guard-skill",
                    "autonomic_hooks": ["SessionStart"],
                    "priority": 10,
                }
            ]
        },
    )

    resp = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": "conv-ss-match-1",
        }
    )
    text = _extract_session_start_text(resp)
    assert "Ship #3492 hook wiring." in text
    assert "[SKILLS-MESH:SessionStart]" in text
    assert "mission-guard-skill" in text
    assert "status=ok" in text


def test_session_start_without_current_md_still_dispatches_skills_mesh(tmp_path: Path) -> None:
    _write_active_mission(tmp_path, include_current=False)
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "boot-only-skill",
                    "autonomic_hooks": ["SessionStart"],
                }
            ]
        },
    )

    resp = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": "conv-ss-nocurrent",
        }
    )
    text = _extract_session_start_text(resp)
    assert "[SKILLS-MESH:SessionStart]" in text
    assert "boot-only-skill" in text


def test_session_start_no_index_or_no_match_preserves_contract_and_no_noise(tmp_path: Path) -> None:
    _write_active_mission(tmp_path, include_current=True)
    resp_no_idx = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": "conv-ss-noidx",
        }
    )
    text_no_idx = _extract_session_start_text(resp_no_idx)
    assert "Ship #3492 hook wiring." in text_no_idx
    assert "[SKILLS-MESH:SessionStart]" not in text_no_idx

    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "stop-only-skill",
                    "autonomic_hooks": ["Stop"],
                }
            ]
        },
    )
    resp_nomatch = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": "conv-ss-nomatch",
        }
    )
    text_nomatch = _extract_session_start_text(resp_nomatch)
    assert "Ship #3492 hook wiring." in text_nomatch
    assert "[SKILLS-MESH:SessionStart]" not in text_nomatch


def test_session_start_fails_open_when_dispatcher_raises(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_active_mission(tmp_path, include_current=True)
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "boom-skill",
                    "autonomic_hooks": ["SessionStart"],
                }
            ]
        },
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated dispatcher failure")

    monkeypatch.setattr(autonomic_dispatcher, "dispatch_event", _boom)

    resp = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "workspacePaths": [str(tmp_path)],
            "conversationId": "conv-ss-boom",
        }
    )
    text = _extract_session_start_text(resp)
    assert "Ship #3492 hook wiring." in text
    assert "[SKILLS-MESH:SessionStart]" not in text


def test_pre_tool_use_invokes_autonomic_dispatcher_for_matching_rule(tmp_path: Path) -> None:
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "pytest-reflex",
                    "autonomic_hooks": {
                        "PreToolUse": {
                            "patterns": ["pytest"],
                        }
                    },
                }
            ]
        },
    )

    codex_payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(tmp_path),
        "tool_name": "bash",
        "tool_input": {"command": "pytest tests/test_demo.py"},
        "session_id": "codex-ptu-match",
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(codex_payload, allow_native=False)
    assert str(resp.get("decision") or "").lower() not in {"deny", "block"}
    hso = resp.get("hookSpecificOutput")
    assert isinstance(hso, dict)
    combined = f"{resp.get('additionalContext', '')}\n{hso.get('additionalContext', '')}"
    assert "[SKILLS-MESH:PreToolUse]" in combined
    assert "pytest-reflex" in combined


def test_pre_tool_use_preserves_antigravity_contract_and_denies(tmp_path: Path) -> None:
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "always-pre",
                    "autonomic_hooks": ["PreToolUse"],
                }
            ]
        },
    )

    # Benign Antigravity call (toolCall envelope): strict protojson strips additionalContext.
    benign = {
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
        "toolCall": {
            "name": "read_file",
            "args": {"Path": str(tmp_path / "README.md")},
        },
    }
    benign_resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(benign, allow_native=False)
    assert str(benign_resp.get("decision") or "").lower() not in {"deny", "block"}
    assert "additionalContext" not in benign_resp

    # Secret write must remain denied even when a matching PreToolUse skill rule exists.
    secret_write = {
        "cwd": str(tmp_path),
        "tool_name": "write_file",
        "tool_input": {
            "TargetFile": str(tmp_path / ".env"),
            "CodeContent": "SECRET=value",
        },
    }
    deny_resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(secret_write, allow_native=False)
    assert str(deny_resp.get("decision") or "").lower() in {"deny", "block"}


def test_pre_tool_use_fails_open_when_dispatcher_raises(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "exploding-skill",
                    "autonomic_hooks": ["PreToolUse"],
                }
            ]
        },
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated pre_tool_use dispatcher crash")

    monkeypatch.setattr(autonomic_dispatcher, "dispatch_event", _boom)

    codex_payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(tmp_path),
        "tool_name": "bash",
        "tool_input": {"command": "echo ok"},
        "session_id": "codex-ptu-boom",
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(codex_payload, allow_native=False)
    assert str(resp.get("decision") or "").lower() not in {"deny", "block"}
    assert "[SKILLS-MESH:PreToolUse]" not in str(resp.get("additionalContext") or "")


def test_fast_path_skip_latency_and_no_dispatcher_import(tmp_path: Path, monkeypatch: Any) -> None:
    # Ensure no matching index exists; fast path must stay under 5ms and avoid importing dispatcher.
    monkeypatch.setitem(sys.modules, "fractalpus.skills_mesh.autonomic_dispatcher", None)

    iterations = 20
    t0 = time.perf_counter()
    for _ in range(iterations):
        assert session_start._dispatch_skills_mesh_session_start(tmp_path) == ""
        assert (
            pre_tool_use_dispatcher._run_skills_mesh_pre_tool_use(
                {"cwd": str(tmp_path), "tool_name": "bash", "tool_input": {"command": "echo hi"}}
            )
            == ""
        )
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / iterations
    assert avg_ms < 5.0, f"Expected fast-path skip <5ms, got {avg_ms:.3f}ms"

    # Also test when an index exists for an unrelated surface (Stop only).
    _write_skills_mesh_index(
        tmp_path,
        {
            "skills": [
                {
                    "name": "stop-only",
                    "autonomic_hooks": ["Stop"],
                }
            ]
        },
    )
    t1 = time.perf_counter()
    for _ in range(iterations):
        assert session_start._dispatch_skills_mesh_session_start(tmp_path) == ""
        assert (
            pre_tool_use_dispatcher._run_skills_mesh_pre_tool_use(
                {"cwd": str(tmp_path), "tool_name": "bash", "tool_input": {"command": "echo hi"}}
            )
            == ""
        )
    avg_unmatched_ms = ((time.perf_counter() - t1) * 1000.0) / iterations
    assert avg_unmatched_ms < 5.0, f"Expected unmatched-surface skip <5ms, got {avg_unmatched_ms:.3f}ms"
