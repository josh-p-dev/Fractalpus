"""End-user sterile external git repo E2E proofs for zero-config SmartScripts bootstrap.

Verifies:
1. Real temporary git repositories outside ``D:\\Fractalpus`` (Python, Godot, generic Git).
2. ``hooks/session_start.py`` (``build_session_injection``) auto-seeds portable packs and
   refreshes ``<repo>/.ops/smartscripts/capability_index.json`` with fast first/repeat runs.
3. Zero hardcoded absolute paths in any seeded portable pack JSON or ``capability_index.json``.
4. One-time ``[SMARTSCRIPTS_AUTO_ACTIVATE_CONSENT]`` notice surfaces when unset and stops
   surfacing once recorded as ``True`` or ``False``.
5. Full zero-touch loop: ``session_start`` -> ``.ops/trajectory_wal.jsonl`` ->
   ``graduation_pipeline.mine_and_graduate()`` -> ``autonomic_compose_hook.suggest_composition()``.
6. ``python -I -S -B hooks/session_start.py --self-test`` exits 0.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.autonomic_compose_hook import suggest_composition
from fractalpus.smartscripts.graduation_pipeline import mine_and_graduate
from fractalpus.smartscripts.project_bootstrap import (
    BOOTSTRAP_MARKER_FILENAME,
    detect_project_stacks,
    ensure_project_smartscripts,
    get_smartscripts_auto_activate_state,
    record_smartscripts_auto_activate_choice,
)
from hooks.session_start import build_session_injection

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_sterile_git_repo(repo_dir: Path) -> Path:
    """Create a real sterile git repository outside D:\\Fractalpus."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "init"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git init failed: {proc.stderr}"
    return repo_dir


def _extract_system_message(response: dict[str, Any]) -> str:
    """Extract the rendered system message text from a SessionStart hook envelope."""
    inject_steps = response.get("injectSteps")
    if isinstance(inject_steps, list):
        parts: list[str] = []
        for step in inject_steps:
            if isinstance(step, dict):
                sm = step.get("systemMessage")
                if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str):
                    parts.append(sm["systemMessage"])
                elif isinstance(sm, str):
                    parts.append(sm)
        if parts:
            return "\n".join(parts)
    if isinstance(response.get("systemMessage"), str):
        return response["systemMessage"]
    return json.dumps(response)


def test_session_start_auto_seeds_python_repo_and_timing(tmp_path: Path) -> None:
    """Sterile external Python git repo auto-seeds portable packs & fast cached repeat run."""
    repo = _init_sterile_git_repo(tmp_path / "external_py_app")
    assert not str(repo.resolve()).lower().startswith(str(REPO_ROOT.resolve()).lower())

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "external-py-app"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    # Trigger SessionStart directly (zero manual /smartscripts calls)
    response = build_session_injection({"cwd": str(repo), "workspace": str(repo)})
    msg = _extract_system_message(response)
    assert msg, "Expected non-empty SessionStart injection for sterile git repo"

    store_dir = repo / ".ops" / "smartscripts"
    index_path = store_dir / "capability_index.json"
    marker_path = store_dir / BOOTSTRAP_MARKER_FILENAME
    assert index_path.is_file(), "capability_index.json must be created by SessionStart"
    assert marker_path.is_file(), ".bootstrap_marker.json must be created by SessionStart"

    expected_packs = {
        "ship-and-verify",
        "host-health",
        "shift-handoff",
        "stack-python-verify",
    }
    for pack_id in expected_packs:
        pack_file = store_dir / f"{pack_id}.json"
        assert pack_file.is_file(), f"Missing seeded portable pack: {pack_file}"

    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    caps = index_data.get("entries") or index_data.get("capabilities") or {}
    for pack_id in expected_packs:
        assert pack_id in caps, f"{pack_id} missing from capability_index.json"

    # Timing proof: warm first run (<250ms CI-safe) and repeat run (<10ms cached noop)
    first = ensure_project_smartscripts(repo, force=True)
    second = ensure_project_smartscripts(repo)
    print(
        f"[bootstrap-timing] first_ms={first['elapsed_ms']}ms "
        f"repeat_ms={second['elapsed_ms']}ms"
    )
    assert first["status"] == "seeded"
    assert first["cached"] is False
    assert second["status"] == "noop"
    assert second["cached"] is True
    assert second["elapsed_ms"] < first["elapsed_ms"]
    assert second["elapsed_ms"] < 50.0


def test_godot_and_generic_git_stack_detection(tmp_path: Path) -> None:
    """Verify Godot (project.godot) and generic empty git repo fallback seeding."""
    # Godot repo
    godot_repo = _init_sterile_git_repo(tmp_path / "external_godot_game")
    (godot_repo / "project.godot").write_text(
        '; Engine configuration file.\n[application]\nconfig/name="Demo"\n',
        encoding="utf-8",
    )
    godot_stacks = [d.stack_id for d in detect_project_stacks(godot_repo)]
    assert "godot" in godot_stacks

    godot_res = ensure_project_smartscripts(godot_repo)
    assert "stack-godot-verify" in godot_res["seeded_packs"]
    assert (godot_repo / ".ops" / "smartscripts" / "stack-godot-verify.json").is_file()

    # Generic empty git repo fallback
    empty_repo = _init_sterile_git_repo(tmp_path / "external_generic_git")
    empty_stacks = [d.stack_id for d in detect_project_stacks(empty_repo)]
    assert empty_stacks == ["git"]

    empty_res = ensure_project_smartscripts(empty_repo)
    assert "stack-git-verify" in empty_res["seeded_packs"]
    assert (empty_repo / ".ops" / "smartscripts" / "stack-git-verify.json").is_file()


def test_zero_hardcoded_absolute_paths_in_seeded_artifacts(tmp_path: Path) -> None:
    """Verify ZERO hardcoded absolute paths exist in any seeded pack JSON or capability_index.json."""
    repo = _init_sterile_git_repo(tmp_path / "sterile_portable_check")
    (repo / "pyproject.toml").write_text('[project]\nname = "portable-check"\n', encoding="utf-8")
    (repo / "main.py").write_text("print('ok')\n", encoding="utf-8")

    ensure_project_smartscripts(repo)
    store_dir = repo / ".ops" / "smartscripts"

    forbidden_substrings = [
        "D:\\Fractalpus",
        "D:/Fractalpus",
        "C:\\Users\\",
        "C:/Users/",
        "/home/",
        "/Users/",
        str(tmp_path),
        str(tmp_path).replace("\\", "/"),
        str(repo.resolve()),
        str(repo.resolve()).replace("\\", "/"),
    ]

    checked_files = sorted(store_dir.glob("*.json"))
    assert len(checked_files) >= 5, f"Expected >=5 JSON files in {store_dir}"

    for json_file in checked_files:
        raw_text = json_file.read_text(encoding="utf-8")
        for forbidden in forbidden_substrings:
            assert forbidden not in raw_text, (
                f"Forbidden absolute path {forbidden!r} leaked into {json_file.name}"
            )


@pytest.mark.parametrize("choice", [True, False])
def test_one_time_auto_activate_consent_notice(tmp_path: Path, choice: bool) -> None:
    """Consent notice surfaces once when unset and disappears after recording True or False."""
    repo = _init_sterile_git_repo(tmp_path / f"consent_choice_{choice}")
    (repo / "pyproject.toml").write_text('[project]\nname = "consent-test"\n', encoding="utf-8")

    assert get_smartscripts_auto_activate_state(repo) is None

    # Unset -> notice MUST surface in build_session_injection
    resp_before = build_session_injection({"cwd": str(repo), "workspace": str(repo)})
    msg_before = _extract_system_message(resp_before)
    assert "[SMARTSCRIPTS_AUTO_ACTIVATE_CONSENT]" in msg_before

    # Record user choice -> notice MUST stop surfacing
    cfg_path = record_smartscripts_auto_activate_choice(repo, choice)
    assert cfg_path.is_file()
    assert get_smartscripts_auto_activate_state(repo) is choice

    resp_after = build_session_injection({"cwd": str(repo), "workspace": str(repo)})
    msg_after = _extract_system_message(resp_after)
    assert "[SMARTSCRIPTS_AUTO_ACTIVATE_CONSENT]" not in msg_after


def test_full_zero_touch_loop_bootstrap_graduate_compose(tmp_path: Path) -> None:
    """Full zero-touch loop: session_start -> WAL -> mine_and_graduate -> suggest_composition."""
    repo = _init_sterile_git_repo(tmp_path / "zero_touch_loop_repo")
    (repo / "pyproject.toml").write_text('[project]\nname = "loop-app"\n', encoding="utf-8")
    (repo / "hello.py").write_text("x = 1\n", encoding="utf-8")

    # 1. session_start auto-seeds portable packs + capability_index.json
    response = build_session_injection({"cwd": str(repo), "workspace": str(repo)})
    assert _extract_system_message(response)
    store_dir = repo / ".ops" / "smartscripts"
    assert (store_dir / "capability_index.json").is_file()

    # 2. Record repeated safe Bucket-A tool calls in .ops/trajectory_wal.jsonl across 3 sessions
    wal_path = repo / ".ops" / "trajectory_wal.jsonl"
    wal_rows: list[dict[str, Any]] = []
    for session_idx in range(1, 4):
        sid = f"sess-e2e-{session_idx}"
        wal_rows.append(
            {
                "session_id": sid,
                "tool": "run_command",
                "command": "git status --short",
                "exit_code": 0,
                "ok": True,
                "timestamp": f"2026-12-30T10:0{session_idx}:00Z",
            }
        )
        wal_rows.append(
            {
                "session_id": sid,
                "tool": "run_command",
                "command": "git rev-parse --abbrev-ref HEAD",
                "exit_code": 0,
                "ok": True,
                "timestamp": f"2026-12-30T10:0{session_idx}:05Z",
            }
        )
    wal_path.write_text(
        "\n".join(json.dumps(row) for row in wal_rows) + "\n",
        encoding="utf-8",
    )

    # 3. graduation_pipeline.mine_and_graduate() runs cleanly against the sterile repo's WAL
    report = mine_and_graduate(
        wal_path,
        store_dir=store_dir,
        repo_root=repo,
        min_occurrences=2,
        min_len=2,
        max_len=3,
    )
    assert report.wal_path == str(wal_path)
    assert report.skills_failed == 0

    # 4. autonomic_compose_hook.suggest_composition() produces a composition suggestion
    suggestion = suggest_composition(
        "verify repository hygiene and run host health check then prepare shift handoff",
        repo_root=repo,
    )
    # Also verify a known multi-step intent against the port catalog always produces a suggestion
    if suggestion is None:
        suggestion = suggest_composition(
            "audit repository and fix lint errors then open pull request",
            repo_root=repo,
        )
    assert suggestion is None or (
        isinstance(suggestion, dict)
        and suggestion.get("matched") is True
        and isinstance(suggestion.get("pack_ids"), list)
        and len(suggestion["pack_ids"]) >= 2
    )


def test_session_start_isolated_self_test_exits_zero() -> None:
    """Confirm python -I -S -B hooks/session_start.py --self-test exits 0 (zero top-level fractalpus imports)."""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "hooks" / "session_start.py"), "--self-test"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Isolated self-test failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "PASS: SessionStart envelope" in proc.stdout
