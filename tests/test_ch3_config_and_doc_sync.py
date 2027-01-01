"""Regression tests for CH-3 (#8390): config obsolete key removal & doc sync."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_config_removes_obsolete_sniper_max_files() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg.get("schema_version") == "1.0"
    assert "sniper_max_files" not in cfg.get("topology", {})
    assert "sniper_max_files" not in cfg.get("adaptive_topology", {})
    assert cfg.get("shift_budgets", {}).get("context_first_when_tokens_present") is True


def test_config_passes_loader_validation() -> None:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import config_loader

        loaded = config_loader.load_config(cwd=REPO_ROOT, plugin_root=REPO_ROOT)
    finally:
        if str(REPO_ROOT / "scripts") in sys.path:
            sys.path.remove(str(REPO_ROOT / "scripts"))

    assert isinstance(loaded, dict)
    assert loaded.get("schema_version") == "1.0"
    assert loaded.get("shift_budgets", {}).get("context_first_when_tokens_present") is True


def test_docs_synced_without_sniper_max_files_cap() -> None:
    llms_text = (REPO_ROOT / "llms.txt").read_text(encoding="utf-8")
    setup_text = (REPO_ROOT / "docs" / "AGENT-SETUP.md").read_text(encoding="utf-8")

    assert "topology.sniper_max_files" not in llms_text
    assert "adaptive_topology.sniper_max_files" not in llms_text
    assert "`600/800` turns and `3500/4500` steps" in llms_text
    assert "`pcp_rotation_compactions: 2`" in llms_text

    assert "| `sniper_max_files`" not in setup_text
    assert "| `context_first_when_tokens_present` | `true` |" in setup_text


def test_check_public_hygiene_passes_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_public_hygiene.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "PASS" in proc.stdout
    assert "WARN" not in proc.stdout
