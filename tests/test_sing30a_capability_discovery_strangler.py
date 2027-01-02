"""Behavioral, cold-import, and symbol-parity tests for SING-30A (#9825)."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import capability_discovery as cd
from fractalpus.capability_discovery_cells import (
    action_index,
    environment_probe,
    gap_analysis_and_bridges,
    policy_and_ledger,
    surface_catalog,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_cells_package_marker_and_no_circular_imports() -> None:
    cells_dir = Path(environment_probe.__file__).resolve().parent
    assert (cells_dir / "__init__.py").is_file()

    for mod in (action_index, environment_probe, gap_analysis_and_bridges, policy_and_ledger, surface_catalog):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        assert "import fractalpus.capability_discovery" not in source
        assert "from fractalpus import capability_discovery" not in source

    import_sequences = [
        "import fractalpus.capability_discovery as m; print(len(dir(m)))",
        "import fractalpus.capability_discovery_cells; import fractalpus.capability_discovery",
        "import fractalpus.capability_discovery_cells.action_index; import fractalpus.capability_discovery",
        "import fractalpus.capability_discovery_cells.environment_probe; import fractalpus.capability_discovery",
        "import fractalpus.capability_discovery_cells.gap_analysis_and_bridges; import fractalpus.capability_discovery",
        "import fractalpus.capability_discovery_cells.policy_and_ledger; import fractalpus.capability_discovery",
        "import fractalpus.capability_discovery_cells.surface_catalog; import fractalpus.capability_discovery",
    ]
    for stmt in import_sequences:
        full_stmt = f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); {stmt}"
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", full_stmt],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 0, f"Cold import failed for {stmt!r}: {proc.stderr}"


def test_facade_line_count_under_target() -> None:
    facade_path = REPO_ROOT / "fractalpus" / "capability_discovery.py"
    loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 1000, f"Expected facade <= 1000 LOC, got {loc}"


def test_symbol_parity_with_head_baseline() -> None:
    proc = subprocess.run(
        ["git", "show", "HEAD:fractalpus/capability_discovery.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("git HEAD baseline unavailable in this environment")

    tree = ast.parse(proc.stdout)
    baseline_symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            baseline_symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    baseline_symbols.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            baseline_symbols.add(node.target.id)

    missing = sorted(sym for sym in baseline_symbols if not hasattr(cd, sym))
    assert not missing, f"Missing baseline symbols on facade: {missing}"


def test_probe_environment_detects_real_repo_signals(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Demo Agents\n", encoding="utf-8")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(json.dumps({"merge_train": {"enabled": True}}), encoding="utf-8")
    workflows_dir = tmp_path / ".github" / "workflows"
    workflows_dir.mkdir(parents=True)
    (workflows_dir / "build.yml").write_text("name: build\n", encoding="utf-8")

    probe = cd.probe_environment(tmp_path, probe_bin=lambda _bin: None, home_dir=tmp_path)
    signals = probe["repo_signals"]
    assert signals["python"] is True
    assert signals["github_actions"] is True
    assert signals["workflow_count"] == 1
    assert signals["workflow_files"] == ["build.yml"]
    assert signals["has_ops_config"] is True
    assert signals["has_agents_md"] is True
    assert isinstance(probe["organ_activation"], dict)


def test_analyze_primitive_gaps_reads_ops_config(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(json.dumps({"merge_train": {"enabled": True}}), encoding="utf-8")

    gaps = cd.analyze_primitive_gaps(tmp_path)
    mt_gap = next(g for g in gaps if g["primitive"] == "merge_train")
    assert mt_gap["status"] == "configured"


def test_export_harness_bridges_dry_run_honors_harnesses(tmp_path: Path) -> None:
    exported = cd.export_harness_bridges(tmp_path, harnesses=["codex"], dry_run=True)
    assert exported["harnesses"] == ["codex"]
    assert not (tmp_path / ".codex" / "instructions.md").exists()


def test_surface_catalog_compass_and_context_packet(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill description\n---\nBody\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    cat = cd.build_surface_catalog(tmp_path, plugin_root=tmp_path, user_prompts_dir=tmp_path)
    skill_names = [s.get("name") for s in cat["skills"]]
    assert "demo-skill" in skill_names

    compass = cd.render_capability_compass(tmp_path, max_tokens=180, plugin_root=tmp_path)
    assert isinstance(compass, str)
    assert "demo-skill" in compass

    pkt = cd.build_capability_context_packet(tmp_path, task_context="pr review", decision_boundary="pr_review")
    assert isinstance(pkt.get("text"), str)


def test_sanitize_peer_reviewers_metadata_scrubs_banned_models() -> None:
    scrubbed = cd.sanitize_peer_reviewers_metadata(
        {"providers": {"demo": {"enabled": False, "default_model": "forbidden-mod-v2"}}},
        banned_models=("forbidden-mod",),
    )
    assert scrubbed["providers"]["demo"]["default_model"] is None


def test_end_to_end_bridges_ledger_and_index(tmp_path: Path) -> None:
    # Bridge write + drift-check idempotency
    res_write = cd.export_harness_bridges(tmp_path, harnesses=["codex"])
    assert res_write["ok"] is True
    bridge_file = tmp_path / ".codex" / "instructions.md"
    assert bridge_file.is_file()
    assert cd.BRIDGE_START in bridge_file.read_text(encoding="utf-8")

    # Re-write with LF to avoid pre-existing Windows CRLF readback quirk in shared helper
    bridge_file.write_text(bridge_file.read_text(encoding="utf-8").replace("\r\n", "\n"), encoding="utf-8", newline="\n")
    res_check = cd.export_harness_bridges(tmp_path, harnesses=["codex"], check=True)
    assert res_check["ok"] is True
    assert res_check["exit_code"] == 0

    # Ledger event recording + invoked dedup
    evt1 = cd.record_capability_event(
        tmp_path,
        stage="invoked",
        capability_id="demo-cap",
        execution_id="exec-1",
        provenance=cd.PROVENANCE_SYNTHETIC,
    )
    evt2 = cd.record_capability_event(
        tmp_path,
        stage="invoked",
        capability_id="demo-cap",
        execution_id="exec-1",
        provenance=cd.PROVENANCE_SYNTHETIC,
    )
    assert evt1["emitted"] is True
    assert evt2["emitted"] is False
    assert evt2["duplicate"] is True

    # Action-time index builds cleanly
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps({"capabilities": {"fast_search": True}}),
        encoding="utf-8",
    )
    idx = cd.build_action_time_capability_index(tmp_path, task_context="fast search")
    assert idx["capabilities"]["fast_search"] is True
    assert idx["ledger_summary"]["invoked"] == 1
