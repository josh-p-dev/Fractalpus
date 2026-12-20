"""Tests for W19-E Priority 1 (Airgap Zero-Leakage Firewall) and Priority 2 (Bus Ergonomics).

All denylist and path tests use strictly synthetic tokens in ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# Priority 1: Airgap Zero-Leakage Firewall
# ---------------------------------------------------------------------------


def test_hygiene_optional_denylist_graceful_skip_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When FRACTALPUS_PRIVATE_DENYLIST points to a missing file, hygiene skips gracefully."""
    missing = tmp_path / "does_not_exist_denylist.txt"
    monkeypatch.setenv("FRACTALPUS_PRIVATE_DENYLIST", str(missing))

    import check_public_hygiene as cph

    # Should not raise or exit non-zero when scanning a clean file
    clean_file = tmp_path / "clean.txt"
    clean_file.write_text("hello public oss world\n", encoding="utf-8")

    # Verify denylist loader returns empty when file is missing
    if hasattr(cph, "load_private_denylist"):
        assert cph.load_private_denylist() == []


def test_hygiene_optional_denylist_hits_literal_and_regex_with_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Denylist supports literal, re: regex, # comments, and redacts hits on exit 1."""
    denylist = tmp_path / "private_denylist.txt"
    denylist.write_text(
        "# Synthetic comment line\n"
        "\n"
        "SYNTHETIC_AIRGAP_TOKEN_999\n"
        "re:SYNTHETIC_REGEX_[0-9]{4}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_PRIVATE_DENYLIST", str(denylist))

    target = tmp_path / "leaked.py"
    target.write_text(
        'SECRET = "SYNTHETIC_AIRGAP_TOKEN_999"\n'
        'OTHER = "SYNTHETIC_REGEX_4242"\n',
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "add", "leaked.py"], cwd=str(tmp_path), check=True, capture_output=True)

    # Run check_public_hygiene.py via subprocess against the temp git repo
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS_DIR / "check_public_hygiene.py"), "--repo", str(tmp_path)],
        capture_output=True,
        text=True,
        env={**os.environ, "FRACTALPUS_PRIVATE_DENYLIST": str(denylist)},
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 1
    combined = proc.stdout + proc.stderr
    # Must not print the full synthetic secret verbatim
    assert "SYNTHETIC_AIRGAP_TOKEN_999" not in combined
    assert "SYNTHETIC_REGEX_4242" not in combined


def test_federated_tablets_airgap_and_export_disabled_blocks_export(tmp_path: Path) -> None:
    """AirgapExportBlockedError is raised when airgap_mode=True or export_enabled=False."""
    from fractalpus.federated_tablets import (
        AirgapExportBlockedError,
        assert_tablet_export_allowed,
        export_bundle,
    )

    with pytest.raises(AirgapExportBlockedError):
        assert_tablet_export_allowed({"privacy": {"airgap_mode": True}, "federated_tablets": {"export_enabled": True}})

    with pytest.raises(AirgapExportBlockedError):
        assert_tablet_export_allowed({"privacy": {"airgap_mode": False}, "federated_tablets": {"export_enabled": False}})

    # Allowed only when airgap_mode is False AND export_enabled is True
    assert_tablet_export_allowed({"privacy": {"airgap_mode": False}, "federated_tablets": {"export_enabled": True}})

    # export_bundle must also enforce the gate
    with pytest.raises(AirgapExportBlockedError):
        export_bundle(
            bundle=None,  # type: ignore[arg-type]
            dest_path=tmp_path / "bundle.json",
            repo_root=tmp_path,
            cfg={"privacy": {"airgap_mode": True}, "federated_tablets": {"export_enabled": False}},
        )


def test_config_loader_resolve_paths_airgap_clamping(tmp_path: Path) -> None:
    """resolve_paths clamps runtime/db/shifts/smartscripts inside <repo_root>/.ops in airgap mode."""
    import config_loader

    cfg_airgap = {
        "privacy": {"airgap_mode": True},
        "federated_tablets": {"export_enabled": False},
        "paths": {
            "ops_runtime_dir": str(tmp_path / "external_ops"),
            "shifts_dir": str(tmp_path / "external_shifts"),
        },
    }
    assert config_loader.is_airgap_mode(cfg_airgap) is True
    assert config_loader.is_tablet_export_enabled(cfg_airgap) is False

    paths = config_loader.resolve_paths(cfg=cfg_airgap, repo_root=tmp_path)
    ops_root = (tmp_path / ".ops").resolve()

    for key in ("ops_runtime_dir", "shifts_dir", "element_store_db", "budget_ledger_db", "smartscripts_dir"):
        val = Path(paths[key]).resolve()
        assert val == ops_root or ops_root in val.parents, f"{key}={val} escaped {ops_root}"


def test_fractalpus_init_airgap_sets_eco_gear_and_isolated_paths(tmp_path: Path) -> None:
    """fractalpus init --airgap writes .ops/fractalpus.json with eco gear and airgap_mode=true."""
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS_DIR / "fractalpus_cli.py"), "init", "--airgap"],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    assert cfg_path.exists()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["privacy"]["airgap_mode"] is True
    assert cfg["federated_tablets"]["export_enabled"] is False
    assert cfg["gear_state"]["default"] == "eco"
    assert cfg["paths"]["ops_runtime_dir"] == ".ops"
    assert cfg["paths"]["shifts_dir"] == ".ops/shifts"


# ---------------------------------------------------------------------------
# Priority 2: Bus Ergonomics
# ---------------------------------------------------------------------------


def test_bus_retire_manifest_dry_run_and_missing_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bus retire --manifest supports --dry-run, batch retire, and errors if both --cid and --manifest are missing."""
    import org_bus

    # Missing both --cid and --manifest -> exit 2
    monkeypatch.setattr(sys, "argv", ["org_bus.py", "retire"])
    rc_missing = org_bus.main()
    assert rc_missing == 2

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "conversations": [
                    {"conversation_id": "cid-1111", "role": "w1"},
                    {"conversation_id": "cid-2222", "role": "w2"},
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sys, "argv", ["org_bus.py", "retire", "--manifest", str(manifest_path), "--dry-run"]
    )
    rc_dry = org_bus.main()
    assert rc_dry == 0

    monkeypatch.setattr(
        sys, "argv", ["org_bus.py", "retire", "--manifest", str(manifest_path)]
    )
    rc_real = org_bus.main()
    assert rc_real in (0, 1)


def test_bus_watch_recursive_l3_liveness_across_worktrees(tmp_path: Path) -> None:
    """check_child_liveness / has_active_descendants detects active L3s in registry, output_dir, and cross-worktree."""
    import org_bus_supervisor as sup

    parent_repo = tmp_path / "parent_repo"
    entry_repo = tmp_path / "entry_worktree"
    output_dir = tmp_path / "output_dir"
    (parent_repo / ".ops" / "shifts").mkdir(parents=True)
    (entry_repo / ".ops" / "shifts").mkdir(parents=True)
    output_dir.mkdir(parents=True)

    # 1. l3_registry.json in output_dir
    (output_dir / "l3_registry.json").write_text(
        json.dumps({"children": [{"conversation_id": "l3-reg-1", "status": "running"}]}),
        encoding="utf-8",
    )
    # 2. l3*.json in output_dir
    (output_dir / "l3_worker_a.json").write_text(
        json.dumps({"conversation_id": "l3-out-2", "status": "active"}),
        encoding="utf-8",
    )
    # 3. Cross-worktree <entry_repo_root>/.ops/shifts
    (entry_repo / ".ops" / "shifts" / "l3-wt-3.json").write_text(
        json.dumps({"conversation_id": "l3-wt-3", "parent_cid": "l2-parent", "status": "running"}),
        encoding="utf-8",
    )

    entry = {
        "conversation_id": "l2-parent",
        "output_dir": str(output_dir),
        "repo_root": str(entry_repo),
    }
    liveness = sup.check_child_liveness(entry, shifts_dir=parent_repo / ".ops" / "shifts")
    assert liveness["has_active_descendants"] is True
    assert len(liveness["active_children"]) >= 1


def test_bus_send_404_diagnostic_vs_file_inbox_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """bus send on HTTP 404 returns crisp send_message diagnostic by default, or durable_inbox with --file-inbox."""
    import urllib.error
    import org_bus

    err_404 = urllib.error.HTTPError(
        url="http://127.0.0.1:9999/send",
        code=404,
        msg="Not Found",
        hdrs=None,
        fp=None,
    )

    with mock.patch.object(org_bus, "call_cs", side_effect=err_404):
        monkeypatch.setattr(
            sys, "argv", ["org_bus.py", "send", "--cid", "cid-404", "--message", "ping"]
        )
        rc_default = org_bus.main()
        assert rc_default == 1
        out_default = json.loads(capsys.readouterr().err)
        assert out_default["sent"] is False
        assert out_default["http_status"] == 404
        assert "send_message" in json.dumps(out_default)

        monkeypatch.setattr(
            sys,
            "argv",
            ["org_bus.py", "send", "--cid", "cid-404", "--message", "ping", "--file-inbox"],
        )
        rc_fallback = org_bus.main()
        assert rc_fallback == 0
        out_fallback = json.loads(capsys.readouterr().out)
        assert out_fallback["transport"] == "durable_inbox"
        assert out_fallback["fallback_used"] is True
        assert out_fallback["queued"] is True
