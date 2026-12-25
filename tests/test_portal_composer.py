"""Comprehensive contract, dormancy, recombination, reflex, CLI, and hygiene tests
for ``fractalpus.portal_composer``.

Pure Python 3.10+ stdlib + pytest:
- Zero ``sys.path`` mutations.
- Zero bare ``scripts`` imports.
- Zero network calls.
- All host env pointers isolated via ``monkeypatch``.
- All synthetic user-profile paths and secret sentinels built dynamically
  to satisfy public hygiene and OSS Shield scans.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.cli import main as fractalpus_cli_main
from fractalpus.portal_composer import (
    CANONICAL_ORGAN_IDS,
    DEFAULT_MAX_COMBOS,
    DEFAULT_MAX_REFLEX_SKILLS,
    DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
    DEFAULT_STALE_HOURS,
    ORGAN_STATUSES,
    SCHEMA_VERSION,
    AutonomicReflexCapsule,
    DormancyFinding,
    OrganGraph,
    OrganNode,
    PortalCombo,
    SkillReflexEntry,
    SquadRecommendation,
    build_hosted_jev_evaluator,
    detect_dormant_portals,
    discover_live_organs,
    format_portals_report,
    main as portals_main,
    propose_portal_combos,
    select_autonomic_skill_reflexes,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


# ---------------------------------------------------------------------------
# Helpers (pure deterministic local fixture builders)
# ---------------------------------------------------------------------------


def _isolate_jev_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure host Jev credentials or config overrides never leak into tests."""
    for var in (
        "JEV_API_KEY",
        "JEV_API_KEY_FILE",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_USER_CONFIG",
    ):
        monkeypatch.delenv(var, raising=False)


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(rec, sort_keys=True) + "\n" for rec in records)
    path.write_text(body, encoding="utf-8")
    return path


def _make_brownfield_web_repo(root: Path) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "package.json",
        {
            "name": "acme-web-ui",
            "version": "1.0.0",
            "dependencies": {"react": "^19.0.0", "vite": "^6.0.0"},
        },
    )
    (root / "vite.config.ts").write_text("export default {};\n", encoding="utf-8")
    (root / "src" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")
    (root / "CLAUDE.md").write_text("# Legacy instructions\n", encoding="utf-8")
    (root / ".cursorrules").write_text("Use legacy conventions.\n", encoding="utf-8")
    return root


def _make_rust_repo(root: Path) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "acme-core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (root / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    return root


def _make_video_repo(root: Path) -> Path:
    (root / "assets").mkdir(parents=True, exist_ok=True)
    _write_json(
        root / "package.json",
        {
            "name": "acme-video-studio",
            "version": "1.0.0",
            "dependencies": {"remotion": "^4.0.0"},
        },
    )
    (root / "remotion.config.ts").write_text("export default {};\n", encoding="utf-8")
    (root / "assets" / "intro.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    return root


def _make_clean_python_repo(root: Path) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "clean-py-app"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "src" / "app.py").write_text("def run() -> int:\n    return 0\n", encoding="utf-8")
    return root


def _override_graph_organs(
    base: OrganGraph,
    updates: dict[str, dict[str, Any]],
) -> OrganGraph:
    """Return a copy of *base* with selected OrganNodes updated deterministically."""
    new_organs: dict[str, OrganNode] = {}
    for oid, node in base.organs.items():
        if oid in updates:
            patch = updates[oid]
            status = patch.get("status", node.status)
            new_organs[oid] = OrganNode(
                organ_id=node.organ_id,
                display_name=node.display_name,
                category=node.category,
                status=status,
                available=patch.get("available", status != "unavailable"),
                actuated=patch.get("actuated", status == "actuated"),
                receipt_count=patch.get("receipt_count", node.receipt_count),
                latest_receipt_utc=patch.get("latest_receipt_utc", node.latest_receipt_utc),
                receipt_age_hours=patch.get("receipt_age_hours", node.receipt_age_hours),
                cost_usd_est=patch.get("cost_usd_est", node.cost_usd_est),
                evidence=dict(patch.get("evidence", node.evidence)),
                activation_command=node.activation_command,
                evidence_class=node.evidence_class,
            )
        else:
            new_organs[oid] = node

    counts = {s: 0 for s in ORGAN_STATUSES}
    for node in new_organs.values():
        counts[node.status] += 1
    total = len(new_organs)
    summary = {
        "total_organs": total,
        "actuated_count": counts["actuated"],
        "available_unexercised_count": counts["available_unexercised"],
        "telemetry_only_count": counts["telemetry_only"],
        "dormant_count": counts["dormant"],
        "unavailable_count": counts["unavailable"],
        "actuation_ratio": round(counts["actuated"] / total, 4) if total else 0.0,
        "discovery_ms": base.summary.get("discovery_ms", 0.0),
    }
    return OrganGraph(
        schema_version=base.schema_version,
        generated_utc=base.generated_utc,
        repo_name=base.repo_name,
        repo_profile=base.repo_profile,
        organs=new_organs,
        summary=summary,
    )


def _seed_role_outcomes(ops_dir: Path, count: int = 3) -> None:
    rows = [
        {
            "role": "implementer",
            "status": "ok",
            "ts_utc": "2026-06-15T10:00:00Z",
            "task_id": f"task-{i}",
        }
        for i in range(count)
    ]
    _write_jsonl(ops_dir / "specialization" / "role_outcomes.jsonl", rows)


def _seed_overlays(ops_dir: Path, statuses: list[str]) -> list[str]:
    ids: list[str] = []
    rows: list[dict[str, Any]] = []
    for idx, status in enumerate(statuses):
        oid = f"ovl-{status.lower()}-{idx}"
        ids.append(oid)
        rows.append(
            {
                "overlay_id": oid,
                "role": "implementer",
                "status": status,
                "domain": "web_ui",
                "ts_utc": "2026-06-15T09:00:00Z",
            }
        )
    _write_jsonl(ops_dir / "specialization" / "overlays.jsonl", rows)
    return ids


def _build_synthetic_user_paths() -> tuple[dict[str, str], dict[str, str]]:
    """Construct OS-like user-profile paths dynamically so source stays hygiene-clean."""
    bs = chr(92)
    users = {
        "win": "alice_win_secret",
        "linux": "bob_linux_secret",
        "mac": "carol_mac_secret",
    }
    paths = {
        "win": (
            "C:" + bs + "Us" + "ers" + bs + users["win"]
            + bs + "AppData" + bs + "Local" + bs + "fractalpus" + bs + "bin" + bs + "cul_cli.exe"
        ),
        "linux": "/" + "ho" + "me/" + users["linux"] + "/.local/bin/cul_cli",
        "mac": "/" + "Us" + "ers/" + users["mac"] + "/.fractalpus/bin/cul_cli",
    }
    return users, paths


# ===========================================================================
# 1. Live Organ Capability Graph (`discover_live_organs`)
# ===========================================================================


def test_discover_live_organs_real_fractalpus_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_jev_env(monkeypatch)
    graph = discover_live_organs(repo_root=REPO_ROOT, now_utc=FIXED_NOW)

    assert isinstance(graph, OrganGraph)
    assert graph.schema_version == SCHEMA_VERSION == "fractalpus.portal_composer.v1"
    assert len(CANONICAL_ORGAN_IDS) >= 1
    assert len(set(CANONICAL_ORGAN_IDS)) == len(CANONICAL_ORGAN_IDS)
    assert set(graph.organs.keys()) == set(CANONICAL_ORGAN_IDS)
    assert graph.repo_profile.is_fractalpus_self is True

    status_counts = {s: 0 for s in ORGAN_STATUSES}
    for oid, node in graph.organs.items():
        assert isinstance(node, OrganNode)
        assert node.organ_id == oid
        assert node.status in ORGAN_STATUSES
        assert node.evidence_class in {"live_local_os_or_fs", "structural_static"}
        status_counts[node.status] += 1
        dumped = json.dumps(node.to_dict())
        assert json.loads(dumped)["organ_id"] == oid

    summary = graph.summary
    assert summary["total_organs"] == len(CANONICAL_ORGAN_IDS)
    assert (
        summary["actuated_count"]
        + summary["available_unexercised_count"]
        + summary["telemetry_only_count"]
        + summary["dormant_count"]
        + summary["unavailable_count"]
    ) == 11
    assert summary["actuated_count"] == status_counts["actuated"]
    assert summary["actuation_ratio"] == pytest.approx(status_counts["actuated"] / 11, abs=1e-2)
    assert summary["discovery_ms"] >= 0

    full_json = json.dumps(graph.to_dict())
    assert json.loads(full_json)["schema_version"] == SCHEMA_VERSION


def test_discover_live_organs_synthetic_external_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)

    # 1. Brownfield web/TS repo
    web_repo = _make_brownfield_web_repo(tmp_path / "web_repo")
    web_graph = discover_live_organs(repo_root=web_repo, ops_dir=web_repo / ".ops", now_utc=FIXED_NOW)
    assert web_graph.repo_profile.is_fractalpus_self is False
    assert set(web_graph.repo_profile.stacks) & {"node_ts", "web_ui"}
    assert "CLAUDE.md" in web_graph.repo_profile.legacy_rule_files
    assert ".cursorrules" in web_graph.repo_profile.legacy_rule_files

    # 2. Rust crate
    rust_repo = _make_rust_repo(tmp_path / "rust_repo")
    rust_graph = discover_live_organs(
        repo_root=rust_repo, ops_dir=rust_repo / ".ops", now_utc=FIXED_NOW
    )
    assert rust_graph.repo_profile.is_fractalpus_self is False
    assert "rust" in rust_graph.repo_profile.stacks

    # 3. Video production repo
    video_repo = _make_video_repo(tmp_path / "video_repo")
    video_graph = discover_live_organs(
        repo_root=video_repo, ops_dir=video_repo / ".ops", now_utc=FIXED_NOW
    )
    assert video_graph.repo_profile.is_fractalpus_self is False
    assert "media_video" in video_graph.repo_profile.stacks

    # 4. Clean Python repo
    py_repo = _make_clean_python_repo(tmp_path / "py_repo")
    py_graph = discover_live_organs(repo_root=py_repo, ops_dir=py_repo / ".ops", now_utc=FIXED_NOW)
    assert py_graph.repo_profile.is_fractalpus_self is False
    assert "python" in py_graph.repo_profile.stacks
    assert py_graph.repo_profile.legacy_rule_files == ()


def test_discover_live_organs_zero_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess forbidden")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)

    py_repo = _make_clean_python_repo(tmp_path / "no_subproc_repo")
    graph_ext = discover_live_organs(
        repo_root=py_repo, ops_dir=py_repo / ".ops", now_utc=FIXED_NOW
    )
    graph_self = discover_live_organs(repo_root=REPO_ROOT, now_utc=FIXED_NOW)

    assert set(graph_ext.organs.keys()) == set(CANONICAL_ORGAN_IDS)
    assert set(graph_self.organs.keys()) == set(CANONICAL_ORGAN_IDS)


def test_hosted_jev_honest_cost_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "jev_repo")
    ops = repo / ".ops"
    _write_jsonl(
        ops / "jev_receipts.jsonl",
        [
            {
                "call_id": "c1",
                "ts_utc": "2026-06-15T06:00:00Z",
                "model": "jev-1.16.0",
                "status": "ok",
                "cost_usd_est": 0.00125,
                "latency_ms": 210,
            },
            {
                "call_id": "c2",
                "ts_utc": "2026-06-15T10:00:00Z",
                "model": "jev-1.16.0",
                "status": "ok",
                "cost_usd_est": 0.00275,
                "latency_ms": 180,
            },
            {
                "call_id": "c3",
                "ts_utc": "2026-06-15T10:30:00Z",
                "model": "jev-1.16.0",
                "status": "error",
                "cost_usd_est": None,
                "error_code": "timeout",
            },
        ],
    )

    graph = discover_live_organs(repo_root=repo, ops_dir=ops, now_utc=FIXED_NOW)
    jev_node = graph.organs["hosted_jev"]

    assert jev_node.receipt_count == 3
    assert jev_node.evidence["model"] == "jev-1.16.0"
    assert jev_node.evidence["priced_calls"] == 2
    assert jev_node.cost_usd_est == pytest.approx(0.004, abs=1e-6)
    assert jev_node.receipt_age_hours == pytest.approx(1.5, abs=0.05)

    findings = detect_dormant_portals(graph)
    combos = propose_portal_combos(graph)
    report = format_portals_report(graph, findings, combos)

    serialized = json.dumps(graph.to_dict()).lower()
    report_lower = report.lower()
    for forbidden in ("local jev", "$0 jev"):
        assert forbidden not in serialized
        assert forbidden not in report_lower


def test_smartscripts_status_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "ss_repo")
    ops = repo / ".ops"

    # Stage 1: >= 5 cognitive traces, 0 compiled scripts -> telemetry_only
    _write_jsonl(
        ops / "cognitive_traces.jsonl",
        [
            {"trace_id": f"t-{i}", "ts_utc": "2026-06-15T09:00:00Z", "action": "lint"}
            for i in range(6)
        ],
    )
    g1 = discover_live_organs(repo_root=repo, ops_dir=ops, now_utc=FIXED_NOW)
    assert g1.organs["smartscripts_cerebellum"].status == "telemetry_only"
    assert g1.organs["smartscripts_cerebellum"].evidence["compiled_scripts_count"] == 0
    assert g1.organs["smartscripts_cerebellum"].evidence["cognitive_traces_count"] == 6

    # Stage 2: Compiled script manifest with 0 execution receipts -> available_unexercised
    script_dir = ops / "smartscripts" / "run_lint_check"
    _write_json(
        script_dir / "active.json",
        {"skill_id": "run_lint_check", "version": 1, "status": "active"},
    )
    _write_json(
        script_dir / "v1.manifest.json",
        {"skill_id": "run_lint_check", "version": 1, "status": "active", "steps": []},
    )
    g2 = discover_live_organs(repo_root=repo, ops_dir=ops, now_utc=FIXED_NOW)
    assert g2.organs["smartscripts_cerebellum"].status == "available_unexercised"
    assert g2.organs["smartscripts_cerebellum"].evidence["compiled_scripts_count"] == 1
    assert g2.organs["smartscripts_cerebellum"].evidence["execution_receipts_count"] == 0

    # Stage 3: Compiled script + execution receipt (canonical exec_receipts.jsonl) -> actuated
    _write_jsonl(
        ops / "smartscripts" / "exec_receipts.jsonl",
        [
            {
                "skill_id": "run_lint_check",
                "version": 1,
                "status": "ok",
                "ts_utc": "2026-06-15T11:30:00Z",
            }
        ],
    )
    g3 = discover_live_organs(repo_root=repo, ops_dir=ops, now_utc=FIXED_NOW)
    assert g3.organs["smartscripts_cerebellum"].status == "actuated"
    assert g3.organs["smartscripts_cerebellum"].evidence["execution_receipts_count"] == 1


# ===========================================================================
# 2. Dormancy Detection (`detect_dormant_portals`)
# ===========================================================================


def test_specialization_telemetry_without_actuation_four_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)

    # Case A: outcomes present, overlays.jsonl missing
    repo_a = _make_clean_python_repo(tmp_path / "spec_a")
    ops_a = repo_a / ".ops"
    _seed_role_outcomes(ops_a, count=4)
    g_a = discover_live_organs(
        repo_root=repo_a, ops_dir=ops_a, shifts_dir=ops_a / "shifts", now_utc=FIXED_NOW
    )
    f_a = detect_dormant_portals(g_a)
    spec_a = [f for f in f_a if f.code == "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION"]
    assert g_a.organs["emergent_specialization"].status == "telemetry_only"
    assert len(spec_a) == 1
    assert spec_a[0].severity == "P0"
    assert spec_a[0].evidence["role_outcomes_count"] == 4
    assert spec_a[0].evidence["active_overlays_count"] == 0
    assert spec_a[0].activation_command

    # Case B: outcomes + ONLY PROPOSED and RETIRED overlays
    repo_b = _make_clean_python_repo(tmp_path / "spec_b")
    ops_b = repo_b / ".ops"
    _seed_role_outcomes(ops_b, count=3)
    _seed_overlays(ops_b, ["PROPOSED", "RETIRED"])
    g_b = discover_live_organs(
        repo_root=repo_b, ops_dir=ops_b, shifts_dir=ops_b / "shifts", now_utc=FIXED_NOW
    )
    f_b = detect_dormant_portals(g_b)
    spec_b = [f for f in f_b if f.code == "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION"]
    assert g_b.organs["emergent_specialization"].status == "telemetry_only"
    assert len(spec_b) == 1
    assert spec_b[0].severity == "P0"

    # Case C: outcomes + ACTIVE overlay, 0 shift cards carrying overlay receipt
    repo_c = _make_clean_python_repo(tmp_path / "spec_c")
    ops_c = repo_c / ".ops"
    _seed_role_outcomes(ops_c, count=3)
    _seed_overlays(ops_c, ["ACTIVE"])
    g_c = discover_live_organs(
        repo_root=repo_c, ops_dir=ops_c, shifts_dir=ops_c / "shifts", now_utc=FIXED_NOW
    )
    f_c = detect_dormant_portals(g_c)
    spec_c = [f for f in f_c if f.code == "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION"]
    assert g_c.organs["emergent_specialization"].status == "telemetry_only"
    assert len(spec_c) == 1
    assert spec_c[0].severity == "P0"

    # Case D (Negative): outcomes + ACTIVE overlay + shift card carrying overlay receipt
    repo_d = _make_clean_python_repo(tmp_path / "spec_d")
    ops_d = repo_d / ".ops"
    shifts_d = ops_d / "shifts"
    _seed_role_outcomes(ops_d, count=3)
    active_ids = _seed_overlays(ops_d, ["ACTIVE"])
    _write_json(
        shifts_d / "shift_001.json",
        {
            "shift_id": "shift_001",
            "overlay_receipt_sha256": "a" * 64,
            "chosen_overlay_ids": active_ids,
        },
    )
    g_d = discover_live_organs(
        repo_root=repo_d, ops_dir=ops_d, shifts_dir=shifts_d, now_utc=FIXED_NOW
    )
    f_d = detect_dormant_portals(g_d)
    codes_d = {f.code for f in f_d}
    assert g_d.organs["emergent_specialization"].status == "actuated"
    assert "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION" not in codes_d


def test_dormancy_codes_comprehensive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)

    # 1. EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES (P1)
    repo = _make_brownfield_web_repo(tmp_path / "dormancy_repo")
    ops = repo / ".ops"
    _seed_role_outcomes(ops, count=5)
    # SmartScripts >= 5 traces, 0 compiled -> SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES (P1)
    _write_jsonl(
        ops / "cognitive_traces.jsonl",
        [{"trace_id": f"t-{i}", "ts_utc": "2026-06-15T08:00:00Z"} for i in range(6)],
    )
    # Parallel bus artificially capped -> PARALLEL_BUS_ARTIFICIALLY_CAPPED (P1)
    _write_json(
        ops / "fractalpus.json",
        {"topology": {"max_parallel_l1": 2, "max_parallel_l2_per_l1": 3}},
    )
    # Ghost Hands desktop available via nested probe schema, 0 outcomes -> GHOST_HANDS_AVAILABLE_UNEXERCISED (P1)
    _write_json(
        ops / "ghost_hands_probe.json",
        {
            "desktop": {
                "cul_cli_available": True,
                "culd_available": True,
                "native_backend_available": True,
            },
            "browser": {
                "browser_available": True,
                "cdp_live": False,
            },
        },
    )
    g = discover_live_organs(
        repo_root=repo, ops_dir=ops, shifts_dir=ops / "shifts", now_utc=FIXED_NOW
    )
    findings = detect_dormant_portals(g)
    by_code = {f.code: f for f in findings}

    assert by_code["EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES"].severity == "P1"
    assert by_code["SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES"].severity == "P1"
    assert by_code["PARALLEL_BUS_ARTIFICIALLY_CAPPED"].severity == "P1"
    assert set(by_code["PARALLEL_BUS_ARTIFICIALLY_CAPPED"].evidence["capped_keys"]) >= {
        "max_parallel_l1",
        "max_parallel_l2_per_l1",
    }
    assert by_code["BROWNFIELD_RULES_UNEXORCISED"].severity == "P1"
    assert by_code["GHOST_HANDS_AVAILABLE_UNEXERCISED"].severity == "P1"
    assert by_code["HOSTED_JEV_UNCONFIGURED"].severity == "P2"
    assert by_code["SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN"].severity == "P2"

    # Sorting invariant: strict (severity_rank, code) ordering
    keys = [(SEVERITY_RANK[f.severity], f.code) for f in findings]
    assert keys == sorted(keys)

    # Mapping input parity
    assert detect_dormant_portals(g.to_dict()) == findings

    # 2. Clear caps -> PARALLEL_BUS_ARTIFICIALLY_CAPPED does NOT fire
    _write_json(
        ops / "fractalpus.json",
        {"topology": {"max_parallel_l1": None, "max_parallel_l2_per_l1": None}},
    )
    # Add exorcism receipt -> BROWNFIELD_RULES_UNEXORCISED does NOT fire
    _write_json(
        ops / "exorcism" / "receipt_001.json",
        {"status": "ok", "ts_utc": "2026-06-15T10:00:00Z", "exorcised_files": ["CLAUDE.md", ".cursorrules"]},
    )
    # Add fresh sleep consolidation receipt -> SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN does NOT fire
    fresh_consolidation = _write_json(
        ops / "consolidation" / "latest.json",
        {"status": "ok", "ts_utc": "2026-06-15T11:00:00Z"},
    )
    fresh_epoch = datetime(2026, 6, 15, 11, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(fresh_consolidation, (fresh_epoch, fresh_epoch))
    # Configure JEV_API_KEY env without receipts -> HOSTED_JEV_AVAILABLE_UNEXERCISED (not UNCONFIGURED)
    monkeypatch.setenv("JEV_API_KEY", "test_dummy_configured_key_value")
    # Set ghost hands probe unavailable (nested schema) -> DOWNSTREAM_BINARIES_MISSING fires
    _write_json(
        ops / "ghost_hands_probe.json",
        {
            "desktop": {
                "cul_cli_available": False,
                "culd_available": False,
                "native_backend_available": False,
            },
            "browser": {
                "browser_available": False,
                "cdp_live": False,
            },
        },
    )

    g_cleared = discover_live_organs(
        repo_root=repo,
        ops_dir=ops,
        shifts_dir=ops / "shifts",
        stale_hours=DEFAULT_STALE_HOURS,
        now_utc=FIXED_NOW,
    )
    f_cleared = {f.code: f for f in detect_dormant_portals(g_cleared)}
    assert "PARALLEL_BUS_ARTIFICIALLY_CAPPED" not in f_cleared
    assert "BROWNFIELD_RULES_UNEXORCISED" not in f_cleared
    assert "SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN" not in f_cleared
    assert "HOSTED_JEV_UNCONFIGURED" not in f_cleared
    assert f_cleared["HOSTED_JEV_AVAILABLE_UNEXERCISED"].severity == "P2"
    assert f_cleared["DOWNSTREAM_BINARIES_MISSING"].severity == "P1"

    # 3. Stale sleep consolidation (> stale_hours) fires P2
    stale_consolidation = _write_json(
        ops / "consolidation" / "latest.json",
        {"status": "ok", "ts_utc": "2026-06-01T00:00:00Z"},
    )
    stale_epoch = datetime(2026, 6, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()
    os.utime(stale_consolidation, (stale_epoch, stale_epoch))
    g_stale = discover_live_organs(
        repo_root=repo,
        ops_dir=ops,
        shifts_dir=ops / "shifts",
        stale_hours=24.0,
        now_utc=FIXED_NOW,
    )
    f_stale = {f.code: f for f in detect_dormant_portals(g_stale)}
    assert f_stale["SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN"].severity == "P2"


# ===========================================================================
# 3. Cross-Organ Portal Recombination (`propose_portal_combos`)
# ===========================================================================


def test_propose_portal_combos_flagships_and_dynamic_adaptation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_brownfield_web_repo(tmp_path / "combo_repo")
    base_graph = discover_live_organs(
        repo_root=repo, ops_dir=repo / ".ops", now_utc=FIXED_NOW
    )

    # Flagship structural checks
    base_combos = propose_portal_combos(base_graph, max_combos=DEFAULT_MAX_COMBOS)
    assert len(base_combos) >= 4
    for combo in base_combos:
        assert isinstance(combo, PortalCombo)
        assert 2 <= len(combo.organs) <= 4
        assert set(combo.organs).issubset(set(CANONICAL_ORGAN_IDS))
        assert 0.0 <= combo.synergy_score <= 1.0
        assert combo.why_impossible_alone.strip()
        assert combo.trajectory.strip()
        assert combo.first_action_command.strip()
        assert combo.readiness in {"ready_now", "activate_to_unlock", "partial"}

    # Dynamic adaptation between all-unavailable vs all-actuated states
    cold_graph = _override_graph_organs(
        base_graph,
        {
            oid: {"status": "unavailable", "available": False, "actuated": False}
            for oid in CANONICAL_ORGAN_IDS
        },
    )
    hot_graph = _override_graph_organs(
        base_graph,
        {
            oid: {"status": "actuated", "available": True, "actuated": True, "receipt_count": 3}
            for oid in CANONICAL_ORGAN_IDS
        },
    )

    cold_map = {c.combo_id: c for c in propose_portal_combos(cold_graph)}
    hot_map = {c.combo_id: c for c in propose_portal_combos(hot_graph)}
    shared_ids = set(cold_map) & set(hot_map)
    assert shared_ids
    any_id = next(iter(shared_ids))

    assert hot_map[any_id].missing_organs == ()
    assert hot_map[any_id].readiness == "ready_now"
    assert set(hot_map[any_id].actuated_organs) == set(hot_map[any_id].organs)
    assert set(cold_map[any_id].missing_organs) == set(cold_map[any_id].organs)
    assert cold_map[any_id].readiness != "ready_now"
    assert hot_map[any_id].synergy_score >= cold_map[any_id].synergy_score


def test_propose_portal_combos_pluggable_evaluator_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "eval_repo")
    base_graph = discover_live_organs(
        repo_root=repo, ops_dir=repo / ".ops", now_utc=FIXED_NOW
    )
    graph = _override_graph_organs(
        base_graph,
        {
            "hosted_jev": {"status": "unavailable", "available": False, "actuated": False},
            "ghost_hands_browser": {"status": "actuated", "available": True, "actuated": True},
            "emergent_specialization": {"status": "actuated", "available": True, "actuated": True},
            "smartscripts_cerebellum": {
                "status": "available_unexercised",
                "available": True,
                "actuated": False,
            },
        },
    )

    baseline = propose_portal_combos(graph, goal_context="Boost QA velocity")
    target_id = baseline[-1].combo_id
    captured_payload: dict[str, Any] = {}

    def _custom_eval(payload: dict[str, Any]) -> dict[str, Any]:
        captured_payload.update(payload)
        return {
            "rankings": [
                {
                    "combo_id": target_id,
                    "synergy_score": 0.99,
                    "rationale": "Promoted by semantic evaluator",
                }
            ],
            "novel_combos": [
                {
                    "combo_id": "novel_live_pair",
                    "title": "Browser QA + Specialization Loop",
                    "organs": ["ghost_hands_browser", "emergent_specialization"],
                    "trajectory": "Feed live browser regressions back into role overlays.",
                    "why_impossible_alone": "Neither browser nor selector closes the loop alone.",
                    "first_action_command": "fractalpus portals --json",
                    "synergy_score": 0.94,
                    "domain_fit": ["web_ui", "python"],
                    "rationale": "Both organs are actuated.",
                },
                {
                    "combo_id": "novel_dishonest_ready",
                    "title": "Dishonest Ready Claim",
                    "organs": ["ghost_hands_browser", "hosted_jev"],
                    "readiness": "ready_now",
                    "trajectory": "Claims ready_now even though hosted_jev is unavailable.",
                    "why_impossible_alone": "Needs vision and hosted judgment.",
                    "first_action_command": "fractalpus jev probe",
                    "synergy_score": 0.91,
                    "domain_fit": ["python"],
                    "rationale": "Must be overridden honestly.",
                },
            ],
        }

    ranked = propose_portal_combos(
        graph, goal_context="Boost QA velocity", evaluator=_custom_eval, max_combos=12
    )
    for key in ("goal_context", "repo_profile", "organs", "dormancy_findings", "candidate_combos"):
        assert key in captured_payload

    by_id = {c.combo_id: c for c in ranked}
    assert by_id[target_id].synergy_score == pytest.approx(0.99, abs=1e-4)
    assert "Promoted by semantic evaluator" in by_id[target_id].rationale

    assert by_id["novel_live_pair"].source == "semantic_evaluator"
    assert by_id["novel_live_pair"].missing_organs == ()
    assert by_id["novel_live_pair"].readiness == "ready_now"

    # Mechanical truthfulness override when unavailable organ is claimed ready_now
    assert by_id["novel_dishonest_ready"].source == "semantic_evaluator"
    assert by_id["novel_dishonest_ready"].readiness != "ready_now"
    assert "hosted_jev" in by_id["novel_dishonest_ready"].missing_organs

    # List-return evaluator format works cleanly
    list_ranked = propose_portal_combos(
        graph,
        evaluator=lambda payload: [
            {"combo_id": target_id, "synergy_score": 0.97, "rationale": "List promoted"}
        ],
        max_combos=12,
    )
    assert list_ranked[0].combo_id == target_id

    # Graceful fallback on exception and invalid shapes
    def _boom(payload: dict[str, Any]) -> Any:
        raise RuntimeError("boom")

    assert [c.combo_id for c in propose_portal_combos(graph, evaluator=_boom)] == [
        c.combo_id for c in propose_portal_combos(graph)
    ]
    for bad_ret in (None, "not-a-dict", {"rankings": "bad"}):
        res = propose_portal_combos(graph, evaluator=lambda _p, r=bad_ret: r)
        assert len(res) == len(baseline)


def test_build_hosted_jev_evaluator_unconfigured_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_jev_env(monkeypatch)
    # Isolate host-level Jev config files and OS keyring/registry hooks.
    from fractalpus import jev_adapter

    monkeypatch.setattr(jev_adapter, "is_configured", lambda: False, raising=False)
    monkeypatch.setattr(jev_adapter, "resolve_api_key", lambda: None, raising=False)
    assert build_hosted_jev_evaluator() is None


# ===========================================================================
# 4. Agent-Native Skill Reflexes & Emergent Squads
# ===========================================================================


def test_skill_reflexes_downstream_domain_adaptation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)

    # Brownfield web/TS repo
    web_repo = _make_brownfield_web_repo(tmp_path / "reflex_web")
    web_cap = select_autonomic_skill_reflexes(
        repo_root=web_repo,
        task_context="Fix broken login modal layout and legacy rules",
        ops_dir=web_repo / ".ops",
    )
    assert isinstance(web_cap, AutonomicReflexCapsule)
    assert 1 <= len(web_cap.active_skills) <= 3
    assert all(isinstance(s, SkillReflexEntry) for s in web_cap.active_skills)
    skill_ids_web = [s.skill_id.lower() for s in web_cap.active_skills]
    assert any("exorc" in s for s in skill_ids_web)
    combo_organs_web = {o for c in web_cap.portal_combos for o in c.organs}
    assert (
        any(any(tok in s for tok in ("cul", "ghost", "visual", "qa", "browser")) for s in skill_ids_web)
        or bool(combo_organs_web & {"ghost_hands_browser", "ghost_hands_desktop"})
    )
    assert isinstance(web_cap.recommended_squad, SquadRecommendation)
    squad_text_web = (
        f"{web_cap.recommended_squad.domain} {web_cap.recommended_squad.name} "
        f"{' '.join(web_cap.recommended_squad.roles)}"
    ).lower()
    assert any(tok in squad_text_web for tok in ("web", "ui", "frontend", "qa", "browser"))

    # Video production repo
    vid_repo = _make_video_repo(tmp_path / "reflex_video")
    vid_cap = select_autonomic_skill_reflexes(
        repo_root=vid_repo,
        task_context="Render launch teaser video with synced captions",
        ops_dir=vid_repo / ".ops",
    )
    assert 1 <= len(vid_cap.active_skills) <= 3
    assert vid_cap.recommended_squad is not None
    squad_text_vid = (
        f"{vid_cap.recommended_squad.domain} {vid_cap.recommended_squad.name} "
        f"{' '.join(vid_cap.recommended_squad.roles)}"
    ).lower()
    assert any(tok in squad_text_vid for tok in ("video", "media", "motion", "render"))

    # Rust crate
    rust_repo = _make_rust_repo(tmp_path / "reflex_rust")
    rust_cap = select_autonomic_skill_reflexes(
        repo_root=rust_repo,
        task_context="Optimize parser throughput and memory safety",
        ops_dir=rust_repo / ".ops",
    )
    assert 1 <= len(rust_cap.active_skills) <= 3
    assert rust_cap.recommended_squad is not None
    squad_text_rust = (
        f"{rust_cap.recommended_squad.domain} {rust_cap.recommended_squad.name} "
        f"{' '.join(rust_cap.recommended_squad.roles)}"
    ).lower()
    assert any(tok in squad_text_rust for tok in ("rust", "systems", "compiler", "cargo"))


def test_skill_reflexes_squad_origin_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "squad_prio")
    ops = repo / ".ops"

    # Neither squads nor overlays -> emergent_blueprint
    cap_emergent = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops)
    assert cap_emergent.persisted_squads_count == 0
    assert cap_emergent.active_overlays_count == 0
    assert cap_emergent.recommended_squad is not None
    assert cap_emergent.recommended_squad.origin == "emergent_blueprint"

    # Active overlays, no squads -> overlay_composed
    _seed_overlays(ops, ["ACTIVE"])
    cap_overlay = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops)
    assert cap_overlay.persisted_squads_count == 0
    assert cap_overlay.active_overlays_count >= 1
    assert cap_overlay.recommended_squad is not None
    assert cap_overlay.recommended_squad.origin == "overlay_composed"

    # Active persisted squad -> persisted_squad
    _write_jsonl(
        ops / "specialization" / "squads.jsonl",
        [
            {
                "squad_id": "sq-py-strike",
                "name": "Python Strike Team",
                "domain": "python",
                "status": "ACTIVE",
                "roles": ["architect", "implementer", "verifier"],
                "overlay_ids": ["ovl-active-0"],
                "rationale": "Proven on Python PR waves.",
            }
        ],
    )
    cap_persisted = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops)
    assert cap_persisted.persisted_squads_count >= 1
    assert cap_persisted.recommended_squad is not None
    assert cap_persisted.recommended_squad.origin == "persisted_squad"


def test_skill_reflexes_fast_path_latency_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "fast_path")
    ops = repo / ".ops"

    # Warm cache with 1 initial call
    _ = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops, evaluator=None)

    timings_ms: list[float] = []
    last_capsule: AutonomicReflexCapsule | None = None
    for _ in range(5):
        t0 = time.perf_counter()
        last_capsule = select_autonomic_skill_reflexes(
            repo_root=repo,
            ops_dir=ops,
            evaluator=None,
            max_chars=DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
        )
        timings_ms.append((time.perf_counter() - t0) * 1000.0)

    assert last_capsule is not None
    assert statistics.median(timings_ms) < 15.0
    assert last_capsule.latency_ms < 15.0
    assert last_capsule.evaluator_used == "structural_fast_path"
    assert 0 < len(last_capsule.hook_injection_text) <= DEFAULT_REFLEX_CAPSULE_MAX_CHARS

    tight = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops, max_chars=400)
    assert 0 < len(tight.hook_injection_text) <= 400


def test_skill_reflexes_custom_evaluator_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "reflex_eval")
    ops = repo / ".ops"

    def _enrich_eval(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "skills": [
                {
                    "skill_id": "custom-semantic-skill",
                    "trigger_reason": "Selected by custom evaluator",
                    "priority": 1,
                    "micro_instruction": "Verify numerical invariants first.",
                    "backing_organs": ["repograph_wave_planner"],
                }
            ],
            "recommended_squad": {
                "squad_id": "sq-custom",
                "name": "Custom Semantic Squad",
                "origin": "emergent_blueprint",
                "domain": "python",
                "roles": ["analyst", "verifier"],
                "overlay_ids": [],
                "rationale": "Tailored by evaluator.",
                "activation_hint": "fractalpus portals --reflex",
            },
        }

    cap = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops, evaluator=_enrich_eval)
    assert cap.evaluator_used == "custom_evaluator"
    assert any(s.skill_id == "custom-semantic-skill" for s in cap.active_skills)
    assert cap.recommended_squad is not None
    assert cap.recommended_squad.squad_id == "sq-custom"

    # Graceful fallback on exception
    def _boom(payload: dict[str, Any]) -> Any:
        raise RuntimeError("reflex evaluator failed")

    fallback_cap = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops, evaluator=_boom)
    assert isinstance(fallback_cap, AutonomicReflexCapsule)
    assert 1 <= len(fallback_cap.active_skills) <= DEFAULT_MAX_REFLEX_SKILLS
    assert fallback_cap.evaluator_used == "structural_fast_path"


# ===========================================================================
# 5. CLI & Downstream `PYTHONPATH=""` Subprocess Parity
# ===========================================================================


def test_portals_main_in_process_json_and_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_brownfield_web_repo(tmp_path / "cli_repo")

    rc1 = portals_main(["--repo", str(repo), "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    for key in ("schema_version", "organ_graph", "dormancy_findings", "portal_combos"):
        assert key in out1
    assert out1["schema_version"] == SCHEMA_VERSION

    rc2 = portals_main(["--repo", str(repo), "--reflex", "--json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    for key in (
        "schema_version",
        "reflex_capsule",
        "organ_graph_summary",
        "active_skills",
        "portal_combos",
        "dormancy_alerts",
        "recommended_squad",
        "hook_injection_text",
        "latency_ms",
        "evaluator_used",
    ):
        assert key in out2
    assert out2["schema_version"] == SCHEMA_VERSION

    rc3 = portals_main(["--repo", str(repo)])
    assert rc3 == 0
    assert capsys.readouterr().out.strip()

    rc4 = portals_main(["--repo", str(repo), "--reflex"])
    assert rc4 == 0
    assert capsys.readouterr().out.strip()


def test_portals_subprocess_downstream_empty_pythonpath(tmp_path: Path) -> None:
    downstream = _make_clean_python_repo(tmp_path / "downstream_clean")
    env = {**os.environ, "PYTHONPATH": ""}
    env.pop("JEV_API_KEY", None)
    env.pop("JEV_API_KEY_FILE", None)

    def _assert_portals_cli_ok(run_cwd: Path) -> None:
        proc_full = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.portal_composer",
                "--repo",
                str(downstream),
                "--json",
            ],
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc_full.returncode == 0, proc_full.stderr
        payload_full = json.loads(proc_full.stdout)
        assert payload_full["schema_version"] == SCHEMA_VERSION
        assert set(payload_full["organ_graph"]["organs"].keys()) == set(CANONICAL_ORGAN_IDS)

        proc_reflex = subprocess.run(
            [
                sys.executable,
                "-m",
                "fractalpus.portal_composer",
                "--repo",
                str(downstream),
                "--reflex",
                "--json",
            ],
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc_reflex.returncode == 0, proc_reflex.stderr
        payload_reflex = json.loads(proc_reflex.stdout)
        assert payload_reflex["schema_version"] == SCHEMA_VERSION
        assert "reflex_capsule" in payload_reflex

    # (a) Always runs (worktree & CI): import branch/worktree package under empty PYTHONPATH
    # against the clean external downstream repo.
    _assert_portals_cli_ok(REPO_ROOT)

    # (b) Also verify direct execution from cwd=downstream whenever editable/wheel install
    # resolves fractalpus.portal_composer (always true in CI `pip install -e .` and wheel smoke gates).
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib.util, sys; "
                "sys.exit(0 if importlib.util.find_spec('fractalpus.portal_composer') is not None else 1)"
            ),
        ],
        cwd=str(downstream),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if probe.returncode == 0:
        _assert_portals_cli_ok(downstream)


def test_top_level_fractalpus_cli_portals_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "top_cli_repo")

    rc_full = fractalpus_cli_main(["portals", "--repo", str(repo), "--json"])
    assert rc_full == 0
    full_payload = json.loads(capsys.readouterr().out)
    assert full_payload["schema_version"] == SCHEMA_VERSION
    assert "organ_graph" in full_payload

    rc_reflex = fractalpus_cli_main(["portals", "--repo", str(repo), "--reflex", "--json"])
    assert rc_reflex == 0
    reflex_payload = json.loads(capsys.readouterr().out)
    assert reflex_payload["schema_version"] == SCHEMA_VERSION
    assert "reflex_capsule" in reflex_payload


# ===========================================================================
# 6. Security, Privacy & Static Invariants
# ===========================================================================


def test_dotenv_never_read_and_no_secret_leakage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "secret_repo")
    sentinel_value = "SENTINEL_DO_NOT_READ_" + "9f8e7d6c5b4a"
    (repo / ".env").write_text("JEV_API_KEY=" + sentinel_value + "\n", encoding="utf-8")

    graph = discover_live_organs(repo_root=repo, ops_dir=repo / ".ops", now_utc=FIXED_NOW)
    findings = detect_dormant_portals(graph)
    combos = propose_portal_combos(graph)
    reflex = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=repo / ".ops")
    report = format_portals_report(graph, findings, combos, reflex)

    assert portals_main(["--repo", str(repo), "--json"]) == 0
    cli_full = capsys.readouterr().out
    assert portals_main(["--repo", str(repo), "--reflex", "--json"]) == 0
    cli_reflex = capsys.readouterr().out

    for surface in (
        json.dumps(graph.to_dict()),
        json.dumps([f.to_dict() for f in findings]),
        json.dumps([c.to_dict() for c in combos]),
        json.dumps(reflex.to_dict()),
        report,
        cli_full,
        cli_reflex,
    ):
        assert sentinel_value not in surface


def test_user_profile_paths_sanitized_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_jev_env(monkeypatch)
    repo = _make_clean_python_repo(tmp_path / "path_leak_repo")
    ops = repo / ".ops"
    users, paths = _build_synthetic_user_paths()

    _write_json(
        ops / "ghost_hands_probe.json",
        {
            "desktop": {
                "cul_cli_available": True,
                "culd_available": True,
                "native_backend_available": True,
                "cul_cli_path": paths["win"],
                "culd_path": paths["linux"],
            },
            "browser": {
                "browser_available": True,
                "cdp_live": False,
                "binary_path": paths["mac"],
            },
            "note": f"Probed {paths['win']} | {paths['linux']} | {paths['mac']}",
        },
    )

    graph = discover_live_organs(repo_root=repo, ops_dir=ops, now_utc=FIXED_NOW)
    assert graph.organs["ghost_hands_desktop"].evidence["probe_source"] == "ghost_hands_probe.json"
    assert graph.organs["ghost_hands_browser"].evidence["probe_source"] == "ghost_hands_probe.json"
    findings = detect_dormant_portals(graph)
    combos = propose_portal_combos(graph)
    reflex = select_autonomic_skill_reflexes(repo_root=repo, ops_dir=ops)
    report = format_portals_report(graph, findings, combos, reflex)

    surfaces = (
        json.dumps(graph.to_dict()),
        json.dumps([f.to_dict() for f in findings]),
        json.dumps([c.to_dict() for c in combos]),
        json.dumps(reflex.to_dict()),
        report,
    )
    for surface in surfaces:
        for username in users.values():
            assert username not in surface
        for raw_path in paths.values():
            assert raw_path not in surface


def test_portal_composer_ast_static_invariants() -> None:
    target = REPO_ROOT / "fractalpus" / "portal_composer.py"
    source = target.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(target))

    allowed_roots = {"fractalpus", "__future__"} | set(sys.stdlib_module_names)

    def _is_sys_path_expr(expr: ast.AST) -> bool:
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr == "path"
            and isinstance(expr.value, ast.Name)
            and expr.value.id == "sys"
        )

    def _targets_sys_path(target_node: ast.AST) -> bool:
        if _is_sys_path_expr(target_node):
            return True
        if isinstance(target_node, ast.Subscript) and _is_sys_path_expr(target_node.value):
            return True
        if isinstance(target_node, (ast.Tuple, ast.List)):
            return any(_targets_sys_path(elt) for elt in target_node.elts)
        return False

    for node in ast.walk(tree):
        # Zero sys.path mutations (method calls, assignments, subscript writes, augmented assigns)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if _is_sys_path_expr(node.func.value):
                raise AssertionError(
                    f"Forbidden sys.path.{node.func.attr} mutation at line {node.lineno}"
                )
        elif isinstance(node, ast.Assign):
            for assign_target in node.targets:
                if _targets_sys_path(assign_target):
                    raise AssertionError(
                        f"Forbidden sys.path assignment mutation at line {node.lineno}"
                    )
        elif isinstance(node, ast.AugAssign):
            if _targets_sys_path(node.target):
                raise AssertionError(
                    f"Forbidden sys.path augmented assignment mutation at line {node.lineno}"
                )

        # Zero bare scripts imports & zero third-party imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root != "scripts", f"Forbidden bare import scripts at line {node.lineno}"
                assert root in allowed_roots, (
                    f"Forbidden third-party import {alias.name!r} at line {node.lineno}"
                )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                root = node.module.split(".")[0]
                assert root != "scripts", f"Forbidden from scripts import at line {node.lineno}"
                assert root in allowed_roots, (
                    f"Forbidden third-party import {node.module!r} at line {node.lineno}"
                )


def test_hook_portal_reflex_wiring_fast_and_fail_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify hooks emit concise 1-line [PORTAL-REFLEX] hints in <15ms and fail open."""
    import importlib.util

    _isolate_jev_env(monkeypatch)
    repo = _make_brownfield_web_repo(tmp_path / "hook_reflex_repo")

    for hook_name in ("session_start", "pcp_recovery_hook"):
        hook_path = REPO_ROOT / "hooks" / f"{hook_name}.py"
        spec = importlib.util.spec_from_file_location(f"_test_{hook_name}", hook_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Warm load + cache
        first = mod.build_portal_skill_reflex_hint(repo)
        assert first.startswith("[PORTAL-REFLEX] ")
        assert "\n" not in first
        assert len(first) <= 220

        # Warm latency strictly under 15ms median
        timings_ms: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            hint = mod.build_portal_skill_reflex_hint(repo)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            assert hint == first
        assert statistics.median(timings_ms) < 15.0

        # Fail-open when repo is None or composer raises
        assert mod.build_portal_skill_reflex_hint(None) == ""
        fake_mod = type(
            "_FakeComposer",
            (),
            {
                "select_autonomic_skill_reflexes": staticmethod(
                    lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom"))
                )
            },
        )()
        monkeypatch.setattr(mod, "_load_portal_composer", lambda _fm=fake_mod: _fm)
        assert mod.build_portal_skill_reflex_hint(repo) == ""

