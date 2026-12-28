"""Behavioral anti-theater tests for scripts/sync_living_docs.py and docs/LIVING_DOCS_MANIFEST.json.

Verifies real offline behavior against isolated ``tmp_path`` fixtures and isolated
copies of the repository without ever leaving the working tree dirty or pinning
volatile repository counts.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
MANIFEST_PATH = REPO_ROOT / "docs" / "LIVING_DOCS_MANIFEST.json"
MAX_FLAGSHIP_README_LINES = 240


def _load_script(name: str) -> ModuleType:
    key = f"_test_anti_theater_{name}"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    target = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(key, str(target))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return mod


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _build_fixture_repo(tmp_path: Path, *, version: str = "3.9.8") -> Path:
    """Create a realistic isolated repository fixture using the real manifest."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    _write(repo / "pyproject.toml", f'[project]\nname = "fractalpus"\nversion = "{version}"\n')
    _write(repo / "plugin.json", json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n")
    _write(
        repo / "fractalpus.config.json",
        json.dumps(
            {
                "schema_version": "1.0",
                "gear_state": {"default": "cruise", "auto_transmission": True},
                "shift_budgets": {"pcp_rotation_compactions": 1},
                "topology": {"sniper_max_files": 20},
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        repo / "CHANGELOG.md",
        f"# Changelog\n\n## [{version}] - 2026-12-26\n- Synthetic release entry.\n",
    )
    _write(
        repo / "scripts" / "fractalpus_cli.py",
        (
            "import argparse\n\n"
            "def build_parser():\n"
            "    parser = argparse.ArgumentParser(prog='fractalpus')\n"
            "    sub = parser.add_subparsers(dest='command')\n"
            "    sub.add_parser('status')\n"
            "    sub.add_parser('doctor')\n"
            "    return parser\n"
        ),
    )

    # Dynamic PCP 5x10-like fixture (2 levels x 3 roles so tests prove zero hardcoding).
    for lvl in ("l0", "l1"):
        _write(repo / "pcp" / "levels" / f"{lvl}.md", f"# {lvl}\n")
    for role in ("architect", "builder", "verifier"):
        _write(repo / "pcp" / "roles" / f"{role}.md", f"# {role}\n")
    _write(repo / "skills" / "demo" / "SKILL.md", "# Demo\n")

    # Dynamic native Blood crates: 2 direct crates + 1 container crate + excluded dirs.
    _write(repo / "fractalpus-native" / "kernel" / "package.blood", 'Package { name: "kernel" }\n')
    _write(repo / "fractalpus-native" / "hooks" / "package.blood", 'Package { name: "hooks" }\n')
    _write(
        repo / "fractalpus-native" / "board_ship" / "lease" / "package.blood",
        'Package { name: "lease" }\n',
    )
    _write(repo / "fractalpus-native" / "toolchain" / "bootstrap.py", "# bootstrap\n")
    _write(
        repo / "fractalpus-native" / "hooks" / "neg_compile_test" / "bad" / "package.blood",
        'Package { name: "bad" }\n',
    )
    _write(
        repo / "fractalpus-native" / "neg_compile_test" / "package.blood",
        'Package { name: "neg" }\n',
    )

    _write(repo / "docs" / "LIVING_DOCS_MANIFEST.json", MANIFEST_PATH.read_text(encoding="utf-8"))
    _write(repo / "docs" / "guide" / "JEV-SETUP.md", "# Jev\n")
    _write(repo / "docs" / "reference" / "PEER-REVIEWERS.md", "# Peer\n")

    wheel = (
        f"https://github.com/josh-p-dev/Fractalpus/releases/download/"
        f"v{version}/fractalpus-{version}-py3-none-any.whl"
    )
    _write(
        repo / "README.md",
        "\n".join(
            [
                "# Fractalpus",
                f'<img alt="Version: {version}" src="https://img.shields.io/badge/version-{version}-7e22ce" />',
                '<a href="#whats-live">What\'s Live</a>',
                f"Install: {wheel}",
                "",
                "<!-- FRACTALPUS:AUTOGEN:README_HIGHLIGHTS:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:README_HIGHLIGHTS:END -->",
                "",
                "Compiled `2 × 3` Post-Compaction Prompts rotate cleanly.",
                "",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ROADMAP.md",
        "\n".join(
            [
                f"# Fractalpus Roadmap (`v{version}`) — `josh-p-dev/Fractalpus`",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "CAPABILITIES-AND-ROADMAP.md",
        "\n".join(
            [
                f"# Fractalpus Capabilities & Roadmap (v{version})",
                f"Live Today in v{version}.",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
                f"Wheel: `{wheel}`",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "ARCHITECTURE.md",
        "\n".join(
            [
                f"# Fractalpus Architecture (`v{version}`)",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
                "Canonical Org Matrix: `2` levels × `3` core roles.",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "AGENT-SETUP.md",
        "\n".join(
            [
                f"# Fractalpus (`v{version}`) — Agent-Native Setup & Configuration Reference",
                f"Wheel: {wheel}",
                f"## 4. Native CLI Reference (All 2 Top-Level Commands — v{version})",
                "## 5. Strict 4-Tier Topology, 2×3 PCP Matrix & 1 Bundled Skills",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
            ]
        ),
    )
    _write(
        repo / "docs" / "README.md",
        "# Docs Hub\n\nOverview, quickstart, current release highlights, and live metrics.\n",
    )
    _write(
        repo / "llms.txt",
        "\n".join(
            [
                f"# Fractalpus (`{version}`)",
                "",
                "> Strict 4-tier topology, `2x3` DRY PCP context recovery.",
                f"Wheel: {wheel}",
                "",
                "## 2 Top-Level CLI Commands (scripts/fractalpus_cli.py)",
                "## 1 Bundled Skills (`skills/*/SKILL.md`)",
                "## 2x3 DRY PCP Matrix (`scripts/pcp_engine.py`)",
                "Evolved from v2.8.0's 5x8 (40-pair) PCP matrix to 2x3.",
                "",
                "<!-- FRACTALPUS:AUTOGEN:START -->",
                "placeholder",
                "<!-- FRACTALPUS:AUTOGEN:END -->",
                "",
                "- **Live Scripts (`1` `scripts/*.py` modules):** demo",
                "",
            ]
        ),
    )
    return repo


def test_dynamic_blood_crate_discovery_and_propagation(tmp_path: Path) -> None:
    sync_mod = _load_script("sync_living_docs")
    repo = _build_fixture_repo(tmp_path, version="3.9.8")

    # Initial crates: direct top-level package.blood only (hooks, kernel) — nested board_ship/lease, toolchain & neg_compile_test excluded.
    assert sync_mod.discover_blood_crates(repo) == ["hooks", "kernel"]
    res = sync_mod.sync_living_docs(repo, write=True)
    assert res["exit_code"] == 0, res["mismatches"]

    for rel, needle in (
        ("README.md", "| **Native Blood Crates** | `2` |"),
        ("README.md", "Unified `2`-Crate Native Blood Core"),
        ("docs/ARCHITECTURE.md", "`2` native Blood crates"),
        ("docs/CAPABILITIES-AND-ROADMAP.md", "Unified `2`-Crate Native Blood Core"),
        ("llms.txt", "`2` native Blood crates"),
    ):
        content = (repo / rel).read_text(encoding="utf-8")
        assert needle in content, f"Expected {needle!r} in {rel}"

    # Adding a 3rd direct Blood crate dynamically updates all living docs with zero hardcoding.
    _write(repo / "fractalpus-native" / "wire_mesh" / "package.blood", 'Package { name: "wire_mesh" }\n')
    assert sync_mod.discover_blood_crates(repo) == ["hooks", "kernel", "wire_mesh"]
    assert sync_mod.check_living_docs(repo)["exit_code"] == 1
    res2 = sync_mod.sync_living_docs(repo, write=True)
    assert res2["exit_code"] == 0, res2["mismatches"]
    assert "| **Native Blood Crates** | `3` |" in (repo / "README.md").read_text(encoding="utf-8")
    assert "`3` native Blood crates" in (repo / "llms.txt").read_text(encoding="utf-8")


def test_anti_theater_rejects_stale_v390_headings_anchors_and_wheel_urls(tmp_path: Path) -> None:
    sync_mod = _load_script("sync_living_docs")
    repo = _build_fixture_repo(tmp_path, version="3.9.8")
    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0

    # 1. Stale "## What's New in v3.9.0" heading and retired anchor fail closed.
    readme_path = repo / "README.md"
    orig_readme = readme_path.read_text(encoding="utf-8")
    readme_path.write_text(
        orig_readme + "\n## What's New in v3.9.0\n\n<a href=\"#whats-new-in-v390\">Old</a>\n",
        encoding="utf-8",
    )
    drift = sync_mod.check_living_docs(repo)
    assert drift["exit_code"] == 1
    labels = {m["label"] for m in drift["mismatches"]}
    assert "stale_heading.stale_whats_new_heading" in labels
    assert "stale_heading.stale_whats_new_anchor" in labels
    readme_path.write_text(orig_readme, encoding="utf-8")

    # 2. Stale v3.9.0 wheel URL in docs/CAPABILITIES-AND-ROADMAP.md fails closed and auto-heals on --write.
    cap_path = repo / "docs" / "CAPABILITIES-AND-ROADMAP.md"
    cap_text = cap_path.read_text(encoding="utf-8").replace("3.9.8", "3.9.0")
    # Keep header/intro at 3.9.8 so we isolate the stale wheel URL specifically.
    cap_text = cap_path.read_text(encoding="utf-8").replace(
        "releases/download/v3.9.8/fractalpus-3.9.8-py3-none-any.whl",
        "releases/download/v3.9.0/fractalpus-3.9.0-py3-none-any.whl",
    )
    cap_path.write_text(cap_text, encoding="utf-8")
    wheel_drift = sync_mod.check_living_docs(repo)
    assert wheel_drift["exit_code"] == 1
    wheel_labels = {m["label"] for m in wheel_drift["mismatches"]}
    assert "anti_theater.stale_wheel_url" in wheel_labels

    healed = sync_mod.sync_living_docs(repo, write=True)
    assert healed["exit_code"] == 0, healed["mismatches"]
    assert "releases/download/v3.9.8/fractalpus-3.9.8-py3-none-any.whl" in cap_path.read_text(encoding="utf-8")

    # 3. Stale "v3.9.0 wins" blurb in docs/README.md fails closed.
    docs_readme = repo / "docs" / "README.md"
    docs_readme.write_text("# Docs\n\nProject overview and v3.9.0 wins.\n", encoding="utf-8")
    hub_drift = sync_mod.check_living_docs(repo)
    assert hub_drift["exit_code"] == 1
    assert any(m["label"] == "stale_heading.stale_v390_wins_blurb" for m in hub_drift["mismatches"])


def _parse_roadmap_rows(markdown_text: str) -> dict[str, tuple[str, str]]:
    """Parse milestone table rows into ``{release_token: (codename, state)}``."""
    rows: dict[str, tuple[str, str]] = {}
    for line in markdown_text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3 or cells[0].startswith(":---") or cells[0] == "Release":
            continue
        release = cells[0].strip("*` ")
        codename = cells[1].strip("* ")
        state = cells[2].strip("* ")
        rows[release] = (codename, state)
    return rows


def _copy_isolated_live_repo(tmp_path: Path, name: str) -> Path:
    """Create a self-contained copy of tracked living-docs inputs in ``tmp_path``."""
    iso = tmp_path / name
    iso.mkdir()
    copy_files = [
        Path("pyproject.toml"),
        Path("plugin.json"),
        Path("fractalpus.config.json"),
        Path("fractalpus.config.schema.json"),
        Path("hooks.json"),
        Path("CHANGELOG.md"),
        Path("LICENSE"),
        Path("CONTRIBUTING.md"),
        Path("crates/fractalpus-cul/README.md"),
        Path("docs/LIVING_DOCS_MANIFEST.json"),
        Path("README.md"),
        Path("llms.txt"),
        Path("rules/AGENTS.md"),
    ]
    (iso / "benchmarks").mkdir(parents=True, exist_ok=True)
    for rel in copy_files:
        src = REPO_ROOT / rel
        if src.is_file():
            dst = iso / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    for rel_dir in ("docs", "pcp", "skills", "scripts", "assets", "fractalpus/organ_probes", "fractalpus/commands"):
        src_dir = REPO_ROOT / rel_dir
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                iso / rel_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                dirs_exist_ok=True,
            )

    for pkg in (REPO_ROOT / "fractalpus-native").rglob("package.blood"):
        rel = pkg.relative_to(REPO_ROOT)
        dst = iso / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pkg, dst)
    return iso


def test_anti_theater_rejects_obsolete_v400_federation_and_dynamic_pcp_drift(tmp_path: Path) -> None:
    sync_mod = _load_script("sync_living_docs")
    repo = _build_fixture_repo(tmp_path, version="3.9.8")
    assert sync_mod.sync_living_docs(repo, write=True)["exit_code"] == 0

    # 1. Obsolete "v4.0.0 | Autonomous Multi-Repo Federation" row fails closed.
    roadmap_path = repo / "docs" / "ROADMAP.md"
    orig_roadmap = roadmap_path.read_text(encoding="utf-8")
    roadmap_path.write_text(
        orig_roadmap + "\n| `v4.0.0` | Autonomous Multi-Repo Federation | Planned |\n",
        encoding="utf-8",
    )
    fed_drift = sync_mod.check_living_docs(repo)
    assert fed_drift["exit_code"] == 1
    assert any(
        m["label"] == "truth_invariant.no_obsolete_v4_federation_placeholder"
        for m in fed_drift["mismatches"]
    )
    roadmap_path.write_text(orig_roadmap, encoding="utf-8")

    # 2. Dynamic PCP matrix drift fails closed (when live is 2x3, stale 5x9 fails,
    #    while historical "v2.8.0's 5x8" in llms.txt stays allowed).
    readme_path = repo / "README.md"
    orig_readme = readme_path.read_text(encoding="utf-8")
    readme_path.write_text(
        orig_readme.replace("Compiled `2 × 3` Post-Compaction Prompts", "Compiled `5 × 9` Post-Compaction Prompts"),
        encoding="utf-8",
    )
    pcp_drift = sync_mod.check_living_docs(repo)
    assert pcp_drift["exit_code"] == 1
    assert any(
        m["file"] == "README.md" and "pcp_matrix" in m["label"]
        for m in pcp_drift["mismatches"]
    )
    readme_path.write_text(orig_readme, encoding="utf-8")

    # Adding a 4th role dynamically turns live PCP into 2x4 -> sync_living_docs --check fails closed.
    _write(repo / "pcp" / "roles" / "skeptic.md", "# skeptic\n")
    dynamic_drift = sync_mod.check_living_docs(repo)
    assert dynamic_drift["exit_code"] == 1
    assert any("pcp" in m["label"] for m in dynamic_drift["mismatches"])


def test_additive_pcp_role_stays_advisory_in_default_parity_and_heals_strict_after_write(
    tmp_path: Path,
) -> None:
    """Adding a new PCP role must not break feature-PR parity, must fail strict parity, and heal on --write."""
    sync_mod = _load_script("sync_living_docs")
    parity_mod = _load_script("check_release_parity")
    iso = _copy_isolated_live_repo(tmp_path, "iso_additive_role")

    # Start clean on the isolated repo copy.
    assert sync_mod.sync_living_docs(iso, write=True)["exit_code"] == 0
    assert parity_mod.check_release_parity(iso, strict=True)["exit_code"] == 0

    # Add a brand-new PCP role (N -> N+1).
    _write(iso / "pcp" / "roles" / "synthetic_specialist.md", "# Synthetic Specialist\n")

    # 1. Default feature-PR parity mode MUST stay exit 0 (advisory only, zero blocking mismatches).
    relaxed = parity_mod.check_release_parity(iso, strict=False)
    assert relaxed["exit_code"] == 0, relaxed["mismatches"]
    assert relaxed["mismatches"] == []
    assert relaxed["advisories"], "Expected additive PCP role drift to emit ADVISORY_SYNC_PENDING"

    # 2. Strict release parity mode MUST fail closed before --write.
    strict_before = parity_mod.check_release_parity(iso, strict=True)
    assert strict_before["exit_code"] == 1
    assert strict_before["mismatches"]

    # 3. Single `sync_living_docs --write` MUST synchronize every PCP claim cleanly.
    healed = sync_mod.sync_living_docs(iso, write=True)
    assert healed["exit_code"] == 0, healed["mismatches"]

    strict_after = parity_mod.check_release_parity(iso, strict=True)
    assert strict_after["exit_code"] == 0, strict_after["mismatches"]
    assert strict_after["advisories"] == []


def test_roadmap_milestone_transitions_always_have_exactly_one_current_release(
    tmp_path: Path,
) -> None:
    """Every patch/minor/major transition (including 3.9.9 and 5.0.0) emits exactly one current row."""
    sync_mod = _load_script("sync_living_docs")
    repo = _build_fixture_repo(tmp_path, version="3.9.8")

    for target_ver in ("3.6.0", "3.9.8", "3.9.9", "4.0.0", "4.0.1", "5.0.0"):
        facts = sync_mod.collect_canonical_facts(repo, expected_version=target_ver)
        roadmap_md = str(facts["roadmap_block"])
        rows = _parse_roadmap_rows(roadmap_md)
        current_rows = [rel for rel, (_codename, state) in rows.items() if "Current" in state]
        assert len(current_rows) == 1, f"Expected 1 current row for v{target_ver}, got {current_rows}"
        if target_ver == "5.0.0":
            assert "In Flight" not in roadmap_md


def test_one_shot_v400_release_bump_simulation_on_isolated_repo_copy(tmp_path: Path) -> None:
    """Prove @cos-1's `sync_living_docs.py --write --expected-version 4.0.0` succeeds cleanly in 1 shot."""
    sync_mod = _load_script("sync_living_docs")
    parity_mod = _load_script("check_release_parity")
    iso = _copy_isolated_live_repo(tmp_path, "iso_v400")

    # Simulate @cos-1 bumping pyproject.toml, plugin.json, and CHANGELOG.md to 4.0.0,
    # then running `sync_living_docs.py --write --expected-version 4.0.0`.
    pyproject_text = (iso / "pyproject.toml").read_text(encoding="utf-8")
    (iso / "pyproject.toml").write_text(
        re.sub(r'(?m)^version\s*=\s*"[^"]+"', 'version = "4.0.0"', pyproject_text, count=1),
        encoding="utf-8",
    )
    plugin_data = json.loads((iso / "plugin.json").read_text(encoding="utf-8"))
    plugin_data["version"] = "4.0.0"
    (iso / "plugin.json").write_text(json.dumps(plugin_data, indent=2) + "\n", encoding="utf-8")
    changelog_text = (iso / "CHANGELOG.md").read_text(encoding="utf-8")
    (iso / "CHANGELOG.md").write_text(
        changelog_text.replace(
            "## [Unreleased]\n",
            "## [Unreleased]\n\n## [4.0.0] - 2026-12-26\n\n- Fractalpus v4.0.0 FOOM release.\n",
            1,
        ),
        encoding="utf-8",
    )

    write_res = sync_mod.sync_living_docs(iso, write=True, expected_version="4.0.0")
    assert write_res["exit_code"] == 0, write_res["mismatches"]

    check_res = sync_mod.check_living_docs(iso, expected_version="4.0.0")
    assert check_res["exit_code"] == 0, check_res["mismatches"]
    assert check_res["mismatches"] == []

    readme = (iso / "README.md").read_text(encoding="utf-8")
    assert 'alt="Version: 4.0.0"' in readme
    assert "badge/version-4.0.0-" in readme
    assert "releases/download/v4.0.0/fractalpus-4.0.0-py3-none-any.whl" in readme
    assert "## What's Live in v4.0.0" in readme
    assert "## What's New in v3.9.0" not in readme
    assert len(readme.splitlines()) <= MAX_FLAGSHIP_README_LINES

    roadmap = (iso / "docs" / "ROADMAP.md").read_text(encoding="utf-8")
    roadmap_rows = _parse_roadmap_rows(roadmap)
    assert "Current" in roadmap_rows["v4.0.0"][1]
    assert roadmap_rows["v5.0.0"][1] == "In Flight"
    assert "Autonomous Multi-Repo Federation" not in roadmap

    caps = (iso / "docs" / "CAPABILITIES-AND-ROADMAP.md").read_text(encoding="utf-8")
    assert "releases/download/v4.0.0/fractalpus-4.0.0-py3-none-any.whl" in caps
    assert "releases/download/v3.9.0/" not in caps
    assert "Autonomous Multi-Repo Federation" not in caps
    assert "`fractalpus mcp serve`" in caps
    assert "`fractalpus peer-review run --scope pr`" in caps
    assert "fractalpus/autopilot/daemon_supervisor.py" in caps
    assert "fractalpus/daemon_supervisor.py" not in caps

    parity_res = parity_mod.check_release_parity(iso, expected_version="4.0.0", strict=True)
    assert parity_res["exit_code"] == 0, parity_res["mismatches"]
    assert parity_res["advisories"] == []


def test_live_readme_stays_under_flagship_line_budget() -> None:
    readme_lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert len(readme_lines) <= MAX_FLAGSHIP_README_LINES, (
        f"README.md must stay <= {MAX_FLAGSHIP_README_LINES} lines, got {len(readme_lines)}"
    )
