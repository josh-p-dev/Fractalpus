"""Tests for hierarchical SmartScript store, adhoc_interceptor defaults, and PS 5.1."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.init_autonomy_picker import (
    AUTONOMY_PROFILES,
    resolve_autonomy_selection,
)
from fractalpus.smartscripts import __main__ as ss_main
from fractalpus.smartscripts.adhoc_interceptor import (
    SmartScriptHealthCache,
    clear_health_cache,
    evaluate_shell_command,
    get_smartscript_health,
)
from fractalpus.smartscripts.runtime_cells.store import (
    SmartScriptStore,
    resolve_primary_repo_root,
    resolve_smartscript_store_hierarchy,
)
from hooks.guards.smartscript_adhoc_guard import (
    _handle_pre_tool_use,
    evaluate_pre_tool_use,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_skill(
    store_dir: Path,
    skill_id: str,
    *,
    workflow_name: str | None = None,
    version: int = 1,
    enabled: bool = True,
    degraded: bool = False,
    health_state: str = "healthy",
    marker: str = "ok",
    include_index: bool = True,
) -> Path:
    sdir = store_dir / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    script_name = f"v{version}_script.py"
    script_path = sdir / script_name
    script_source = (
        f"def run(inputs=None):\n"
        f"    return {{'ok': True, 'marker': {marker!r}, 'exit_code': 0}}\n"
    )
    script_path.write_text(script_source, encoding="utf-8")

    from fractalpus.smartscripts.compiler import SmartScriptManifest

    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=workflow_name or skill_id,
        version=version,
        provenance="live_execution",
        verified_run_count=2,
        input_schema=[],
        preconditions=[],
        steps=[],
        postconditions=[],
        enabled=enabled,
        degraded=degraded,
        rollback_disabled=False,
        script_filename=script_name,
    )
    manifest.script_sha256 = hashlib.sha256(script_path.read_bytes()).hexdigest()
    manifest_data = manifest.to_dict()
    manifest_data["health_state"] = health_state
    _write_json(sdir / f"v{version}.manifest.json", manifest_data)
    _write_json(sdir / "active.json", {"skill_id": skill_id, "active_version": version})

    if include_index:
        idx_path = store_dir / "capability_index.json"
        if idx_path.is_file():
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
        else:
            idx = {"schema_version": "1.0", "skills": []}
        skills = [s for s in idx.get("skills", []) if s.get("skill_id") != skill_id]
        skills.append(
            {
                "skill_id": skill_id,
                "active_version": f"v{version}",
                "health_state": health_state,
            }
        )
        idx["skills"] = skills
        _write_json(idx_path, idx)
    return sdir


def _init_git_repo_and_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "primary_repo"
    wt = tmp_path / "external_wt"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "README.md"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", "feat/wt-test", str(wt)],
        check=True,
        capture_output=True,
    )
    return repo, wt


def test_hierarchy_discovers_primary_root_and_respects_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, wt = _init_git_repo_and_worktree(tmp_path)
    fake_home = tmp_path / "fake_home"
    depot_packs = fake_home / ".smartscript-depot" / "packs"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert resolve_primary_repo_root(wt) == repo.resolve()
    assert resolve_primary_repo_root(repo) == repo.resolve()

    wt_store_dir = wt / ".ops" / "smartscripts"
    primary_store_dir = repo / ".ops" / "smartscripts"
    hierarchy = resolve_smartscript_store_hierarchy(wt_store_dir)
    assert hierarchy == [wt_store_dir, primary_store_dir.resolve(), depot_packs]

    # Seed skills across all 3 layers to verify precedence: worktree > primary > depot
    _write_skill(
        depot_packs, "shared-skill", workflow_name="from-depot", marker="depot"
    )
    _write_skill(
        depot_packs, "depot-only", workflow_name="depot-only", marker="depot"
    )

    _write_skill(
        primary_store_dir,
        "shared-skill",
        workflow_name="from-primary",
        marker="primary",
    )
    _write_skill(
        primary_store_dir,
        "primary-only",
        workflow_name="primary-only",
        marker="primary",
    )

    _write_skill(
        wt_store_dir, "shared-skill", workflow_name="from-worktree", marker="worktree"
    )

    store = SmartScriptStore(wt_store_dir, include_builtin=False)
    listed = {item["skill_id"]: item for item in store.list_skills()}
    assert {"shared-skill", "primary-only", "depot-only"}.issubset(listed)
    assert len(listed) == 3

    assert listed["shared-skill"]["workflow_name"] == "from-worktree"
    assert (
        Path(listed["shared-skill"]["store_path"]).resolve()
        == (wt_store_dir / "shared-skill").resolve()
    )

    assert listed["primary-only"]["workflow_name"] == "primary-only"
    assert (
        Path(listed["primary-only"]["store_path"]).resolve()
        == (primary_store_dir / "primary-only").resolve()
    )

    assert listed["depot-only"]["workflow_name"] == "depot-only"
    assert (
        Path(listed["depot-only"]["store_path"]).resolve()
        == (depot_packs / "depot-only").resolve()
    )

    # inspect / load_manifest works from external worktree for primary-only skill
    manifest, m_path, s_path = store.load_manifest("primary-only")
    assert manifest.workflow_name == "primary-only"
    assert m_path.is_file() and s_path.is_file()
    assert m_path.resolve().parent == (primary_store_dir / "primary-only").resolve()

    # Isolated custom store outside git repo does NOT pull in host depot
    isolated = tmp_path / "custom_store"
    assert resolve_smartscript_store_hierarchy(isolated) == [isolated]


def test_adhoc_interceptor_inherits_primary_health_and_mode_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_health_cache()
    monkeypatch.delenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", raising=False)
    repo, wt = _init_git_repo_and_worktree(tmp_path)

    primary_ops = repo / ".ops"
    primary_ss = primary_ops / "smartscripts"
    _write_skill(primary_ss, "merge-closeout", workflow_name="merge-closeout")
    _write_json(
        primary_ops / "fractalpus.json",
        {"smartscripts": {"adhoc_interceptor": {"mode": "advisory"}}},
    )

    wt_ops = wt / ".ops"
    assert not wt_ops.exists()

    cache = SmartScriptHealthCache()
    # Warm cache
    h1 = cache.get_health("merge-closeout", wt_ops)
    m1 = cache.get_mode_from_config(wt_ops)
    assert h1.is_healthy is True
    assert m1 == "advisory"

    # Measure warm lookup latency (<2ms per lookup)
    t0 = time.perf_counter()
    for _ in range(50):
        assert cache.get_health("merge-closeout", wt_ops).is_healthy is True
    health_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    assert health_ms < 2.0, f"expected warm get_health <2ms, got {health_ms:.3f}ms"

    t1 = time.perf_counter()
    for _ in range(50):
        assert cache.get_mode_from_config(wt_ops) == "advisory"
    mode_ms = ((time.perf_counter() - t1) * 1000.0) / 50.0
    assert mode_ms < 2.0, (
        f"expected warm get_mode_from_config <2ms, got {mode_ms:.3f}ms"
    )

    # Local worktree fractalpus.json overrides primary root mode
    _write_json(
        wt_ops / "fractalpus.json",
        {"smartscripts": {"adhoc_interceptor": {"mode": "enforce"}}},
    )
    assert cache.get_mode_from_config(wt_ops) == "enforce"

    # Missing skill fails open honestly
    assert get_smartscript_health("nonexistent-skill", wt_ops).is_healthy is False
    dec = evaluate_shell_command(
        "echo hello world",
        ws_root=wt,
        write_ledger=False,
    )
    assert dec.action == "allow"


def test_guard_does_not_bail_out_when_worktree_lacks_ops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_health_cache()
    monkeypatch.delenv("FRACTALPUS_ADHOC_INTERCEPTOR_MODE", raising=False)
    repo, wt = _init_git_repo_and_worktree(tmp_path)

    primary_ops = repo / ".ops"
    _write_skill(primary_ops / "smartscripts", "merge-closeout")
    _write_json(
        primary_ops / "fractalpus.json",
        {"smartscripts": {"adhoc_interceptor": {"mode": "enforce"}}},
    )
    assert not (wt / ".ops").exists()

    cmd = "gh pr merge 99 --squash; git worktree remove ../wt-99; git worktree prune"
    payload = {
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd, "cwd": str(wt)},
        },
        "workspacePaths": [str(wt)],
    }
    resp = evaluate_pre_tool_use(payload)
    assert resp.get("decision") in ("deny", "block") or (
        isinstance(resp.get("hookSpecificOutput"), dict)
        and resp["hookSpecificOutput"].get("permissionDecision") == "deny"
    )

    class _Ctx:
        def __init__(self) -> None:
            self.is_cmd = True
            self.tool_name = "run_command"
            self.cmd_text = cmd
            self.args = {"CommandLine": cmd, "cwd": str(wt)}
            self.ws_root = wt
            self.harness = "antigravity"
            self.payload = payload

    handle_resp = _handle_pre_tool_use(_Ctx())
    assert handle_resp is not None


@pytest.mark.parametrize(
    ("profile", "expected_mode"),
    [
        ("careful", "advisory"),
        ("balanced", "advisory"),
        ("high", "enforce"),
        ("ultra-aggro", "enforce"),
    ],
)
def test_autonomy_profiles_and_config_fallback(
    tmp_path: Path,
    profile: str,
    expected_mode: str,
) -> None:
    assert AUTONOMY_PROFILES[profile]["adhoc_mode"] == expected_mode
    sel = resolve_autonomy_selection(profile)
    assert sel.adhoc_mode == expected_mode

    ops_dir = tmp_path / profile / ".ops"
    _write_json(ops_dir / "fractalpus.json", {"autonomy_profile": profile})
    cache = SmartScriptHealthCache()
    assert cache.get_mode_from_config(ops_dir) == expected_mode


def test_record_step_argv_json_cmd_and_validation(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    wal_path = tmp_path / "trajectories.wal.jsonl"

    assert (
        ss_main.main(
            [
                "record-start",
                "--workflow",
                "ps51-demo",
                "--session-dir",
                str(session_dir),
                "--wal",
                str(wal_path),
            ]
        )
        == 0
    )
    sessions = [p for p in session_dir.iterdir() if p.suffix == ".json"]
    assert len(sessions) == 1
    session_id = json.loads(sessions[0].read_text(encoding="utf-8"))["session_id"]

    # --argv-json works cleanly with quotes
    assert (
        ss_main.main(
            [
                "record-step",
                "--session",
                session_id,
                "--session-dir",
                str(session_dir),
                "--argv-json",
                '["python", "-c", "print(\\"hello\\")"]',
            ]
        )
        == 0
    )

    # --cmd works cleanly
    assert (
        ss_main.main(
            [
                "record-step",
                "--session",
                session_id,
                "--session-dir",
                str(session_dir),
                "--cmd",
                'python -c "print(123)"',
            ]
        )
        == 0
    )

    # Legacy -- <cmd...> works cleanly
    assert (
        ss_main.main(
            [
                "record-step",
                "--session",
                session_id,
                "--session-dir",
                str(session_dir),
                "--",
                "python",
                "-c",
                "print('legacy')",
            ]
        )
        == 0
    )

    # Invalid --argv-json cases exit with code 2
    for bad in ("{not-json", '{"a": 1}', "[]", "[1, 2]"):
        rc = ss_main.main(
            [
                "record-step",
                "--session",
                session_id,
                "--session-dir",
                str(session_dir),
                "--argv-json",
                bad,
            ]
        )
        assert rc == 2, f"expected exit 2 for bad --argv-json={bad!r}, got {rc}"
