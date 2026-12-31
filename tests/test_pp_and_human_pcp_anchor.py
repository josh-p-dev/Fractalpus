"""Behavioral & live entrypoint tests for human PCP anchors and /pp + /pcp skills."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO_ROOT / "hooks" / "pcp_recovery_hook.py"


def _load_hook() -> Any:
    mod_name = "pcp_recovery_hook_pv2_test"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_checkpoint_line(transcript: Path, step_index: int, content: str = "compact") -> None:
    line = json.dumps(
        {
            "step_index": step_index,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "created_at": f"2026-12-30T23:55:{step_index % 60:02d}Z",
            "content": content,
        }
    )
    with transcript.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")


def _extract_injected_text(result: dict[str, Any]) -> str:
    steps = result.get("injectSteps") or []
    assert steps, f"Expected injectSteps in {result!r}"
    return str(steps[0]["systemMessage"]["systemMessage"])


def _assert_bomless_lf(path: Path) -> None:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected UTF-8 BOM in {path}"
    assert b"\r\n" not in raw, f"Unexpected CRLF line endings in {path}"


def test_inline_anchor_arm_and_persistence_schema(tmp_path: Path) -> None:
    hook = _load_hook()
    repo = tmp_path / "repo"
    cid = "conv-anchor-inline-1"
    path, doc = hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id=cid,
        scope="conversation",
        inline_text="Always verify live receipts before claiming DONE.",
    )
    expected_path = repo / ".ops" / "pcp_anchors" / f"{cid}.json"
    assert path == expected_path
    assert path.is_file()
    _assert_bomless_lf(path)

    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded == doc
    for key in (
        "schema_version",
        "scope",
        "conversation_id",
        "active",
        "paused",
        "prompt_ref",
        "inline_text",
        "compactions_survived",
        "armed_at",
        "updated_at",
        "last_injected_at",
    ):
        assert key in loaded
    assert loaded["schema_version"] == 1
    assert loaded["scope"] == "conversation"
    assert loaded["conversation_id"] == cid
    assert loaded["active"] is True
    assert loaded["paused"] is False
    assert loaded["prompt_ref"] is None
    assert loaded["inline_text"] == "Always verify live receipts before claiming DONE."
    assert loaded["compactions_survived"] == 0
    assert loaded["last_injected_at"] is None


def test_prompt_ref_expansion_and_combine_with_inline(tmp_path: Path) -> None:
    hook = _load_hook()
    repo = tmp_path / "repo"
    prompts_dir = repo / ".ops" / "prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "AmbitionMaxx.md").write_text(
        "Ship the highest-leverage verified fix with zero fluff.\n",
        encoding="utf-8",
        newline="\n",
    )
    (prompts_dir / "concise_ops.txt").write_text(
        "Keep summaries under 5 bullets.\n",
        encoding="utf-8",
        newline="\n",
    )

    # Case-insensitive match + combined @prompt:<Name> + inline_text
    _path, doc = hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id="conv-prompt-ref",
        prompt_ref="@prompt:ambitionmaxx",
        inline_text="Stay on branch feat/demo.",
    )
    assert doc["prompt_ref"] == "ambitionmaxx"
    resolved = hook.resolve_human_pcp_anchor_text(doc, repo_root=repo)
    assert "Ship the highest-leverage verified fix with zero fluff." in resolved
    assert "Stay on branch feat/demo." in resolved

    # .txt extension fallback
    _path2, doc2 = hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id="conv-prompt-txt",
        prompt_ref="CONCISE_OPS",
    )
    resolved2 = hook.resolve_human_pcp_anchor_text(doc2, repo_root=repo)
    assert resolved2 == "Keep summaries under 5 bullets."


def test_live_compaction_reinjects_and_increments_counter(tmp_path: Path) -> None:
    hook = _load_hook()
    pe = hook._get_pcp_engine()
    repo = tmp_path / "repo"
    (repo / ".ops" / "pcp").mkdir(parents=True)
    (repo / ".ops" / "prompts").mkdir(parents=True)
    (repo / ".ops" / "prompts" / "FocusMode.md").write_text("Focus on tests first.", encoding="utf-8", newline="\n")
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    cid = "conv-live-cp-1"

    pe.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_pv2_test",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        custom_pins=["Verify human PCP anchor"],
        strict_index=True,
    )
    anchor_path, _ = hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id=cid,
        prompt_ref="@prompt:FocusMode",
        inline_text="Never drop error checks.",
    )

    tr.write_text(
        json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "start"}) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    payload = {
        "conversationId": cid,
        "transcriptPath": str(tr),
        "artifactDirectoryPath": str(art),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 2,
    }
    assert hook.handle_pre_invocation(payload) == {}

    # Compaction #1 -> 0 -> 1
    _write_checkpoint_line(tr, 10, "cp-1")
    r1 = hook.handle_pre_invocation(dict(payload, initialNumSteps=11))
    msg1 = _extract_injected_text(r1)
    assert "compactions_survived=1" in msg1
    assert "Focus on tests first." in msg1
    assert "Never drop error checks." in msg1
    for cmd in ("pcp", "pp", "guide", "compact"):
        assert f"[{cmd}](slashCommand;{cmd})" in msg1
    after1 = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert after1["compactions_survived"] == 1
    assert isinstance(after1["last_injected_at"], str) and after1["last_injected_at"]
    _assert_bomless_lf(anchor_path)

    # Immediate next invocation debounces cleanly (no double increment)
    assert hook.handle_pre_invocation(dict(payload, initialNumSteps=12)) == {}
    after_debounce = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert after_debounce["compactions_survived"] == 1

    # Compaction #2 -> 1 -> 2
    _write_checkpoint_line(tr, 20, "cp-2")
    r2 = hook.handle_pre_invocation(dict(payload, initialNumSteps=21))
    msg2 = _extract_injected_text(r2)
    assert "compactions_survived=2" in msg2
    assert "Focus on tests first." in msg2
    after2 = json.loads(anchor_path.read_text(encoding="utf-8"))
    assert after2["compactions_survived"] == 2


def test_conversation_vs_repo_default_and_artifact_fallback(tmp_path: Path) -> None:
    hook = _load_hook()
    repo = tmp_path / "repo"
    art = tmp_path / "art"
    cid = "conv-prec-1"

    # Repo-default anchor
    repo_path, _ = hook.arm_human_pcp_anchor(
        repo_root=repo,
        scope="repo",
        inline_text="Repo default instruction.",
    )
    assert repo_path == repo / ".ops" / "pcp_anchor.json"
    loaded_path, loaded_doc = hook.load_human_pcp_anchor(repo_root=repo, conversation_id=cid)
    assert loaded_path == repo_path
    assert loaded_doc is not None and loaded_doc["inline_text"] == "Repo default instruction."

    # Conversation-scoped overrides repo-default
    conv_path, _ = hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id=cid,
        scope="conversation",
        inline_text="Conversation override instruction.",
    )
    loaded_path2, loaded_doc2 = hook.load_human_pcp_anchor(repo_root=repo, conversation_id=cid)
    assert loaded_path2 == conv_path
    assert loaded_doc2 is not None and loaded_doc2["inline_text"] == "Conversation override instruction."

    # Artifact fallback when no repo root is provided
    art_path, _ = hook.arm_human_pcp_anchor(
        artifact_dir=art,
        conversation_id=cid,
        inline_text="Artifact fallback instruction.",
    )
    assert art_path == art / ".pcp_human_anchor.json"
    loaded_art_path, loaded_art_doc = hook.load_human_pcp_anchor(artifact_dir=art, conversation_id=cid)
    assert loaded_art_path == art_path
    assert loaded_art_doc is not None and loaded_art_doc["inline_text"] == "Artifact fallback instruction."


def test_pause_resume_and_clear_lifecycle(tmp_path: Path) -> None:
    hook = _load_hook()
    pe = hook._get_pcp_engine()
    repo = tmp_path / "repo"
    (repo / ".ops" / "pcp").mkdir(parents=True)
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    cid = "conv-lifecycle-1"

    pe.mint_shift_card(
        conversation_id=cid,
        level="L2",
        role="builder",
        slot="l2_lifecycle",
        parent_conversation_id="conv-l1",
        workspace_root=repo,
        custom_pins=["Verify lifecycle"],
        strict_index=True,
    )
    hook.arm_human_pcp_anchor(
        repo_root=repo,
        conversation_id=cid,
        inline_text="HUMAN ANCHOR SENTINEL",
    )
    tr.write_text("", encoding="utf-8", newline="\n")
    payload = {
        "conversationId": cid,
        "transcriptPath": str(tr),
        "artifactDirectoryPath": str(art),
        "cwd": str(repo),
        "invocationNum": 0,
        "initialNumSteps": 1,
    }

    # Pause -> must NOT inject
    _p, paused_doc = hook.set_human_pcp_paused(True, repo_root=repo, conversation_id=cid)
    assert paused_doc is not None and paused_doc["paused"] is True
    _write_checkpoint_line(tr, 5, "cp-paused")
    r_paused = hook.handle_pre_invocation(dict(payload, initialNumSteps=6))
    assert "HUMAN ANCHOR SENTINEL" not in _extract_injected_text(r_paused)

    # Resume -> MUST inject again
    _p, resumed_doc = hook.set_human_pcp_paused(False, repo_root=repo, conversation_id=cid)
    assert resumed_doc is not None and resumed_doc["paused"] is False
    _write_checkpoint_line(tr, 10, "cp-resumed")
    r_resumed = hook.handle_pre_invocation(dict(payload, initialNumSteps=11))
    assert "HUMAN ANCHOR SENTINEL" in _extract_injected_text(r_resumed)

    # Clear -> must NOT inject
    assert hook.clear_human_pcp_anchor(repo_root=repo, conversation_id=cid) is True
    assert hook.clear_human_pcp_anchor(repo_root=repo, conversation_id=cid) is False
    _write_checkpoint_line(tr, 15, "cp-cleared")
    r_cleared = hook.handle_pre_invocation(dict(payload, initialNumSteps=16))
    assert "HUMAN ANCHOR SENTINEL" not in _extract_injected_text(r_cleared)


@pytest.mark.parametrize("skill_name", ["pp", "pcp"])
def test_skill_frontmatter_and_hygiene(skill_name: str) -> None:
    skill_path = REPO_ROOT / "skills" / skill_name / "SKILL.md"
    if not skill_path.is_file():
        pytest.skip(f"{skill_path} not yet created by parallel skills-author")
    _assert_bomless_lf(skill_path)
    text = skill_path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{skill_path} missing YAML frontmatter opener"
    end_idx = text.find("\n---\n", 4)
    assert end_idx != -1, f"{skill_path} missing YAML frontmatter closer"
    frontmatter = text[4:end_idx]
    assert f"name: {skill_name}" in frontmatter
    assert "description:" in frontmatter
    assert "disable-slash-command: true" not in frontmatter
    assert f"[{skill_name}](slashCommand;{skill_name})" in text
    assert "(slashCommand;/" not in text
