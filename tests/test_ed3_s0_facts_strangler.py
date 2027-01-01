"""Behavioral and adversarial tests for ED-3 #8729 Strangler-Fig extraction.

Covers ``fractalpus/docs_sync/s0_fact_extractors.py`` and its re-exports in
``fractalpus/docs_sync/s0_facts.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.docs_sync import s0_fact_extractors, s0_facts

REPO_ROOT = Path(__file__).resolve().parent.parent

_MOVED_SYMBOLS = (
    "DEFAULT_REPO_SLUG",
    "DEFAULT_ROLE_COUNT",
    "DEFAULT_LEVEL_COUNT",
    "DEFAULT_SKILL_COUNT",
    "DEFAULT_SCRIPT_COUNT",
    "FileSignatureCache",
    "clear_fact_extractor_cache",
    "get_fact_extractor_cache_stats",
    "_normalize_newlines",
    "_normalize_version",
    "_sanitize_single_line",
    "_load_module_from_file",
    "_parse_pyproject_version_fallback",
    "_read_pyproject_version",
    "_extract_cli_subcommands_ast",
    "_extract_command_cell_subcommands_ast",
    "_extract_cli_cell_register_parser_subcommands_ast",
    "discover_top_level_cli_commands",
    "_extract_primary_cli_domains_ast",
    "discover_primary_cli_domains",
    "_detect_cli_count_from_docs",
    "_collect_core_roles",
    "_collect_levels",
    "_skill_disables_slash_command",
    "_collect_skills",
    "_collect_user_invocable_skills",
    "_collect_script_count",
    "_collect_fractalpus_py_modules_count",
    "discover_blood_crates",
    "_collect_blood_crates",
    "_read_config_defaults",
    "_read_repo_slug",
    "_parse_changelog_highlights",
)


def _bump_mtime(path: Path, delta_ns: int = 10_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


def test_reexport_identity_parity() -> None:
    for name in _MOVED_SYMBOLS:
        assert hasattr(s0_fact_extractors, name), f"Missing {name} in s0_fact_extractors"
        assert hasattr(s0_facts, name), f"Missing re-export {name} in s0_facts"
        assert getattr(s0_facts, name) is getattr(s0_fact_extractors, name)


def test_zero_circular_import_standalone() -> None:
    code = (
        "import importlib.util, sys; "
        "spec = importlib.util.spec_from_file_location("
        "'_standalone_s0_fact_extractors', "
        "'fractalpus/docs_sync/s0_fact_extractors.py'); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert 'fractalpus.docs_sync.s0_facts' not in sys.modules; "
        "assert callable(mod.discover_top_level_cli_commands)"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_cache_hit_and_invalidation_on_file_modify(tmp_path: Path) -> None:
    s0_fact_extractors.clear_fact_extractor_cache()
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "demo"\nversion = "1.0.0"\n', encoding="utf-8")

    v1 = s0_fact_extractors._read_pyproject_version(tmp_path)
    assert v1 == "1.0.0"
    assert s0_fact_extractors.get_fact_extractor_cache_stats() == {
        "hits": 0,
        "misses": 1,
        "entries": 1,
    }

    v1_cached = s0_fact_extractors._read_pyproject_version(tmp_path)
    assert v1_cached == "1.0.0"
    assert s0_fact_extractors.get_fact_extractor_cache_stats()["hits"] == 1

    pyproject.write_text('[project]\nname = "demo"\nversion = "1.2.3"\n', encoding="utf-8")
    _bump_mtime(pyproject)
    v2 = s0_fact_extractors._read_pyproject_version(tmp_path)
    assert v2 == "1.2.3"
    assert s0_fact_extractors.get_fact_extractor_cache_stats()["misses"] == 2


def test_cache_invalidation_on_directory_add_and_remove(tmp_path: Path) -> None:
    s0_fact_extractors.clear_fact_extractor_cache()
    skills_dir = tmp_path / "skills"
    alpha = skills_dir / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "SKILL.md").write_text("---\nname: alpha\n---\n", encoding="utf-8")

    names_1, count_1 = s0_fact_extractors._collect_skills(tmp_path)
    assert (names_1, count_1) == (["alpha"], 1)

    names_1_hit, count_1_hit = s0_fact_extractors._collect_skills(tmp_path)
    assert (names_1_hit, count_1_hit) == (["alpha"], 1)
    assert s0_fact_extractors.get_fact_extractor_cache_stats()["hits"] == 1

    beta = skills_dir / "beta"
    beta.mkdir(parents=True)
    (beta / "SKILL.md").write_text("---\nname: beta\n---\n", encoding="utf-8")

    names_2, count_2 = s0_fact_extractors._collect_skills(tmp_path)
    assert (names_2, count_2) == (["alpha", "beta"], 2)

    (alpha / "SKILL.md").unlink()
    names_3, count_3 = s0_fact_extractors._collect_skills(tmp_path)
    assert (names_3, count_3) == (["beta"], 1)


def test_cache_returns_defensive_copy(tmp_path: Path) -> None:
    s0_fact_extractors.clear_fact_extractor_cache()
    cfg = tmp_path / "fractalpus.config.json"
    cfg.write_text(json.dumps({"models": {"l0": "model-a"}}), encoding="utf-8")

    first = s0_fact_extractors._read_config_defaults(tmp_path)
    assert first["models"]["l0"] == "model-a"
    first["models"]["l0"] = "mutated-by-caller"

    second = s0_fact_extractors._read_config_defaults(tmp_path)
    assert second["models"]["l0"] == "model-a"


def test_cold_vs_warm_collect_canonical_facts_identical() -> None:
    s0_fact_extractors.clear_fact_extractor_cache()
    cold = s0_facts.collect_canonical_facts(REPO_ROOT)
    warm = s0_facts.collect_canonical_facts(REPO_ROOT)
    assert json.dumps(cold, sort_keys=True) == json.dumps(warm, sort_keys=True)
    assert s0_fact_extractors.get_fact_extractor_cache_stats()["hits"] > 0


def test_real_repo_smoke_extractors() -> None:
    cmds = s0_fact_extractors.discover_top_level_cli_commands(REPO_ROOT)
    domains = s0_fact_extractors.discover_primary_cli_domains(REPO_ROOT)
    skills, skill_count = s0_fact_extractors._collect_skills(REPO_ROOT)
    version = s0_fact_extractors._read_pyproject_version(REPO_ROOT)
    cfg = s0_fact_extractors._read_config_defaults(REPO_ROOT)

    assert cmds == sorted(set(cmds)) and len(cmds) > 0
    assert domains == sorted(set(domains)) and len(domains) > 0
    assert skills == sorted(set(skills)) and skill_count == len(skills) and skill_count > 0
    assert "." in version
    assert isinstance(cfg, dict) and "models" in cfg


def test_s0_facts_shrunk_below_original_loc() -> None:
    s0_facts_path = REPO_ROOT / "fractalpus" / "docs_sync" / "s0_facts.py"
    loc = len(s0_facts_path.read_text(encoding="utf-8").splitlines())
    assert loc < 2791, f"Expected s0_facts.py to shrink below 2791 LOC, got {loc}"
