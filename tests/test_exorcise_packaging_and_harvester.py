"""Behavioral tests for R2 exorcise fixes:
1. 100% of skills/*/SKILL.md (plus nested Blood assets) are packaged in
   pyproject.toml [tool.setuptools.data-files], including on Python 3.10.
2. fractalpus.exorcist_cells skips `.worktrees`, excludes pytest `monkeypatch`
   env-isolation (setenv/delenv/chdir), and still counts dependency replacement
   (`monkeypatch.setattr`/`setitem`) as mock references.
3. Sniper max-files defaults in bus_cells._shared and frontier.wave_planner
   follow the active plugin root (via `get_plugin_root`), never freeze ambient
   overrides at import time, and keep planner-to-bus parity.
"""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as tomllib  # type: ignore[no-redef,import-not-found]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

from fractalpus._paths import load_plugin_script
from fractalpus.bus_cells import _shared as bus_shared
from fractalpus.exorcist_cells import harvest_repo_evidence, models as exorcist_models
from fractalpus.frontier import wave_planner

org_bus = load_plugin_script("org_bus")

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_data_files_fallback(text: str) -> dict[str, list[str]]:
    """Python 3.10 stdlib fallback parser supporting single- and multi-element arrays."""
    in_section = False
    out: dict[str, list[str]] = {}
    pending_key: str | None = None
    pending_buf: list[str] = []

    for raw_line in text.splitlines():
        # Strip line comments outside quotes simply by stopping at '#' when not inside quotes
        stripped = raw_line.strip()
        if pending_key is not None:
            pending_buf.append(stripped)
            if "]" in stripped:
                joined = " ".join(pending_buf)
                out[pending_key] = re.findall(r'"([^"]+)"', joined)
                pending_key = None
                pending_buf = []
            continue
        if stripped.startswith("["):
            in_section = stripped == "[tool.setuptools.data-files]"
            continue
        if not in_section or not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        m_key = re.match(r'^"([^"]+)"\s*=\s*(\[.*)$', stripped)
        if not m_key:
            continue
        key, rest = m_key.group(1), m_key.group(2)
        if "]" in rest:
            array_part = rest.split("]", 1)[0]
            out[key] = re.findall(r'"([^"]+)"', array_part)
        else:
            pending_key = key
            pending_buf = [rest]
    return out


def _load_pyproject_data_files() -> dict[str, list[str]]:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if tomllib is not None:
        parsed = tomllib.loads(text)
        return dict(parsed["tool"]["setuptools"]["data-files"])
    return _parse_data_files_fallback(text)


def test_python310_toml_fallback_parses_multi_element_arrays() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    parsed_fallback = _parse_data_files_fallback(text)
    if tomllib is not None:
        parsed_stdlib = dict(tomllib.loads(text)["tool"]["setuptools"]["data-files"])
        assert parsed_fallback == parsed_stdlib
    assert "skills/blood/*.md" in parsed_fallback["share/fractalpus/skills/blood"]
    assert "skills/blood/LICENSE.MIT" in parsed_fallback["share/fractalpus/skills/blood"]


def test_pyproject_packages_all_skill_directories() -> None:
    skill_dirs = sorted(
        p.name
        for p in (REPO_ROOT / "skills").iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    )
    assert skill_dirs, "Expected at least one skill directory under skills/"

    data_files = _load_pyproject_data_files()
    missing = [
        name
        for name in skill_dirs
        if f"share/fractalpus/skills/{name}" not in data_files
    ]
    assert missing == [], f"Skills missing from pyproject.toml data-files: {missing}"

    for name in skill_dirs:
        key = f"share/fractalpus/skills/{name}"
        assert f"skills/{name}/*.md" in data_files[key]

    # Assert exact Blood nested asset destinations and cover every file on disk.
    expected_blood_mappings = {
        "share/fractalpus/skills/blood": ["skills/blood/*.md", "skills/blood/LICENSE.MIT"],
        "share/fractalpus/skills/blood/examples": ["skills/blood/examples/*.blood"],
        "share/fractalpus/skills/blood/examples/cli": ["skills/blood/examples/cli/*.blood"],
        "share/fractalpus/skills/blood/references": ["skills/blood/references/*.md"],
    }
    for dest, expected_patterns in expected_blood_mappings.items():
        assert dest in data_files, f"Missing destination mapping: {dest}"
        for pattern in expected_patterns:
            assert pattern in data_files[dest], f"Missing {pattern} in {dest}"

    blood_files = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "skills" / "blood").rglob("*")
        if p.is_file()
    )
    assert blood_files
    uncovered = []
    for rel in blood_files:
        parent_rel = Path(rel).parent.as_posix()
        dest = f"share/fractalpus/{parent_rel}"
        patterns = data_files.get(dest, [])
        if not any(fnmatch.fnmatchcase(rel, pat) for pat in patterns):
            uncovered.append((rel, dest))
    assert uncovered == [], f"Blood assets missing from data-files: {uncovered}"


def test_exorcist_skips_worktrees_directory(tmp_path: Path) -> None:
    assert ".worktrees" in exorcist_models._SKIP_DIR_NAMES

    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    wt_dir = tmp_path / ".worktrees" / "lane-a"
    wt_dir.mkdir(parents=True)
    (wt_dir / "app.py").write_text("MAX_WORKERS = 999\n", encoding="utf-8")
    (wt_dir / "AGENTS.md").write_text("# Duplicate worktree rules\n", encoding="utf-8")

    packet = harvest_repo_evidence(tmp_path)
    doc_paths = [d.path for d in packet.instruction_docs]
    assert not any(".worktrees" in p for p in doc_paths), doc_paths

    const_paths = [
        item["path"] for item in packet.structural_inventory.hardcoded_numeric_constants
    ]
    assert not any(".worktrees" in p for p in const_paths), const_paths


def test_exorcist_monkeypatch_env_isolation_not_counted_as_mock(tmp_path: Path) -> None:
    assert "monkeypatch" not in exorcist_models._MOCK_IDENTIFIERS

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_env_isolation.py").write_text(
        "def test_env_isolation(monkeypatch, tmp_path):\n"
        "    monkeypatch.setenv('FRACTALPUS_MODE', 'test')\n"
        "    monkeypatch.delenv('FRACTALPUS_UNUSED', raising=False)\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    assert True\n",
        encoding="utf-8",
    )

    packet = harvest_repo_evidence(tmp_path)
    ratios = packet.structural_inventory.test_file_ratios
    assert len(ratios) == 1
    assert ratios[0]["mock_reference_count"] == 0


def test_exorcist_monkeypatch_setattr_and_setitem_counted_as_mock(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_dep_replacement.py").write_text(
        "def test_dep_replacement(monkeypatch, mod, cache, tmp_path):\n"
        "    monkeypatch.setenv('FRACTALPUS_MODE', 'test')\n"
        "    monkeypatch.delenv('FRACTALPUS_UNUSED', raising=False)\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    monkeypatch.setattr(mod, 'run', lambda *a, **kw: 0)\n"
        "    monkeypatch.setitem(cache, 'k', 'v')\n"
        "    assert True\n",
        encoding="utf-8",
    )

    packet = harvest_repo_evidence(tmp_path)
    ratios = packet.structural_inventory.test_file_ratios
    assert len(ratios) == 1
    assert ratios[0]["mock_reference_count"] == 2


def test_sniper_max_files_matches_canonical_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_key in ("FRACTALPUS_CONFIG", "FRACTALPUS_USER_CONFIG", "FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        monkeypatch.delenv(env_key, raising=False)
    canonical_cfg = json.loads(
        (REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8")
    )
    canonical_max = int(canonical_cfg["topology"]["sniper_max_files"])
    assert canonical_max == 20
    assert bus_shared.DEFAULT_SNIPER_MAX_FILES == canonical_max
    assert bus_shared.MAX_SNIPER_FILES == canonical_max
    assert wave_planner.SNIPER_MAX_FILES_DEFAULT == canonical_max
    assert wave_planner._resolve_sniper_max_files(tmp_path, None) == canonical_max


def test_wave_planner_uses_active_plugin_root_and_matches_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alt_plugin = tmp_path / "alt_plugin"
    alt_plugin.mkdir()
    (alt_plugin / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 10}}),
        encoding="utf-8",
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    eleven_files = [f"fractalpus/mod_{i}.py" for i in range(11)]

    monkeypatch.setenv("FRACTALPUS_ROOT", str(alt_plugin))
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)

    assert wave_planner._load_canonical_sniper_max_files_default() == 10
    assert wave_planner._resolve_sniper_max_files(repo_dir, None) == 10

    plan = wave_planner.plan_wave(
        repo_dir,
        [{"task_id": "t1", "title": "11 files", "files": eleven_files}],
    )
    assert len(plan.lanes) == 1
    assert plan.lanes[0].topology_route == "strict_4_tier"

    with pytest.raises(ValueError, match="<=10"):
        org_bus.validate_sniper_scope(eleven_files, cwd=repo_dir)

    # Deferred module attribute must also honor the active plugin root.
    assert wave_planner.SNIPER_MAX_FILES_DEFAULT == 10


def test_wave_planner_honors_runtime_fractalpus_config_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_cfg = tmp_path / "override.json"
    override_cfg.write_text(
        json.dumps({"topology": {"sniper_max_files": 10}}),
        encoding="utf-8",
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    eleven_files = [f"fractalpus/mod_{i}.py" for i in range(11)]

    monkeypatch.setenv("FRACTALPUS_CONFIG", str(override_cfg))
    monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)

    assert wave_planner._resolve_sniper_max_files(repo_dir, None) == 10
    plan = wave_planner.plan_wave(
        repo_dir,
        [{"task_id": "t1", "title": "11 files", "files": eleven_files}],
    )
    assert len(plan.lanes) == 1
    assert plan.lanes[0].topology_route == "strict_4_tier"
    with pytest.raises(ValueError, match="<=10"):
        org_bus.validate_sniper_scope(eleven_files, cwd=repo_dir)


def test_wave_planner_honors_repo_adaptive_topology_and_string_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)
    monkeypatch.delenv("PLUGIN_ROOT", raising=False)

    repo_legacy = tmp_path / "repo_legacy"
    (repo_legacy / ".ops").mkdir(parents=True)
    (repo_legacy / ".ops" / "fractalpus.json").write_text(
        json.dumps({"adaptive_topology": {"sniper_max_files": 10}}),
        encoding="utf-8",
    )
    eleven_files = [f"fractalpus/mod_{i}.py" for i in range(11)]
    assert wave_planner._resolve_sniper_max_files(repo_legacy, None) == 10
    plan = wave_planner.plan_wave(
        repo_legacy,
        [{"task_id": "t1", "title": "11 files", "files": eleven_files}],
    )
    assert plan.lanes[0].topology_route == "strict_4_tier"
    plan_ten = wave_planner.plan_wave(
        repo_legacy,
        [{"task_id": "t10", "title": "10 files", "files": eleven_files[:10]}],
    )
    assert plan_ten.lanes[0].topology_route == "1-hop_sniper"

    # Repo-root fractalpus.config.json compatibility
    repo_root_cfg = tmp_path / "repo_root_cfg"
    repo_root_cfg.mkdir()
    (repo_root_cfg / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 5}}),
        encoding="utf-8",
    )
    assert wave_planner._resolve_sniper_max_files(repo_root_cfg, None) == 5

    # Numeric string parity (including signed "+10") with role_routing_cell._parse_positive_int
    for raw_cap in ("10", "+10"):
        str_override = tmp_path / "str_override.json"
        str_override.write_text(
            json.dumps({"topology": {"sniper_max_files": raw_cap}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("FRACTALPUS_CONFIG", str(str_override))
        assert wave_planner._resolve_sniper_max_files(tmp_path, None) == 10
        plan_signed = wave_planner.plan_wave(
            tmp_path,
            [{"task_id": "ts", "title": "11 files", "files": eleven_files}],
        )
        assert plan_signed.lanes[0].topology_route == "strict_4_tier"
        with pytest.raises(ValueError, match="<=10"):
            org_bus.validate_sniper_scope(eleven_files, cwd=tmp_path)

    # Invalid higher-priority overrides (0) fall back to bus default (20), not user cap (30).
    user_cfg = tmp_path / "user_cfg.json"
    user_cfg.write_text(
        json.dumps({"topology": {"sniper_max_files": 30}}),
        encoding="utf-8",
    )
    zero_override = tmp_path / "zero_override.json"
    zero_override.write_text(
        json.dumps(
            {
                "topology": {"sniper_max_files": 0},
                "adaptive_topology": {"sniper_max_files": 0},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    monkeypatch.setenv("FRACTALPUS_CONFIG", str(zero_override))
    twenty_one_files = [f"fractalpus/mod_{i}.py" for i in range(21)]
    assert wave_planner._resolve_sniper_max_files(tmp_path, None) == 20
    plan_zero = wave_planner.plan_wave(
        tmp_path,
        [{"task_id": "tz", "title": "21 files", "files": twenty_one_files}],
    )
    assert plan_zero.lanes[0].topology_route == "strict_4_tier"
    with pytest.raises(ValueError, match="<=20"):
        org_bus.validate_sniper_scope(twenty_one_files, cwd=tmp_path)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)

    # Conflicting layer parity: FRACTALPUS_CONFIG adaptive_topology=25 vs stock topology=20.
    # Planner MUST never emit a 1-hop_sniper manifest that the bus validator rejects (20).
    high_override = tmp_path / "high_override.json"
    high_override.write_text(
        json.dumps({"adaptive_topology": {"sniper_max_files": 25}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_CONFIG", str(high_override))
    twenty_one = [f"fractalpus/mod_{i}.py" for i in range(21)]
    assert wave_planner._resolve_sniper_max_files(tmp_path, None) == 20
    plan_21 = wave_planner.plan_wave(
        tmp_path,
        [{"task_id": "t21", "title": "21 files", "files": twenty_one}],
    )
    assert plan_21.lanes[0].topology_route == "strict_4_tier"
    with pytest.raises(ValueError, match="<=20"):
        org_bus.validate_sniper_scope(twenty_one, cwd=tmp_path)

    # False-valued FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT keeps inheritance enabled
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    prim_repo = tmp_path / "prim_repo"
    (prim_repo / ".ops").mkdir(parents=True)
    (prim_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 10}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(prim_repo)], check=True)
    subprocess.run(
        ["git", "-C", str(prim_repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "init"],
        check=True,
    )
    linked_wt = tmp_path / "linked_wt"
    subprocess.run(
        ["git", "-C", str(prim_repo), "worktree", "add", "-q", "-b", "wt-test", str(linked_wt)],
        check=True,
    )
    try:
        for false_val in ("0", "false"):
            monkeypatch.setenv("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT", false_val)
            assert wave_planner._resolve_sniper_max_files(linked_wt, None) == 10
            with pytest.raises(ValueError, match="<=10"):
                org_bus.validate_sniper_scope(eleven_files, cwd=linked_wt)
    finally:
        subprocess.run(["git", "-C", str(prim_repo), "worktree", "remove", "--force", str(linked_wt)], check=False)


def test_wave_planner_import_tolerates_bom_and_empty_plugin_config(
    tmp_path: Path,
) -> None:
    bom_plugin = tmp_path / "bom_plugin"
    bom_plugin.mkdir()
    stock = (REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8")
    (bom_plugin / "fractalpus.config.json").write_bytes(b"\xef\xbb\xbf" + stock.encode("utf-8"))

    env_bom = os.environ.copy()
    env_bom["FRACTALPUS_ROOT"] = str(bom_plugin)
    env_bom.pop("PLUGIN_ROOT", None)
    proc_bom = subprocess.run(
        [
            sys.executable,
            "-c",
            "import fractalpus.astra_pool, fractalpus.frontier.wave_planner as wp; "
            "assert wp.SNIPER_MAX_FILES_DEFAULT == 20; print('BOM_OK')",
        ],
        cwd=str(REPO_ROOT),
        env=env_bom,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bom.returncode == 0, f"stdout={proc_bom.stdout!r} stderr={proc_bom.stderr!r}"

    empty_plugin = tmp_path / "empty_plugin"
    empty_plugin.mkdir()
    (empty_plugin / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    env_empty = os.environ.copy()
    env_empty["FRACTALPUS_ROOT"] = str(empty_plugin)
    env_empty.pop("PLUGIN_ROOT", None)
    proc_empty = subprocess.run(
        [
            sys.executable,
            "-c",
            "import fractalpus.astra_pool, fractalpus.frontier.wave_planner; print('IMPORT_OK')",
        ],
        cwd=str(REPO_ROOT),
        env=env_empty,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 0, f"stdout={proc_empty.stdout!r} stderr={proc_empty.stderr!r}"


def test_wave_planner_raises_on_invalid_plugin_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_plugin = tmp_path / "bad_plugin"
    bad_plugin.mkdir()
    (bad_plugin / "fractalpus.config.json").write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(bad_plugin))
    with pytest.raises(json.JSONDecodeError):
        wave_planner._load_canonical_sniper_max_files_default()

    empty_plugin = tmp_path / "empty_plugin"
    empty_plugin.mkdir()
    (empty_plugin / "fractalpus.config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_ROOT", str(empty_plugin))
    with pytest.raises(ValueError, match="sniper_max_files"):
        wave_planner._load_canonical_sniper_max_files_default()


def test_bus_defaults_ignore_ambient_config_override_at_import(tmp_path: Path) -> None:
    override_cfg = tmp_path / "ambient_override.json"
    override_cfg.write_text(
        json.dumps({"topology": {"sniper_max_files": 50}}),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["FRACTALPUS_CONFIG"] = str(override_cfg)
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)

    code = (
        "import os\n"
        "from fractalpus.bus_cells import _shared, role_routing_cell\n"
        "assert _shared.DEFAULT_SNIPER_MAX_FILES == 20, _shared.DEFAULT_SNIPER_MAX_FILES\n"
        "assert _shared.MAX_SNIPER_FILES == 20, _shared.MAX_SNIPER_FILES\n"
        "assert role_routing_cell.resolve_sniper_max_files() == 50\n"
        "del os.environ['FRACTALPUS_CONFIG']\n"
        "assert role_routing_cell.resolve_sniper_max_files(cfg={}) == 20\n"
        "assert role_routing_cell.resolve_sniper_max_files() == 20\n"
        "print('ISOLATION_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "ISOLATION_OK" in proc.stdout


def test_wave_planner_routes_multi_subsystem_lane_to_strict_4_tier() -> None:
    multi_sub = [f"backend/api/mod_{i}.py" for i in range(10)] + ["frontend/ui/index.js"]
    route, _reason, sub_count = wave_planner.classify_lane_topology(
        multi_sub, sniper_max_files=20
    )
    assert sub_count == 2
    assert route == "strict_4_tier"

    nested_sub = [f"src/api/f{i}.py" for i in range(10)] + ["src/ui/index.py"]
    route_nested, _reason_nested, sub_count_nested = wave_planner.classify_lane_topology(
        nested_sub, sniper_max_files=20
    )
    assert sub_count_nested == 2
    assert route_nested == "strict_4_tier"

    wildcard_sub = [f"src/*/new{i}.py" for i in range(11)]
    route_wild, _reason_wild, _sub_count_wild = wave_planner.classify_lane_topology(
        wildcard_sub, sniper_max_files=20
    )
    assert route_wild == "strict_4_tier"

    recursive_wild = ["src/**"] + [f"src/new{i}.py" for i in range(10)]
    route_rec, _reason_rec, _sub_count_rec = wave_planner.classify_lane_topology(
        recursive_wild, sniper_max_files=20
    )
    assert route_rec == "strict_4_tier"

    # Even with a populated single-sub inventory, broad ownership pattern `src/**` stays strict.
    populated_repo = [f"src/api/f{i}.py" for i in range(11)]
    route_pop, _reason_pop, _sub_count_pop = wave_planner.classify_lane_topology(
        ["src/**"], sniper_max_files=20, repo_files=populated_repo
    )
    assert route_pop == "strict_4_tier"


def test_wave_planner_clamps_explicit_limit_against_bus_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_key in ("FRACTALPUS_CONFIG", "FRACTALPUS_USER_CONFIG", "FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        monkeypatch.delenv(env_key, raising=False)
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 5}}),
        encoding="utf-8",
    )
    six_files = [f"src/api/mod_{i}.py" for i in range(6)]
    assert wave_planner._resolve_sniper_max_files(tmp_path, 10) == 5
    plan = wave_planner.plan_wave(
        tmp_path,
        [{"task_id": "t6", "title": "6 files", "files": six_files}],
        sniper_max_files=10,
    )
    assert plan.lanes[0].topology_route == "strict_4_tier"
    with pytest.raises(ValueError, match="<=5"):
        org_bus.validate_sniper_scope(six_files, cwd=tmp_path)

    single_sub_wild = [f"src/api/new{i}.py" for i in range(5)]
    route_single, _reason_single, sub_count_single = wave_planner.classify_lane_topology(
        single_sub_wild, sniper_max_files=20
    )
    assert sub_count_single == 1
    assert route_single == "1-hop_sniper"
