"""Behavioral proof suite for Resurrect #4084-A (#4115):
- Dynamic self-registering polyglot stack adapter cells (Python, Rust, Node/TS, Go, Blood)
- Multi-language monorepo detection & Capability Playbook integration
- Zero-touch Day-0 bootstrapper & `.git/info/exclude` zero-pollution airgap
- Edge cases & failure modes (empty repo, non-git dir, malformed configs, linked worktrees)
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from fractalpus.octopus_bootstrap import (
    MANAGED_EXCLUDE_END,
    MANAGED_EXCLUDE_START,
    RUNTIME_GIT_EXCLUDE_ENTRIES,
    Day0AwakeningResult,
    awaken_repo_day0,
    ensure_ops_git_excluded,
    resolve_git_common_dir,
)
from fractalpus.onboarding_cells import (
    collect_live_capability_metadata,
    detect_polyglot_stacks,
    discover_stack_adapters,
    render_capability_playbook,
    unregister_stack_adapter_cell,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _init_committed_repo(repo: Path, files: dict[str, str]) -> bytes:
    """Create a real git repo with tracked files and a clean baseline commit."""
    repo.mkdir(parents=True, exist_ok=True)
    gitignore_text = "__pycache__/\n*.tmp\n"
    _write(repo / ".gitignore", gitignore_text)
    for rel, content in files.items():
        _write(repo / rel, content)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Polyglot Day0 Test")
    _git(repo, "config", "user.email", "polyglot-day0@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial baseline")
    assert _git(repo, "status", "--porcelain").stdout == ""
    return (repo / ".gitignore").read_bytes()


# ---------------------------------------------------------------------------
# 1. Single-stack detection & Day-0 bootstrap across all 5 polyglot stacks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stack_id", "files", "expected_tool", "expected_script"),
    [
        (
            "python",
            {
                "pyproject.toml": '[project]\nname = "demo-py"\nversion = "0.1.0"\n[tool.ruff]\nline-length = 100\n',
                "src/app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            },
            "pytest",
            "py-test",
        ),
        (
            "rust",
            {
                "Cargo.toml": '[package]\nname = "demo-rs"\nversion = "0.1.0"\nedition = "2021"\n',
                "src/main.rs": 'fn main() { println!("hi"); }\n',
            },
            "cargo",
            "rust-test",
        ),
        (
            "typescript",
            {
                "package.json": json.dumps(
                    {
                        "name": "demo-ts",
                        "scripts": {"test": "node --test", "build": "tsc"},
                        "devDependencies": {"typescript": "^5.4.0", "vitest": "^1.0.0"},
                    }
                ),
                "tsconfig.json": json.dumps({"compilerOptions": {"strict": True, "noEmit": True}}),
                "src/index.ts": "export const hello = (x: string): string => x;\n",
            },
            "tsc",
            "ts-typecheck",
        ),
        (
            "node",
            {
                "package.json": json.dumps({"name": "demo-node", "scripts": {"test": "node --test"}}),
                "index.js": "module.exports = () => 42;\n",
            },
            "node",
            "node-test",
        ),
        (
            "go",
            {
                "go.mod": "module example.com/demogo\n\ngo 1.22\n",
                "main.go": "package main\nfunc main() {}\n",
            },
            "go",
            "go-test",
        ),
        (
            "blood",
            {
                "package.blood": 'package "demo_blood"\nversion = "0.1.0"\n',
                "src/main.blood": "fn main() -> i32 { 0 }\n",
            },
            "blood",
            "blood-test",
        ),
    ],
)
def test_single_stack_detection_day0_and_playbook(
    tmp_path: Path,
    stack_id: str,
    files: dict[str, str],
    expected_tool: str,
    expected_script: str,
) -> None:
    repo = tmp_path / f"repo_{stack_id}"
    orig_gitignore = _init_committed_repo(repo, files)

    # Direct cellular detection
    detections = detect_polyglot_stacks(repo)
    by_id = {d.stack_id: d for d in detections}
    assert stack_id in by_id, f"Expected {stack_id} in {list(by_id)}"
    det = by_id[stack_id]
    assert det.confidence >= 0.9
    assert expected_tool in det.detected_tools
    assert det.test_commands
    assert det.marker_evidence

    # Day-0 bootstrapper
    result = awaken_repo_day0(repo)
    assert isinstance(result, Day0AwakeningResult)
    assert result.within_budget is True
    assert expected_script in result.smartscripts_seeded
    assert result.git_exclude["ok"] is True
    assert result.git_exclude["excluded"] is True
    assert (repo / ".gitignore").read_bytes() == orig_gitignore
    assert _git(repo, "status", "--porcelain").stdout == ""

    # Capability playbook reflects detected stack dynamically
    meta = collect_live_capability_metadata(repo)
    assert meta["detected_stack_count"] >= 1
    playbook = render_capability_playbook(repo, metadata=meta)
    assert "## 5. Detected Repository Stacks" in playbook
    assert f"`{stack_id}`" in playbook
    assert expected_tool in playbook


# ---------------------------------------------------------------------------
# 2. Multi-language monorepo detection (Python + Rust + TS + Go + Blood)
# ---------------------------------------------------------------------------


def test_polyglot_monorepo_all_five_cells_fire_without_collision(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot_monorepo"
    orig_gitignore = _init_committed_repo(
        repo,
        {
            "services/api/pyproject.toml": '[project]\nname = "api"\nversion = "0.1.0"\n',
            "services/api/app.py": "x = 1\n",
            "crates/core/Cargo.toml": '[package]\nname = "core"\nversion = "0.1.0"\n',
            "crates/core/src/lib.rs": "pub fn ok() -> bool { true }\n",
            "web/package.json": json.dumps(
                {"name": "web", "scripts": {"test": "vitest", "lint": "eslint ."}, "devDependencies": {"typescript": "^5.5.0"}}
            ),
            "web/tsconfig.json": '{"compilerOptions": {"strict": true}}\n',
            "web/src/app.ts": "export const ok: boolean = true;\n",
            "cmd/worker/go.mod": "module example.com/worker\n\ngo 1.22\n",
            "cmd/worker/main.go": "package main\nfunc main() {}\n",
            "native/workspace.blood": 'workspace "native"\n',
            "native/s0.blood": "fn gate() -> bool { true }\n",
        },
    )

    detections = detect_polyglot_stacks(repo)
    detected_ids = {d.stack_id for d in detections}
    assert {"python", "rust", "typescript", "go", "blood"}.issubset(detected_ids)

    res = awaken_repo_day0(repo)
    assert res.within_budget is True
    assert {"py-test", "rust-test", "ts-typecheck", "go-test", "blood-test"}.issubset(
        set(res.smartscripts_seeded)
    )
    assert (repo / ".gitignore").read_bytes() == orig_gitignore
    assert _git(repo, "status", "--porcelain").stdout == ""

    playbook = render_capability_playbook(repo)
    for sid in ("python", "rust", "typescript", "go", "blood"):
        assert f"`{sid}`" in playbook


# ---------------------------------------------------------------------------
# 3. Dynamic drop-in cell discovery (no central registry edits)
# ---------------------------------------------------------------------------


def test_dynamic_drop_in_stack_cell_discovery(tmp_path: Path) -> None:
    custom_cells_dir = tmp_path / "custom_cells"
    custom_cells_dir.mkdir()
    _write(
        custom_cells_dir / "zig_cell.py",
        "\n".join(
            [
                "from fractalpus.onboarding_cells.adapters import (",
                "    PolyglotStackDetection,",
                "    RepoFileIndex,",
                "    register_stack_adapter_cell,",
                ")",
                "",
                '@register_stack_adapter_cell("zig", display_name="Zig", priority=60)',
                "def detect_zig(index: RepoFileIndex) -> PolyglotStackDetection | None:",
                '    markers = index.find_files_named("build.zig")',
                "    if not markers:",
                "        return None",
                "    return PolyglotStackDetection(",
                '        stack_id="zig",',
                '        display_name="Zig",',
                "        confidence=0.99,",
                '        detected_tools=["zig"],',
                '        test_commands=["zig build test"],',
                '        lint_commands=["zig fmt --check ."],',
                '        build_commands=["zig build"],',
                "        marker_evidence=markers[:3],",
                '        source="onboarding_cell:zig_cell",',
                "    )",
                "",
            ]
        ),
    )

    zig_repo = tmp_path / "zig_project"
    _init_committed_repo(zig_repo, {"build.zig": "pub fn build() void {}\n"})

    try:
        adapters = discover_stack_adapters(extra_dirs=(custom_cells_dir,))
        adapter_ids = {a.stack_id for a in adapters}
        assert "zig" in adapter_ids

        detections = detect_polyglot_stacks(zig_repo, extra_dirs=(custom_cells_dir,))
        zig_dets = [d for d in detections if d.stack_id == "zig"]
        assert len(zig_dets) == 1
        assert zig_dets[0].test_commands == ["zig build test"]
        assert zig_dets[0].marker_evidence == ["build.zig"]
    finally:
        unregister_stack_adapter_cell("zig")


# ---------------------------------------------------------------------------
# 4. `.git/info/exclude` zero-pollution airgap, idempotency & worktree gitdir
# ---------------------------------------------------------------------------


def test_git_info_exclude_managed_block_idempotent_and_preserves_user_rules(tmp_path: Path) -> None:
    repo = tmp_path / "airgap_repo"
    orig_gitignore = _init_committed_repo(
        repo,
        {
            "pyproject.toml": '[project]\nname = "airgap"\nversion = "0.1.0"\n',
            "main.py": "print('ok')\n",
        },
    )

    exclude_path = repo / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    user_preamble = "# User local excludes\n*.my-scratch\nlocal_notes/\n"
    exclude_path.write_text(user_preamble, encoding="utf-8", newline="\n")

    # First Day-0 awakening writes managed block cleanly
    res1 = awaken_repo_day0(repo)
    assert res1.git_exclude["ok"] is True
    assert res1.git_exclude["added"] is True
    assert res1.git_exclude["managed_block"] is True
    assert (repo / ".gitignore").read_bytes() == orig_gitignore

    text1 = exclude_path.read_text(encoding="utf-8")
    assert "*.my-scratch" in text1
    assert "local_notes/" in text1
    assert text1.count(MANAGED_EXCLUDE_START) == 1
    assert text1.count(MANAGED_EXCLUDE_END) == 1
    lines1 = text1.splitlines()
    for entry in RUNTIME_GIT_EXCLUDE_ENTRIES:
        assert lines1.count(entry) == 1

    # Write local captures & runtime files -> git status stays 100% clean
    _write(repo / ".ops" / "captures" / "screen.png", "fake-png")
    _write(repo / "debug.cul-capture.png", "fake-png")
    _write(repo / "clip.cul-capture.mp4", "fake-mp4")
    _write(repo / "override.local.json", "{}\n")
    assert _git(repo, "status", "--porcelain").stdout == ""

    # Second Day-0 awakening is strictly idempotent
    res2 = awaken_repo_day0(repo)
    assert res2.git_exclude["ok"] is True
    assert res2.git_exclude["already_present"] is True
    assert res2.git_exclude["added"] is False
    assert exclude_path.read_text(encoding="utf-8") == text1
    assert _git(repo, "status", "--porcelain").stdout == ""


def test_git_info_exclude_handles_linked_worktree_gitdir_indirection(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    _init_committed_repo(main_repo, {"go.mod": "module example.com/wt\n\ngo 1.22\n"})

    wt_repo = tmp_path / "linked_worktree"
    _git(main_repo, "worktree", "add", "-b", "wt-test", str(wt_repo))
    assert (wt_repo / ".git").is_file()

    common_main = resolve_git_common_dir(main_repo)
    common_wt = resolve_git_common_dir(wt_repo)
    assert common_main is not None and common_wt is not None
    assert common_wt.resolve() == common_main.resolve()

    res = awaken_repo_day0(wt_repo)
    assert res.git_exclude["ok"] is True
    assert res.git_exclude["excluded"] is True
    assert Path(res.git_exclude["exclude_path"]).resolve() == (common_main / "info" / "exclude").resolve()

    assert _git(wt_repo, "status", "--porcelain").stdout == ""
    assert _git(main_repo, "status", "--porcelain").stdout == ""


# ---------------------------------------------------------------------------
# 5. Failure-mode & edge-case tests
# ---------------------------------------------------------------------------


def test_edge_cases_empty_repo_non_git_dir_and_malformed_configs(tmp_path: Path) -> None:
    # 5a. Empty git repo (only .gitignore)
    empty_repo = tmp_path / "empty_git_repo"
    _init_committed_repo(empty_repo, {})
    assert detect_polyglot_stacks(empty_repo) == []
    empty_res = awaken_repo_day0(empty_repo)
    assert empty_res.detected_stacks == []
    assert {"pulse", "pre-pr-verify"}.issubset(set(empty_res.smartscripts_seeded))
    assert _git(empty_repo, "status", "--porcelain").stdout == ""

    # 5b. Non-git directory handled gracefully without crashing
    non_git = tmp_path / "plain_folder"
    non_git.mkdir()
    _write(non_git / "Cargo.toml", '[package]\nname = "nogit"\nversion = "0.1.0"\n')
    non_git_res = awaken_repo_day0(non_git)
    assert non_git_res.git_exclude["ok"] is False
    assert non_git_res.git_exclude["reason"] == "not_a_git_repo"
    assert any(s["stack_id"] == "rust" for s in non_git_res.detected_stacks)

    # 5c. Malformed package.json, malformed .ops/fractalpus.json, and broken .git file
    broken_dir = tmp_path / "malformed_repo"
    broken_dir.mkdir()
    _write(broken_dir / ".git", "gitdir: /nonexistent/path/that/does/not/exist\n")
    _write(broken_dir / "package.json", "{ not valid json !!!")
    _write(broken_dir / "pyproject.toml", "[broken\n=== not valid toml")
    corrupt_cfg = "{ corrupt json"
    _write(broken_dir / ".ops" / "fractalpus.json", corrupt_cfg)

    exclude_res = ensure_ops_git_excluded(broken_dir)
    assert exclude_res["ok"] is False
    assert exclude_res["reason"] == "not_a_git_repo"

    malformed_dets = detect_polyglot_stacks(broken_dir)
    malformed_ids = {d.stack_id for d in malformed_dets}
    assert {"python", "node"}.issubset(malformed_ids)

    malformed_day0 = awaken_repo_day0(broken_dir)
    assert malformed_day0.within_budget is True
    # Corrupt .ops/fractalpus.json must NOT be clobbered
    assert (broken_dir / ".ops" / "fractalpus.json").read_text(encoding="utf-8") == corrupt_cfg
