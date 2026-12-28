"""Behavioral tests for SubstrateManifestV1, reopen_radar telemetry/sanitizer, intake guards, and deprecation metadata."""

from __future__ import annotations

import json
from pathlib import Path
import time

from fractalpus.epistemic import reopen_triggers
from fractalpus.pilots.reopen_ideas.intake_engine import (
    extract_predicates_s0,
    mine_todo_blocked,
)
from fractalpus.reopen_radar.models import RadarHypothesis, TriggerCondition
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot
from fractalpus.smartscripts.substrate_manifest import (
    SCHEMA_VERSION,
    build_substrate_manifest,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. SubstrateManifestV1
# ---------------------------------------------------------------------------


def test_substrate_manifest_schema_and_determinism(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "models": {"l0": "model-a", "worker": "model-b"},
                "shift_budgets": {"context_window_tokens": 128_000},
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"provenance": "live_execution", "capability_id": "cap_alpha"},
        ],
    )

    m1 = build_substrate_manifest(tmp_path)
    m2 = build_substrate_manifest(tmp_path)
    assert m1["schema_version"] == SCHEMA_VERSION == "SubstrateManifestV1"
    assert m1["manifest_sha256"] == m2["manifest_sha256"]
    assert len(m1["manifest_sha256"]) == 64

    # Mutating capability_ledger.jsonl changes manifest_sha256.
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"provenance": "live_execution", "capability_id": "cap_alpha"},
            {"provenance": "live_execution", "capability_id": "cap_beta"},
        ],
    )
    m3 = build_substrate_manifest(tmp_path)
    assert m3["manifest_sha256"] != m1["manifest_sha256"]

    # Mutating .ops/fractalpus.json changes manifest_sha256.
    cfg_path.write_text(
        json.dumps(
            {
                "models": {"l0": "model-c", "worker": "model-b"},
                "shift_budgets": {"context_window_tokens": 256_000},
            }
        ),
        encoding="utf-8",
    )
    m4 = build_substrate_manifest(tmp_path)
    assert m4["manifest_sha256"] != m3["manifest_sha256"]


def test_substrate_manifest_filters_to_live_execution_only(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"provenance": "live_execution", "capability_id": "real_organ"},
            {"provenance": "live_execution", "capability_id": "native_rust_gate"},
            {"provenance": "synthetic", "capability_id": "fake_organ"},
            {"provenance": "dry_run", "capability_id": "dry_organ"},
            {"capability_id": "missing_provenance_organ"},
        ],
    )
    manifest = build_substrate_manifest(tmp_path)
    organs = manifest["native_organs"]
    assert organs["live_execution_count"] == 2
    assert organs["live_capabilities"] == ["native_rust_gate", "real_organ"]
    assert organs["live_capability_count"] == 2
    assert organs["native_crate_live"] is True


def test_substrate_manifest_bounded_tail_seek_multi_mb(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    jev_path = ops / "jev_receipts.jsonl"

    # Write >4 MB of JSONL receipts.
    padding = "x" * 200
    line = json.dumps({"latency_ms": 12.5, "cost_usd": 0.001, "pad": padding}) + "\n"
    line_count = (4 * 1024 * 1024) // len(line) + 50
    with jev_path.open("w", encoding="utf-8") as fh:
        fh.writelines([line] * line_count)
    # Add a distinct tail record to verify EOF tail is read.
    with jev_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"latency_ms": 42.0, "cost_usd": 0.002, "answered_model": "jev-tail"}) + "\n")

    assert jev_path.stat().st_size > 4 * 1024 * 1024

    t0 = time.perf_counter()
    manifest = build_substrate_manifest(tmp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 200.0, f"tail-seek took {elapsed_ms:.1f}ms (expected <200ms)"
    assert manifest["latency_and_cost"]["s1_p95_latency_ms"] is not None
    assert manifest["models"].get("jev") == "jev-tail"


# ---------------------------------------------------------------------------
# 2. reopen_radar.telemetry.collect_telemetry_snapshot
# ---------------------------------------------------------------------------


def test_collect_telemetry_snapshot_uses_substrate_manifest_and_overrides(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / ".ops" / "capability_ledger.jsonl",
        [
            {"provenance": "live_execution", "capability_id": "cap_live"},
        ],
    )
    _write_jsonl(
        tmp_path / ".ops" / "jev_receipts.jsonl",
        [
            {"latency_ms": 18.0, "cost_usd": 0.0005, "answered_model": "jev-1.16.0"},
        ],
    )

    metrics, sources = collect_telemetry_snapshot(
        tmp_path,
        overrides={"s1_p95_latency_ms": 99.0, "custom_flag": True},
    )
    assert "substrate_manifest_v1" in sources
    assert "caller_overrides" in sources
    assert metrics["capability_live_execution_count"] == 1
    assert metrics["s1.p95_latency_ms"] == 18.0
    assert metrics["s1_p95_latency_ms"] == 99.0  # override wins
    assert metrics["custom_flag"] is True


# ---------------------------------------------------------------------------
# 3. ReopenRadarRegistry sanitizer
# ---------------------------------------------------------------------------


def _make_hyp(
    hypothesis_id: str,
    *,
    source_path: str = "fractalpus/core.py",
    source_kind: str = "todo_blocked",
    blocker: str = "GH-123",
    metric_key: str = "s1_p95_latency_ms",
) -> RadarHypothesis:
    return RadarHypothesis(
        hypothesis_id=hypothesis_id,
        title=hypothesis_id,
        status="dormant",
        conditions=(
            TriggerCondition(metric_key=metric_key, operator="<=", threshold=50),
        ),
        metadata={"source_path": source_path, "blocker": blocker, "source_kind": source_kind},
    )


def test_registry_sanitize_purges_garbage_preserves_valid_and_is_idempotent(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "reopen_radar.jsonl"
    raw_records = [
        _make_hyp("garbage-tests", source_path="tests/test_foo.py"),
        _make_hyp("garbage-self", source_path="fractalpus/pilots/reopen_ideas/intake_engine.py"),
        _make_hyp("garbage-ellipsis", blocker="..."),
        _make_hyp("garbage-metric", metric_key="metric"),
        _make_hyp(
            "blood-podcast-intel-hot-routing",
            source_path="docs/adr/001.md",
            source_kind="adr",
            blocker="",
        ),
        _make_hyp(
            "downstream-auto-upgrade-default-on",
            source_path="docs/adr/002.md",
            source_kind="adr",
            blocker="",
        ),
    ]
    _write_jsonl(store, [{"event": "hypothesis", "record": h.to_dict()} for h in raw_records])

    reg = ReopenRadarRegistry(store_path=store, repo_root=tmp_path)
    remaining_ids = {h.hypothesis_id for h in reg.list_all()}
    assert remaining_ids == {
        "blood-podcast-intel-hot-routing",
        "downstream-auto-upgrade-default-on",
    }
    assert reg.sanitized_count == 4

    # Re-write with garbage directly and verify sanitize() persists atomically and is idempotent.
    _write_jsonl(store, [{"event": "hypothesis", "record": h.to_dict()} for h in raw_records])
    reg2 = ReopenRadarRegistry(store_path=store, repo_root=tmp_path)
    # _load() already dropped garbage in memory; re-inject one to exercise sanitize() disk write.
    reg2._hypotheses["garbage-reinjected"] = _make_hyp("garbage-reinjected", blocker="...")
    dropped = reg2.sanitize()
    assert dropped == 1
    assert reg2.sanitize() == 0

    reloaded = ReopenRadarRegistry(store_path=store, repo_root=tmp_path)
    assert {h.hypothesis_id for h in reloaded.list_all()} == {
        "blood-podcast-intel-hot-routing",
        "downstream-auto-upgrade-default-on",
    }


# ---------------------------------------------------------------------------
# 4. intake_engine guards
# ---------------------------------------------------------------------------


def test_intake_engine_excludes_self_and_tests_and_rejects_placeholders(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir(parents=True)
    (tmp_path / "tests" / "test_sample.py").write_text(
        "# TODO(blocked-by: GH-1): should be ignored in tests/\n",
        encoding="utf-8",
    )
    self_dir = tmp_path / "fractalpus" / "pilots" / "reopen_ideas"
    self_dir.mkdir(parents=True)
    (self_dir / "intake_engine.py").write_text(
        "# TODO(blocked-by: GH-2): should be ignored in reopen_ideas/\n",
        encoding="utf-8",
    )
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "app.py").write_text(
        "# TODO(blocked-by: ...): placeholder ellipsis\n"
        "# TODO(blocked-by: GH-42): enable when latency <= 15 ms\n",
        encoding="utf-8",
    )

    ideas, _ = mine_todo_blocked(tmp_path)
    assert len(ideas) == 1
    assert ideas[0].blocker == "GH-42"
    assert ideas[0].source_path == "src/app.py"

    # Verify generic metric_key == "metric" is skipped in S0 extraction.
    conds = extract_predicates_s0("metric <= 10", fallback_slug="demo")
    assert all(c.metric_key != "metric" for c in conds)


# ---------------------------------------------------------------------------
# 5. Deprecation metadata on fractalpus.epistemic.reopen_triggers
# ---------------------------------------------------------------------------


def test_epistemic_reopen_triggers_deprecation_metadata() -> None:
    assert reopen_triggers.DEPRECATED is True
    assert reopen_triggers.DEPRECATION_EXPIRY == "2027-02-15"
    assert reopen_triggers.CANONICAL_REPLACEMENT == "fractalpus.reopen_radar"
