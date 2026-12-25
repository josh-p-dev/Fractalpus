"""Lockstep parity & migration tests for AGENTS.project.md.tmpl and scripts/migrations.py."""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TEMPLATE_PATH = REPO_ROOT / "templates" / "AGENTS.project.md.tmpl"
DEFAULT_CONFIG_PATH = REPO_ROOT / "fractalpus.config.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import migrations  # noqa: E402

REQUIRED_V3_TERMS: tuple[str, ...] = (
    "L0 -> L1 -> L2 -> Mode A L3",
    "Adaptive Topology",
    "fractalpus bus launch-sniper",
    "fractalpus status",
    "fractalpus doctor",
    "fractalpus capabilities --verify-live",
    "fractalpus rsi",
)

FORBIDDEN_STALE_V2_TERMS: tuple[str, ...] = (
    "dispatching L2/worker lanes",
    "Feature coordinator / reviewer driving scoped branches to merged PRs",
)

UNICODE_CUSTOM_RULES = (
    "## 3. Project-Specific Rules\n"
    "- Always run `pytest -q` before opening a PR.\n"
    "- Custom unicode preserved verbatim: α -> β | ✓ box: ┌─┐\n"
    "- Keep API latency under 50ms p99. 🚀\n"
)


def _load_default_config() -> dict[str, Any]:
    return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


def _render_template_with_cfg(cfg: dict[str, Any], project_name: str = "LockstepApp") -> str:
    models = cfg["models"]
    rendered = TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "{{PROJECT_NAME}}": project_name,
        "{{MODEL_L0}}": str(models["l0"]),
        "{{MODEL_L1}}": str(models["l1"]),
        "{{MODEL_L2}}": str(models["l2"]),
        "{{MODEL_WORKER}}": str(models["worker"]),
    }
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    return rendered


def _extract_managed_block(text: str) -> str:
    start = migrations.AGENTS_MANAGED_START
    end = migrations.AGENTS_MANAGED_END
    start_idx = text.index(start)
    end_idx = text.index(end)
    assert start_idx < end_idx, "MANAGED END marker appears before START marker"
    return text[start_idx : end_idx + len(end)]


def _run_cli(
    *args: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _transform_to_markerless_v1_shape(rendered_agents_md: str, custom_rules: str) -> str:
    """Mirror the markerless header transformation used by upgrade tests."""
    head, _sep, _tail = rendered_agents_md.partition("## 3. Project-Specific Rules")
    head = (
        head.replace(f"{migrations.AGENTS_MANAGED_START}\n", "")
        .replace(f"{migrations.AGENTS_MANAGED_END}\n", "")
        .replace("### Model Tiers & Org Routing", "## 1. Model Tiers & Org Routing")
        .replace("### Core Engineering Laws", "## 2. Core Engineering Laws")
    )
    head = re.sub(
        r"(- \*\*Workers \(`[^`\n]*`\):\*\* [^\n]+\n).*?(## 2\. Core Engineering Laws\n)",
        r"\1\n\2",
        head,
        flags=re.DOTALL,
    )
    return head + custom_rules


def test_template_and_migrations_managed_block_byte_lockstep() -> None:
    default_cfg = _load_default_config()
    rendered_template = _render_template_with_cfg(default_cfg, project_name="LockstepApp")
    template_block = _extract_managed_block(rendered_template)
    migration_block = migrations.render_managed_agents_block(default_cfg, plugin_root=REPO_ROOT)

    assert template_block == migration_block


def test_v3_cartridge_terms_present_and_stale_v2_terms_absent() -> None:
    default_cfg = _load_default_config()
    rendered_template = _render_template_with_cfg(default_cfg, project_name="TermsApp")
    migration_block = migrations.render_managed_agents_block(default_cfg, plugin_root=REPO_ROOT)

    for label, text in (("template", rendered_template), ("migrations", migration_block)):
        for term in REQUIRED_V3_TERMS:
            assert term in text, f"Missing required v3.0.0+ term {term!r} in {label}"
        for stale in FORBIDDEN_STALE_V2_TERMS:
            assert stale not in text, f"Found stale v2.x wording {stale!r} in {label}"


def test_init_and_auto_have_zero_unrendered_placeholders_and_zero_upgrade_drift(
    tmp_path: Path,
) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    mode = "junction" if os.name == "nt" else "symlink"
    install_proc = _run_cli("install", "--mode", mode, "--target", str(plugins_dir / "fractalpus"))
    assert install_proc.returncode == 0, install_proc.stdout + install_proc.stderr

    # 1. Standard init
    repo_std = tmp_path / "std_repo"
    init_std = _run_cli("init", str(repo_std), "--project", "TestApp")
    assert init_std.returncode == 0, init_std.stdout + init_std.stderr
    agents_std = (repo_std / "AGENTS.md").read_text(encoding="utf-8")
    assert "{{" not in agents_std
    assert migrations.AGENTS_MANAGED_START in agents_std
    assert migrations.AGENTS_MANAGED_END in agents_std

    upg_std = _run_cli(
        "upgrade",
        "--repo",
        str(repo_std),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--json",
    )
    assert upg_std.returncode == 0, upg_std.stdout + upg_std.stderr
    data_std = json.loads(upg_std.stdout)
    assert data_std["agents_md"]["changed"] is False
    assert data_std["agents_md"]["status"] == "unchanged"
    if "drift_actions" in data_std:
        assert data_std["drift_actions"] == []
    assert not any("AGENTS.md" in act for act in data_std.get("actions", []))

    # 2. Init with --auto
    repo_auto = tmp_path / "auto_repo"
    repo_auto.mkdir()
    (repo_auto / "pyproject.toml").write_text(
        '[project]\nname = "autoapp"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    init_auto = _run_cli("init", str(repo_auto), "--project", "AutoApp", "--auto")
    assert init_auto.returncode == 0, init_auto.stdout + init_auto.stderr
    agents_auto = (repo_auto / "AGENTS.md").read_text(encoding="utf-8")
    assert "{{" not in agents_auto
    assert migrations.AGENTS_MANAGED_START in agents_auto
    assert migrations.AGENTS_MANAGED_END in agents_auto

    upg_auto = _run_cli(
        "upgrade",
        "--repo",
        str(repo_auto),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--json",
    )
    assert upg_auto.returncode == 0, upg_auto.stdout + upg_auto.stderr
    data_auto = json.loads(upg_auto.stdout)
    assert data_auto["agents_md"]["changed"] is False
    assert data_auto["agents_md"]["status"] == "unchanged"
    if "drift_actions" in data_auto:
        assert data_auto["drift_actions"] == []
    assert not any("AGENTS.md" in act for act in data_auto.get("actions", []))


def test_migrate_agents_md_idempotent_and_preserves_unicode_rules_on_tier_update(
    tmp_path: Path,
) -> None:
    cfg = copy.deepcopy(_load_default_config())
    repo = tmp_path / "idempotent_repo"
    repo.mkdir()
    agents_path = repo / "AGENTS.md"

    rendered = _render_template_with_cfg(cfg, project_name="UnicodeApp")
    head, _sep, _tail = rendered.partition("## 3. Project-Specific Rules")
    agents_path.write_text(head + UNICODE_CUSTOM_RULES, encoding="utf-8")

    # Repeated calls on up-to-date managed block are strictly idempotent
    r1 = migrations.migrate_agents_md(repo, REPO_ROOT, cfg)
    assert r1["status"] == "unchanged"
    assert r1["changed"] is False
    assert r1["mode"] == "markers_present"

    r2 = migrations.migrate_agents_md(repo, REPO_ROOT, cfg)
    assert r2["status"] == "unchanged"
    assert r2["changed"] is False
    assert agents_path.read_text(encoding="utf-8").endswith(UNICODE_CUSTOM_RULES)

    # Updating models.l1 changes ONLY the managed block and keeps unicode rules verbatim
    updated_cfg = copy.deepcopy(cfg)
    updated_cfg["models"]["l1"] = "gemini-4-custom-l1"
    r3 = migrations.migrate_agents_md(repo, REPO_ROOT, updated_cfg)
    assert r3["status"] == "updated"
    assert r3["changed"] is True
    assert r3["mode"] == "markers_present"

    after_update = agents_path.read_text(encoding="utf-8")
    assert "gemini-4-custom-l1" in after_update
    assert after_update.endswith(UNICODE_CUSTOM_RULES)

    # Immediately following call with updated config is unchanged again
    r4 = migrations.migrate_agents_md(repo, REPO_ROOT, updated_cfg)
    assert r4["status"] == "unchanged"
    assert r4["changed"] is False


def test_migrate_agents_md_wraps_genuine_v1_header_and_upgrades_to_v3(tmp_path: Path) -> None:
    cfg = copy.deepcopy(_load_default_config())
    repo = tmp_path / "genuine_v1_repo"
    repo.mkdir()
    agents_path = repo / "AGENTS.md"

    genuine_v1 = (
        "# LegacyV1App — Project Cartridge (`AGENTS.md`)\n\n"
        "> **Layer 1 Org OS:** Powered by **Fractalpus** (`fractalpus.config.json` + `.ops/fractalpus.json`).\n"
        "> **Live State:** Read `.ops/CURRENT.md` and `.ops/MISSION.json` at session start before editing or dispatching work.\n\n"
        "## 1. Model Tiers & Org Routing\n"
        "Model tiers and banned models are configured in **one place**: `.ops/fractalpus.json` (overriding the plugin default `fractalpus.config.json`).\n"
        "Update tiers in one command:\n"
        "```bash\n"
        "fractalpus models set --l0 <model> --l1 <model> --l2 <model> --worker <model>\n"
        "```\n"
        "- **L0 (`gemini-4-carbon-high`):** Portfolio strategy, ground-truth checks, and cross-shift coordination.\n"
        "- **L1 (`gemini-4-neon-medium`):** Domain lead owning a coherent workstream and dispatching L2/worker lanes.\n"
        "- **L2 (`gemini-helium-medium`):** Feature coordinator / reviewer driving scoped branches to merged PRs.\n"
        "- **Workers (`gemini-helium-low`):** Disjoint file authors, investigators, and verifiers.\n\n"
        "## 2. Core Engineering Laws\n"
        "- **Honesty Ladder:** Never conflate *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live*. Attach command receipts to every claim.\n"
        "- **Small Real PRs:** Land changes on feature branches -> open PR -> independent review -> merge -> fast-forward `main`. Never force-push or bypass hooks.\n"
        "- **Disjoint Ownership:** One writer per file. Parallel workers share a workspace only on strictly disjoint file sets.\n"
        "- **Zero Secrets:** Never commit API keys, tokens, private credentials, or machine-local usernames/paths.\n\n"
        + UNICODE_CUSTOM_RULES
    )
    agents_path.write_text(genuine_v1, encoding="utf-8")

    res = migrations.migrate_agents_md(repo, REPO_ROOT, cfg)
    assert res["status"] == "updated"
    assert res["changed"] is True
    assert res["mode"] == "wrapped_v1_header"

    after = agents_path.read_text(encoding="utf-8")
    assert after.startswith("# LegacyV1App — Project Cartridge (`AGENTS.md`)\n\n")
    assert migrations.AGENTS_MANAGED_START in after
    assert migrations.AGENTS_MANAGED_END in after
    assert after.endswith(UNICODE_CUSTOM_RULES)

    for term in REQUIRED_V3_TERMS:
        assert term in after, f"Upgraded v1.0 block missing v3.0.0+ term {term!r}"
    for stale in FORBIDDEN_STALE_V2_TERMS:
        assert stale not in after, f"Upgraded v1.0 block still contains stale term {stale!r}"


def test_migrate_agents_md_wraps_transformed_v3_markerless_header(tmp_path: Path) -> None:
    cfg = copy.deepcopy(_load_default_config())
    repo = tmp_path / "transformed_v3_repo"
    repo.mkdir()
    agents_path = repo / "AGENTS.md"

    rendered = _render_template_with_cfg(cfg, project_name="TransformedApp")
    transformed = _transform_to_markerless_v1_shape(rendered, UNICODE_CUSTOM_RULES)
    agents_path.write_text(transformed, encoding="utf-8")

    res = migrations.migrate_agents_md(repo, REPO_ROOT, cfg)
    assert res["status"] == "updated"
    assert res["changed"] is True
    assert res["mode"] == "wrapped_v1_header"

    after = agents_path.read_text(encoding="utf-8")
    assert after.startswith("# TransformedApp — Project Cartridge (`AGENTS.md`)\n\n")
    assert migrations.AGENTS_MANAGED_START in after
    assert migrations.AGENTS_MANAGED_END in after
    assert after.endswith(UNICODE_CUSTOM_RULES)


def test_migrate_agents_md_prepends_arbitrary_custom_file_verbatim(tmp_path: Path) -> None:
    cfg = copy.deepcopy(_load_default_config())
    repo = tmp_path / "custom_repo"
    repo.mkdir()
    agents_path = repo / "AGENTS.md"

    custom_doc = (
        "# Bespoke Repo Guide\n\n"
        "Non-boilerplate instructions with custom unicode: α -> β.\n"
        "- Do not rewrite this section.\n"
    )
    agents_path.write_text(custom_doc, encoding="utf-8")

    res = migrations.migrate_agents_md(repo, REPO_ROOT, cfg)
    assert res["status"] == "updated"
    assert res["changed"] is True
    assert res["mode"] == "prepended_existing"

    after = agents_path.read_text(encoding="utf-8")
    assert after.startswith(migrations.AGENTS_MANAGED_START)
    assert migrations.AGENTS_MANAGED_END in after
    assert after.endswith(f"\n\n{custom_doc}")


def test_render_managed_agents_block_github_board_optional_line() -> None:
    cfg_empty = copy.deepcopy(_load_default_config())
    cfg_empty["github"]["repo"] = ""
    block_empty = migrations.render_managed_agents_block(cfg_empty, plugin_root=REPO_ROOT)
    assert "**GitHub Board:**" not in block_empty

    cfg_set = copy.deepcopy(_load_default_config())
    cfg_set["github"]["repo"] = "acme/widget-service"
    block_set = migrations.render_managed_agents_block(cfg_set, plugin_root=REPO_ROOT)
    assert "- **GitHub Board:** `acme/widget-service`" in block_set
