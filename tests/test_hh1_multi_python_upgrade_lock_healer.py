"""Unit and isolated-parity tests for HH-1 (#9283) multi-Python upgrade lock healer."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from fractalpus.upgrade_cells.multi_python_upgrade_lock_healer import (
    SCHEMA_VERSION,
    TARGET_TRANSIENT_ORGANS,
    DegradedOrganHealReceipt,
    auto_resolve_degraded_organs,
    run_multi_python_upgrade_with_lock,
)
from fractalpus.upgrade_cells.upgrade_sentinel_lock import (
    LOCK_FILENAME,
    auto_resolve_upgrade_degraded_organs,
    is_upgrade_in_progress,
    refresh_upgrade_lock,
    run_multi_python_upgrade_with_heal,
)


def _write_jsonl(path: Path, rows: list[dict[str, object] | str]) -> None:
    lines = [
        row if isinstance(row, str) else json.dumps(row, separators=(",", ":"))
        for row in rows
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_lock_held_and_refreshed_across_multiple_steps(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    observed_states: list[tuple[str, bool, str | None]] = []

    def upgrade_fn(exe: str) -> None:
        lock_file = ops_dir / LOCK_FILENAME
        assert lock_file.is_file()
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        observed_states.append(
            (exe, is_upgrade_in_progress(ops_dir), payload.get("expires_utc"))
        )

    report = run_multi_python_upgrade_with_lock(
        ops_dir,
        ["python-a", "python-b", "python-c"],
        upgrade_fn,
        ttl_seconds=60.0,
        auto_resolve=False,
    )

    assert report.schema == SCHEMA_VERSION
    assert report.interpreters_attempted == 3
    assert report.interpreters_succeeded == 3
    assert report.lock_held_during_all_steps is True
    assert report.lock_refreshes == 3
    assert report.lock_released_on_exit is True
    assert all(held for _, held, _ in observed_states)
    assert not (ops_dir / LOCK_FILENAME).exists()
    assert len(report.sha384_digest) == 96
    int(report.sha384_digest, 16)


def test_lock_released_on_step_exception(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    def failing_upgrade(exe: str) -> None:
        assert is_upgrade_in_progress(ops_dir) is True
        if exe == "python-bad":
            raise RuntimeError("boom")

    report = run_multi_python_upgrade_with_lock(
        ops_dir,
        ["python-good", "python-bad", "python-after"],
        failing_upgrade,
        ttl_seconds=60.0,
        auto_resolve=False,
    )

    assert report.interpreters_attempted == 3
    assert report.interpreters_succeeded == 2
    assert report.lock_held_during_all_steps is True
    assert report.lock_released_on_exit is True
    assert not (ops_dir / LOCK_FILENAME).exists()
    assert report.steps[1].succeeded is False
    assert "RuntimeError: boom" in report.steps[1].error


def test_refresh_upgrade_lock_handles_missing_dir(tmp_path: Path) -> None:
    assert refresh_upgrade_lock(None) is None
    assert refresh_upgrade_lock(tmp_path / "does_not_exist") is None


def test_auto_resolve_archives_transient_rows_when_parity_passes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    degraded = ops_dir / "degraded_organs.jsonl"
    healed = ops_dir / "degraded_organs.healed.jsonl"

    _write_jsonl(
        degraded,
        [
            {
                "organ": "routing_economy",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.routing_economy'",
            },
            {
                "organ": "gh_issue_living_spec_fetch",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.bus_cells.budget_circuit_cell'",
            },
        ],
    )

    receipt = auto_resolve_degraded_organs(
        ops_dir=ops_dir,
        python_executables=[sys.executable],
        parity_verifier=lambda **_: SimpleNamespace(ok=True),
    )

    assert receipt.healed_count == 2
    assert receipt.remaining_count == 0
    assert receipt.parity_ok is True
    assert len(receipt.sha384_digest) == 96
    int(receipt.sha384_digest, 16)

    # Deterministic SHA-384 digest recomputation
    recomputed = DegradedOrganHealReceipt(
        schema=receipt.schema,
        healed_utc=receipt.healed_utc,
        healed_count=receipt.healed_count,
        remaining_count=receipt.remaining_count,
        verified_modules=receipt.verified_modules,
        parity_ok=receipt.parity_ok,
        healed_rows=receipt.healed_rows,
    )
    assert recomputed.sha384_digest == receipt.sha384_digest

    archived = _read_jsonl(healed)
    assert len(archived) == 2
    archived_organs = {r["organ"] for r in archived}
    assert {"routing_economy", "gh_issue_living_spec_fetch"}.issubset(archived_organs)
    assert "routing_economy" in TARGET_TRANSIENT_ORGANS
    assert "gh_issue_living_spec_fetch" in TARGET_TRANSIENT_ORGANS
    assert all(len(str(r["heal_sha384"])) == 96 for r in archived)
    assert _read_jsonl(degraded) == []


def test_auto_resolve_preserves_rows_on_parity_failure_and_non_transient(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    degraded = ops_dir / "degraded_organs.jsonl"
    healed = ops_dir / "degraded_organs.healed.jsonl"

    _write_jsonl(
        degraded,
        [
            {
                "organ": "routing_economy",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.routing_economy'",
            },
            {
                "organ": "routing_economy",
                "error_type": "RuntimeError",
                "error": "connection reset by peer",
            },
            {
                "organ": "unrelated_organ",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'some.other.module'",
            },
            "not-valid-json{",
        ],
    )

    receipt = auto_resolve_degraded_organs(
        ops_dir=ops_dir,
        python_executables=[sys.executable],
        parity_verifier=lambda **_: SimpleNamespace(ok=False),
    )

    assert receipt.healed_count == 0
    assert receipt.remaining_count == 4
    assert receipt.parity_ok is False
    assert not healed.exists()
    raw_lines = [
        line for line in degraded.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(raw_lines) == 4


def test_real_isolated_import_parity_for_target_organs(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    degraded = ops_dir / "degraded_organs.jsonl"
    healed = ops_dir / "degraded_organs.healed.jsonl"

    _write_jsonl(
        degraded,
        [
            {
                "organ": "routing_economy",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.routing_economy'",
            },
            {
                "organ": "gh_issue_living_spec_fetch",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.bus_cells.budget_circuit_cell'",
            },
        ],
    )

    receipt = auto_resolve_degraded_organs(
        ops_dir=ops_dir,
        python_executables=[sys.executable],
    )

    assert receipt.parity_ok is True
    assert receipt.healed_count == 2
    assert receipt.remaining_count == 0
    assert "fractalpus.routing_economy" in receipt.verified_modules
    assert "fractalpus.bus_cells.budget_circuit_cell" in receipt.verified_modules
    assert len(_read_jsonl(healed)) == 2


def test_upgrade_sentinel_lock_wired_entrypoint_heals(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    degraded = ops_dir / "degraded_organs.jsonl"
    healed = ops_dir / "degraded_organs.healed.jsonl"

    _write_jsonl(
        degraded,
        [
            {
                "organ": "routing_economy",
                "error_type": "ModuleNotFoundError",
                "error": "No module named 'fractalpus.routing_economy'",
            },
        ],
    )

    seen_locked: list[bool] = []
    report = run_multi_python_upgrade_with_heal(
        ops_dir,
        [sys.executable],
        lambda _exe: seen_locked.append(is_upgrade_in_progress(ops_dir)),
        ttl_seconds=60.0,
        parity_verifier=lambda **_: SimpleNamespace(ok=True),
    )

    assert seen_locked == [True]
    assert report.lock_released_on_exit is True
    assert report.heal_receipt is not None
    assert report.heal_receipt.healed_count == 1
    assert len(_read_jsonl(healed)) == 1
    assert _read_jsonl(degraded) == []

    noop_receipt = auto_resolve_upgrade_degraded_organs(
        ops_dir=ops_dir,
        python_executables=[sys.executable],
        parity_verifier=lambda **_: SimpleNamespace(ok=True),
    )
    assert noop_receipt.healed_count == 0
    assert noop_receipt.remaining_count == 0
