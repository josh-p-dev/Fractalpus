"""Tests for Wave 28-C cross-harness capability discovery, gap analysis, and bridges."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import public_api
from fractalpus.capability_discovery import (
    BRIDGE_END,
    BRIDGE_START,
    analyze_primitive_gaps,
    export_harness_bridges,
    probe_environment,
)

CLI_PATH = REPO_ROOT / "scripts" / "fractalpus_cli.py"


def _run_cli(args: list[str], *, cwd: Path | None = None, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(CLI_PATH), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_public_api_exports() -> None:
    for sym in ("probe_environment", "analyze_primitive_gaps", "export_harness_bridges"):
        assert sym in public_api.PUBLIC_API_SYMBOLS
        assert callable(getattr(public_api, sym))
        assert sym in public_api.__all__


def test_probe_environment_harnesses_toolchains_and_zero_leakage(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (repo / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text("{}", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")

    secret_val = "TOP_SECRET_API_TOKEN_987654"
    (repo / ".env").write_text(f"API_KEY={secret_val}\n", encoding="utf-8")

    fake_home = tmp_path / "alice_secret_home"
    fake_home.mkdir()
    (fake_home / ".cursor").mkdir()
    (fake_home / ".gemini").mkdir()

    available_bins = {
        "codex": str(fake_home / "bin" / "codex"),
        "claude": str(fake_home / "bin" / "claude"),
        "git": "/usr/bin/git",
        "python3": "/usr/bin/python3",
        "cargo": "/usr/bin/cargo",
        "node": "/usr/bin/node",
    }

    report = probe_environment(
        repo,
        probe_bin=lambda name: available_bins.get(name),
        home_dir=fake_home,
    )

    assert report["schema_version"] == "1.0"
    assert report["repo_name"] == "sample_repo"

    harnesses = report["harnesses"]
    for h in ("antigravity", "codex", "claude-code", "cursor", "gemini-cli", "opencode"):
        assert h in harnesses
    assert harnesses["codex"]["detected"] is True
    assert harnesses["codex"]["binary_available"] is True
    assert harnesses["claude-code"]["detected"] is True
    assert harnesses["claude-code"]["binary_name"] == "claude"
    assert harnesses["cursor"]["detected"] is True
    assert ".cursor" in harnesses["cursor"]["home_markers_present"]
    assert harnesses["gemini-cli"]["detected"] is True
    assert harnesses["antigravity"]["detected"] is False
    assert harnesses["opencode"]["detected"] is False

    toolchains = report["toolchains"]
    for tc in ("git", "gh", "python", "pytest", "cargo", "node", "npm", "uv", "docker", "rustc"):
        assert tc in toolchains
    assert toolchains["git"]["available"] is True
    assert toolchains["python"]["available"] is True
    assert toolchains["cargo"]["available"] is True
    assert toolchains["node"]["available"] is True
    assert toolchains["docker"]["available"] is False

    signals = report["repo_signals"]
    assert signals["python"] is True
    assert signals["rust"] is True
    assert signals["node_ts"] is True
    assert signals["go"] is True
    assert signals["github_actions"] is True
    assert signals["workflow_count"] == 1
    assert signals["fractalpus_cartridge"] is True

    serialized = json.dumps(report)
    assert str(fake_home) not in serialized
    assert "alice_secret_home" not in serialized
    assert secret_val not in serialized


def test_analyze_primitive_gaps_missing_vs_configured_and_sorted(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    gaps = analyze_primitive_gaps(empty_repo)

    required_keys = {"priority", "primitive", "status", "rationale", "evidence", "recommended_command"}
    assert gaps
    for item in gaps:
        assert required_keys.issubset(item.keys())

    # Verify deterministic sorting by (priority order, primitive name)
    priority_rank = {"p0": 0, "p1": 1, "p2": 2}
    sort_keys = [(priority_rank[g["priority"]], g["primitive"]) for g in gaps]
    assert sort_keys == sorted(sort_keys)

    by_name = {g["primitive"]: g for g in gaps}
    assert by_name["oss_shield"]["status"] == "missing"
    assert by_name["polyglot_onboard"]["status"] == "missing"
    assert by_name["cross_harness_bridges"]["status"] == "missing"

    # Now configure core cartridge + workflow
    wf = empty_repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "oss.yml").write_text("run: fractalpus oss-shield\n", encoding="utf-8")
    (empty_repo / ".ops").mkdir()
    (empty_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"merge_train": {"enabled": True}, "symbol_guard": {"enabled": True}}),
        encoding="utf-8",
    )
    (empty_repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    export_harness_bridges(empty_repo, harnesses=["codex"])

    gaps_after = {g["primitive"]: g for g in analyze_primitive_gaps(empty_repo)}
    assert gaps_after["oss_shield"]["status"] == "configured"
    assert gaps_after["merge_train"]["status"] == "configured"
    assert gaps_after["symbol_guard"]["status"] == "configured"
    assert gaps_after["cross_harness_bridges"]["status"] == "configured"
    assert "polyglot_onboard" not in gaps_after


def test_export_harness_bridges_dry_run_check_idempotency_and_user_content(tmp_path: Path) -> None:
    repo = tmp_path / "bridge_repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    user_header = "# My Custom CLAUDE Notes\nKeep this line intact.\n"
    user_footer = "\n## Custom Footer\nDo not delete me.\n"
    (repo / "CLAUDE.md").write_text(user_header + user_footer, encoding="utf-8")

    # dry_run writes nothing
    dry = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor", "generic"], dry_run=True)
    assert dry["ok"] is True
    assert dry["exit_code"] == 0
    assert dry["mode"] == "dry_run"
    assert not (repo / ".codex" / "instructions.md").exists()
    assert not (repo / ".cursor" / "rules" / "fractalpus.mdc").exists()
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == user_header + user_footer

    # check before write exits 2
    chk_missing = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor", "generic"], check=True)
    assert chk_missing["ok"] is False
    assert chk_missing["exit_code"] == 2
    assert ".codex/instructions.md" in chk_missing["missing"]
    assert "CLAUDE.md" in chk_missing["drifted"]
    assert chk_missing["generic_ok"] is True

    # write bridges
    written = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor", "generic"])
    assert written["ok"] is True
    assert written["exit_code"] == 0

    codex_path = repo / ".codex" / "instructions.md"
    claude_path = repo / "CLAUDE.md"
    cursor_path = repo / ".cursor" / "rules" / "fractalpus.mdc"
    assert codex_path.is_file()
    assert claude_path.is_file()
    assert cursor_path.is_file()

    # Cursor file has YAML frontmatter
    cursor_text = cursor_path.read_text(encoding="utf-8")
    assert cursor_text.startswith("---\n")
    assert "alwaysApply: true" in cursor_text

    # CLAUDE.md preserves user content outside managed block
    claude_text = claude_path.read_text(encoding="utf-8")
    assert "Keep this line intact." in claude_text
    assert "Do not delete me." in claude_text
    assert BRIDGE_START in claude_text
    assert BRIDGE_END in claude_text

    # Zero-leakage & banned model assertions
    for path in (codex_path, claude_path, cursor_path):
        content = path.read_text(encoding="utf-8")
        assert "C:\\Users" not in content
        assert "D:\\" not in content
        assert "/home/" not in content
        assert "hydrogen" not in content.lower()

    # check after write exits 0
    chk_ok = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor", "generic"], check=True)
    assert chk_ok["ok"] is True
    assert chk_ok["exit_code"] == 0

    # idempotency: second run yields identical bytes
    snap_before = {p: p.read_bytes() for p in (codex_path, claude_path, cursor_path)}
    second = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor", "generic"])
    assert second["exit_code"] == 0
    snap_after = {p: p.read_bytes() for p in (codex_path, claude_path, cursor_path)}
    assert snap_after == snap_before


def test_cli_discover_and_bridge_workflow(tmp_path: Path) -> None:
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")

    # discover --json
    res = _run_cli(["discover", "--repo", str(repo), "--json"])
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert "environment" in payload
    assert "gaps" in payload
    assert payload["environment"]["repo_name"] == "cli_repo"

    # --dry-run writes nothing
    res_dry = _run_cli([
        "discover", "--repo", str(repo), "--export-bridges",
        "--harnesses", "codex,claude,cursor,generic", "--dry-run", "--json",
    ])
    assert res_dry.returncode == 0, res_dry.stderr
    dry_payload = json.loads(res_dry.stdout)
    assert dry_payload["mode"] == "dry_run"
    assert not (repo / ".codex" / "instructions.md").exists()

    # --check exits 2 before export
    res_chk1 = _run_cli([
        "discover", "--repo", str(repo), "--export-bridges",
        "--harnesses", "codex,claude,cursor,generic", "--check",
    ])
    assert res_chk1.returncode == 2

    # actual export
    res_exp = _run_cli([
        "discover", "--repo", str(repo), "--export-bridges",
        "--harnesses", "codex,claude,cursor,generic",
    ])
    assert res_exp.returncode == 0, res_exp.stderr

    # --check exits 0 after export
    res_chk2 = _run_cli([
        "discover", "--repo", str(repo), "--export-bridges",
        "--harnesses", "codex,claude,cursor,generic", "--check",
    ])
    assert res_chk2.returncode == 0, res_chk2.stderr


def test_models_show_displays_hydrogen_in_banned(tmp_path: Path) -> None:
    repo = tmp_path / "models_repo"
    (repo / ".ops").mkdir(parents=True)
    cfg = {
        "schema_version": "2.0",
        "banned_models": {
            "universal_substrings": ["hydrogen", "carbon"],
        },
    }
    (repo / ".ops" / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")

    res_json = _run_cli(["models", "show", "--repo", str(repo), "--json"])
    assert res_json.returncode == 0, res_json.stderr
    data = json.loads(res_json.stdout)
    banned_list = (data.get("banned_models") or {}).get("universal_substrings") or []
    assert "hydrogen" in [str(x).lower() for x in banned_list]

    res_text = _run_cli(["models", "show", "--repo", str(repo)])
    assert res_text.returncode == 0, res_text.stderr
    assert "hydrogen" in res_text.stdout.lower()


def test_cul_visual_qa_exposed_in_primitive_gaps(tmp_path: Path) -> None:
    repo = tmp_path / "cul_repo"
    repo.mkdir()
    gaps = analyze_primitive_gaps(repo)
    by_name = {g["primitive"]: g for g in gaps}
    assert "cul_visual_qa" in by_name
    assert by_name["cul_visual_qa"]["status"] in ("missing", "configured", "under_utilized")


def test_export_harness_bridges_inverted_markers_fail_closed(tmp_path: Path) -> None:
    repo = tmp_path / "inverted_repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    corrupt_content = f"header\n{BRIDGE_END}\nmiddle\n{BRIDGE_START}\nfooter\n"
    claude_path = repo / "CLAUDE.md"
    claude_path.write_text(corrupt_content, encoding="utf-8")

    with pytest.raises(ValueError, match="(?i)inverted|marker|order"):
        export_harness_bridges(repo, harnesses=["claude"])

    # Original file content must remain completely untouched
    assert claude_path.read_text(encoding="utf-8") == corrupt_content


def test_export_harness_bridges_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    repo = tmp_path / "atomic_repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")

    res = export_harness_bridges(repo, harnesses=["codex", "claude", "cursor"])
    assert res["ok"] is True
    assert res["exit_code"] == 0

    for parent in (repo, repo / ".codex", repo / ".cursor" / "rules"):
        leftovers = [p.name for p in parent.iterdir() if p.name.endswith(".tmp") or ".tmp" in p.name]
        assert leftovers == []


def test_capability_discovery_worktree_gc_reference() -> None:
    cap_src = (REPO_ROOT / "fractalpus" / "capability_discovery.py").read_text(encoding="utf-8")
    assert "scripts/worktree_gc.py" not in cap_src

