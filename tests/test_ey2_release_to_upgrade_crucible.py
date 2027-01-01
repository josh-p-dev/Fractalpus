"""Adversarial tests for EY-2 (#8873) release-to-upgrade certification crucible."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.commands.cli_cells.release_parity_cell import passthrough_dispatch
from fractalpus.crucibles.release_to_upgrade_crucible import (
    STAGE_ORDER,
    UTF8_BOM,
    run_release_to_upgrade_crucible,
)


def test_happy_path_all_six_stages_and_nine_census_checks(tmp_path: Path) -> None:
    receipt = run_release_to_upgrade_crucible(tmp_path)

    assert receipt.all_passed is True
    assert receipt.failed_stage is None
    assert receipt.exit_code == 0
    assert receipt.census_passed == 9
    assert receipt.census_total == 9
    assert tuple(stage.name for stage in receipt.stages) == STAGE_ORDER
    assert all(stage.passed for stage in receipt.stages)
    assert all(check.passed for check in receipt.census_checks)


def test_tampered_wheel_fails_closed_at_wheel_verify(tmp_path: Path) -> None:
    def _corrupt_wheel(stage_name: str, sandbox: Path) -> None:
        if stage_name != "release_checksums":
            return
        wheels = list((sandbox / "dist").glob("*.whl"))
        assert len(wheels) == 1
        data = bytearray(wheels[0].read_bytes())
        data[len(data) // 2] ^= 0xFF
        wheels[0].write_bytes(bytes(data))

    receipt = run_release_to_upgrade_crucible(tmp_path, post_stage_hook=_corrupt_wheel)

    assert receipt.all_passed is False
    assert receipt.failed_stage == "wheel_verify"
    assert receipt.exit_code == 1


def test_preseeded_bom_lockfile_fails_closed_at_lockfile_sync(tmp_path: Path) -> None:
    lockfile = tmp_path / ".ops" / "fractalpus.lock.json"
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    lockfile.write_bytes(UTF8_BOM + b'{"version": "0.0.0-cert.1"}\n')

    receipt = run_release_to_upgrade_crucible(tmp_path)

    assert receipt.all_passed is False
    assert receipt.failed_stage == "lockfile_sync"
    assert receipt.exit_code == 1


def test_hook_injected_bom_lockfile_fails_closed_at_lockfile_sync(tmp_path: Path) -> None:
    def _inject_bom_lockfile(stage_name: str, sandbox: Path) -> None:
        if stage_name != "isolated_import":
            return
        lockfile = sandbox / ".ops" / "fractalpus.lock.json"
        lockfile.parent.mkdir(parents=True, exist_ok=True)
        lockfile.write_bytes(UTF8_BOM + b"{}\n")

    receipt = run_release_to_upgrade_crucible(tmp_path, post_stage_hook=_inject_bom_lockfile)

    assert receipt.all_passed is False
    assert receipt.failed_stage == "lockfile_sync"
    assert receipt.exit_code == 1


def test_cli_cell_run_crucible_json(tmp_path: Path, capsys: object) -> None:
    exit_code = passthrough_dispatch(
        ["release-parity", "--run-crucible", "--json", "--crucible-sandbox", str(tmp_path)]
    )
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["all_passed"] is True
    assert payload["failed_stage"] is None
    assert payload["census_passed"] == 9
    assert payload["census_total"] == 9
