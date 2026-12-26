"""Behavioral tests for Rev47-4 Polyglot Cones, Contention Radar & Strangler.

Covers GDScript (`.gd`, `.tscn`, root & nested `project.godot`), Blood (`.blood`,
`package.blood`), and backward compatibility with Python, TypeScript, JavaScript,
Rust, and Go.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus.architect.ast_conflict_cones import (
    build_symbol_graph,
    compute_conflict_cones,
)
from fractalpus.architect.contention_radar import _count_code_lines, scan_contention
from fractalpus.architect.strangler_planner import plan_strangler_split


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_big_gd_file(num_funcs: int = 18, body_lines: int = 90) -> str:
    """Generate a >1,500-LOC GDScript file with clean top-level functions."""
    parts = [
        "class_name MegaController",
        "extends Node",
        "",
        "signal state_changed(new_state)",
        "enum Mode { IDLE, ACTIVE, PAUSED }",
        "const MAX_ITEMS := 128",
        "",
    ]
    for i in range(num_funcs):
        prefix = "combat" if i < 6 else ("ui" if i < 12 else "audio")
        parts.append(f"func {prefix}_step_{i:02d}(delta: float) -> void:")
        for j in range(body_lines):
            parts.append(f"\tvar v_{j} := {j} + delta")
        parts.append("")
    return "\n".join(parts) + "\n"


def _make_big_blood_file(num_fns: int = 18, body_lines: int = 90) -> str:
    """Generate a >1,500-LOC Blood file with services, effects, and functions."""
    parts = [
        "effect TelemetryEffect { fn record(msg: str); }",
        "service CoreOrchestrator {",
        "    fn ping() -> bool { true }",
        "}",
        "",
    ]
    for i in range(num_fns):
        prefix = "billing" if i < 6 else ("auth" if i < 12 else "ledger")
        parts.append(f"pub fn {prefix}_op_{i:02d}(x: i64) -> i64 {{")
        for j in range(body_lines):
            parts.append(f"    let v_{j} = x + {j};")
        parts.append("    x")
        parts.append("}")
        parts.append("")
    return "\n".join(parts) + "\n"


def _populate_polyglot_repo(root: Path, *, nested_godot: bool = False) -> None:
    """Create a realistic polyglot fixture repo with GD, TSCN, Blood, Py, RS, TS, Go."""
    g_root = root / "game" if nested_godot else root

    # Godot project & cache dirs (must be skipped)
    _write(g_root / "project.godot", 'config_version=5\n[application]\nconfig/name="Demo"\n')
    _write(g_root / ".godot" / "cached_script.gd", "func should_skip() -> void:\n\tpass\n")
    _write(g_root / ".import" / "imported.gd", "func should_skip_import() -> void:\n\tpass\n")

    # GDScript hierarchy + scene reference
    _write(
        g_root / "scripts" / "base_actor.gd",
        (
            "class_name BaseActor\n"
            "extends Node2D\n\n"
            "signal damaged(amount)\n"
            "const DEFAULT_HP := 100\n\n"
            "func take_damage(amount: int) -> void:\n"
            "\temit_signal('damaged', amount)\n"
        ),
    )
    _write(
        g_root / "scripts" / "player.gd",
        (
            "class_name PlayerActor\n"
            "extends BaseActor\n\n"
            'const WeaponScene := preload("res://scripts/weapon.gd")\n\n'
            "func attack() -> void:\n"
            "\tvar w = WeaponScene.new()\n"
            "\tprint(w)\n"
        ),
    )
    _write(
        g_root / "scripts" / "weapon.gd",
        (
            "class_name WeaponItem\n"
            "extends Resource\n\n"
            "static func swing() -> int:\n"
            "\treturn 10\n"
        ),
    )
    _write(
        g_root / "scripts" / "enemy.gd",
        (
            "extends BaseActor\n\n"
            "func chase(target: PlayerActor) -> void:\n"
            "\tprint(target)\n"
        ),
    )
    _write(
        g_root / "scenes" / "main.tscn",
        (
            '[gd_scene load_steps=2 format=3]\n'
            '[ext_resource type="Script" path="res://scripts/player.gd" id="1_plr"]\n'
            '[node name="Main" type="Node2D"]\n'
            'script = ExtResource("1_plr")\n'
        ),
    )

    # Blood package & cache dir (.blood/ cache dir must be skipped, *.blood files indexed)
    _write(root / ".blood" / "store" / "cache.blood", "pub fn skip_cache() -> i64 { 0 }\n")
    _write(
        root / "package.blood",
        (
            'name: "demo_pkg"\n'
            'entry: "src/main.blood"\n'
            'modules: ["services/auth", "effects/audit"]\n'
        ),
    )
    _write(
        root / "src" / "effects" / "audit.blood",
        (
            "effect AuditLog {\n"
            "    fn log(event: str);\n"
            "}\n\n"
            "pub fn record_event(event: str) -> bool {\n"
            "    true\n"
            "}\n"
        ),
    )
    _write(
        root / "src" / "services" / "auth.blood",
        (
            "use effects::audit;\n\n"
            "service AuthService {\n"
            "    fn verify(token: str) -> bool { true }\n"
            "}\n\n"
            "pub fn login(user: str) -> bool needs AuditLog {\n"
            "    true\n"
            "}\n"
        ),
    )
    _write(
        root / "src" / "main.blood",
        (
            "mod api;\n"
            "use services::auth::login;\n\n"
            "pub fn start() -> bool needs { AuditLog } {\n"
            "    true\n"
            "}\n"
        ),
    )
    _write(
        root / "src" / "api.blood",
        (
            "use services::auth;\n\n"
            "pub fn handle_request(user: str) -> bool {\n"
            "    true\n"
            "}\n"
        ),
    )

    # Python / TS / JS / Rust / Go backward-compatibility files
    _write(root / "pypkg" / "core.py", "def helper(x: int) -> int:\n    return x + 1\n")
    _write(
        root / "pypkg" / "app.py",
        "from pypkg.core import helper\n\ndef run(x: int) -> int:\n    return helper(x)\n",
    )
    _write(root / "web" / "util.ts", "export function add(a: number, b: number): number { return a + b; }\n")
    _write(root / "web" / "index.ts", "import { add } from './util';\nexport const sum = add(1, 2);\n")
    _write(root / "js" / "math.js", "export function double(n) { return n * 2; }\n")
    _write(root / "rust_crate" / "src" / "lib.rs", "pub fn greet() -> i32 { 42 }\n")
    _write(
        root / "rust_crate" / "src" / "main.rs",
        "use crate::lib::greet;\nfn main() { let _ = greet(); }\n",
    )
    _write(root / "pkg" / "svc" / "svc.go", "package svc\n\nfunc Serve() int { return 1 }\n")


def test_count_code_lines_comments() -> None:
    gd_lines = ["# comment", "", "func foo():", "    # inner", "    return 1"]
    assert _count_code_lines(gd_lines, "gdscript") == 2

    bl_lines = ["// comment", "", "pub fn foo() {", "    // inner", "    1", "}"]
    assert _count_code_lines(bl_lines, "blood") == 3

    py_lines = ["# py comment", "x = 1", ""]
    assert _count_code_lines(py_lines, "python") == 1


def test_scan_contention_polyglot_root_godot_and_skip_dirs(tmp_path: Path) -> None:
    _populate_polyglot_repo(tmp_path, nested_godot=False)
    report = scan_contention(tmp_path, top_n=25, max_commits=0)

    assert report["languages"]["gdscript"] >= 5
    assert report["languages"]["blood"] >= 5
    assert report["languages"]["python"] >= 2
    assert report["languages"]["typescript"] >= 2
    assert report["languages"]["javascript"] >= 1
    assert report["languages"]["rust"] >= 2
    assert report["languages"]["go"] >= 1

    locks_by_path = {lock["path"]: lock for lock in report["top_locks"]}

    # Cache dirs skipped while *.blood files remain indexed
    assert not any(p.startswith(".godot/") for p in locks_by_path)
    assert not any(p.startswith(".import/") for p in locks_by_path)
    assert not any(p.startswith(".blood/") for p in locks_by_path)
    assert "src/services/auth.blood" in locks_by_path
    assert "scripts/base_actor.gd" in locks_by_path
    assert "scenes/main.tscn" in locks_by_path

    # GDScript fan-in: base_actor.gd extended by player.gd and enemy.gd
    assert locks_by_path["scripts/base_actor.gd"]["import_fan_in"] >= 2
    # player.gd referenced by scenes/main.tscn ext_resource and enemy.gd type hint
    assert locks_by_path["scripts/player.gd"]["import_fan_in"] >= 2
    # weapon.gd preloaded by player.gd
    assert locks_by_path["scripts/weapon.gd"]["import_fan_in"] >= 1

    # Blood fan-in: auth.blood used by main.blood (`use services::auth::login`),
    # api.blood (`use services::auth`), and package.blood (`modules`)
    assert locks_by_path["src/services/auth.blood"]["import_fan_in"] >= 2
    # audit.blood used by auth.blood (`use` + `needs AuditLog`), main.blood (`needs`), package.blood
    assert locks_by_path["src/effects/audit.blood"]["import_fan_in"] >= 2


def test_scan_contention_nested_godot_and_dispatch_hubs_and_god_files(tmp_path: Path) -> None:
    _populate_polyglot_repo(tmp_path, nested_godot=True)

    # GDScript dispatch hub (match arms >= 8)
    gd_hub = (
        "func dispatch(cmd: String) -> void:\n"
        "\tmatch cmd:\n"
        + "".join(f'\t\t"op_{i}":\n\t\t\tpass\n' for i in range(9))
    )
    _write(tmp_path / "game" / "scripts" / "router.gd", gd_hub)

    # Blood dispatch hub (match arms `=>` >= 10)
    bl_hub = (
        "pub fn route(op: i64) -> i64 {\n"
        "    match op {\n"
        + "".join(f"        {i} => {i * 2},\n" for i in range(11))
        + "        _ => 0,\n"
        "    }\n"
        "}\n"
    )
    _write(tmp_path / "src" / "router.blood", bl_hub)

    # >1,500-LOC god-files in both GDScript and Blood
    _write(tmp_path / "game" / "scripts" / "mega.gd", _make_big_gd_file())
    _write(tmp_path / "src" / "mega.blood", _make_big_blood_file())

    report = scan_contention(tmp_path, top_n=25, max_commits=0)
    locks_by_path = {lock["path"]: lock for lock in report["top_locks"]}

    # Nested game/project.godot resolves res://scripts/player.gd and res://scripts/weapon.gd
    assert locks_by_path["game/scripts/player.gd"]["import_fan_in"] >= 2
    assert locks_by_path["game/scripts/weapon.gd"]["import_fan_in"] >= 1

    # Dispatch hubs detected
    assert locks_by_path["game/scripts/router.gd"]["is_dispatch_hub"] is True
    assert locks_by_path["src/router.blood"]["is_dispatch_hub"] is True

    # >1,500-LOC god-files flagged at the top
    top_two_paths = {report["top_locks"][0]["path"], report["top_locks"][1]["path"]}
    assert "game/scripts/mega.gd" in top_two_paths
    assert "src/mega.blood" in top_two_paths
    assert locks_by_path["game/scripts/mega.gd"]["lines"] > 1500
    assert locks_by_path["src/mega.blood"]["lines"] > 1500


def test_symbol_graph_and_conflict_cones_nested_godot_and_blood(tmp_path: Path) -> None:
    _populate_polyglot_repo(tmp_path, nested_godot=True)

    graph = build_symbol_graph(tmp_path)
    files = graph["files"]

    # Cache dirs excluded; real files included
    assert not any(p.startswith(".godot/") for p in files)
    assert not any(p.startswith(".import/") for p in files)
    assert not any(p.startswith(".blood/") for p in files)
    assert "game/scripts/base_actor.gd" in files
    assert "game/scenes/main.tscn" in files
    assert "src/services/auth.blood" in files
    assert "package.blood" in files

    # Verify GDScript & TSCN import resolution inside nested project.godot
    player_targets = {i["target_file"] for i in files["game/scripts/player.gd"]["imports"]}
    assert "game/scripts/base_actor.gd" in player_targets
    assert "game/scripts/weapon.gd" in player_targets

    tscn_targets = {i["target_file"] for i in files["game/scenes/main.tscn"]["imports"]}
    assert "game/scripts/player.gd" in tscn_targets

    # Verify Blood symbol & module resolution
    auth_targets = {i["target_file"] for i in files["src/services/auth.blood"]["imports"]}
    assert "src/effects/audit.blood" in auth_targets

    main_targets = {i["target_file"] for i in files["src/main.blood"]["imports"]}
    assert "src/services/auth.blood" in main_targets
    assert "src/api.blood" in main_targets

    # Backward compatibility: Python, TS, Rust files present with expected symbols
    assert "helper" in files["pypkg/core.py"]["exports"]
    assert "add" in files["web/util.ts"]["exports"]
    assert "greet" in files["rust_crate/src/lib.rs"]["exports"]

    # Transitive reverse-dependency cones across disjoint globs
    cones_report = compute_conflict_cones(
        tmp_path,
        [
            {"lane": "gd-weapon", "owned_globs": ["game/scripts/weapon.gd"]},
            {"lane": "gd-scene", "owned_globs": ["game/scenes/main.tscn"]},
            {"lane": "bl-audit", "owned_globs": ["src/effects/audit.blood"]},
            {"lane": "bl-main", "owned_globs": ["src/main.blood"]},
        ],
        max_depth=3,
    )
    assert cones_report["direct_glob_overlaps"] == []
    assert cones_report["safe_for_parallel_dispatch"] is False

    cones = {c["lane"]: c for c in cones_report["cones"]}
    # weapon.gd <- player.gd <- main.tscn (transitive cone depth 2)
    assert "game/scripts/player.gd" in cones["gd-weapon"]["transitive_cone_files"]
    assert "game/scenes/main.tscn" in cones["gd-weapon"]["transitive_cone_files"]
    # audit.blood <- auth.blood <- main.blood (transitive cone)
    assert "src/services/auth.blood" in cones["bl-audit"]["transitive_cone_files"]
    assert "src/main.blood" in cones["bl-audit"]["transitive_cone_files"]


def test_plan_strangler_split_gdscript_and_blood(tmp_path: Path) -> None:
    gd_path = _write(tmp_path / "game" / "mega.gd", _make_big_gd_file())
    bl_path = _write(tmp_path / "src" / "mega.blood", _make_big_blood_file())

    gd_plan = plan_strangler_split(gd_path, repo_path=tmp_path)
    assert gd_plan["language"] == "gdscript"
    assert gd_plan["safety_checks"]["non_destructive_plan"] is True
    assert gd_plan["safety_checks"]["disjoint_cell_globs"] is True
    assert gd_plan["safety_checks"]["preserves_facade_path"] is True
    assert len(gd_plan["cells"]) >= 3
    gd_globs = [c["owned_glob"] for c in gd_plan["cells"]]
    assert len(gd_globs) == len(set(gd_globs))
    assert all(g.endswith(".gd") for g in gd_globs)
    assert "preload()" in gd_plan["registration_contract"]["mechanism"]
    assert gd_plan["registration_contract"]["entry_file"].endswith("/index.gd")

    bl_plan = plan_strangler_split(bl_path, repo_path=tmp_path)
    assert bl_plan["language"] == "blood"
    assert bl_plan["safety_checks"]["non_destructive_plan"] is True
    assert bl_plan["safety_checks"]["disjoint_cell_globs"] is True
    assert bl_plan["safety_checks"]["preserves_facade_path"] is True
    assert len(bl_plan["cells"]) >= 3
    bl_globs = [c["owned_glob"] for c in bl_plan["cells"]]
    assert len(bl_globs) == len(set(bl_globs))
    assert all(g.endswith(".blood") for g in bl_globs)
    assert "mod <cell>" in bl_plan["registration_contract"]["mechanism"]
    assert bl_plan["registration_contract"]["entry_file"].endswith("/mod.blood")


def test_plan_strangler_split_existing_languages_compat(tmp_path: Path) -> None:
    py_file = _write(
        tmp_path / "pkg" / "mod.py",
        "\n".join(f"def fn_{i}():\n    return {i}\n" for i in range(6)),
    )
    ts_file = _write(
        tmp_path / "web" / "mod.ts",
        "\n".join(f"export function fn{i}() {{ return {i}; }}" for i in range(6)),
    )
    rs_file = _write(
        tmp_path / "src" / "mod.rs",
        "\n".join(f"pub fn fn_{i}() -> i32 {{ {i} }}" for i in range(6)),
    )
    go_file = _write(
        tmp_path / "pkg" / "mod.go",
        "package pkg\n" + "\n".join(f"func Fn{i}() int {{ return {i} }}" for i in range(6)),
    )

    assert plan_strangler_split(py_file, repo_path=tmp_path)["language"] == "python"
    assert plan_strangler_split(ts_file, repo_path=tmp_path)["language"] == "typescript"
    assert plan_strangler_split(rs_file, repo_path=tmp_path)["language"] == "rust"
    assert plan_strangler_split(go_file, repo_path=tmp_path)["language"] == "go"
