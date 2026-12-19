"""Wave 6F P0/P1 regression tests for hooks/fractal_topology_guard.py and scripts/pcp_engine.py.

Covers:
  - P1-B1: apply_patch fail-closed parsing (case-insensitive, unified diff, diff --git,
    patch/input/content/text + nested dicts, empty/unparseable payloads denied at L0/L1).
  - Live L3 Bug #1: linked-worktree resolve_shift_card() finds primary repo/configured shifts
    cards (pure-Python .git/commondir + git fallback, cross-repo isolation preserved).
  - Live L3 Bug #2: Mode B leaf subagents resolve to worker when parentConversationId points
    to an L2/L3 card or explicit subagent metadata is set; L0/L1/unknown still fail closed.
  - P1-B3: _load_l2_state() prefers fresher fallback sidecar over stale/corrupt primary.
  - P1-D8: normalize_level() stops silently promoting invalid levels to "l0".
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = REPO_ROOT / "hooks" / "fractal_topology_guard.py"
PCP_SCRIPT = REPO_ROOT / "scripts" / "pcp_engine.py"

sys.path.insert(0, str(REPO_ROOT / "hooks"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fractal_topology_guard as ftg  # noqa: E402
import pcp_engine  # noqa: E402


def _run_guard_subprocess(payload: dict[str, Any], *, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ.copy()
    env.pop("FRACTALPUS_LEVEL", None)
    env.pop("PCP_LEVEL", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-B", str(GUARD_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Guard exited {proc.returncode}: stderr={proc.stderr!r}"
    assert proc.stdout.strip(), f"Empty stdout from guard: stderr={proc.stderr!r}"
    return json.loads(proc.stdout)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"


def _make_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    primary = tmp_path / "primary_repo"
    primary.mkdir()
    _git(primary, "init", "-b", "main")
    _git(primary, "config", "user.email", "test@example.com")
    _git(primary, "config", "user.name", "Test User")
    (primary / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(primary, "add", "README.md")
    _git(primary, "commit", "-m", "init")
    linked = tmp_path / "linked_wt"
    _git(primary, "worktree", "add", "-b", "feat/l3-slice", str(linked))
    return primary, linked


# ---------------------------------------------------------------------------
# P1-B1: apply_patch fail-closed at L0/L1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ("L0", "L1"))
@pytest.mark.parametrize(
    "args",
    (
        {"patch": "*** update file: scripts/foo.py\n@@\n-a\n+b\n"},
        {"patch": "*** add file: scripts/new.py\n+print(1)\n"},
        {"patch": "*** delete file: scripts/old.py\n"},
        {"patch": "*** update file: .ops/CURRENT.md\n*** move to: scripts/moved.py\n"},
        {"patch": "--- a/scripts/foo.py\n+++ b/scripts/foo.py\n@@ -1 +1 @@\n-a\n+b\n"},
        {"patch": "--- scripts/foo.py\n+++ scripts/foo.py\n@@ -1 +1 @@\n-a\n+b\n"},
        {"patch": "--- /dev/null\n+++ b/scripts/new.py\n@@ -0,0 +1 @@\n+x\n"},
        {"patch": "--- a/scripts/foo.py\t2026-01-01 00:00:00\n+++ b/scripts/foo.py\t2026-01-01 00:00:01\n"},
        {"patch": "diff --git a/scripts/foo.py b/scripts/foo.py\nnew file mode 100644\n"},
        {"patch": '*** update file: .ops/CURRENT.md\n@@\n+ok\ndiff --git "a/my dir/evil.py" "b/my dir/evil.py"\nold mode 100644\nnew mode 100755\n'},
        {"text": "*** Update File: scripts/foo.py\n@@\n-a\n+b\n"},
        {"input": "*** update file: scripts/foo.py\n"},
        {"content": "--- a/scripts/foo.py\n+++ b/scripts/foo.py\n"},
        {"patch": "", "text": "*** update file: scripts/foo.py\n"},
        {"input": {"patch": "*** update file: scripts/foo.py\n"}},
        # Empty / unparseable payloads MUST fail closed at L0/L1
        {},
        {"patch": ""},
        {"patch": "   \n\t\n"},
        {"patch": "not a valid patch header at all"},
        {"patch": "--- /dev/null\n+++ /dev/null\n"},
        # Mixed allowed + forbidden path MUST deny
        {"patch": "*** update file: .ops/CURRENT.md\n*** update file: scripts/evil.py\n"},
    ),
)
def test_p1_b1_apply_patch_denied_at_coordinator_levels(
    tmp_path: Path, level: str, args: dict[str, Any]
) -> None:
    resp = _run_guard_subprocess({
        "cwd": str(tmp_path),
        "level": level,
        "toolCall": {"name": "apply_patch", "args": args},
    })
    assert resp.get("decision") == "deny", (level, args, resp)


@pytest.mark.parametrize(
    "args",
    (
        {"patch": "*** update file: .ops/CURRENT.md\n@@\n-old\n+new\n"},
        {"text": "--- a/.ops/CURRENT.md\n+++ b/.ops/CURRENT.md\n@@ -1 +1 @@\n-old\n+new\n"},
        {"input": "*** add file: briefs/l1_task_brief.md\n+# Brief\n"},
        {"patch": "--- /dev/null\n+++ b/.ops/plan.md\n@@ -0,0 +1 @@\n+# Plan\n"},
        {"patch": "*** update file: .ops/CURRENT.md\n@@\n--- note about flag\n+updated note\n"},
    ),
)
def test_p1_b1_apply_patch_allowed_for_coordinator_ops_paths(
    tmp_path: Path, args: dict[str, Any]
) -> None:
    resp = _run_guard_subprocess({
        "cwd": str(tmp_path),
        "level": "L0",
        "toolCall": {"name": "apply_patch", "args": args},
    })
    assert resp.get("decision") == "allow", (args, resp)


def test_p1_b1_apply_patch_tool_name_case_insensitive(tmp_path: Path) -> None:
    resp = _run_guard_subprocess({
        "cwd": str(tmp_path),
        "level": "L0",
        "toolCall": {"name": "Apply_Patch", "args": {"patch": "*** update file: scripts/evil.py\n"}},
    })
    assert resp.get("decision") == "deny", resp


# ---------------------------------------------------------------------------
# Live L3 Bug #1: linked-worktree shift card lookup
# ---------------------------------------------------------------------------


def test_live_l3_bug1_linked_worktree_finds_primary_repo_ops_shift_card(tmp_path: Path) -> None:
    primary, linked = _make_repo_with_worktree(tmp_path)
    l3_cid = "cid-l3-linked-wt-1"
    pcp_engine.mint_shift_card(
        conversation_id=l3_cid,
        level="L3",
        role="builder",
        slot="l3_wt_slice",
        workspace_root=primary,
        strict_index=True,
    )

    assert pcp_engine.resolve_primary_repo_root(linked) == primary.resolve()

    subdir = linked / "nested" / "pkg"
    subdir.mkdir(parents=True)
    ws_from_sub = pcp_engine.resolve_workspace_root(subdir)
    assert ws_from_sub is not None and pcp_engine.paths_equal(ws_from_sub, linked)

    card, source, path = pcp_engine.resolve_shift_card(conversation_id=l3_cid, cwd=subdir)
    assert source == "repo_ops_shift_index", (source, path, card)
    assert card["level"] == "L3"
    assert path is not None and pcp_engine.paths_equal(path.parent.parent.parent, primary)

    # Guard subprocess inside linked worktree resolves L3 and allows direct edit.
    resp = _run_guard_subprocess({
        "cwd": str(linked),
        "conversationId": l3_cid,
        "toolCall": {"name": "edit_file", "args": {"Path": str(linked / "scripts" / "foo.py")}},
    })
    assert resp.get("decision") == "allow", resp


def test_live_l3_bug1_linked_worktree_finds_primary_configured_shifts_dir(tmp_path: Path) -> None:
    primary, linked = _make_repo_with_worktree(tmp_path)
    shifts_dir = tmp_path / "central_shifts"
    (primary / ".ops").mkdir(parents=True, exist_ok=True)
    (primary / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(shifts_dir)}}),
        encoding="utf-8",
    )
    l3_cid = "cid-l3-central-wt"
    pcp_engine.mint_shift_card(
        conversation_id=l3_cid,
        level="L3",
        role="verifier",
        slot="l3_central_wt",
        workspace_root=primary,
        shifts_dir=shifts_dir,
        strict_index=True,
    )

    card, source, path = pcp_engine.resolve_shift_card(conversation_id=l3_cid, cwd=linked)
    assert source == "configured_shifts_index", (source, path, card)
    assert card["level"] == "L3"


def test_live_l3_bug1_pure_python_gitdir_without_git_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, linked = _make_repo_with_worktree(tmp_path)
    l3_cid = "cid-l3-no-git-bin"
    pcp_engine.mint_shift_card(
        conversation_id=l3_cid,
        level="L3",
        role="builder",
        slot="l3_no_git",
        workspace_root=primary,
        strict_index=True,
    )

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError("git unavailable")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert pcp_engine.resolve_primary_repo_root(linked) == primary.resolve()
    card, source, _ = pcp_engine.resolve_shift_card(conversation_id=l3_cid, cwd=linked)
    assert source == "repo_ops_shift_index" and card["level"] == "L3"


def test_live_l3_bug1_cross_repo_card_still_rejected(tmp_path: Path) -> None:
    _primary, linked = _make_repo_with_worktree(tmp_path)
    other_repo = tmp_path / "unrelated_repo"
    other_repo.mkdir()
    l3_cid = "cid-l3-other-repo"
    shifts_dir = tmp_path / "shared_shifts"
    pcp_engine.mint_shift_card(
        conversation_id=l3_cid,
        level="L3",
        role="builder",
        slot="l3_other",
        workspace_root=other_repo,
        shifts_dir=shifts_dir,
        strict_index=True,
    )
    (_primary / ".ops").mkdir(parents=True, exist_ok=True)
    (_primary / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(shifts_dir)}}),
        encoding="utf-8",
    )

    card, source, path = pcp_engine.resolve_shift_card(conversation_id=l3_cid, cwd=linked)
    assert source == "interactive_default" and path is None
    assert card["level"] == "L0"


# ---------------------------------------------------------------------------
# Live L3 Bug #2: Mode B leaf subagent handling (zero L0/L1 weakening)
# ---------------------------------------------------------------------------


def test_live_l3_bug2_mode_b_leaf_subagent_and_fail_closed_security(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for cid, lvl in (
        ("cid-parent-l0", "L0"),
        ("cid-parent-l1", "L1"),
        ("cid-parent-l2", "L2"),
        ("cid-parent-l3", "L3"),
    ):
        pcp_engine.mint_shift_card(
            conversation_id=cid,
            level=lvl,
            role="coordinator" if lvl in ("L0", "L1") else "builder",
            slot=f"slot_{lvl.lower()}",
            workspace_root=repo,
            strict_index=True,
        )

    edit_call = {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "target.py")}}

    # L2 and L3 parents allow Mode B leaf child without its own shift card.
    for parent_cid in ("cid-parent-l2", "cid-parent-l3"):
        resp = _run_guard_subprocess({
            "cwd": str(repo),
            "conversationId": f"leaf-of-{parent_cid}",
            "parentConversationId": parent_cid,
            "toolCall": edit_call,
        })
        assert resp.get("decision") == "allow", (parent_cid, resp)

    # Explicit subagent metadata without conflicting parent also resolves to worker.
    resp_flag = _run_guard_subprocess({
        "cwd": str(repo),
        "conversationId": "leaf-explicit-flag",
        "isSubagent": True,
        "toolCall": edit_call,
    })
    assert resp_flag.get("decision") == "allow", resp_flag

    # Security invariant: L0/L1/unknown parents MUST fail closed even if isSubagent=True.
    for bad_parent in ("cid-parent-l0", "cid-parent-l1", "cid-parent-missing"):
        resp_bad = _run_guard_subprocess({
            "cwd": str(repo),
            "conversationId": f"leaf-of-{bad_parent}",
            "parentConversationId": bad_parent,
            "isSubagent": True,
            "toolCall": edit_call,
        })
        assert resp_bad.get("decision") == "deny", (bad_parent, resp_bad)

    # Security invariant: unknown top-level conversation (no card, no parent, no flag) -> L0 deny.
    resp_unknown = _run_guard_subprocess({
        "cwd": str(repo),
        "conversationId": "cid-unknown-top-level",
        "toolCall": edit_call,
    })
    assert resp_unknown.get("decision") == "deny", resp_unknown

    # Mode B leaf child still cannot launch depth > L3 (L4+).
    resp_l4 = _run_guard_subprocess({
        "cwd": str(repo),
        "conversationId": "leaf-l4-attempt",
        "parentConversationId": "cid-parent-l2",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "fractalpus bus launch-one --level L4 --role builder"},
        },
    })
    assert resp_l4.get("decision") == "deny", resp_l4
    assert "L4+" in resp_l4.get("reason", ""), resp_l4


# ---------------------------------------------------------------------------
# P1-B3: Prefer fresher fallback sidecar over stale primary
# ---------------------------------------------------------------------------


def _write_sidecar(path: Path, data: dict[str, Any], mtime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


def test_p1_b3_prefers_fresher_fallback_sidecar(tmp_path: Path) -> None:
    art_dir = tmp_path / "art"
    payload = {"artifactDirectoryPath": str(art_dir), "conversationId": "cid-b3-test"}
    primary = ftg._l2_state_path(payload)
    fallback = ftg._l2_temp_state_path(payload)
    assert primary != fallback

    try:
        # Case 1: Fallback has more edited_files + pending_nudge=True + newer mtime.
        _write_sidecar(primary, {"edited_files": ["a.py"], "pending_nudge": False}, 1_000_000_000)
        _write_sidecar(fallback, {"edited_files": ["a.py", "b.py"], "pending_nudge": True}, 2_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["edited_files"] == ["a.py", "b.py"]
        assert st["pending_nudge"] is True

        # Case 2: Equal mtime, fallback has more edited_files.
        _write_sidecar(primary, {"edited_files": ["a.py"], "pending_nudge": False}, 3_000_000_000)
        _write_sidecar(fallback, {"edited_files": ["a.py", "b.py"], "pending_nudge": True}, 3_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["edited_files"] == ["a.py", "b.py"]
        assert st["pending_nudge"] is True

        # Case 3: Equal edited_files, fallback has newer mtime (e.g., nudge consumed).
        _write_sidecar(primary, {"edited_files": ["a.py", "b.py"], "pending_nudge": True}, 4_000_000_000)
        _write_sidecar(fallback, {"edited_files": ["a.py", "b.py"], "pending_nudge": False}, 5_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["pending_nudge"] is False

        # Case 4: Equal edited_files & mtime, pending_nudge=True breaks tie.
        _write_sidecar(primary, {"edited_files": ["a.py"], "pending_nudge": False}, 6_000_000_000)
        _write_sidecar(fallback, {"edited_files": ["a.py"], "pending_nudge": True}, 6_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["pending_nudge"] is True

        # Case 5: Fresher primary beats stale fallback.
        _write_sidecar(primary, {"edited_files": ["a.py", "b.py", "c.py"], "pending_nudge": False}, 7_000_000_000)
        _write_sidecar(fallback, {"edited_files": ["a.py"], "pending_nudge": True}, 6_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["edited_files"] == ["a.py", "b.py", "c.py"]

        # Case 6: Corrupt primary JSON does not shadow valid fallback.
        primary.write_text("{corrupt", encoding="utf-8")
        _write_sidecar(fallback, {"edited_files": ["x.py"], "pending_nudge": True}, 8_000_000_000)
        st = ftg._load_l2_state(payload)
        assert st["edited_files"] == ["x.py"]
        assert st["pending_nudge"] is True
    finally:
        fallback.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# P1-D8: normalize_level() rejects invalid levels instead of promoting to "l0"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ("L4", "l5", "level-9", "typo", "", None, "admin"))
def test_p1_d8_normalize_level_no_silent_l0_promotion(bad: str | None) -> None:
    assert pcp_engine.normalize_level(bad) is None
    assert pcp_engine.normalize_level(bad, default="l2") == "l2"
    assert pcp_engine.normalize_level(bad, default="worker") == "worker"
    with pytest.raises(ValueError):
        pcp_engine.normalize_level(bad, strict=True)


def test_p1_d8_mint_and_render_reject_invalid_levels(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        pcp_engine.mint_shift_card(
            conversation_id="cid-bad-lvl",
            level="L4",
            role="builder",
            slot="bad_slot",
            workspace_root=tmp_path,
        )

    proc = subprocess.run(
        [sys.executable, "-B", str(PCP_SCRIPT), "render", "--level", "L4", "--cwd", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "Invalid level" in proc.stderr
