"""Unit & CLI tests for adaptive config-driven sniper file cap (L3-W4-1b / #1581).

Purely local/offline: monkeypatched RPCs, tmp_path repos/manifests, zero network
or GitHub CLI calls.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import org_bus  # noqa: E402
import pcp_engine  # noqa: E402


SEMVER_SIX_FILES = [
    "pyproject.toml",
    "fractalpus.config.json",
    "plugin.json",
    "package.json",
    "scripts/org_bus.py",
    "CHANGELOG.md",
]


def _make_files(count: int) -> list[str]:
    return [f"scripts/file_{i}.py" for i in range(count)]


def _write_ops_config(repo_root: pathlib.Path, data: dict[str, Any]) -> pathlib.Path:
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cfg_path


def _make_launch_one_args(
    tmp_path: pathlib.Path,
    *,
    slot: str = "l2-adaptive-test",
    owned_globs: list[str] | None = None,
    sniper: bool = False,
    sniper_files: list[str] | None = None,
    level: str = "L2",
    role: str = "builder",
) -> argparse.Namespace:
    brief = tmp_path / f"{slot}_brief.md"
    brief.write_text(f"# Brief for {slot}\n", encoding="utf-8")
    out_dir = tmp_path / "out" / slot
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    return argparse.Namespace(
        repo_root=str(tmp_path),
        project_id="test-proj",
        slot=slot,
        title=f"Test {slot}",
        brief_file=str(brief),
        output_dir=str(out_dir),
        shifts_dir=str(shifts_dir),
        tags="l2,sniper" if sniper else "",
        level=level,
        role=role,
        owned_glob=list(owned_globs or []),
        sniper=sniper,
        sniper_file=list(sniper_files or []),
        parent_cid="",
        allow_unverified_parent=False,
        retire_old_cid="",
        allow_l0_model=False,
        auto_role_layer=False,
        handoff_file="",
        child_manifest="",
        epic="",
        issue="",
        no_gh_issue=True,
        allow_peer_takeover=False,
        custom_layer=[],
        pcp_pin=[],
        no_central_index=True,
        model="",
        registry_json="",
        manifest="",
        dry_run=True,
        no_jev=True,
    )


def _make_batch_manifest(
    tmp_path: pathlib.Path,
    conversations: list[dict[str, Any]],
    *,
    name: str = "manifest.json",
) -> pathlib.Path:
    prepared: list[dict[str, Any]] = []
    for entry in conversations:
        item = dict(entry)
        slot = item["slot"]
        brief = tmp_path / f"{slot}_brief.md"
        brief.write_text(f"# Brief for {slot}\n", encoding="utf-8")
        out_dir = tmp_path / "batch_out" / slot
        out_dir.mkdir(parents=True, exist_ok=True)
        item.setdefault("title", f"Batch {slot}")
        item.setdefault("brief_path", str(brief))
        item.setdefault("output_dir", str(out_dir))
        item.setdefault("level", "L2")
        item.setdefault("role", "builder")
        item.setdefault("no_gh_issue", True)
        prepared.append(item)
    spec = tmp_path / name
    spec.write_text(
        json.dumps({"project_id": "test-proj", "conversations": prepared}, indent=2),
        encoding="utf-8",
    )
    return spec


def _make_batch_args(
    tmp_path: pathlib.Path,
    manifest_path: pathlib.Path,
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=str(manifest_path),
        registry_out="",
        slot="",
        project_id="test-proj",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        parent_cid="",
        allow_unverified_parent=False,
        force_relaunch=False,
        no_gh_issue=True,
        allow_peer_takeover=False,
        allow_glob_overlap=False,
        strict_topology=False,
        no_jev=True,
    )


def _patch_launch_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_bus, "resolve_project_id", lambda explicit="", **kw: explicit or "test-proj")
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **kw: "gemini-helium-medium")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **kw: None)
    monkeypatch.setattr(org_bus, "format_scars_for_launch", lambda *a, **kw: "")

    def _fake_mint_shift_card(**kw: Any) -> tuple[dict[str, Any], list[pathlib.Path]]:
        out = pathlib.Path(kw["output_card"])
        out.parent.mkdir(parents=True, exist_ok=True)
        card = {
            "conversation_id": kw["conversation_id"],
            "slot": kw["slot"],
            "level": kw["level"],
            "role": kw["role"],
        }
        out.write_text(json.dumps(card), encoding="utf-8")
        return card, [out]

    monkeypatch.setattr(pcp_engine, "mint_shift_card", _fake_mint_shift_card)
    monkeypatch.setattr(
        org_bus,
        "_index_shift_card_to_central_dir",
        lambda card_obj, written_cards, **kw: list(written_cards),
    )


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(tmp_path))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)


# ---------------------------------------------------------------------------
# 1. Defaults & Legacy Compatibility
# ---------------------------------------------------------------------------


def test_default_sniper_max_files_and_resolve_defaults(tmp_path: pathlib.Path) -> None:
    assert org_bus.MAX_SNIPER_FILES == 3
    assert org_bus.DEFAULT_SNIPER_MAX_FILES == 10

    # Absent .ops/fractalpus.json -> default 10
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 10

    # Omitted topology.sniper_max_files -> default 10
    _write_ops_config(tmp_path, {"topology": {}})
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 10

    # Explicit topology.sniper_max_files = 10 -> 10
    _write_ops_config(tmp_path, {"topology": {"sniper_max_files": 10}})
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 10

    # Bare legacy validate_sniper_scope (no cwd / no max_files) keeps MAX_SNIPER_FILES (3)
    assert org_bus.validate_sniper_scope(_make_files(3)) == _make_files(3)
    with pytest.raises(ValueError, match="<=3 files"):
        org_bus.validate_sniper_scope(_make_files(4))


def test_validate_sniper_scope_default_cap_with_cwd(tmp_path: pathlib.Path) -> None:
    files_6 = _make_files(6)
    files_10 = _make_files(10)
    files_11 = _make_files(11)

    assert org_bus.validate_sniper_scope(files_6, cwd=tmp_path) == files_6
    assert org_bus.validate_sniper_scope(files_10, cwd=tmp_path) == files_10
    with pytest.raises(ValueError, match="<=10 files"):
        org_bus.validate_sniper_scope(files_11, cwd=tmp_path)


# ---------------------------------------------------------------------------
# 2. Explicit Config Overrides (4 and 12) Across All Four Paths
# ---------------------------------------------------------------------------


def test_custom_cap_4_enforced_across_all_four_paths(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_ops_config(tmp_path, {"topology": {"sniper_max_files": 4}})
    files_4 = _make_files(4)
    files_5 = _make_files(5)

    # Path 1: resolve_sniper_max_files
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 4

    # Path 2: validate_sniper_scope
    assert org_bus.validate_sniper_scope(files_4, cwd=tmp_path) == files_4
    with pytest.raises(ValueError, match="<=4 files"):
        org_bus.validate_sniper_scope(files_5, cwd=tmp_path)

    # Path 3: launch-sniper (cmd_launch_one)
    _patch_launch_side_effects(monkeypatch)
    monkeypatch.setattr(org_bus, "_patch_written_shift_cards", lambda *a, **kw: None)
    monkeypatch.setattr(
        org_bus,
        "create_full_conversation",
        lambda **kw: ({"id": "cid-sniper-4", "state": {"runState": "RUNNING"}}, "gemini-helium-medium"),
    )

    args_ok = _make_launch_one_args(tmp_path, slot="sniper-4-ok", sniper=True, sniper_files=files_4)
    assert org_bus.cmd_launch_one(args_ok) == 0
    rec = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rec["sniper_files"] == files_4

    args_too_many = _make_launch_one_args(tmp_path, slot="sniper-5-bad", sniper=True, sniper_files=files_5)
    with pytest.raises(ValueError, match="<=4 files"):
        org_bus.cmd_launch_one(args_too_many)

    # Path 4: batch cmd_launch manifest
    manifest_ok = _make_batch_manifest(
        tmp_path,
        [{"slot": "batch-sniper-4", "sniper": True, "sniper_files": files_4}],
        name="manifest_ok.json",
    )
    assert org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_ok)) == 0
    capsys.readouterr()

    manifest_bad = _make_batch_manifest(
        tmp_path,
        [{"slot": "batch-sniper-5", "sniper": True, "sniper_files": files_5}],
        name="manifest_bad.json",
    )
    with pytest.raises(ValueError, match="<=4 files"):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_bad))


def test_custom_cap_12_allows_12_and_rejects_13(tmp_path: pathlib.Path) -> None:
    _write_ops_config(tmp_path, {"topology": {"sniper_max_files": 12}})
    files_12 = _make_files(12)
    files_13 = _make_files(13)

    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 12
    assert org_bus.validate_sniper_scope(files_12, cwd=tmp_path) == files_12
    with pytest.raises(ValueError, match="<=12 files"):
        org_bus.validate_sniper_scope(files_13, cwd=tmp_path)


# ---------------------------------------------------------------------------
# 3. Invalid Config Values Fall Back to Default 10
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [0, -1, "bad", True, False, None, "0", "-5", "3.5"])
def test_invalid_sniper_max_files_falls_back_to_default(
    tmp_path: pathlib.Path,
    bad_value: Any,
) -> None:
    assert org_bus.resolve_sniper_max_files(cfg={"topology": {"sniper_max_files": bad_value}}) == 10

    _write_ops_config(tmp_path, {"topology": {"sniper_max_files": bad_value}})
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 10


# ---------------------------------------------------------------------------
# 4. End-to-End Mocked `launch-sniper` CLI (6 SemVer Files & 11-File Reject)
# ---------------------------------------------------------------------------


def test_launch_sniper_cli_6_semver_files_succeeds_and_records_card(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _write_ops_config(repo, {"antigravity_project_id": "proj-semver"})
    brief = tmp_path / "brief.md"
    brief.write_text("# SemVer bump\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "UpdateConversation":
            return {"ok": True}
        return {"conversation": {"id": "cid-semver-6", "model": payload["model"]}}

    argv = [
        "org_bus.py",
        "launch-sniper",
        "--slot",
        "l2_semver",
        "--title",
        "SemVer release bump",
        "--brief-file",
        str(brief),
        "--output-dir",
        str(out_dir),
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-gh-issue",
    ]
    for path in SEMVER_SIX_FILES:
        argv.extend(["--sniper-file", path])

    monkeypatch.setattr(org_bus, "call_cs", _fake_cs)
    monkeypatch.setattr(sys, "argv", argv)

    rc = org_bus.main()
    assert rc == 0

    rec = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rec["sniper"] is True
    assert rec["sniper_files"] == SEMVER_SIX_FILES
    assert rec["owned_globs"] == SEMVER_SIX_FILES

    pcp_card_path = out_dir / "pcp_card.json"
    assert pcp_card_path.is_file()
    pcp_card = json.loads(pcp_card_path.read_text(encoding="utf-8"))
    assert pcp_card["sniper"] is True
    assert pcp_card["sniper_files"] == SEMVER_SIX_FILES


def test_launch_sniper_cli_11_files_rejected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _write_ops_config(repo, {"antigravity_project_id": "proj-semver"})
    brief = tmp_path / "brief.md"
    brief.write_text("# Too broad\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"

    def _fake_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("call_cs must not be invoked when sniper scope exceeds cap")

    argv = [
        "org_bus.py",
        "launch-sniper",
        "--slot",
        "l2_too_many",
        "--title",
        "Too broad sniper",
        "--brief-file",
        str(brief),
        "--output-dir",
        str(out_dir),
        "--repo-root",
        str(repo),
        "--shifts-dir",
        str(shifts_dir),
        "--no-gh-issue",
    ]
    for path in _make_files(11):
        argv.extend(["--sniper-file", path])

    monkeypatch.setattr(org_bus, "call_cs", _fake_cs)
    monkeypatch.setattr(sys, "argv", argv)

    try:
        rc = org_bus.main()
    except ValueError as exc:
        assert "<=10 files" in str(exc)
    else:
        assert rc != 0


# ---------------------------------------------------------------------------
# 5. SNIPER_FAST_PATH_RECOMMENDED Warning Tracks Resolved Cap
# ---------------------------------------------------------------------------


def _run_launch_one_warning_check(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    owned_globs: list[str],
) -> dict[str, Any]:
    args = _make_launch_one_args(tmp_path, owned_globs=owned_globs, level="L2")
    with (
        patch.object(org_bus, "resolve_project_id", return_value="test-proj"),
        patch.object(org_bus, "create_full_conversation", return_value=({"id": "cid-l2-warn"}, "gemini-helium-medium")),
        patch.object(org_bus, "_patch_written_shift_cards"),
    ):
        rc = org_bus.cmd_launch_one(args)
    assert rc == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_sniper_fast_path_warning_fires_for_6_concrete_files_under_default_10(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt = _run_launch_one_warning_check(tmp_path, capsys, _make_files(6))
    assert receipt.get("warning") == "SNIPER_FAST_PATH_RECOMMENDED"


def test_sniper_fast_path_warning_not_fired_for_11_concrete_files_under_default_10(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt = _run_launch_one_warning_check(tmp_path, capsys, _make_files(11))
    assert "warning" not in receipt


def test_sniper_fast_path_warning_not_fired_for_wildcard_glob(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    receipt = _run_launch_one_warning_check(tmp_path, capsys, ["scripts/*.py"])
    assert "warning" not in receipt


def test_sniper_fast_path_warning_respects_custom_cap_3(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_ops_config(tmp_path, {"topology": {"sniper_max_files": 3}})

    receipt_3 = _run_launch_one_warning_check(tmp_path, capsys, _make_files(3))
    assert receipt_3.get("warning") == "SNIPER_FAST_PATH_RECOMMENDED"

    receipt_4 = _run_launch_one_warning_check(tmp_path, capsys, _make_files(4))
    assert "warning" not in receipt_4


# ---------------------------------------------------------------------------
# 6. adaptive_topology.sniper_max_files Precedence & Fallthrough
# ---------------------------------------------------------------------------


def test_adaptive_topology_sniper_max_files_override_and_enforcement(tmp_path: pathlib.Path) -> None:
    assert org_bus.resolve_sniper_max_files(cfg={"adaptive_topology": {"sniper_max_files": 6}}) == 6
    assert org_bus.resolve_sniper_max_files(cfg={"adaptive_topology": {"sniper_max_files": "6"}}) == 6

    _write_ops_config(tmp_path, {"adaptive_topology": {"sniper_max_files": 5}})
    files_5 = _make_files(5)
    files_6 = _make_files(6)

    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 5
    assert org_bus.validate_sniper_scope(files_5, cwd=tmp_path) == files_5
    with pytest.raises(ValueError, match="<=5 files"):
        org_bus.validate_sniper_scope(files_6, cwd=tmp_path)


def test_topology_sniper_max_files_takes_precedence_over_adaptive_topology(tmp_path: pathlib.Path) -> None:
    data = {"topology": {"sniper_max_files": 4}, "adaptive_topology": {"sniper_max_files": 8}}

    assert org_bus.resolve_sniper_max_files(cfg=data) == 4

    _write_ops_config(tmp_path, data)
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 4


@pytest.mark.parametrize("bad_primary", [0, -1, "bad", True, False, None])
def test_invalid_topology_sniper_max_files_falls_through_to_adaptive_topology(
    tmp_path: pathlib.Path,
    bad_primary: Any,
) -> None:
    data = {"topology": {"sniper_max_files": bad_primary}, "adaptive_topology": {"sniper_max_files": 7}}

    assert org_bus.resolve_sniper_max_files(cfg=data) == 7

    _write_ops_config(tmp_path, data)
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 7


@pytest.mark.parametrize("bad_adaptive", ["bad", True])
def test_invalid_topology_and_adaptive_topology_fall_back_to_default(
    tmp_path: pathlib.Path,
    bad_adaptive: Any,
) -> None:
    data = {"topology": {"sniper_max_files": 0}, "adaptive_topology": {"sniper_max_files": bad_adaptive}}

    assert org_bus.resolve_sniper_max_files(cfg=data) == org_bus.DEFAULT_SNIPER_MAX_FILES == 10

    _write_ops_config(tmp_path, data)
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == org_bus.DEFAULT_SNIPER_MAX_FILES == 10


def test_operational_caps_max_sniper_files_ignored(tmp_path: pathlib.Path) -> None:
    only_caps = {"operational_caps": {"max_sniper_files": 3}}
    assert org_bus.resolve_sniper_max_files(cfg=only_caps) == org_bus.DEFAULT_SNIPER_MAX_FILES == 10

    _write_ops_config(tmp_path, only_caps)
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == org_bus.DEFAULT_SNIPER_MAX_FILES == 10

    caps_and_adaptive = {
        "operational_caps": {"max_sniper_files": 3},
        "adaptive_topology": {"sniper_max_files": 6},
    }
    assert org_bus.resolve_sniper_max_files(cfg=caps_and_adaptive) == 6

    _write_ops_config(tmp_path, caps_and_adaptive)
    assert org_bus.resolve_sniper_max_files(cwd=tmp_path) == 6
