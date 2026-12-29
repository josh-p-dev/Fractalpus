"""Behavioral SSOT tests for minimal-delta presets and living-docs drift checks.

Loads canonical values dynamically from ``fractalpus.config.json`` and
``scripts/config_loader.py`` (zero hardcoded model-slug literals) and tests
``scripts/sync_living_docs.py`` against both the live repo and isolated
``tmp_path`` copies.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
EXAMPLES_DIR = REPO_ROOT / "examples"
CANONICAL_CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"

PRESET_PATHS = sorted(EXAMPLES_DIR.glob("preset-*.json"))
assert PRESET_PATHS, f"Expected preset-*.json files under {EXAMPLES_DIR}"

BOILERPLATE_SECTIONS = (
    "github",
    "safety_rails",
    "topology",
    "paths",
    "planning",
    "chief_of_staff",
    "banned_models",
)
_EXCLUDED_BLOOD_DIRS = frozenset({"toolchain", "neg_compile_test", "negative_compile"})


def _load_script(name: str) -> ModuleType:
    key = f"_test_exorcise_ssot_{name}"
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


def _load_canonical_config() -> dict:
    return json.loads(CANONICAL_CONFIG_PATH.read_text(encoding="utf-8-sig"))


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
        Path("crates/fractalpus-ghost-hands/README.md"),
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

    for rel_dir in (
        "docs",
        "pcp",
        "skills",
        "scripts",
        "assets",
        "fractalpus/organ_probes",
        "fractalpus/commands",
    ):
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


# ---------------------------------------------------------------------------
# 1. Preset minimal-delta & invariant tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preset_path", PRESET_PATHS, ids=lambda p: p.name)
def test_preset_has_minimal_delta_structure(preset_path: Path) -> None:
    raw = json.loads(preset_path.read_text(encoding="utf-8-sig"))
    assert isinstance(raw, dict)
    for section in BOILERPLATE_SECTIONS:
        assert section not in raw, (
            f"{preset_path.name} duplicates boilerplate top-level section {section!r}"
        )


@pytest.mark.parametrize("preset_path", PRESET_PATHS, ids=lambda p: p.name)
def test_preset_deep_merge_preserves_invariants_and_validates(
    preset_path: Path, tmp_path: Path
) -> None:
    cfg_loader = _load_script("config_loader")
    canonical = _load_canonical_config()
    canonical_l0 = canonical["models"]["l0"]
    preset_raw = json.loads(preset_path.read_text(encoding="utf-8-sig"))
    preset_l0 = preset_raw["models"]["l0"]
    canonical_dict_sections = {k for k, v in canonical.items() if isinstance(v, dict)}
    canonical_bans = set(cfg_loader.CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS)

    merged_preset = cfg_loader.load_preset(
        preset_path, cwd=tmp_path, plugin_root=REPO_ROOT
    )
    merged_explicit = cfg_loader.load_config(
        cwd=tmp_path, plugin_root=REPO_ROOT, explicit_config_path=preset_path
    )

    for label, merged in (
        ("load_preset", merged_preset),
        ("load_config(explicit_config_path)", merged_explicit),
    ):
        univ_bans = set(merged["banned_models"]["universal_substrings"])
        missing = canonical_bans - univ_bans
        assert not missing, f"{label} on {preset_path.name} dropped bans: {sorted(missing)}"

        missing_sections = canonical_dict_sections - set(merged.keys())
        assert not missing_sections, (
            f"{label} on {preset_path.name} dropped sections: {sorted(missing_sections)}"
        )

        banned_preset_l0, reason = cfg_loader.is_model_banned(
            preset_l0, allow_l0=True, cfg=merged
        )
        assert not banned_preset_l0, (
            f"{label} on {preset_path.name} banned preset models.l0 ({reason})"
        )

        banned_canon_l0, canon_reason = cfg_loader.is_model_banned(
            canonical_l0, allow_l0=True, cfg=merged
        )
        assert not banned_canon_l0, (
            f"{label} on {preset_path.name} banned canonical models.l0 ({canon_reason})"
        )

        validation = cfg_loader.validate_effective_config(merged)
        assert validation["ok"], (
            f"{label} on {preset_path.name} failed validation: {validation['errors']}"
        )


def test_synthetic_preset_cannot_strip_canonical_universal_bans(tmp_path: Path) -> None:
    cfg_loader = _load_script("config_loader")
    canonical_bans = list(cfg_loader.CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS)
    canonical_bans_set = set(canonical_bans)

    for name, banned_override in (
        ("replace_empty", {"mode": "replace", "universal_substrings": []}),
        ("unban_canonical", {"unban_substrings": canonical_bans}),
    ):
        synth_path = tmp_path / f"preset-synthetic-{name}.json"
        synth_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "preset_name": f"synthetic-{name}",
                    "banned_models": banned_override,
                }
            ),
            encoding="utf-8",
        )
        for merged in (
            cfg_loader.load_preset(synth_path, cwd=tmp_path, plugin_root=REPO_ROOT),
            cfg_loader.load_config(
                cwd=tmp_path, plugin_root=REPO_ROOT, explicit_config_path=synth_path
            ),
        ):
            univ_bans = set(merged["banned_models"]["universal_substrings"])
            missing = canonical_bans_set - univ_bans
            assert not missing, f"{name} stripped canonical bans: {sorted(missing)}"


def test_load_preset_missing_path_raises_config_error(tmp_path: Path) -> None:
    cfg_loader = _load_script("config_loader")
    missing = tmp_path / "does-not-exist-preset.json"
    with pytest.raises(cfg_loader.ConfigError):
        cfg_loader.load_preset(missing, cwd=tmp_path, plugin_root=REPO_ROOT)


# ---------------------------------------------------------------------------
# 2. sync_living_docs.py live & simulated drift tests
# ---------------------------------------------------------------------------


def test_sync_living_docs_live_check_exits_zero(tmp_path: Path) -> None:
    """Verify sync_living_docs.py --write + --check round-trip idempotency in an isolated repo copy.

    Running --check directly against live origin/main breaks unrelated feature PRs whenever
    any PR adds a Python module (e.g. Core Python Modules 1015 -> 1016). Living-docs sync
    runs at release time, while this test verifies the generator/checker contract cleanly.
    """
    iso = _copy_isolated_live_repo(tmp_path, "iso_roundtrip")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    write_proc = subprocess.run(
        [sys.executable, "-B", "scripts/sync_living_docs.py", "--offline", "--write"],
        cwd=str(iso),
        env=env,
        capture_output=True,
        text=True,
    )
    assert write_proc.returncode == 0, (
        f"sync_living_docs.py --write failed (exit {write_proc.returncode}):\n"
        f"STDOUT:\n{write_proc.stdout}\nSTDERR:\n{write_proc.stderr}"
    )
    check_proc = subprocess.run(
        [sys.executable, "-B", "scripts/sync_living_docs.py", "--offline", "--check"],
        cwd=str(iso),
        env=env,
        capture_output=True,
        text=True,
    )
    assert check_proc.returncode == 0, (
        f"sync_living_docs.py --check failed after --write (exit {check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )


def test_discover_blood_crates_matches_actual_top_level_directories() -> None:
    sync_mod = _load_script("sync_living_docs")
    native_dir = REPO_ROOT / "fractalpus-native"
    expected = sorted(
        entry.name
        for entry in native_dir.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(".")
        and entry.name not in _EXCLUDED_BLOOD_DIRS
        and (entry / "package.blood").is_file()
    )
    assert sync_mod.discover_blood_crates(REPO_ROOT) == expected


def test_sync_living_docs_detects_simulated_stale_blood_crate_count(
    tmp_path: Path,
) -> None:
    sync_mod = _load_script("sync_living_docs")
    iso = _copy_isolated_live_repo(tmp_path, "iso_blood_drift")
    readme_path = iso / "README.md"
    readme = readme_path.read_text(encoding="utf-8")
    actual_count = len(sync_mod.discover_blood_crates(iso))
    stale_count = actual_count + 9
    needle = f"| **Native Blood Crates** | `{actual_count}` |"
    assert needle in readme
    readme_path.write_text(
        readme.replace(needle, f"| **Native Blood Crates** | `{stale_count}` |", 1),
        encoding="utf-8",
    )
    res = sync_mod.check_living_docs(iso)
    assert res["exit_code"] != 0


def test_sync_living_docs_detects_simulated_drifted_model_tier_claim(
    tmp_path: Path,
) -> None:
    sync_mod = _load_script("sync_living_docs")
    iso = _copy_isolated_live_repo(tmp_path, "iso_model_drift")
    canonical = _load_canonical_config()
    l0_slug = canonical["models"]["l0"]
    readme_path = iso / "README.md"
    readme = readme_path.read_text(encoding="utf-8")
    start_marker = "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:START -->"
    end_marker = "<!-- FRACTALPUS:AUTOGEN:README_LIVE_METRICS:END -->"
    assert start_marker in readme and end_marker in readme
    pattern = re.compile(
        rf"({re.escape(start_marker)}.*?){re.escape(l0_slug)}(.*?{re.escape(end_marker)})",
        re.DOTALL,
    )
    drifted, count = pattern.subn(r"\1drifted-model-tier-placeholder\2", readme, count=1)
    assert count == 1, f"Expected canonical models.l0 inside {start_marker}"
    readme_path.write_text(drifted, encoding="utf-8")
    res = sync_mod.check_living_docs(iso)
    assert res["exit_code"] != 0


@pytest.mark.parametrize("rel_doc", ("README.md", "docs/ARCHITECTURE.md"))
def test_sync_living_docs_detects_injected_zero_rust_claim(
    tmp_path: Path, rel_doc: str
) -> None:
    """Semantic zero-Rust claims are gated by S1 Jev (jev_s1.contradicts_3substrate_architecture)."""
    sync_mod = _load_script("sync_living_docs")
    iso = _copy_isolated_live_repo(tmp_path, f"iso_zero_rust_{rel_doc.replace('/', '_')}")
    doc_path = iso / rel_doc
    original = doc_path.read_text(encoding="utf-8")
    doc_path.write_text(
        original + "\nSimulated drift claim: zero-Rust architecture.\n",
        encoding="utf-8",
    )

    def _mock_jev_pack(state, questions, **_kwargs):
        is_target = isinstance(state, dict) and state.get("doc_path") == rel_doc
        return {
            "call_id": "test-jev-zero-rust",
            "answers": {
                "contradicts_hosted_jev_truth": 0.02,
                "contradicts_3substrate_architecture": 0.95 if is_target else 0.02,
                "contradicts_version_or_roadmap_facts": 0.02,
                "has_stale_or_fabricated_claims": 0.05,
            },
        }

    res = sync_mod.sync_living_docs(iso, write=False, ask_pack_fn=_mock_jev_pack)
    assert res["exit_code"] != 0
    labels = {m["label"] for m in res["mismatches"]}
    assert "jev_s1.contradicts_3substrate_architecture" in labels, f"Unexpected labels: {labels}"
