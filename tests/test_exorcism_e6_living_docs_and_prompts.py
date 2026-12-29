"""Behavioral and Bucket-A safety tests for Exorcism E6 (living docs & prompts)."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

from fractalpus.vitals.common import SEMVER_3_0_0

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module(name: str, rel_path: str) -> ModuleType:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _read_text(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. README.md product clarity & release metadata invariants
# ---------------------------------------------------------------------------


def test_readme_clarity_and_release_metadata() -> None:
    text = _read_text("README.md")
    assert "40,000x" not in text
    assert not re.search(r"sniper_max_files\s*[:=]\s*10\b", text)
    # No embedded multi-version changelog headings inside README.md
    assert not re.search(r"^##\s+\[?\d+\.\d+\.\d+\]?", text, re.MULTILINE)
    # Preserves release version badge & pinned wheel download URL
    assert re.search(r'img\s+alt="Version:\s*\d+\.\d+\.\d+"', text)
    assert re.search(
        r"releases/download/v\d+\.\d+\.\d+/fractalpus-\d+\.\d+\.\d+-py3-none-any\.whl",
        text,
    )


# ---------------------------------------------------------------------------
# 2. docs/GHOST-HANDS.md hype removal & Bucket A invariants
# ---------------------------------------------------------------------------


def test_ghost_hands_cul_no_hype_and_bucket_a_preserved() -> None:
    text = _read_text("docs/GHOST-HANDS.md")
    assert "40,000x" not in text
    assert "CAPTCHA" in text
    assert "[UNTRUSTED_WEB_CONTENT]" in text
    assert ".ops/ghost_hands_kill_switch" in text
    assert "127.0.0.1" in text or "loopback" in text.lower()
    assert "Hard Privacy Rail" in text


# ---------------------------------------------------------------------------
# 3. Bucket A protected sections across rules, skills, and CONTRIBUTING.md
# ---------------------------------------------------------------------------


def test_bucket_a_protected_sections_preserved() -> None:
    agents = _read_text("rules/AGENTS.md")
    assert "## 4. Hard Safety Rails" in agents
    assert "safety_rails.forbidden_path_patterns" in agents
    assert "git pull --ff-only origin main" in agents
    assert "git worktree remove" in agents
    assert "billable cloud spend" in agents

    cul_skill = _read_text("skills/ghost-hands/SKILL.md")
    assert "TIER_B_HUMAN_CONFIRM" in cul_skill
    assert "BLOCKED_SSRF" in cul_skill
    assert "BLOCKED_ROBOTS" in cul_skill
    assert "BLOCKED_BY_CAPTCHA" in cul_skill
    assert "[UNTRUSTED_WEB_CONTENT]" in cul_skill
    assert ".ops/ghost_hands_kill_switch" in cul_skill
    assert "SendInput" in cul_skill

    exorcise_skill = _read_text("skills/exorcise/SKILL.md")
    assert "Bucket A" in exorcise_skill
    assert "Fail-Closed" in exorcise_skill or "fail-closed" in exorcise_skill.lower()

    contributing = _read_text("CONTRIBUTING.md")
    assert "CODEOWNERS" in contributing
    assert "fork" in contributing.lower()


# ---------------------------------------------------------------------------
# 4. Prompt/Skill/PCP/CONTRIBUTING SSOT fixes + Push-Don't-Poll mandate
# ---------------------------------------------------------------------------


def test_push_dont_poll_mandate_in_rules_and_pcp() -> None:
    for rel_path in (
        "rules/AGENTS.md",
        "pcp/base.md",
        "pcp/levels/l0.md",
        "pcp/levels/l1.md",
        "pcp/levels/l2.md",
    ):
        text = _read_text(rel_path)
        assert "bus watch --interval" not in text, f"Found polling dogma in {rel_path}"


def test_prompt_skill_ssot_invariants() -> None:
    agents = _read_text("rules/AGENTS.md")
    assert not re.search(r"sniper_max_files\s*[:=]\s*10\b", agents)
    assert "< 30 steps/wave" not in agents

    # rules/AGENTS.md slash commands autogen block lists only user-invocable skills
    # (skills without `disable-slash-command: true` in YAML frontmatter).
    discovered_skills = sorted(
        p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md")
    )
    assert discovered_skills, "Expected bundled skills on disk"
    user_invocable: list[str] = []
    hidden_skills: list[str] = []
    for name in discovered_skills:
        skill_text = (REPO_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        fm_m = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", skill_text, re.DOTALL)
        is_hidden = bool(
            fm_m
            and re.search(
                r"^disable-slash-command\s*:\s*['\"]?(?:true|yes|on|1)['\"]?\s*(?:#.*)?$",
                fm_m.group(1),
                re.MULTILINE | re.IGNORECASE,
            )
        )
        if is_hidden:
            hidden_skills.append(name)
        else:
            user_invocable.append(name)

    m = re.search(
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:START\s*-->(.*?)"
        r"<!--\s*FRACTALPUS:AUTOGEN:SLASH_COMMANDS:END\s*-->",
        agents,
        re.DOTALL,
    )
    assert m is not None, "Missing SLASH_COMMANDS autogen block in rules/AGENTS.md"
    slash_block = m.group(1)
    for skill_name in user_invocable:
        assert f"`/{skill_name}`" in slash_block, (
            f"User-invocable skill /{skill_name} missing from rules/AGENTS.md slash commands"
        )
    for hidden_name in hidden_skills:
        assert f"`/{hidden_name}`" not in slash_block, (
            f"Hidden skill /{hidden_name} leaked into rules/AGENTS.md slash commands"
        )

    peer_reviewer = _read_text("skills/peer-reviewer/SKILL.md")
    assert "peer_reviewers" in peer_reviewer
    assert '"codex"' in peer_reviewer or "codex" in peer_reviewer
    assert '"claude_code"' in peer_reviewer or "claude_code" in peer_reviewer

    shift_handoff = _read_text("skills/shift-handoff/SKILL.md")
    assert "160/280" not in shift_handoff

    contributing = _read_text("CONTRIBUTING.md")
    assert "v1.11.0" not in contributing
    assert "Wave 7" not in contributing

    cul_skill = _read_text("skills/ghost-hands/SKILL.md")
    assert f"v{SEMVER_3_0_0}" not in cul_skill
    assert "8-32 tabs" not in cul_skill


# ---------------------------------------------------------------------------
# 5. scripts/sync_living_docs.py v2 behavioral tests
# ---------------------------------------------------------------------------


def test_sync_living_docs_dynamic_discovery_and_idempotency(tmp_path: Path) -> None:
    sync_mod = _load_script_module("sync_living_docs_e6", "scripts/sync_living_docs.py")

    # Dynamic discovery on real repo
    facts = sync_mod.collect_canonical_facts(REPO_ROOT)
    assert facts["cli_count"] > 0
    assert facts["skill_count"] == len(list((REPO_ROOT / "skills").glob("*/SKILL.md")))

    # Primary CLI domains hook + fallback behavior
    domains_repo = sync_mod.discover_primary_cli_domains(REPO_ROOT)
    assert isinstance(domains_repo, list)
    assert domains_repo, "Primary CLI domains on repo should be non-empty"
    assert sync_mod.discover_primary_cli_domains(tmp_path) == []

    router_dir = tmp_path / "fractalpus" / "commands"
    router_dir.mkdir(parents=True)
    (router_dir / "domain_router.py").write_text(
        'def get_primary_cli_domains():\n    return ["alpha", "beta", "gamma"]\n',
        encoding="utf-8",
    )
    domains_hook = sync_mod.discover_primary_cli_domains(tmp_path)
    assert domains_hook == ["alpha", "beta", "gamma"]

    # Config defaults generation reads live fractalpus.config.json
    cfg = json.loads(_read_text("fractalpus.config.json"))
    cfg_defaults = sync_mod._read_config_defaults(REPO_ROOT)
    expected_sniper = cfg.get("topology", {}).get("sniper_max_files", cfg_defaults["sniper_max_files"])
    assert cfg_defaults["sniper_max_files"] == expected_sniper
    rendered = sync_mod._render_config_defaults(facts)
    assert str(expected_sniper) in rendered

    # Idempotency & fail-closed drift detection on an isolated fixture copy
    # (decoupled from untracked .ops/ runtime state and sibling feature-branch module counts)
    iso_repo = tmp_path / "isolated_living_docs_repo"
    iso_repo.mkdir()
    manifest_rel = Path("docs") / "LIVING_DOCS_MANIFEST.json"
    manifest_data = json.loads((REPO_ROOT / manifest_rel).read_text(encoding="utf-8"))
    files_to_copy: list[Path] = [
        Path("pyproject.toml"),
        Path("plugin.json"),
        Path("fractalpus.config.json"),
        Path("CHANGELOG.md"),
        manifest_rel,
        *(Path(entry["path"]) for entry in manifest_data.get("docs", []) if isinstance(entry, dict) and entry.get("path")),
        *(p.relative_to(REPO_ROOT) for p in (REPO_ROOT / "skills").glob("*/SKILL.md")),
        *(p.relative_to(REPO_ROOT) for p in (REPO_ROOT / "pcp").rglob("*.md")),
    ]
    for rel in files_to_copy:
        src_file = REPO_ROOT / rel
        if src_file.is_file():
            dst_file = iso_repo / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.write_bytes(src_file.read_bytes())

    cli_script = iso_repo / "scripts" / "fractalpus_cli.py"
    cli_script.parent.mkdir(parents=True, exist_ok=True)
    cli_script.write_text(
        "import argparse\n\n"
        "def build_parser():\n"
        "    parser = argparse.ArgumentParser(prog='fractalpus')\n"
        "    sub = parser.add_subparsers(dest='command')\n"
        "    sub.add_parser('status')\n"
        "    sub.add_parser('doctor')\n"
        "    return parser\n",
        encoding="utf-8",
    )

    first_write = sync_mod.sync_living_docs(iso_repo, write=True)
    assert first_write["status"] == "ok", first_write["mismatches"]
    assert first_write["exit_code"] == 0
    assert first_write["mismatches"] == []

    check_report = sync_mod.check_living_docs(iso_repo)
    assert check_report["status"] == "ok", check_report["mismatches"]
    assert check_report["exit_code"] == 0
    assert check_report["mismatches"] == []

    second_write = sync_mod.sync_living_docs(iso_repo, write=True)
    assert second_write["status"] == "ok", second_write["mismatches"]
    assert second_write["updated_files"] == []
    assert second_write["mismatches"] == []

    # Mutate an autogen block in llms.txt and verify fail-closed drift detection
    llms_path = iso_repo / "llms.txt"
    drifted_llms = re.sub(
        r"(<!--\s*FRACTALPUS:AUTOGEN:START\s*-->)(.*?)(<!--\s*FRACTALPUS:AUTOGEN:END\s*-->)",
        r"\1\nintentionally drifted snapshot\n\3",
        llms_path.read_text(encoding="utf-8"),
        count=1,
        flags=re.DOTALL,
    )
    llms_path.write_text(drifted_llms, encoding="utf-8", newline="\n")
    drift_report = sync_mod.check_living_docs(iso_repo)
    assert drift_report["status"] == "drift"
    assert drift_report["exit_code"] == 1
    assert any(m.get("file") == "llms.txt" for m in drift_report["mismatches"])


# ---------------------------------------------------------------------------
# 6. scripts/check_release_parity.py fail-closed drift guard tests
# ---------------------------------------------------------------------------


def _make_minimal_fixture_repo(tmp_path: Path, doc_body: str) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cli_dir = tmp_path / "fractalpus"
    cmd_dir = cli_dir / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    (cmd_dir / "status.py").write_text(
        'COMMAND = CommandSpec(name="status")\n',
        encoding="utf-8",
    )
    (cmd_dir / "doctor.py").write_text(
        'COMMAND = CommandSpec(name="doctor")\n',
        encoding="utf-8",
    )
    (cli_dir / "cli.py").write_text(
        'def build_parser():\n'
        '    subparsers.add_parser("status")\n'
        '    subparsers.add_parser("doctor")\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "3.8.2"\n',
        encoding="utf-8",
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "3.8.2"}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "fractalpus.config.json").write_text(
        json.dumps({"topology": {"sniper_max_files": 20}}) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [3.8.2] - 2026-04-01\n- Legacy gemini-2.5-pro note.\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text(
        '<img alt="Version: 3.8.2" />\n'
        "https://github.com/josh-p-dev/Fractalpus/releases/download/v3.8.2/"
        "fractalpus-3.8.2-py3-none-any.whl\n\n"
        f"{doc_body}\n",
        encoding="utf-8",
    )
    return tmp_path


def test_release_parity_drift_guards_fail_closed_and_avoid_false_positives(
    tmp_path: Path,
) -> None:
    parity_mod = _load_script_module(
        "check_release_parity_e6", "scripts/check_release_parity.py"
    )

    # 1. Contradictory CLI count fails closed
    repo_cli = _make_minimal_fixture_repo(
        tmp_path / "cli_drift",
        "Fractalpus exposes 62 top-level `fractalpus` commands.",
    )
    res_cli = parity_mod.check_release_parity(repo_cli)
    assert res_cli["exit_code"] == 1
    assert any("cli_count" in m["label"] for m in res_cli["mismatches"])

    # 2. Stale sniper_max_files: 10 fails closed
    repo_sniper = _make_minimal_fixture_repo(
        tmp_path / "sniper_drift",
        "Set `topology.sniper_max_files: 10` for fast lane.",
    )
    res_sniper = parity_mod.check_release_parity(repo_sniper)
    assert res_sniper["exit_code"] == 1
    assert any("sniper_max_files" in m["label"] for m in res_sniper["mismatches"])

    # 3. Outdated pre-Rev-40 default model recommendation outside autogen fails closed
    repo_model = _make_minimal_fixture_repo(
        tmp_path / "model_drift",
        "Default L1 model recommendation: `gemini-2.5-pro`.",
    )
    res_model = parity_mod.check_release_parity(repo_model)
    assert res_model["exit_code"] == 1
    assert any("stale_model" in m["label"] for m in res_model["mismatches"])

    # 4. No false positives on banned_models lists or CHANGELOG.md
    repo_clean = _make_minimal_fixture_repo(
        tmp_path / "clean_repo",
        "Always enforce `banned_models` (never use `claude-sonnet-4` or `gemini-hydrogen`).",
    )
    res_clean = parity_mod.check_release_parity(repo_clean)
    assert res_clean["exit_code"] == 0, f"Unexpected mismatches: {res_clean['mismatches']}"


# ---------------------------------------------------------------------------
# 7. docs/ reorganization behavioral invariants
# ---------------------------------------------------------------------------


def test_docs_reorganization_invariants() -> None:
    docs_root = REPO_ROOT / "docs"
    guide_files = [
        p for p in (docs_root / "guide").glob("*.md") if p.name.upper() != "README.MD"
    ]
    assert len(guide_files) >= 1, "Expected at least one guide in docs/guide/"
    assert (docs_root / "reference" / "README.md").is_file()
    assert (docs_root / "archive" / "research" / "README.md").is_file()
    assert (docs_root / "ghost-hands" / "Fractalpus-Ghost-Hands-Lab.html").is_file()

    root_files = [p.name for p in docs_root.iterdir() if p.is_file()]
    clutter = [
        name
        for name in root_files
        if re.match(r"^(?:W2[3-6]|wave\d+|alchemy_grid)", name, re.IGNORECASE)
    ]
    assert not clutter, f"Unexpected historical clutter at docs/ root: {clutter}"
