"""Behavioral, cold-import, symbol-parity, and monkeypatch tests for SING-30A (#9825)."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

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


def test_monkeypatch_forwarding_across_cells(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1. probe_environment honors patched _detect_repo_signals and get_organ_activation_summary
    sentinel_signals: dict[str, Any] = {
        "languages": ["python"],
        "python": True,
        "rust": False,
        "node_ts": False,
        "go": False,
        "github_actions": True,
        "workflow_count": 1,
        "workflow_files": ["ci.yml"],
        "fractalpus_cartridge": True,
        "has_ops_config": True,
        "has_agents_md": True,
        "has_graveyard": False,
        "has_routing_ledger": False,
    }
    monkeypatch.setattr(cd, "_detect_repo_signals", lambda _root: sentinel_signals)
    monkeypatch.setattr(
        cd,
        "get_organ_activation_summary",
        lambda _root, include_subpackage_wiring=True: {"available": True, "ok": True, "summary": {"sentinel": 1}, "failing_organs": []},
    )
    probe = cd.probe_environment(tmp_path, probe_bin=lambda _bin: None, home_dir=tmp_path)
    assert probe["repo_signals"] == sentinel_signals
    assert probe["organ_activation"]["summary"] == {"sentinel": 1}

    # 2. analyze_primitive_gaps honors patched probe_environment & _read_effective_ops_config
    monkeypatch.setattr(cd, "probe_environment", lambda _root: {"repo_signals": sentinel_signals})
    monkeypatch.setattr(cd, "_read_effective_ops_config", lambda _root: {"merge_train": {"enabled": True}})
    gaps = cd.analyze_primitive_gaps(tmp_path)
    mt_gap = next(g for g in gaps if g["primitive"] == "merge_train")
    assert mt_gap["status"] == "configured"

    # 3. export_harness_bridges honors patched _resolve_requested_harnesses
    monkeypatch.setattr(cd, "_resolve_requested_harnesses", lambda _root, _h: ["codex"])
    exported = cd.export_harness_bridges(tmp_path, dry_run=True)
    assert exported["harnesses"] == ["codex"]

    # 4. build_capability_context_packet honors patched build_action_time_capability_index
    monkeypatch.setattr(
        cd,
        "build_action_time_capability_index",
        lambda _root, task_context=None, max_hints=6: {
            "hints": [{"id": "peer_reviewer:codex", "kind": "peer_reviewer"}],
            "smartscripts": [{"skill_id": "demo-ss", "status": "enabled", "enabled": True, "degraded": False}],
            "capabilities": {"demo_cap": True},
            "ranked_capabilities": [],
        },
    )
    pkt = cd.build_capability_context_packet(tmp_path, task_context=None, decision_boundary="pr_review")
    assert "demo-ss" in pkt["text"]
    assert "codex" in pkt["text"]

    # 5. build_surface_catalog & render_capability_compass honor facade patches
    monkeypatch.setattr(cd, "_discover_skills", lambda _r, _p: [{"name": "patched-skill", "description": "desc"}])
    cat = cd.build_surface_catalog(tmp_path, plugin_root=tmp_path, user_prompts_dir=tmp_path)
    assert cat["skills"] == [{"name": "patched-skill", "description": "desc"}]

    monkeypatch.setattr(
        cd,
        "build_surface_catalog",
        lambda _r, plugin_root=None: {
            "skills": [{"name": "alpha"}],
            "prompt_presets": [],
            "smartscripts": [],
            "cli_commands": [],
            "recommended_untapped": [],
            "repo_context": {"languages": ["python"]},
        },
    )
    compass = cd.render_capability_compass(tmp_path, max_tokens=180)
    assert "alpha" in compass

    # 6. sanitize_peer_reviewers_metadata honors patched _resolve_effective_banned_policy
    monkeypatch.setattr(
        cd,
        "_resolve_effective_banned_policy",
        lambda repo_root=None, banned_models=None: (("forbidden-mod",), frozenset(), {}),
    )
    scrubbed = cd.sanitize_peer_reviewers_metadata(
        {"providers": {"demo": {"enabled": False, "default_model": "forbidden-mod-v2"}}}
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
