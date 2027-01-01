"""Tests for live selective role/task living-memory crucible (DU-1 #8641)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.crucibles.selective_memory_live_crucible import (
    SCHEMA_VERSION,
    main,
    run_selective_memory_crucible,
)
from fractalpus.memory.role_task_context_router import (
    DEFAULT_MAX_CHARS,
    route_role_task_context,
    run_live_budget_crucible,
)


def test_selective_memory_crucible_all_five_tiers_within_budget_and_isolated(
    tmp_path: Path,
) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    receipt_file = tmp_path / "crucible_receipt.json"

    receipt = run_selective_memory_crucible(
        max_chars=DEFAULT_MAX_CHARS,
        output_path=receipt_file,
        now_utc=now,
    )

    assert receipt["schema_version"] == SCHEMA_VERSION
    assert receipt["all_within_budget"] is True
    assert receipt["expired_scars_evicted"] > 0
    assert receipt["cross_role_leaks"] == 0
    assert receipt["ok"] is True

    tiers = [t["tier"] for t in receipt["tiers"]]
    assert tiers == ["L0", "L1", "L2", "L3", "worker"]

    for tier_entry in receipt["tiers"]:
        assert tier_entry["char_count"] <= 600
        assert tier_entry["within_budget"] is True
        assert tier_entry["cross_role_leaks"] == 0

    builder_tier = next(t for t in receipt["tiers"] if t["tier"] == "L3")
    assert "scar-ver-1" not in builder_tier["kept_scars"]

    assert receipt_file.exists()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == "crucible.selective_memory.v1"
    assert persisted["ok"] is True


def test_router_emits_atomic_telemetry_receipt_and_delegates_crucible(
    tmp_path: Path,
) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    receipt_file = tmp_path / "router_receipt.json"

    result = route_role_task_context(
        [
            {
                "heading": "Builder Note",
                "body": "Stay within budget.",
                "role_id": "builder",
            }
        ],
        [
            {
                "record_id": "scar-ver-only",
                "role_id": "verifier",
                "summary": "Verifier-only scar",
                "updated_at_utc": now.isoformat(),
            }
        ],
        role_id="builder",
        task_family="memory",
        max_chars=DEFAULT_MAX_CHARS,
        now_utc=now,
        receipt_path=receipt_file,
        emit_receipt=True,
    )

    assert "scar-ver-only" not in result.kept_scars
    assert result.excluded_role_count == 1
    assert receipt_file.exists()

    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "crucible.selective_memory.v1"
    assert payload["within_budget"] is True
    assert payload["role_id"] == "builder"

    crucible_receipt = run_live_budget_crucible(max_chars=DEFAULT_MAX_CHARS, now_utc=now)
    assert crucible_receipt["ok"] is True


def test_cli_main_writes_receipt_and_exits_zero(tmp_path: Path) -> None:
    out_file = tmp_path / "cli_receipt.json"
    exit_code = main(["--output", str(out_file), "--max-chars", "600", "--json"])
    assert exit_code == 0
    assert out_file.exists()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema_version"] == "crucible.selective_memory.v1"
    assert data["all_within_budget"] is True
    assert data["expired_scars_evicted"] > 0
    assert data["cross_role_leaks"] == 0
