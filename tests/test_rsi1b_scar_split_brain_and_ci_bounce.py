"""Behavioral tests for RSI-1B (#9652): unified 3-way scar artifact resolver & pre-push gate."""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import pytest

from fractalpus.commands.cli_cells.jev_ci_peer_cell import _check_compiled_scar_guards
from fractalpus.consolidation.sleep_engine_cells.post_wave_orchestrator import (
    _verify_scar_pattern_integrity,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import load_compiled_scar_guards
from fractalpus.rsi.friction_gate_synthesizer import iter_friction_events
from fractalpus.rsi.scar_artifact_resolver import (
    SCAR_ARTIFACT_FILENAMES,
    inspect_scar_artifacts_health,
    load_unified_scar_artifacts,
    load_unified_scar_guards,
    load_unified_scar_rules,
    resolve_freshest_scar_artifact_path,
    resolve_scar_artifact_paths,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_scar_payload(path: Path, filename: str, entry: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if filename == "compiled_scar_rules.json":
        payload: object = {"rules": [entry]}
    elif filename == "compiled_scar_guards.json":
        payload = {"guards": [entry]}
    else:
        payload = {"code_guards": [entry], "wave_guards": []}
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


@pytest.mark.parametrize("filename", SCAR_ARTIFACT_FILENAMES)
def test_all_three_scar_filenames_resolved_by_all_consumers(
    tmp_path: Path, filename: str
) -> None:
    rsi_dir = tmp_path / ".ops" / "rsi"
    entry = {
        "rule_id": "scar-unified-01",
        "description": "Avoid stale lock contention in worker pool",
        "pattern": "stale_lock",
        "target_globs": ["fractalpus/rsi/*.py"],
        "active": True,
        "mast_tag": "ci_failure",
    }
    artifact = rsi_dir / filename
    _write_scar_payload(artifact, filename, entry)

    assert resolve_freshest_scar_artifact_path(tmp_path) == artifact
    assert len(load_unified_scar_artifacts(tmp_path)) == 1
    assert len(load_unified_scar_rules(tmp_path)) == 1
    assert len(load_unified_scar_guards(tmp_path)) == 1

    # Consumer 1: cone_and_tablet_helpers
    cone_guards = load_compiled_scar_guards(tmp_path)
    assert len(cone_guards) == 1
    assert len(cone_guards[0]["sha384"]) == 96
    assert cone_guards[0]["provenance"]["source_kind"] == "compiled_scar_guard"

    # Consumer 2: jev_ci_peer_cell doctor check
    doctor = _check_compiled_scar_guards(tmp_path)
    assert doctor["ok"] is True
    assert doctor["status"] == "ok"
    assert doctor["details"]["count"] == 1
    assert doctor["details"]["active_count"] == 1
    assert filename in doctor["details"]["valid_files"]

    # Consumer 3: friction_gate_synthesizer
    events = list(iter_friction_events([rsi_dir]))
    assert len(events) == 1
    assert "stale lock contention" in events[0].message.lower()

    # Consumer 4: post_wave_orchestrator
    integrity = _verify_scar_pattern_integrity(tmp_path / ".ops", repo_path=tmp_path)
    assert integrity["status"] in {"ok", "issues_found", "unavailable"}
    if integrity["status"] != "unavailable":
        assert integrity["total_records"] == 1


def test_freshest_mtime_wins_during_dedup(tmp_path: Path) -> None:
    rsi_dir = tmp_path / ".ops" / "rsi"
    older = rsi_dir / "compiled_scar_rules.json"
    newer = rsi_dir / "compiled_guards_latest.json"

    _write_scar_payload(
        older,
        older.name,
        {
            "rule_id": "scar-dup-01",
            "description": "old stale description",
            "active": True,
        },
    )
    _write_scar_payload(
        newer,
        newer.name,
        {
            "rule_id": "scar-dup-01",
            "description": "fresh authoritative description",
            "active": True,
        },
    )
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_700_000_500, 1_700_000_500))

    paths = resolve_scar_artifact_paths(tmp_path)
    assert paths[0] == newer
    unified = load_unified_scar_artifacts(tmp_path)
    assert len(unified) == 1
    assert unified[0]["description"] == "fresh authoritative description"
    assert unified[0]["source_filename"] == newer.name

    events = list(iter_friction_events([rsi_dir]))
    assert len(events) == 1
    assert events[0].message == "fresh authoritative description"


def test_corrupt_empty_and_bom_fallback(tmp_path: Path) -> None:
    rsi_dir = tmp_path / ".ops" / "rsi"
    rsi_dir.mkdir(parents=True, exist_ok=True)

    # Corrupt + empty files
    (rsi_dir / "compiled_scar_rules.json").write_text("{bad json", encoding="utf-8")
    (rsi_dir / "compiled_scar_guards.json").write_text("   ", encoding="utf-8")

    # Valid UTF-8 BOM file
    valid_path = rsi_dir / "compiled_guards_latest.json"
    valid_payload = json.dumps(
        {
            "code_guards": [
                {
                    "guard_id": "scar-bom-01",
                    "description": "Recovered from BOM artifact",
                    "active": True,
                }
            ],
            "wave_guards": [],
        }
    )
    valid_path.write_text(valid_payload, encoding="utf-8-sig")

    health = inspect_scar_artifacts_health(tmp_path)
    assert health["ok"] is True
    assert health["details"]["state"] == "valid"
    assert health["details"]["count"] == 1
    assert len(health["details"]["corrupt_files"]) == 2

    cone_guards = load_compiled_scar_guards(tmp_path)
    assert len(cone_guards) == 1
    assert cone_guards[0]["guard_id"] == "scar-bom-01"

    events = list(iter_friction_events([rsi_dir]))
    assert len(events) == 1
    assert "Recovered from BOM artifact" in events[0].message


def test_builder_role_documents_pre_push_ci_bounce_gate() -> None:
    builder_md = (REPO_ROOT / "pcp" / "roles" / "builder.md").read_text(encoding="utf-8")
    assert "anti_theater_guard.py --strict" in builder_md
    assert "check_organ_wiring.py --base origin/main" in builder_md
    assert "ruff check" in builder_md
    assert "git push" in builder_md


def test_resolver_boundaries_and_hygiene() -> None:
    resolver_path = REPO_ROOT / "fractalpus" / "rsi" / "scar_artifact_resolver.py"
    source = resolver_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert "scar_compiler" not in node.module
            assert "scar_harvester" not in node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert "scar_compiler" not in alias.name
                assert "scar_harvester" not in alias.name

    win_user_prefix = "C:" + "\\Users\\"
    mac_user_prefix = "/Users" + "/"
    assert win_user_prefix.lower() not in source.lower()
    assert mac_user_prefix not in source
    assert not re.search(r"\b(?:HARD_CAP_|MAX_WORKERS|MAX_TABS)\b", source)
