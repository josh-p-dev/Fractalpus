"""Behavioral tests for R47.4 polyglot VoI scanner and Stage-1 Wave Compiler (#2356)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.voi_planner import (
    run_stage1_voi_scouting,
    scan_repo_targets,
)


def _write(root: Path, rel_path: str, content: str) -> Path:
    full = root / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content, encoding="utf-8")
    return full


def test_polyglot_scanner_discovers_extensions_skips_caches_and_boosts_epic(
    tmp_path: Path,
) -> None:
    """Scanner indexes .py/.rs/.ts/.gd/.tscn/.blood, skips cache dirs, and boosts epic matches."""
    _write(
        tmp_path,
        "scripts/core_state.gd",
        "\n".join(
            [
                "class_name CoreState",
                "extends Node",
                "signal state_changed",
                "func apply_delta(value: int, limit: int) -> int:",
                "    if value > limit:",
                "        return limit",
                "    elif value < 0:",
                "        return 0",
                "    return value",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "scripts/player_controller.gd",
        "\n".join(
            [
                "extends CoreState",
                'const CoreRef = preload("res://scripts/core_state.gd")',
                "func step_motion(speed: float, grounded: bool) -> float:",
                "    if grounded && speed > 0.0:",
                "        return speed",
                "    for i in range(2):",
                "        speed = speed * 0.9",
                "    return speed",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "scenes/main_level.tscn",
        "\n".join(
            [
                "[gd_scene format=3]",
                '[ext_resource type="Script" path="res://scripts/player_controller.gd" id="1"]',
                '[node name="Main" type="Node"]',
                'script = ExtResource("1")',
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "kernel/scheduler.blood",
        "\n".join(
            [
                "module scheduler",
                "effect Budget",
                "service Arbiter",
                "fn decide(load: Int, cap: Int) -> Bool:",
                "    if load > cap:",
                "        return false",
                "    match load:",
                "        0 => true",
                "        _ => true",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "kernel/dispatcher.blood",
        "\n".join(
            [
                "use scheduler",
                "needs Budget",
                "fn dispatch(item: Int) -> Int:",
                "    if item > 0:",
                "        perform Budget",
                "    return item",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "src/state.rs",
        "\n".join(
            [
                "pub struct State { pub count: usize }",
                "impl State {",
                "    pub fn bump(&mut self, max_v: usize) -> usize {",
                "        if self.count < max_v {",
                "            self.count += 1;",
                "        }",
                "        self.count",
                "    }",
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "src/engine.rs",
        "\n".join(
            [
                "mod state;",
                "use crate::state;",
                "pub fn tick(limit: usize) -> usize {",
                "    for _ in 0..limit {",
                "        if limit > 3 {",
                "            return limit;",
                "        }",
                "    }",
                "    0",
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "web/transport.ts",
        "\n".join(
            [
                "export function fetchJson(url: string, retry: number): string {",
                "  if (!url || retry < 0) {",
                "    return '';",
                "  }",
                "  try {",
                "    return url;",
                "  } catch {",
                "    return '';",
                "  }",
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "web/api_client.ts",
        "\n".join(
            [
                "import { fetchJson } from './transport';",
                "export function loadProfile(id: string): string {",
                "  if (id.length > 0) {",
                "    return fetchJson(id, 1);",
                "  }",
                "  return '';",
                "}",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        "py/orchestrator.py",
        "\n".join(
            [
                "def run_step(flag, items):",
                "    if flag:",
                "        for item in items:",
                "            if item:",
                "                return item",
                "    return None",
            ]
        )
        + "\n",
    )

    # Cache artifacts that MUST be skipped while keeping *.gd / *.blood files scanned
    _write(tmp_path, ".godot/cache.gd", "extends Node\nfunc ignored():\n    pass\n")
    _write(
        tmp_path,
        ".blood/store/cached.blood",
        "module cached\nfn ignored() -> Int:\n    return 0\n",
    )

    baseline = scan_repo_targets(tmp_path)
    baseline_repeat = scan_repo_targets(tmp_path)
    by_id = {t.target_id: t for t in baseline}
    repeat_by_id = {t.target_id: t for t in baseline_repeat}

    expected_files = {
        "scripts/core_state.gd",
        "scripts/player_controller.gd",
        "scenes/main_level.tscn",
        "kernel/scheduler.blood",
        "kernel/dispatcher.blood",
        "src/state.rs",
        "src/engine.rs",
        "web/transport.ts",
        "web/api_client.ts",
        "py/orchestrator.py",
    }
    assert expected_files.issubset(by_id.keys())
    assert ".godot/cache.gd" not in by_id
    assert ".blood/store/cached.blood" not in by_id

    for tid in (
        "scripts/core_state.gd",
        "scripts/player_controller.gd",
        "scenes/main_level.tscn",
        "kernel/scheduler.blood",
        "kernel/dispatcher.blood",
        "src/state.rs",
        "src/engine.rs",
        "web/transport.ts",
        "web/api_client.ts",
    ):
        target = by_id[tid]
        assert target.ast_complexity > 0, f"expected non-zero complexity for {tid}"
        assert target.estimated_tokens > 0, f"expected positive tokens for {tid}"
        assert target.estimated_tokens == repeat_by_id[tid].estimated_tokens

    # Cross-file references resolve into real fan_in / fan_out / neighbors
    assert by_id["scripts/core_state.gd"].fan_in >= 1
    assert "scripts/core_state.gd" in by_id["scripts/player_controller.gd"].neighbors
    assert by_id["scripts/player_controller.gd"].fan_out >= 1
    assert "scripts/player_controller.gd" in by_id["scenes/main_level.tscn"].neighbors
    assert by_id["kernel/scheduler.blood"].fan_in >= 1
    assert "kernel/scheduler.blood" in by_id["kernel/dispatcher.blood"].neighbors
    assert by_id["src/state.rs"].fan_in >= 1
    assert "src/state.rs" in by_id["src/engine.rs"].neighbors
    assert by_id["web/transport.ts"].fan_in >= 1
    assert "web/transport.ts" in by_id["web/api_client.ts"].neighbors

    # Epic description boosts matching target without starving unrelated high-centrality hubs
    boosted = scan_repo_targets(
        tmp_path,
        epic_description="Harden web transport retry handling and api_client errors",
    )
    boosted_by_id = {t.target_id: t for t in boosted}

    assert (
        boosted_by_id["web/transport.ts"].impact_weight
        > by_id["web/transport.ts"].impact_weight
    )
    assert (
        boosted_by_id["web/transport.ts"].prior_risk_prob
        >= by_id["web/transport.ts"].prior_risk_prob
    )
    assert (
        boosted_by_id["scripts/core_state.gd"].impact_weight
        >= by_id["scripts/core_state.gd"].impact_weight
    )
    assert (
        boosted_by_id["scripts/core_state.gd"].prior_risk_prob
        >= by_id["scripts/core_state.gd"].prior_risk_prob
    )


def test_stage1_wave_compiler_80_file_polyglot_with_god_file(tmp_path: Path) -> None:
    """80-file polyglot repo with a 3,000-LOC god-file stops by marginal VoI with >=50% reduction."""
    hub_names = [
        "core/hub_alpha.py",
        "core/hub_beta.py",
        "core/hub_gamma.py",
        "core/hub_delta.py",
        "core/hub_epsilon.gd",
        "core/hub_zeta.blood",
    ]
    # 6 compact, high-complexity, undocumented hubs referencing each other
    for idx in range(4):
        others = [f"hub_{n}" for n in ("alpha", "beta", "gamma", "delta") if n != ("alpha", "beta", "gamma", "delta")[idx]]
        imports = "\n".join(f"import core.{o}" for o in others)
        lines = [
            imports,
            f"def route_{idx}(a, b, c, d):",
            "    if a > 0 and b > 0:",
            "        for i in range(a):",
            "            if i % 2 == 0 or c > 0:",
            "                try:",
            "                    if d > i:",
            "                        b += 1",
            "                except Exception:",
            "                    b -= 1",
            "            elif c < 0:",
            "                while b > 0:",
            "                    b -= 1",
            "    elif a < 0:",
            "        return b if b > c else c",
            "    return b + d",
        ]
        _write(tmp_path, hub_names[idx], "\n".join(lines) + "\n")

    _write(
        tmp_path,
        hub_names[4],
        "\n".join(
            [
                "class_name HubEpsilon",
                "extends Node",
                "signal alert",
                "func compute(a: int, b: int, c: int) -> int:",
                "    if a > 0 && b > 0:",
                "        for i in range(a):",
                "            if i % 2 == 0 || c > 0:",
                "                b += 1",
                "            elif c < 0:",
                "                b -= 1",
                "    elif a < 0:",
                "        while b > 0:",
                "            b -= 1",
                "    return b",
            ]
        )
        + "\n",
    )
    _write(
        tmp_path,
        hub_names[5],
        "\n".join(
            [
                "module hub_zeta",
                "effect Route",
                "service Switchboard",
                "fn route(x: Int, y: Int, z: Int) -> Int:",
                "    if x > 0 && y > 0:",
                "        match z:",
                "            0 => return x",
                "            1 => return y",
                "            _ => perform Route",
                "    for i in range(x):",
                "        if i > y || z < 0:",
                "            y += 1",
                "    return y",
            ]
        )
        + "\n",
    )

    # 1 bloated 3,000-LOC god-file (massive token cost, trivial structure)
    god_lines = [f"ENTRY_{i} = {i}" for i in range(3000)]
    _write(tmp_path, "legacy/monolith_dump.py", "\n".join(god_lines) + "\n")

    # 73 routine low-complexity leaves across polyglot extensions (total = 6 + 1 + 73 = 80)
    exts = (".py", ".rs", ".ts", ".gd", ".blood")
    for i in range(73):
        ext = exts[i % len(exts)]
        rel = f"leaves/leaf_{i:02d}{ext}"
        if ext == ".py":
            lines = ['"""Routine config constants."""'] + [f"VAL_{k} = {k + i}" for k in range(34)]
        elif ext == ".rs":
            lines = [f"// routine leaf {i}"] + [f"pub const V_{k}: usize = {k + i};" for k in range(34)]
        elif ext == ".ts":
            lines = [f"// routine leaf {i}"] + [f"export const V_{k} = {k + i};" for k in range(34)]
        elif ext == ".gd":
            lines = [f"# routine leaf {i}"] + [f"const V_{k} := {k + i}" for k in range(34)]
        else:
            lines = [f"// routine leaf {i}"] + [f"let v_{k} = {k + i}" for k in range(34)]
        _write(tmp_path, rel, "\n".join(lines) + "\n")

    result = run_stage1_voi_scouting(
        tmp_path,
        epic_description="Refactor core hub routing contracts",
        budget_tokens=None,
        use_jev=False,
        epic_issue="#2356",
        ticket_issue=2356,
    )

    # Pinned return schema
    assert result["schema_version"] == "1.0"
    assert result["parallelism_mode"] == "unlimited"
    assert result["total_candidate_count"] == 80
    assert result["selected_count"] == len(result["selected_targets"])
    assert result["skipped_count"] == len(result["skipped_targets"])
    assert result["selected_count"] + result["skipped_count"] == 80
    assert result["selected_count"] > 0

    assert result["total_repo_tokens"] > 0
    assert result["selected_tokens"] < result["total_repo_tokens"]
    assert result["token_reduction_pct"] >= 50.0

    assert result["halted_by_marginal_voi"] is True
    receipt = result["stopping_receipt"]
    assert set(receipt.keys()) >= {
        "should_stop",
        "stop_reason",
        "marginal_voi_threshold",
        "max_remaining_net_voi",
        "calibration_mode",
    }
    assert receipt["should_stop"] is True

    # selected_targets strictly sorted descending by voi_per_token
    voi_rates = [item["voi_per_token"] for item in result["selected_targets"]]
    assert voi_rates == sorted(voi_rates, reverse=True)

    # priority_risk_map covers all 80 candidate targets with POSIX paths and [0.0, 1.0] scores
    risk_map = result["priority_risk_map"]
    all_target_ids = {t["target_id"] for t in result["selected_targets"]} | {
        t["target_id"] for t in result["skipped_targets"]
    }
    assert len(risk_map) >= 80
    assert len(risk_map) == len(all_target_ids)
    assert all_target_ids.issubset(risk_map.keys())
    for path_key, score in risk_map.items():
        assert "\\" not in path_key
        assert 0.0 <= score <= 1.0

    manifest = result["scout_manifest"]
    assert manifest["parallelism_mode"] == "unlimited"
    assert len(manifest["conversations"]) == result["selected_count"]


def test_stage1_wave_compiler_zero_artificial_slot_caps_unlimited(
    tmp_path: Path,
) -> None:
    """All 40 distinct high-impact modules are selected with zero artificial slot caps."""
    count = 40
    for i in range(count):
        refs = [f"import mod_{(i + step) % count:02d}" for step in (1, 2, 3, 4)]
        body = "\n".join(
            [
                *refs,
                f"def execute_{i}(a, b, c):",
                "    if a > 0 and b > 0:",
                "        for j in range(a):",
                "            if j % 2 == 0 or c > 0:",
                "                try:",
                "                    b += j",
                "                except Exception:",
                "                    b -= 1",
                "            elif c < 0:",
                "                while b > 0:",
                "                    b -= 1",
                "    return b if b > c else c",
            ]
        )
        _write(tmp_path, f"mod_{i:02d}.py", body + "\n")

    result = run_stage1_voi_scouting(
        tmp_path,
        budget_tokens=None,
        use_jev=False,
    )

    assert result["total_candidate_count"] == count
    assert result["selected_count"] == count
    assert result["skipped_count"] == 0
    assert result["parallelism_mode"] == "unlimited"
    assert result["scout_manifest"]["parallelism_mode"] == "unlimited"
    assert len(result["scout_manifest"]["conversations"]) == count
    assert result["stopping_receipt"]["stop_reason"] == "all_targets_selected"
