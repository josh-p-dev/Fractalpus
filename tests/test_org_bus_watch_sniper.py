from __future__ import annotations

import argparse
import json
import pathlib
import sys
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402


def test_cmd_watch_resolves_shifts_dir_from_ops_config(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    custom_shifts = tmp_path / "custom_shifts"
    custom_shifts.mkdir(parents=True)
    (custom_shifts / "cid-1.json").write_text(
        json.dumps({"conversation_id": "cid-1", "slot": "slot-a"}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": "custom_shifts"}}),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        ops_dir="",
        shifts_dir="",
        slots="slot-a",
        manifest=str(tmp_path / "manifest.json"),
        parent_cid="",
        restore=False,
    )

    captured: dict[str, str] = {}

    def _fake_supervisor_watch(ns: argparse.Namespace, **_kwargs: object) -> int:
        captured["shifts_dir"] = str(getattr(ns, "shifts_dir", ""))
        return 0

    with patch.object(org_bus.org_bus_supervisor, "cmd_watch", side_effect=_fake_supervisor_watch):
        rc = org_bus.cmd_watch(args)

    assert rc == 0
    assert pathlib.Path(captured["shifts_dir"]).resolve() == custom_shifts.resolve()


def test_cmd_watch_fails_fast_on_no_matching_slots(
    tmp_path: pathlib.Path,
    capsys: object,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "cid-other.json").write_text(
        json.dumps({"conversation_id": "cid-other", "slot": "other-slot"}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"shifts_dir": str(shifts_dir)}}),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        ops_dir="",
        shifts_dir="",
        slots="missing-slot",
        manifest=str(tmp_path / "manifest.json"),
        parent_cid="",
        restore=False,
    )

    with patch.object(org_bus.org_bus_supervisor, "cmd_watch") as mock_watch:
        rc = org_bus.cmd_watch(args)

    assert rc == 1
    mock_watch.assert_not_called()
    out = capsys.readouterr().out.strip().splitlines()[-1]  # type: ignore[attr-defined]
    payload = json.loads(out)
    assert payload["event"] == "ERROR"
    assert payload["reason"] == "no_matching_slots_in_shifts_dir"
    assert payload["slots"] == ["missing-slot"]


def _make_launch_args(
    tmp_path: pathlib.Path,
    *,
    owned_globs: list[str],
    level: str = "L2",
) -> argparse.Namespace:
    brief = tmp_path / "brief.md"
    brief.write_text("Test brief", encoding="utf-8")
    out_dir = tmp_path / "out"
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    return argparse.Namespace(
        repo_root=str(tmp_path),
        project_id="test-proj",
        slot="l2-test",
        title="Test L2",
        brief_file=str(brief),
        output_dir=str(out_dir),
        shifts_dir=str(shifts_dir),
        tags="",
        level=level,
        role="builder",
        owned_glob=owned_globs,
        sniper=False,
        sniper_file=[],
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
    )


def test_cmd_launch_one_warns_sniper_fast_path_for_concrete_l2_globs(
    tmp_path: pathlib.Path,
    capsys: object,
) -> None:
    args = _make_launch_args(
        tmp_path,
        owned_globs=["scripts/org_bus.py", "tests/test_org_bus_watch_sniper.py"],
        level="L2",
    )
    with (
        patch.object(org_bus, "resolve_project_id", return_value="test-proj"),
        patch.object(org_bus, "create_full_conversation", return_value=({"id": "cid-l2-1"}, "gemini-helium-medium")),
        patch.object(org_bus, "_patch_written_shift_cards"),
    ):
        rc = org_bus.cmd_launch_one(args)

    assert rc == 0
    out = capsys.readouterr().out.strip().splitlines()[-1]  # type: ignore[attr-defined]
    receipt = json.loads(out)
    assert receipt.get("warning") == "SNIPER_FAST_PATH_RECOMMENDED"


def test_cmd_launch_one_no_sniper_warning_with_wildcard_glob(
    tmp_path: pathlib.Path,
    capsys: object,
) -> None:
    args = _make_launch_args(
        tmp_path,
        owned_globs=["scripts/*.py"],
        level="L2",
    )
    with (
        patch.object(org_bus, "resolve_project_id", return_value="test-proj"),
        patch.object(org_bus, "create_full_conversation", return_value=({"id": "cid-l2-1"}, "gemini-helium-medium")),
        patch.object(org_bus, "_patch_written_shift_cards"),
    ):
        rc = org_bus.cmd_launch_one(args)

    assert rc == 0
    out = capsys.readouterr().out.strip().splitlines()[-1]  # type: ignore[attr-defined]
    receipt = json.loads(out)
    assert "warning" not in receipt
