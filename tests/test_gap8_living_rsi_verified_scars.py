"""Behavioral tests for Gap 8: living RSI loop, static wiring, and verified scars."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.subsystems import proprioception
from fractalpus.autopilot.subsystems.rsi_living import run_rsi_living_tick
from fractalpus.quality import astra_scar_ingestor


def test_proprioception_static_critic_wired_and_executes(tmp_path: Path) -> None:
    """evaluate_snapshot is statically bound in proprioception and persists latest receipt."""
    assert callable(getattr(proprioception, "evaluate_snapshot", None))

    receipt = proprioception.run_proprioception(tmp_path, dry_run=True)
    assert isinstance(receipt, dict)
    assert "status" in receipt
    assert "classification" in receipt

    latest_path = tmp_path / ".ops" / "proprioception_latest.json"
    assert latest_path.is_file()
    persisted = json.loads(latest_path.read_text(encoding="utf-8"))
    assert isinstance(persisted, dict)
    assert "status" in persisted


def test_rsi_living_dry_run_does_not_write_ops_rsi(tmp_path: Path) -> None:
    """Dry-run returns full living RSI receipt keys without creating .ops/rsi/."""
    receipt = run_rsi_living_tick(tmp_path, dry_run=True)
    expected_keys = {
        "status",
        "subsystem",
        "timestamp_utc",
        "dry_run",
        "repo_root",
        "astra_scars",
        "daemon_ready",
        "traces",
        "firewall",
        "mining",
        "scars_count",
        "guards",
        "plan",
        "borax_tournament",
        "persisted_files",
    }
    assert expected_keys.issubset(receipt.keys())
    assert receipt["persisted_files"] == []
    assert not (tmp_path / ".ops" / "rsi").exists()


def test_rsi_living_mutates_real_ops_rsi_state(tmp_path: Path) -> None:
    """Non-dry-run mines .ops/DONE.json friction and writes living RSI state artifacts."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    done_payload = {
        "status": "done",
        "task_id": "gap8-synthetic-friction",
        "errors": ["AssertionError: unexpected silent fallback in rsi_living"],
        "friction": [
            {
                "kind": "regression",
                "summary": "Unwired subsystem tick silently skipped downstream consumption",
                "error": "AssertionError: missing receipt",
            }
        ],
    }
    (ops_dir / "DONE.json").write_text(json.dumps(done_payload, indent=2), encoding="utf-8")

    receipt = run_rsi_living_tick(tmp_path, dry_run=False)
    assert isinstance(receipt, dict)
    assert receipt.get("subsystem") == "rsi_living"

    rsi_dir = ops_dir / "rsi"
    for filename in (
        "living_cycle_latest.json",
        "compiled_guards_latest.json",
        "scars_triaged_latest.json",
    ):
        target = rsi_dir / filename
        assert target.is_file(), f"Missing expected RSI JSON artifact: {target}"
        parsed = json.loads(target.read_text(encoding="utf-8"))
        assert isinstance(parsed, (dict, list))

    wave_brief = rsi_dir / "wave_brief_latest.md"
    assert wave_brief.is_file(), f"Missing expected RSI Markdown artifact: {wave_brief}"
    assert wave_brief.read_text(encoding="utf-8").strip()


def test_daemon_supervisor_executes_living_rsi_and_speculative_tick(tmp_path: Path) -> None:
    """Supervisor tick runs rsi_living and populates tick_cells['cells']['speculative']."""
    supervisor = AutopilotDaemonSupervisor(tmp_path, subsystems=["rsi_living"])
    result = supervisor.tick(dry_run=True, force_all=True)

    assert "rsi_living" in result["subsystems"]
    rsi_receipt = result["subsystems"]["rsi_living"]
    assert rsi_receipt["name"] == "rsi_living"
    assert rsi_receipt["ok"] is True

    tick_cells = result.get("tick_cells")
    assert isinstance(tick_cells, dict)
    cells = tick_cells.get("cells")
    assert isinstance(cells, dict)
    assert "speculative" in cells
    spec_cell = cells["speculative"]
    assert spec_cell["cell"] == "speculative"
    assert isinstance(spec_cell.get("summary"), dict)


def test_rsi_living_consumes_astra_scar_ingestor_from_ops(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """rsi_living invokes ingest_astra_scars_from_ops and surfaces its exact counts."""

    @dataclass
    class _StubScarIngestionReport:
        accepted: tuple[dict[str, str], ...] = ({"id": "s1"}, {"id": "s2"}, {"id": "s3"})
        deduplicated_count: int = 2
        rejected: tuple[dict[str, str], ...] = ({"reason": "missing_expiry"},)
        verified_count: int = 2

        def to_dict(self) -> dict[str, Any]:
            return {
                "accepted": list(self.accepted),
                "deduplicated_count": self.deduplicated_count,
                "rejected": list(self.rejected),
                "verified_count": self.verified_count,
            }

    report = _StubScarIngestionReport()
    called_with: list[Path] = []

    def _fake_ingest(repo_root: Path | str, *args: Any, **kwargs: Any) -> _StubScarIngestionReport:
        _ = (args, kwargs)
        called_with.append(Path(repo_root))
        return report

    monkeypatch.setattr(
        astra_scar_ingestor,
        "ingest_astra_scars_from_ops",
        _fake_ingest,
        raising=False,
    )

    receipt = run_rsi_living_tick(tmp_path, dry_run=False)
    assert called_with, "Expected run_rsi_living_tick to invoke ingest_astra_scars_from_ops"
    ingestion = receipt["astra_scars"]
    assert isinstance(ingestion, dict)
    assert ingestion.get("status") == "ok"
    assert ingestion.get("accepted_count") == 3
    assert ingestion.get("deduplicated_count") == 2
    assert ingestion.get("rejected_count") == 1
    assert ingestion.get("verified_count") == 2
