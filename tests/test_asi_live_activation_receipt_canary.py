"""Behavioral tests for ASI-1 (#6075) activation receipt metadata & MCP epoch refresh."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

from fractalpus.mcp_server.server import MCPServer
from fractalpus.release_activation_gate import verify_live_release
from fractalpus.upgrade_cells.activation_receipt import (
    build_activation_receipt,
    read_activation_receipt,
    write_activation_receipts,
)


def test_activation_receipt_preserves_generation_fields(tmp_path: Path) -> None:
    """build/write/read activation receipt round-trips ASI-1 generation metadata."""
    receipt = build_activation_receipt(
        activated_version="5.22.0",
        activated_commit_sha="deadbeef1234",
        python_site_packages={},
        plugin_json_version="5.22.0",
        native_binary_sha256="abc123",
        recycled_mcp_pids=[101, 202],
        activated_utc="2026-12-31T00:00:00Z",
        generation_state="active",
        serving_pid=4242,
        loaded_generation=76,
        target_generation=76,
        prior_generation_digest="sha256:prior75",
        tier1_canary_ok=True,
    )
    assert receipt["generation_state"] == "active"
    assert receipt["serving_pid"] == 4242
    assert receipt["loaded_generation"] == 76
    assert receipt["target_generation"] == 76
    assert receipt["prior_generation_digest"] == "sha256:prior75"
    assert receipt["tier1_canary_ok"] is True

    write_activation_receipts(receipt, repo_root=tmp_path)
    loaded = read_activation_receipt(repo_root=tmp_path)
    assert loaded is not None
    assert loaded["generation_state"] == "active"
    assert loaded["serving_pid"] == 4242
    assert loaded["loaded_generation"] == 76
    assert loaded["target_generation"] == 76
    assert loaded["prior_generation_digest"] == "sha256:prior75"
    assert loaded["tier1_canary_ok"] is True


def test_mcp_server_refresh_generation_clears_stale_epoch(tmp_path: Path) -> None:
    """Advancing upgrade_epoch.json flags reload_required; refresh_generation activates it."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    epoch_path = ops_dir / "upgrade_epoch.json"
    epoch_path.write_text(json.dumps({"upgrade_epoch": 74}), encoding="utf-8")

    server = MCPServer(repo_root=tmp_path)
    manifest_path = ops_dir / "mcp_server_live.json"
    initial = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert initial["upgrade_epoch"] == 74
    assert initial["reload_required"] is False
    assert initial["generation_state"] == "active"
    assert initial["serving_pid"] == os.getpid()

    epoch_path.write_text(json.dumps({"upgrade_epoch": 76}), encoding="utf-8")
    changed = server.check_upgrade_epoch(emit_notification=True)
    assert changed is True
    pending = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert pending["upgrade_epoch"] == 74
    assert pending["observed_upgrade_epoch"] == 76
    assert pending["reload_required"] is True
    assert pending["generation_state"] == "pending"
    notes = server.drain_notifications()
    assert len(notes) == 1
    assert notes[0]["params"]["upgrade_epoch"] == 76

    refreshed = server.refresh_generation()
    assert refreshed["upgrade_epoch"] == 76
    assert refreshed["reload_required"] is False
    assert refreshed["generation_state"] == "active"
    assert refreshed["serving_pid"] == os.getpid()

    final = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert final["upgrade_epoch"] == 76
    assert final["reload_required"] is False
    assert final["generation_state"] == "active"
    assert final["serving_pid"] == os.getpid()


def test_release_activation_gate_surfaces_generation_metadata(tmp_path: Path) -> None:
    """verify_live_release surfaces generation_state, serving_pid, and tier1_canary_ok."""
    plugins_dir = tmp_path / "plugins"
    plugin_manifest = plugins_dir / "fractalpus" / "plugin.json"
    plugin_manifest.parent.mkdir(parents=True)
    plugin_manifest.write_text(json.dumps({"version": "5.22.0"}), encoding="utf-8")

    receipt = build_activation_receipt(
        activated_version="5.22.0",
        activated_commit_sha="cafebabe",
        python_site_packages={},
        plugin_json_version="5.22.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2026-12-31T00:00:00Z",
        generation_state="active",
        serving_pid=os.getpid(),
        loaded_generation=76,
        target_generation=76,
        prior_generation_digest="sha256:prev75",
        tier1_canary_ok=True,
    )
    write_activation_receipts(receipt, repo_root=tmp_path, plugins_dir=plugins_dir)

    result = verify_live_release(
        repo_root=tmp_path,
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
        auto_recycle_stale_mcp=False,
        evict_shadows=False,
        git_runner=lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="v5.22.0\n", stderr=""),
        python_prober=lambda p: {
            "interpreter": str(p),
            "ok": True,
            "version": "5.22.0",
            "package_location": "/site-packages/fractalpus",
            "is_site_packages": True,
            "error": "",
        },
        process_lister=list,
    )
    ar = result["checks"]["activation_receipt"]
    assert ar["ok"] is True
    assert ar["generation_state"] == "active"
    assert ar["serving_pid"] == os.getpid()
    assert ar["loaded_generation"] == 76
    assert ar["target_generation"] == 76
    assert ar["prior_generation_digest"] == "sha256:prev75"
    assert ar["tier1_canary_ok"] is True


def test_plugin_copy_ignore_excludes_tilde_orphan_dirs() -> None:
    """plugin_copy_ignore excludes ~* orphan dirs alongside standard excluded dirs."""
    from fractalpus.upgrade_cells.local_main_sync import plugin_copy_ignore

    ignored = plugin_copy_ignore(
        "/skills",
        ["plan", "ship", "~orphan-dir", "~tmp123", ".git", "__pycache__"],
    )
    assert "~orphan-dir" in ignored
    assert "~tmp123" in ignored
    assert ".git" in ignored
    assert "__pycache__" in ignored
    assert "plan" not in ignored
    assert "ship" not in ignored
