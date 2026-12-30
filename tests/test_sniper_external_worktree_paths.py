"""E2E tests for Issue #4543: sniper PreToolUse edits in external git worktrees."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hooks import fractal_topology_guard
from hooks.guards._paths import _candidate_paths

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=_NO_WINDOW,
    )


def _init_repo_with_external_worktree(
    tmp_path: Path,
    *,
    configured_wt_root: Path | None = None,
    wt_name: str = "sniper-ext",
) -> tuple[Path, Path]:
    repo = tmp_path / "PrimaryRepo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    src_file = repo / "src" / "path" / "to" / "file.rs"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("pub fn ok() -> i32 { 1 }\n", encoding="utf-8")

    other_file = repo / "src" / "path" / "to" / "other.rs"
    other_file.write_text("pub fn other() -> i32 { 2 }\n", encoding="utf-8")

    gov_file = repo / "hooks" / "evil.py"
    gov_file.parent.mkdir(parents=True)
    gov_file.write_text("x = 1\n", encoding="utf-8")

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "topology": {
                    "enforce_topology_hook": True,
                    "forbid_direct_code_edits_at": ["L0", "L1"],
                    "l2_enforce_mode": "strict",
                    "l2_direct_edit_soft_limit": 0,
                    "sniper_max_files": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    if configured_wt_root is not None:
        (ops_dir / "fractalpus.local.json").write_text(
            json.dumps({"paths": {"worktree_root": str(configured_wt_root)}}),
            encoding="utf-8",
        )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    wt_parent = configured_wt_root if configured_wt_root is not None else (tmp_path / "external-wts")
    wt_parent.mkdir(parents=True, exist_ok=True)
    wt_dir = wt_parent / wt_name
    _git(repo, "worktree", "add", "-b", f"feat/{wt_name}", str(wt_dir), "main")
    return repo, wt_dir


def _write_shift_card(
    repo: Path,
    cid: str,
    *,
    level: str,
    sniper_files: list[str],
    worktree_path: Path | None = None,
    owned_globs: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card: dict[str, Any] = {
        "conversation_id": cid,
        "level": level,
        "role": "sniper",
        "sniper": True,
        "sniper_files": sniper_files,
        "status": "active",
    }
    if worktree_path is not None:
        card["worktree_path"] = str(worktree_path)
    if owned_globs is not None:
        card["owned_globs"] = owned_globs
    if extra:
        card.update(extra)
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(json.dumps(card), encoding="utf-8")
    return card_path


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").lower() in {"deny", "block"}:
        return True
    hso = resp.get("hookSpecificOutput")
    return isinstance(hso, dict) and str(hso.get("permissionDecision") or "").lower() in {
        "deny",
        "block",
    }


def _call_edit(
    ws_root: Path,
    target_path: str,
    *,
    cid: str,
    cwd: Path | None = None,
    level: str | None = None,
    card_path: Path | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cwd": str(cwd if cwd is not None else ws_root),
        "conversationId": cid,
        "workspacePaths": [str(ws_root)],
        "tool_name": "edit_file",
        "tool_input": {"Path": target_path},
    }
    if level is not None:
        payload["level"] = level
    if card_path is not None:
        payload["pcp_card_path"] = str(card_path)
    if extra_payload:
        payload.update(extra_payload)
    return fractal_topology_guard.handle_payload(payload)


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("FRACTALPUS_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_SPILLOVER_OPS_DIR", raising=False)


# ---------------------------------------------------------------------------
# Unit regression: _candidate_paths Windows mixed-case handling
# ---------------------------------------------------------------------------


def test_candidate_paths_mixed_case_windows_and_nonexistent(tmp_path: Path) -> None:
    repo = tmp_path / "PrimaryRepo"
    repo.mkdir()
    target = repo / "src" / "new_missing_file.rs"
    target_str = str(target)
    if os.name == "nt":
        # Flip drive letter and directory casing for a non-existent file.
        drive, rest = target_str[0], target_str[1:]
        flipped = (drive.lower() if drive.isupper() else drive.upper()) + rest.replace(
            "PrimaryRepo", "primaryrepo"
        )
        cands = _candidate_paths(flipped, repo)
    else:
        cands = _candidate_paths(target_str, repo)
    assert cands == ["src/new_missing_file.rs"]

    # Equal to root returns [].
    root_str = str(repo)
    if os.name == "nt":
        drive, rest = root_str[0], root_str[1:]
        root_str = (drive.lower() if drive.isupper() else drive.upper()) + rest
    assert _candidate_paths(root_str, repo) == []


# ---------------------------------------------------------------------------
# 1 & 2. Declared sniper_file in external worktree ALLOW; undeclared DENY (L1 + L2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_declared_sniper_file_in_external_worktree_allow_and_undeclared_deny(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, wt_dir = _init_repo_with_external_worktree(tmp_path, wt_name=f"sniper-{level.lower()}")
    cid = f"cid-ext-{level.lower()}"
    card = _write_shift_card(
        repo,
        cid,
        level=level,
        sniper_files=["src/path/to/file.rs"],
    )

    declared = wt_dir / "src" / "path" / "to" / "file.rs"
    undeclared = wt_dir / "src" / "path" / "to" / "other.rs"

    # Declared file inside external linked worktree (with cwd=repo OR cwd=wt_dir) -> ALLOW.
    resp_ok_repo_cwd = _call_edit(repo, str(declared), cid=cid, cwd=repo, level=level, card_path=card)
    assert not _is_denied(resp_ok_repo_cwd), resp_ok_repo_cwd

    resp_ok_wt_cwd = _call_edit(repo, str(declared), cid=cid, cwd=wt_dir, level=level, card_path=card)
    assert not _is_denied(resp_ok_wt_cwd), resp_ok_wt_cwd

    # Undeclared file inside same external worktree -> DENY.
    resp_deny = _call_edit(repo, str(undeclared), cid=cid, cwd=wt_dir, level=level, card_path=card)
    assert _is_denied(resp_deny), resp_deny


# ---------------------------------------------------------------------------
# 3. Spoofed file with matching relative tail in unrelated non-worktree dir -> DENY
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_spoofed_matching_tail_in_unrelated_dir_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, _ = _init_repo_with_external_worktree(tmp_path, wt_name=f"real-{level.lower()}")
    cid = f"cid-spoof-dir-{level.lower()}"
    card = _write_shift_card(repo, cid, level=level, sniper_files=["src/path/to/file.rs"])

    spoof_dir = tmp_path / "totally-unrelated"
    spoof_file = spoof_dir / "src" / "path" / "to" / "file.rs"
    spoof_file.parent.mkdir(parents=True)
    spoof_file.write_text("spoofed\n", encoding="utf-8")

    resp = _call_edit(repo, str(spoof_file), cid=cid, cwd=repo, level=level, card_path=card)
    assert _is_denied(resp), resp
    assert "not in declared sniper_files" in json.dumps(resp), resp


# ---------------------------------------------------------------------------
# 4. Spoofed .git file pointing to foreign repo or missing backlink -> DENY
# ---------------------------------------------------------------------------


def test_spoofed_git_pointer_foreign_repo_and_missing_backlink_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, _ = _init_repo_with_external_worktree(tmp_path, wt_name="real-wt")

    # Foreign real repo with its own real linked worktree.
    foreign_repo = tmp_path / "ForeignRepo"
    foreign_repo.mkdir()
    _git(foreign_repo, "init", "-b", "main")
    _git(foreign_repo, "config", "user.email", "test@example.com")
    _git(foreign_repo, "config", "user.name", "Test User")
    (foreign_repo / "src" / "path" / "to").mkdir(parents=True)
    (foreign_repo / "src" / "path" / "to" / "file.rs").write_text("foreign\n", encoding="utf-8")
    _git(foreign_repo, "add", ".")
    _git(foreign_repo, "commit", "-m", "foreign")
    foreign_wt = tmp_path / "foreign-wts" / "wt-foreign"
    foreign_wt.parent.mkdir(parents=True)
    _git(foreign_repo, "worktree", "add", "-b", "feat/f", str(foreign_wt), "main")

    # Spoofed .git file pointing at a fake gitdir inside PrimaryRepo with NO backlink.
    spoof_no_backlink = tmp_path / "spoof-no-backlink"
    spoof_file = spoof_no_backlink / "src" / "path" / "to" / "file.rs"
    spoof_file.parent.mkdir(parents=True)
    spoof_file.write_text("spoof\n", encoding="utf-8")
    fake_gitdir = repo / ".git" / "worktrees" / "fake-missing-backlink"
    fake_gitdir.mkdir(parents=True)
    (fake_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (spoof_no_backlink / ".git").write_text(f"gitdir: {fake_gitdir}\n", encoding="utf-8")

    cid = "cid-spoof-git"
    card = _write_shift_card(repo, cid, level="L1", sniper_files=["src/path/to/file.rs"])

    resp_foreign = _call_edit(
        repo,
        str(foreign_wt / "src" / "path" / "to" / "file.rs"),
        cid=cid,
        cwd=repo,
        level="L1",
        card_path=card,
    )
    assert _is_denied(resp_foreign), resp_foreign
    assert "not in declared sniper_files" in json.dumps(resp_foreign), resp_foreign

    resp_no_backlink = _call_edit(
        repo,
        str(spoof_file),
        cid=cid,
        cwd=repo,
        level="L1",
        card_path=card,
    )
    assert _is_denied(resp_no_backlink), resp_no_backlink
    assert "not in declared sniper_files" in json.dumps(resp_no_backlink), resp_no_backlink


# ---------------------------------------------------------------------------
# 5. Windows mixed-case drive letter / backslash normalization + cap dedup
# ---------------------------------------------------------------------------


def test_mixed_case_drive_and_backslashes_allow_without_double_counting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, wt_dir = _init_repo_with_external_worktree(tmp_path, wt_name="wt-case-norm")
    cid = "cid-case-norm"
    card = _write_shift_card(repo, cid, level="L2", sniper_files=["src/path/to/file.rs"])

    target = wt_dir / "src" / "path" / "to" / "file.rs"
    target_posix = target.as_posix()
    target_win = str(target).replace("/", "\\")
    if os.name == "nt":
        drive, rest = target_posix[0], target_posix[1:]
        target_posix = (drive.lower() if drive.isupper() else drive.upper()) + rest
        wdrive, wrest = target_win[0], target_win[1:]
        target_win = (wdrive.upper() if wdrive.islower() else wdrive.lower()) + wrest

    # Three different representations of the exact same file must all ALLOW
    # and must NOT double-count against sniper_max_files=1.
    for variant in (target_win, target_posix, r".\src\path\to\file.rs"):
        resp = _call_edit(repo, variant, cid=cid, cwd=wt_dir, level="L2", card_path=card)
        assert not _is_denied(resp), f"Denied variant {variant!r}: {resp}"


# ---------------------------------------------------------------------------
# 6. External worktree allowed when ws_root is another linked worktree or subdir
# ---------------------------------------------------------------------------


def test_external_worktree_allowed_from_sibling_linked_worktree_and_repo_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, wt_a = _init_repo_with_external_worktree(tmp_path, wt_name="wt-a")
    wt_b = tmp_path / "other-wts" / "wt-b"
    wt_b.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", "feat/wt-b", str(wt_b), "main")

    target_in_b = wt_b / "src" / "path" / "to" / "file.rs"

    # Case A: ws_root is linked worktree wt_a, editing declared file in wt_b -> ALLOW.
    cid_a = "cid-from-wta"
    card_a = _write_shift_card(repo, cid_a, level="L1", sniper_files=["src/path/to/file.rs"])
    resp_a = _call_edit(wt_a, str(target_in_b), cid=cid_a, cwd=wt_b, level="L1", card_path=card_a)
    assert not _is_denied(resp_a), resp_a

    # Case B: ws_root is a subdirectory of PrimaryRepo, editing declared file in wt_b -> ALLOW.
    subdir = repo / "src" / "path"
    cid_sub = "cid-from-subdir"
    card_sub = _write_shift_card(repo, cid_sub, level="L1", sniper_files=["src/path/to/file.rs"])
    resp_sub = _call_edit(
        subdir, str(target_in_b), cid=cid_sub, cwd=wt_b, level="L1", card_path=card_sub
    )
    assert not _is_denied(resp_sub), resp_sub


# ---------------------------------------------------------------------------
# 7. Registered worktree_path under configured paths.worktree_root vs unregistered non-git dir
# ---------------------------------------------------------------------------


def test_configured_worktree_root_registered_allowed_unregistered_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    configured_root = tmp_path / "custom-wt-root"
    repo, _ = _init_repo_with_external_worktree(
        tmp_path, configured_wt_root=configured_root, wt_name="linked-in-root"
    )

    # Non-git directory explicitly registered via worktree_path under configured worktree_root -> ALLOW.
    reg_dir = configured_root / "registered-nongit"
    reg_file = reg_dir / "src" / "path" / "to" / "file.rs"
    reg_file.parent.mkdir(parents=True)
    reg_file.write_text("ok\n", encoding="utf-8")

    # Unregistered non-git directory under same configured worktree_root -> DENY.
    unreg_dir = configured_root / "unregistered-nongit"
    unreg_file = unreg_dir / "src" / "path" / "to" / "file.rs"
    unreg_file.parent.mkdir(parents=True)
    unreg_file.write_text("nope\n", encoding="utf-8")

    cid = "cid-configured-wt"
    card = _write_shift_card(
        repo,
        cid,
        level="L1",
        sniper_files=["src/path/to/file.rs"],
        worktree_path=reg_dir,
    )

    resp_reg = _call_edit(repo, str(reg_file), cid=cid, cwd=repo, level="L1", card_path=card)
    assert not _is_denied(resp_reg), resp_reg

    resp_unreg = _call_edit(repo, str(unreg_file), cid=cid, cwd=repo, level="L1", card_path=card)
    assert _is_denied(resp_unreg), resp_unreg
    assert "not in declared sniper_files" in json.dumps(resp_unreg), resp_unreg

    # Spoofed .git inside even the registered dir pointing to a foreign repo -> DENY.
    evil_reg_file = reg_dir / "sub" / "file.rs"
    evil_reg_file.parent.mkdir(parents=True)
    evil_reg_file.write_text("bad\n", encoding="utf-8")
    (reg_dir / ".git").write_text("gitdir: /nonexistent/foreign/.git/worktrees/x\n", encoding="utf-8")
    resp_spoof_reg = _call_edit(
        repo, str(evil_reg_file), cid=cid, cwd=repo, level="L1", card_path=card
    )
    assert _is_denied(resp_spoof_reg), resp_spoof_reg
    assert "not in declared sniper_files" in json.dumps(resp_spoof_reg), resp_spoof_reg


# ---------------------------------------------------------------------------
# Bonus: velocity_tier == "S" block with owned_globs on external worktree
# ---------------------------------------------------------------------------


def test_velocity_tier_s_owned_globs_external_worktree_and_gov_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(tmp_path, monkeypatch)
    repo, wt_dir = _init_repo_with_external_worktree(tmp_path, wt_name="wt-tier-s")
    cid = "cid-tier-s-l0"
    card = _write_shift_card(
        repo,
        cid,
        level="L0",
        sniper_files=[],
        owned_globs=["src/**/*.rs", "hooks/**"],
        extra={"tier": "S"},
    )

    allowed_file = wt_dir / "src" / "path" / "to" / "file.rs"
    gov_file = wt_dir / "hooks" / "evil.py"

    resp_ok = _call_edit(repo, str(allowed_file), cid=cid, cwd=wt_dir, level="L0", card_path=card)
    assert not _is_denied(resp_ok), resp_ok

    resp_gov = _call_edit(repo, str(gov_file), cid=cid, cwd=wt_dir, level="L0", card_path=card)
    assert _is_denied(resp_gov), resp_gov
