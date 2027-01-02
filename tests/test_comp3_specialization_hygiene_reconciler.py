"""Real unmocked tests for COMP-3 (.ops/specialization/ hygiene reconciler)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.organ_probes.compounding_vitality_probe import (
    evaluate_compounding_vitality,
)
from fractalpus.specialization.hygiene_reconciler import reconcile_specialization_dir
from fractalpus.specialization.store import SpecializationStore, compact_squads_jsonl
from fractalpus.vitals.bom_and_jsonl_compactor import run_bom_and_jsonl_compaction


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
    path.write_text(payload, encoding="utf-8")


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _seed_python_repo_with_pollution(root: Path) -> Path:
    now_iso = datetime.now(timezone.utc).isoformat()
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    ops = root / ".ops"
    spec = ops / "specialization"
    roles = ops / "roles"
    spec.mkdir(parents=True, exist_ok=True)
    roles.mkdir(parents=True, exist_ok=True)

    _write_jsonl(roles / "outcomes.jsonl", [{"role": "builder", "ts_utc": now_iso}])
    _write_jsonl(spec / "role_outcomes.jsonl", [{"role": "builder", "ts_utc": now_iso}])
    (spec / ".auto_evolve_state.json").write_text(
        json.dumps({"last_tick_utc": now_iso, "tick_count": 2}),
        encoding="utf-8",
    )

    _write_jsonl(
        spec / "squads.jsonl",
        [
            {
                "squad_id": "cloudflare-workers-squad",
                "domain_signature": "cloudflare-workers",
                "owned_globs": ["workers/**", ".worktrees/**"],
                "members": [{"role": "worker", "owned_globs": ["src/**", ".worktrees/**"]}],
            },
            {
                "squad_id": "godot-gdscript-squad",
                "domain_signature": "godot-gdscript",
                "owned_globs": ["scripts/**"],
                "members": [{"role": "gd", "owned_globs": ["scripts/**", ".worktrees/**"]}],
            },
            {
                "squad_id": "blood-native-squad",
                "domain_signature": "blood-native",
                "owned_globs": ["compiler/**"],
                "members": [{"role": "compiler", "owned_globs": ["compiler/**", ".worktrees/**"]}],
            },
            {
                "squad_id": "security-redteam-squad",
                "domain_signature": "security-redteam",
                "owned_globs": ["src/**", ".worktrees/**"],
                "members": [
                    {
                        "role": "redteam",
                        "owned_globs": [
                            "tests/**",
                            ".worktrees/**",
                            "pkg.egg-info/**",
                        ],
                    }
                ],
            },
            {
                "squad_id": "core-python-squad",
                "domain_signature": "core-python",
                "owned_globs": ["src/**", "demo.egg-info/**"],
                "members": [{"role": "builder", "owned_globs": ["src/**"]}],
            },
        ],
    )

    _write_jsonl(
        spec / "overlays.jsonl",
        [
            {"overlay_id": "cloudflare-workers-overlay", "domain_signature": "cloudflare-workers"},
            {"overlay_id": "godot-gdscript-overlay", "domain_signature": "godot-gdscript"},
            {"overlay_id": "core-python-overlay", "domain_signature": "core-python"},
        ],
    )

    now_ts = time.time()
    stale_ts = now_ts - 180.0
    for name in (
        ".tmp_squads_old1",
        ".tmp_squads_old2",
        "..auto_evolve_state.json.123.456.abc.tmp",
    ):
        p = spec / name
        p.write_text("stale", encoding="utf-8")
        os.utime(p, (stale_ts, stale_ts))

    fresh_ts = now_ts - 5.0
    for name in (
        ".tmp_squads_active",
        "..auto_evolve_state.json.999.888.live.tmp",
    ):
        p = spec / name
        p.write_text("active", encoding="utf-8")
        os.utime(p, (fresh_ts, fresh_ts))

    return spec


def test_reconcile_purges_wrong_stack_globs_and_stale_tmps(tmp_path: Path) -> None:
    repo = tmp_path / "py_repo"
    spec = _seed_python_repo_with_pollution(repo)

    summary = reconcile_specialization_dir(repo, stale_tmp_age_s=60.0)

    assert summary["ok"] is True
    assert summary["changed"] is True
    assert summary["squads_removed"] == 3
    assert summary["overlays_removed"] == 2
    assert summary["globs_scrubbed"] == 4
    assert summary["squads_rewritten"] is True
    assert summary["overlays_rewritten"] is True
    assert summary["tmp_files_reaped"] == 3
    assert sorted(summary["tmp_files_reaped_names"]) == [
        "..auto_evolve_state.json.123.456.abc.tmp",
        ".tmp_squads_old1",
        ".tmp_squads_old2",
    ]

    # Fresh in-flight temp files must remain untouched.
    assert (spec / ".tmp_squads_active").is_file()
    assert (spec / "..auto_evolve_state.json.999.888.live.tmp").is_file()

    # Surviving squads have no polluted globs at top-level or inside members.
    squads = _read_jsonl(spec / "squads.jsonl")
    assert [s["squad_id"] for s in squads] == ["security-redteam-squad", "core-python-squad"]
    assert squads[0]["owned_globs"] == ["src/**"]
    assert squads[0]["members"][0]["owned_globs"] == ["tests/**"]
    assert squads[1]["owned_globs"] == ["src/**"]

    overlays = _read_jsonl(spec / "overlays.jsonl")
    assert [o["overlay_id"] for o in overlays] == ["core-python-overlay"]

    # Compounding vitality probe Loop 2 reports zero wrong_stack and zero bad_globs.
    report = evaluate_compounding_vitality(repo, strict=False)
    loop2 = report["loops"]["specialization_outcomes"]
    assert loop2["wrong_stack_squads"] == []
    assert loop2["polluted_globs"] == []


def test_reconcile_preserves_valid_stack_squads_with_markers(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot_repo"
    spec = repo / ".ops" / "specialization"
    spec.mkdir(parents=True, exist_ok=True)
    (repo / "wrangler.toml").write_text("name = 'worker'\n", encoding="utf-8")
    (repo / "project.godot").write_text("config_version=5\n", encoding="utf-8")
    (repo / "workspace.blood").write_text("name = 'app'\n", encoding="utf-8")

    _write_jsonl(
        spec / "squads.jsonl",
        [
            {"squad_id": "cloudflare-workers-squad", "domain_signature": "cloudflare-workers"},
            {"squad_id": "godot-gdscript-squad", "domain_signature": "godot-gdscript"},
            {"squad_id": "blood-native-squad", "domain_signature": "blood-native"},
        ],
    )
    _write_jsonl(
        spec / "overlays.jsonl",
        [
            {"overlay_id": "cloudflare-workers-overlay"},
            {"overlay_id": "godot-gdscript-overlay"},
            {"overlay_id": "blood-native-overlay"},
        ],
    )

    summary = reconcile_specialization_dir(repo, stale_tmp_age_s=60.0)
    assert summary["squads_removed"] == 0
    assert summary["overlays_removed"] == 0
    assert summary["squads_rewritten"] is False
    assert summary["overlays_rewritten"] is False
    assert summary["changed"] is False
    assert sorted(summary["detected_stacks"]) == ["blood", "cloudflare_workers", "godot"]

    assert len(_read_jsonl(spec / "squads.jsonl")) == 3
    assert len(_read_jsonl(spec / "overlays.jsonl")) == 3


def test_reconcile_is_idempotent_zero_write_on_second_run(tmp_path: Path) -> None:
    repo = tmp_path / "idem_repo"
    spec = _seed_python_repo_with_pollution(repo)

    first = reconcile_specialization_dir(repo, stale_tmp_age_s=60.0)
    assert first["changed"] is True

    squads_path = spec / "squads.jsonl"
    overlays_path = spec / "overlays.jsonl"
    squads_bytes_1 = squads_path.read_bytes()
    overlays_bytes_1 = overlays_path.read_bytes()
    squads_mtime_1 = squads_path.stat().st_mtime_ns
    overlays_mtime_1 = overlays_path.stat().st_mtime_ns

    second = reconcile_specialization_dir(repo, stale_tmp_age_s=60.0)
    assert second["changed"] is False
    assert second["squads_removed"] == 0
    assert second["overlays_removed"] == 0
    assert second["globs_scrubbed"] == 0
    assert second["squads_rewritten"] is False
    assert second["overlays_rewritten"] is False
    assert second["tmp_files_reaped"] == 0

    assert squads_path.read_bytes() == squads_bytes_1
    assert overlays_path.read_bytes() == overlays_bytes_1
    assert squads_path.stat().st_mtime_ns == squads_mtime_1
    assert overlays_path.stat().st_mtime_ns == overlays_mtime_1


def test_store_and_compactor_invoke_reconciler(tmp_path: Path) -> None:
    # 1. SpecializationStore.load_squads_jsonl reconciles automatically.
    repo1 = tmp_path / "store_repo"
    spec1 = _seed_python_repo_with_pollution(repo1)
    store = SpecializationStore(store_dir=spec1, resolve_worktree=False, auto_evolve=False)
    squads = store.load_squads_jsonl()
    assert [s.squad_id for s in squads] == ["security-redteam-squad", "core-python-squad"]
    assert not (spec1 / ".tmp_squads_old1").exists()

    # 2. compact_squads_jsonl reconciles automatically.
    repo2 = tmp_path / "compact_repo"
    spec2 = _seed_python_repo_with_pollution(repo2)
    res_compact = compact_squads_jsonl(spec2 / "squads.jsonl")
    assert res_compact["ok"] is True
    assert [r["squad_id"] for r in _read_jsonl(spec2 / "squads.jsonl")] == [
        "security-redteam-squad",
        "core-python-squad",
    ]

    # 3. run_bom_and_jsonl_compaction reconciles automatically.
    repo3 = tmp_path / "bom_repo"
    spec3 = _seed_python_repo_with_pollution(repo3)
    res_bom = run_bom_and_jsonl_compaction(repo3)
    assert res_bom["ok"] is True
    assert res_bom["specialization_reconcile"]["squads_removed"] == 3
    assert [r["squad_id"] for r in _read_jsonl(spec3 / "squads.jsonl")] == [
        "security-redteam-squad",
        "core-python-squad",
    ]
