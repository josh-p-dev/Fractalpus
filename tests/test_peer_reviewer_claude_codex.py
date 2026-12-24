"""Tests for peer reviewer integration (Codex parity, CLI, anti-slop guardrails,
action-time capability discovery, capabilities, and doctor checks).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import fractalpus.capability_discovery as capability_discovery
import scripts.fractalpus_cli as fractalpus_cli
import scripts.peer_reviewer as peer_reviewer


# ---------------------------------------------------------------------------
# 2. Codex CLI parity & auto provider selection (scripts/peer_reviewer.py)
# ---------------------------------------------------------------------------


def test_peer_reviewer_auto_selection_and_graceful_degradation(tmp_path: Path) -> None:
    # Neither enabled/installed -> unavailable_fallback_same_harness
    with (
        patch.object(peer_reviewer, "_can_discover_claude", return_value=False),
        patch.object(peer_reviewer, "_can_discover_codex", return_value=False),
        patch("shutil.which", return_value=None),
    ):
        res = peer_reviewer.run_peer_review(
            tmp_path,
            provider="auto",
            diff_files=["a.py", "b.py", "c.py", "d.py"],
        )
    assert res["status"] == "unavailable_fallback_same_harness"
    assert res["exit_code"] == 0
    assert res["skipped"] is True

    # Enable codex and mock its availability -> auto selects codex
    peer_reviewer.set_peer_reviewer_enabled(tmp_path, "codex", True)
    with (
        patch.object(peer_reviewer, "_can_discover_claude", return_value=False),
        patch.object(peer_reviewer, "_can_discover_codex", return_value=True),
        patch("shutil.which", side_effect=lambda x: "/usr/bin/codex" if x == "codex" else None),
    ):
        det = peer_reviewer.detect_peer_reviewers(tmp_path)
        assert det["preferred_provider"] == "codex"

        # Codex delegation parity (dry_run)
        dry_res = peer_reviewer.run_peer_review(
            tmp_path,
            provider="auto",
            diff_files=["a.py", "b.py", "c.py", "d.py"],
            dry_run=True,
        )
        assert dry_res["status"] == "dry_run"
        assert dry_res["provider"] == "codex"


def test_peer_reviewer_codex_delegation_parity(tmp_path: Path) -> None:
    peer_reviewer.set_peer_reviewer_enabled(tmp_path, "codex", True, model="gpt-5.3-codex")
    mock_astra = MagicMock()
    mock_astra.main.return_value = 0

    with (
        patch.object(peer_reviewer, "_can_discover_codex", return_value=True),
        patch("shutil.which", side_effect=lambda x: "/usr/bin/codex" if x == "codex" else None),
        patch.object(peer_reviewer, "_get_astra_portable", return_value=mock_astra),
    ):
        res = peer_reviewer.run_peer_review(
            tmp_path,
            provider="codex",
            diff_files=["a.py", "b.py", "c.py", "d.py"],
            diff_hash="hash-codex-1",
            pr="42",
        )
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["provider"] == "codex"
    assert mock_astra.main.called


# ---------------------------------------------------------------------------
# 3. CLI enable / disable / status (fractalpus peer-review)
# ---------------------------------------------------------------------------


def test_cli_peer_review_enable_disable_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps({"org_name": "TestOrg", "custom_key": 123}), encoding="utf-8")

    # Enable claude-code with model
    rc = fractalpus_cli.main(
        [
            "peer-review",
            "enable",
            "claude-code",
            "--model",
            "claude-opus-4-6",
            "--repo",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc == 0
    out_enable = json.loads(capsys.readouterr().out)
    assert out_enable["claude_code"]["enabled"] is True
    assert out_enable["claude_code"]["default_model"] == "claude-opus-4-6"

    # Verify other keys were not clobbered
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["org_name"] == "TestOrg"
    assert saved["custom_key"] == 123

    # Enable codex
    rc = fractalpus_cli.main(
        ["peer-review", "enable", "codex", "--repo", str(tmp_path), "--json"]
    )
    assert rc == 0
    out_codex = json.loads(capsys.readouterr().out)
    assert out_codex["codex"]["enabled"] is True

    # Disable claude-code
    rc = fractalpus_cli.main(
        ["peer-review", "disable", "claude-code", "--repo", str(tmp_path), "--json"]
    )
    assert rc == 0
    out_disable = json.loads(capsys.readouterr().out)
    assert out_disable["claude_code"]["enabled"] is False
    assert out_disable["codex"]["enabled"] is True

    # Status --json
    rc = fractalpus_cli.main(
        ["peer-review", "status", "--repo", str(tmp_path), "--json"]
    )
    assert rc == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["ok"] is True
    assert "providers" in out_status
    assert out_status["providers"]["codex"]["enabled"] is True
    assert out_status["providers"]["claude_code"]["enabled"] is False


# ---------------------------------------------------------------------------
# 4. Anti-slop guardrails
# ---------------------------------------------------------------------------


def test_anti_slop_trivial_diff_and_max_passes_cap(tmp_path: Path) -> None:
    peer_reviewer.set_peer_reviewer_enabled(tmp_path, "claude-code", True)

    with (
        patch.object(peer_reviewer, "_can_discover_claude", return_value=True),
        patch("shutil.which", side_effect=lambda x: "/usr/bin/claude" if x == "claude" else None),
    ):
        # < 4 files auto-skip
        res_small = peer_reviewer.run_peer_review(
            tmp_path,
            provider="claude-code",
            diff_files=["a.py", "b.py", "c.py"],
        )
        assert res_small["status"] == "skipped_trivial_diff"
        assert res_small["skipped"] is True

        # Doc-only >= 4 files auto-skip
        res_docs = peer_reviewer.run_peer_review(
            tmp_path,
            provider="claude-code",
            diff_files=["README.md", "docs/a.md", "docs/b.txt", "docs/c.rst"],
        )
        assert res_docs["status"] == "skipped_trivial_diff"
        assert res_docs["skipped"] is True

        # Force overrides trivial diff auto-skip
        res_force_small = peer_reviewer.run_peer_review(
            tmp_path,
            provider="claude-code",
            diff_files=["a.py"],
            force=True,
            dry_run=True,
        )
        assert res_force_small["status"] == "dry_run"

        # max_passes_per_pr = 1 hard cap via .ops/peer_review_ledger.jsonl
        ledger_path = tmp_path / ".ops" / "peer_review_ledger.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(
            json.dumps({"pr": "99", "diff_hash": "abc123", "exit_code": 0, "status": "ok"}) + "\n",
            encoding="utf-8",
        )

        res_cap = peer_reviewer.run_peer_review(
            tmp_path,
            provider="claude-code",
            diff_files=["a.py", "b.py", "c.py", "d.py"],
            pr="99",
            diff_hash="abc123",
        )
        assert res_cap["status"] == "skipped_max_passes_reached"
        assert res_cap["skipped"] is True

        # --force bypasses max_passes_per_pr cap
        res_cap_force = peer_reviewer.run_peer_review(
            tmp_path,
            provider="claude-code",
            diff_files=["a.py", "b.py", "c.py", "d.py"],
            pr="99",
            diff_hash="abc123",
            force=True,
            dry_run=True,
        )
        assert res_cap_force["status"] == "dry_run"


# ---------------------------------------------------------------------------
# 5. Action-time discovery (fractalpus/capability_discovery.py)
# ---------------------------------------------------------------------------


def test_action_time_capability_index_peer_reviewer_hint(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)

    # Disabled -> NO noisy prompt hints
    disabled_det = {
        "auto_leverage_when_enabled": True,
        "any_enabled": False,
        "any_available": False,
        "preferred_provider": None,
        "providers": {
            "claude_code": {"enabled": False, "available": False},
            "codex": {"enabled": False, "available": False},
        },
    }
    with patch.object(capability_discovery, "detect_peer_reviewers", return_value=disabled_det):
        idx_off = capability_discovery.build_action_time_capability_index(
            tmp_path, task_context="review PR"
        )
    hints_off = idx_off.get("decision_hints") or idx_off.get("hints") or []
    assert not any("peer_review" in str(h).lower() or "peer-review" in str(h).lower() or "peer reviewers" in str(h).lower() for h in hints_off)

    # Enabled & available -> surfaces peer reviewer hint & records 8-state ledger provenance
    enabled_det = {
        "auto_leverage_when_enabled": True,
        "any_enabled": True,
        "any_available": True,
        "preferred_provider": "claude-code",
        "invoke_hint": "fractalpus peer-review run --provider claude-code",
        "claude_code": {"enabled": True, "available": True, "default_model": "claude-opus-4-6"},
        "codex": {"enabled": False, "available": False},
        "providers": {
            "claude_code": {"enabled": True, "available": True, "default_model": "claude-opus-4-6"},
            "codex": {"enabled": False, "available": False},
        },
    }
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "auto_leverage_when_enabled": True,
                    "claude_code": {"enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )
    with patch.object(capability_discovery, "detect_peer_reviewers", return_value=enabled_det):
        idx_on = capability_discovery.build_action_time_capability_index(
            tmp_path, task_context="review PR"
        )
    hints_on = idx_on.get("decision_hints") or idx_on.get("hints") or []
    assert any("peer" in str(h).lower() for h in hints_on)
    assert "ledger_summary" in idx_on


# ---------------------------------------------------------------------------
# 6. Capabilities & Doctor (fractalpus capabilities --json & doctor --json)
# ---------------------------------------------------------------------------


def test_capabilities_and_doctor_json_peer_reviewers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "claude_code": {
                        "enabled": True,
                        "cli": "claude",
                        "default_model": "claude-opus-4-6",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # capabilities --json
    rc_cap = fractalpus_cli.main(["capabilities", "--repo", str(tmp_path), "--json"])
    assert rc_cap == 0
    cap_payload = json.loads(capsys.readouterr().out)
    assert "peer_reviewers" in cap_payload.get("subsystems", {})
    pr_sub = cap_payload["subsystems"]["peer_reviewers"]
    assert pr_sub["enabled"] is True
    assert "invoke_hint" in pr_sub

    # doctor --json: must NOT falsely flag peer_reviewers.claude_code.default_model as banned_models contradiction
    fractalpus_cli.main(["doctor", "--repo", str(tmp_path), "--json"])
    doc_payload = json.loads(capsys.readouterr().out)
    checks_by_name = {c["name"]: c for c in doc_payload.get("checks", [])}
    assert "peer_reviewers" in checks_by_name
    for cname, cinfo in checks_by_name.items():
        if "banned" in cname or "model" in cname:
            assert "claude-opus-4-6" not in str(cinfo.get("detail", "")), (
                f"Doctor check {cname} falsely flagged peer_reviewers.claude_code.default_model: {cinfo}"
            )
