"""Wave 4 E2E tests for Epic #48: zero-drift onboarding, doc-sync parity, and wheel bundling.

Covers:
  - Issue #49: Mechanical doc-sync & CLI/role/skill/version parity gate (`scripts/check_public_hygiene.py`)
  - Issue #50: Zero-config GitHub remote auto-detection & merge precedence (`scripts/repo_profiler.py`, `scripts/fractalpus_cli.py`)
  - Issue #51: `release.yml`, `assets/logo.svg` wheel bundling, wheel-safe module loading & doc sync
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402
from scripts import fractalpus_cli  # noqa: E402
from scripts import repo_profiler  # noqa: E402

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

CORE_DOCS: tuple[str, ...] = ("README.md", "llms.txt", "docs/AGENT-SETUP.md")
CHANGELOG_DOC = "CHANGELOG.md"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_hygiene_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "check_public_hygiene.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _copy_manifest_repo(dest: Path) -> Path:
    """Copy minimal manifest/config/preset files (no docs/scripts/roles/skills)."""
    dest.mkdir(parents=True, exist_ok=True)
    for rel in (
        "plugin.json",
        "pyproject.toml",
        "fractalpus.config.schema.json",
        "fractalpus.config.json",
    ):
        shutil.copy2(REPO_ROOT / rel, dest / rel)
    examples_dest = dest / "examples"
    examples_dest.mkdir(parents=True, exist_ok=True)
    for preset in sorted((REPO_ROOT / "examples").glob("preset-*.json")):
        shutil.copy2(preset, examples_dest / preset.name)
    return dest


def _copy_doc_sync_repo(dest: Path) -> Path:
    """Copy manifests plus full doc-sync surface into a clean synthetic temp repo."""
    _copy_manifest_repo(dest)
    for rel in (
        "README.md",
        "llms.txt",
        "docs/AGENT-SETUP.md",
        "CHANGELOG.md",
        "scripts/fractalpus_cli.py",
        "scripts/pcp_engine.py",
        "scripts/org_bus.py",
    ):
        src = REPO_ROOT / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    roles_dest = dest / "pcp" / "roles"
    roles_dest.mkdir(parents=True, exist_ok=True)
    for role_md in sorted((REPO_ROOT / "pcp" / "roles").glob("*.md")):
        shutil.copy2(role_md, roles_dest / role_md.name)

    for skill_md in sorted((REPO_ROOT / "skills").glob("*/SKILL.md")):
        dst = dest / "skills" / skill_md.parent.name / "SKILL.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_md, dst)

    return dest


def _init_git_repo(repo_dir: Path, origin_url: str | None = None) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", str(repo_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    if origin_url is not None:
        subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "add", "origin", origin_url],
            capture_output=True,
            text=True,
            check=True,
        )
    return repo_dir


def _run_fractalpus_init(
    repo_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *extra_args: str,
) -> int:
    """Invoke `fractalpus init` in-process with isolated fleet registry."""
    fleet_registry = tmp_path / "isolated_fleet_repos.json"
    monkeypatch.setenv("FRACTALPUS_FLEET_REGISTRY", str(fleet_registry))
    return fractalpus_cli.main(["init", *extra_args, str(repo_dir)])


def _read_data_files(pyproject_path: Path) -> dict[str, list[str]]:
    text = pyproject_path.read_text(encoding="utf-8")
    if _tomllib is not None:
        raw = _tomllib.loads(text)["tool"]["setuptools"]["data-files"]
        return {str(k): [str(v) for v in vals] for k, vals in raw.items()}

    data_files: dict[str, list[str]] = {}
    in_section = False
    current_key: str | None = None
    buf = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == "[tool.setuptools.data-files]"
            continue
        if not in_section or not stripped or stripped.startswith("#"):
            continue
        if current_key is None:
            match = re.match(r'^"([^"]+)"\s*=\s*(.*)$', stripped)
            assert match, f"Unexpected line in [tool.setuptools.data-files]: {line!r}"
            current_key = match.group(1)
            buf = match.group(2)
        else:
            buf += " " + stripped
        if "]" in buf:
            data_files[current_key] = re.findall(r'"([^"]+)"', buf)
            current_key = None
            buf = ""
    assert current_key is None, f"Unterminated data-files entry for {current_key!r}"
    return data_files


# ---------------------------------------------------------------------------
# 1. Issue #49 — Mechanical Doc-Sync & CLI/Role/Skill/Version Parity Gate
# ---------------------------------------------------------------------------


def test_live_repo_doc_sync_parity_passes() -> None:
    report = check_public_hygiene.scan_repo(REPO_ROOT)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []

    doc_sync = report["doc_sync"]
    assert doc_sync["checked"] is True
    assert doc_sync["ok"] is True
    assert isinstance(doc_sync["cli_commands"], list) and len(doc_sync["cli_commands"]) >= 1, doc_sync["cli_commands"]
    assert isinstance(doc_sync["pcp_roles"], list) and len(doc_sync["pcp_roles"]) >= 1, doc_sync["pcp_roles"]
    disk_skills = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(disk_skills) >= 18 and "exorcise" in disk_skills, disk_skills
    assert doc_sync["skills"] == disk_skills, doc_sync["skills"]
    assert len(doc_sync["docs_checked"]) >= 1, doc_sync["docs_checked"]
    assert doc_sync["docs_checked"] == [*CORE_DOCS, CHANGELOG_DOC]


def test_cli_json_and_human_outputs_include_doc_sync() -> None:
    json_proc = _run_hygiene_cli("--repo", str(REPO_ROOT), "--json")
    assert json_proc.returncode == 0, json_proc.stdout + json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["ok"] is True
    assert "doc_sync" in payload
    assert payload["doc_sync"]["checked"] is True
    assert payload["doc_sync"]["ok"] is True
    assert isinstance(payload["doc_sync"]["cli_commands"], list) and len(payload["doc_sync"]["cli_commands"]) >= 1
    assert isinstance(payload["doc_sync"]["pcp_roles"], list) and len(payload["doc_sync"]["pcp_roles"]) >= 1
    disk_skills = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(disk_skills) >= 18 and "exorcise" in disk_skills, disk_skills
    assert payload["doc_sync"]["skills"] == disk_skills
    assert len(payload["doc_sync"]["docs_checked"]) >= 1
    assert payload["doc_sync"]["docs_checked"] == [*CORE_DOCS, CHANGELOG_DOC]

    human_proc = _run_hygiene_cli("--repo", str(REPO_ROOT))
    assert human_proc.returncode == 0, human_proc.stdout + human_proc.stderr
    assert "doc_sync:" in human_proc.stdout
    expected_summary = (
        f"cli={len(payload['doc_sync']['cli_commands'])} "
        f"roles={len(payload['doc_sync']['pcp_roles'])} "
        f"skills={len(disk_skills)} "
        f"docs={len(payload['doc_sync']['docs_checked'])}"
    )
    assert expected_summary in human_proc.stdout


def test_doc_sync_detects_undocumented_cli_subcommand(tmp_path: Path) -> None:
    repo = _copy_doc_sync_repo(tmp_path / "repo_cli_drift")
    cli_path = repo / "scripts" / "fractalpus_cli.py"
    source = cli_path.read_text(encoding="utf-8")
    anchor = "    return parser"
    assert anchor in source
    patched = source.replace(
        anchor,
        '    sub.add_parser("ghost", help="Undocumented test subcommand.")\n' + anchor,
        1,
    )
    cli_path.write_text(patched, encoding="utf-8")

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert report["doc_sync"]["ok"] is False
    assert "ghost" in report["doc_sync"]["cli_commands"]
    cli_findings = [f for f in report["findings"] if f["rule"] == "doc_missing_cli_command"]
    assert {f["path"] for f in cli_findings} == set(CORE_DOCS)
    assert all("ghost" in f["message"] for f in cli_findings)


def test_doc_sync_detects_undocumented_pcp_role_and_registry_mismatch(tmp_path: Path) -> None:
    repo = _copy_doc_sync_repo(tmp_path / "repo_role_drift")
    (repo / "pcp" / "roles" / "phantom.md").write_text("# Phantom Role\n", encoding="utf-8")

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert report["doc_sync"]["ok"] is False
    assert "phantom" in report["doc_sync"]["pcp_roles"]

    missing_role_docs = [f for f in report["findings"] if f["rule"] == "doc_missing_pcp_role"]
    assert {f["path"] for f in missing_role_docs} == set(CORE_DOCS)
    assert all("phantom" in f["message"] for f in missing_role_docs)

    registry_mismatches = [f for f in report["findings"] if f["rule"] == "role_registry_mismatch"]
    assert {f["path"] for f in registry_mismatches} == {
        "scripts/pcp_engine.py",
        "scripts/org_bus.py",
    }
    assert all("phantom" in f["message"] for f in registry_mismatches)


def test_doc_sync_detects_undocumented_skill(tmp_path: Path) -> None:
    repo = _copy_doc_sync_repo(tmp_path / "repo_skill_drift")
    skill_dir = repo / "skills" / "phantom-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# Phantom Skill\n", encoding="utf-8")

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert report["doc_sync"]["ok"] is False
    assert "phantom-skill" in report["doc_sync"]["skills"]

    skill_findings = [f for f in report["findings"] if f["rule"] == "doc_missing_skill"]
    assert {f["path"] for f in skill_findings} == set(CORE_DOCS)
    assert all("phantom-skill" in f["message"] for f in skill_findings)


def test_doc_sync_detects_version_drift_in_docs_and_changelog(tmp_path: Path) -> None:
    repo = _copy_doc_sync_repo(tmp_path / "repo_version_drift")

    # Bump both manifests in lockstep to 9.9.9 without updating docs or CHANGELOG.md
    pyproject_path = repo / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    new_pyproject, n = re.subn(
        r'(?m)^(version\s*=\s*")[^"]+(")',
        r"\g<1>9.9.9\2",
        pyproject_text,
        count=1,
    )
    assert n == 1
    pyproject_path.write_text(new_pyproject, encoding="utf-8")

    plugin_path = repo / "plugin.json"
    plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
    plugin_data["version"] = "9.9.9"
    plugin_path.write_text(json.dumps(plugin_data, indent=2) + "\n", encoding="utf-8")

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert report["parity"]["ok"] is True
    assert report["parity"]["version_match"] is True
    assert report["doc_sync"]["ok"] is False

    ver_findings = [f for f in report["findings"] if f["rule"] == "doc_missing_version"]
    assert {f["path"] for f in ver_findings} == set(CORE_DOCS)
    assert all("9.9.9" in f["message"] for f in ver_findings)

    cl_findings = [f for f in report["findings"] if f["rule"] == "changelog_missing_version"]
    assert [f["path"] for f in cl_findings] == [CHANGELOG_DOC]
    assert "9.9.9" in cl_findings[0]["message"]


def test_doc_sync_detects_missing_required_doc(tmp_path: Path) -> None:
    repo = _copy_doc_sync_repo(tmp_path / "repo_missing_readme")
    (repo / "README.md").unlink()

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    assert report["doc_sync"]["checked"] is True
    assert report["doc_sync"]["ok"] is False
    missing = [f for f in report["findings"] if f["rule"] == "missing_doc_file"]
    assert any(f["path"] == "README.md" for f in missing)


def test_check_doc_sync_parity_is_strict_on_empty_dir(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    findings = check_public_hygiene.check_doc_sync_parity(empty_dir)
    rules = {f["rule"] for f in findings}
    assert "missing_or_invalid_cli_source" in rules
    assert "missing_or_empty_pcp_roles" in rules
    assert "missing_or_empty_skills" in rules
    assert "missing_doc_file" in rules
    missing_doc_paths = {f["path"] for f in findings if f["rule"] == "missing_doc_file"}
    assert missing_doc_paths == {*CORE_DOCS, CHANGELOG_DOC}


def test_manifest_only_repo_skips_doc_sync_cleanly(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "manifest_only")
    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["parity"]["ok"] is True
    assert report["doc_sync"]["checked"] is False
    assert report["doc_sync"]["ok"] is True
    assert report["doc_sync"]["docs_checked"] == []


def test_doc_sync_identifier_boundaries_prevent_short_name_false_positives(tmp_path: Path) -> None:
    repo = tmp_path / "boundary_repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "fractalpus_cli.py").write_text(
        "import argparse\n"
        "def build_parser():\n"
        "    parser = argparse.ArgumentParser()\n"
        "    sub = parser.add_subparsers()\n"
        '    sub.add_parser("init")\n'
        "    return parser\n",
        encoding="utf-8",
    )
    (repo / "pcp" / "roles").mkdir(parents=True)
    (repo / "pcp" / "roles" / "l0.md").write_text("# L0 Role\n", encoding="utf-8")
    (repo / "pcp" / "levels").mkdir(parents=True)
    for level_name in ("l0", "l1", "l2", "l3", "worker"):
        (repo / "pcp" / "levels" / f"{level_name}.md").write_text(f"# {level_name}\n", encoding="utf-8")
    for short_skill in ("l0", "l1", "l2"):
        sk_dir = repo / "skills" / short_skill
        sk_dir.mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text(f"# {short_skill}\n", encoding="utf-8")
    (repo / "docs").mkdir(parents=True)

    # Contain substrings like "model", "l10", "l20", "pre-l1", "l0_extra" — NO standalone l0/l1/l2.
    decoy_doc = (
        "# Repo 1.0.0\n"
        "Run `fractalpus init` to start.\n"
        "Uses model l10, l20, pre-l1, l0_extra, and xl2foo.\n"
    )
    for rel_doc in CORE_DOCS:
        (repo / rel_doc).write_text(decoy_doc, encoding="utf-8")
    (repo / CHANGELOG_DOC).write_text("## [1.0.0]\n- Initial.\n", encoding="utf-8")
    (repo / "plugin.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")

    findings = check_public_hygiene.check_doc_sync_parity(repo)
    missing_roles = [f for f in findings if f["rule"] == "doc_missing_pcp_role"]
    missing_skills = [f for f in findings if f["rule"] == "doc_missing_skill"]
    assert {f["path"] for f in missing_roles} == set(CORE_DOCS)
    assert all("'l0'" in f["message"] for f in missing_roles)
    for short_skill in ("l0", "l1", "l2"):
        assert any(f"'{short_skill}'" in f["message"] for f in missing_skills)

    # Now add standalone identifiers — doc_sync should pass completely.
    exact_doc = decoy_doc + "\nRoles & skills: `l0`, `l1`, `l2`.\n"
    for rel_doc in CORE_DOCS:
        (repo / rel_doc).write_text(exact_doc, encoding="utf-8")
    assert check_public_hygiene.check_doc_sync_parity(repo) == []


# ---------------------------------------------------------------------------
# 2. Issue #50 — Zero-Config GitHub Remote Auto-Detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # Valid HTTPS
        ("https://github.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo", "owner/repo"),
        ("https://github.com/owner/repo/", "owner/repo"),
        ("https://github.com/owner/repo.git/", "owner/repo"),
        ("https://user@github.com/owner/repo.git", "owner/repo"),
        ("https://GITHUB.COM/Owner/Repo.git", "Owner/Repo"),
        ("https://github.com/owner/repo.git?ref=main#top", "owner/repo"),
        # Valid SSH / git://
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("git@github.com:owner/repo", "owner/repo"),
        ("GIT@github.com:owner/repo.git/", "owner/repo"),
        ("ssh://git@github.com/owner/repo.git", "owner/repo"),
        ("ssh://git@github.com:22/owner/repo.git", "owner/repo"),
        ("git://github.com/owner/repo.git", "owner/repo"),
    ],
)
def test_parse_github_remote_valid_urls(url: str, expected: str) -> None:
    assert repo_profiler.parse_github_remote(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/owner/repo.git",
        "git@gitlab.com:owner/repo.git",
        "https://bitbucket.org/owner/repo.git",
        "https://evil.example/github.com/owner/repo.git",
        "https://notgithub.com/owner/repo.git",
        "https://github.com.evil.com/owner/repo.git",
        "file:///tmp/owner/repo.git",
        "/tmp/github.com/owner/repo",
        "https://github.com/only-owner",
        "git@github.com:only-owner",
        "https://github.com/../repo.git",
        "https://github.com/owner/..",
        "https://github.com/owner/repo with space",
        "",
        "   \t\n  ",
    ],
)
def test_parse_github_remote_rejects_invalid_and_spoofed_urls(url: str) -> None:
    assert repo_profiler.parse_github_remote(url) is None


def test_detect_github_repo_real_temp_git_repos(tmp_path: Path) -> None:
    https_repo = _init_git_repo(tmp_path / "https_repo", "https://github.com/acme/widget.git")
    assert repo_profiler.detect_github_repo(https_repo) == "acme/widget"

    ssh_repo = _init_git_repo(tmp_path / "ssh_repo", "git@github.com:acme/gadget.git")
    assert repo_profiler.detect_github_repo(ssh_repo) == "acme/gadget"

    no_origin_repo = _init_git_repo(tmp_path / "no_origin")
    assert repo_profiler.detect_github_repo(no_origin_repo) is None

    non_git_dir = tmp_path / "plain_dir"
    non_git_dir.mkdir()
    assert repo_profiler.detect_github_repo(non_git_dir) is None


def test_init_auto_populates_github_config_and_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "auto_init_repo", "git@github.com:acme/auto-app.git")
    (repo / "pyproject.toml").write_text('[project]\nname = "auto-app"\nversion = "0.1.0"\n', encoding="utf-8")

    rc = _run_fractalpus_init(repo, monkeypatch, tmp_path, "--auto")
    assert rc == 0

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    gh = cfg["github"]
    assert gh["repo"] == "acme/auto-app"
    assert gh["enforce_issue_binding"] is True
    assert gh["require_sub_issues_per_wave"] is True


def test_init_auto_force_fills_empty_github_repo_without_clobbering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "auto_fill_repo", "https://github.com/acme/filled.git")
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "org_name": "KeepMe",
                "github": {"repo": ""},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    rc = _run_fractalpus_init(repo, monkeypatch, tmp_path, "--auto", "--force")
    assert rc == 0

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["org_name"] == "KeepMe"
    assert cfg["github"]["repo"] == "acme/filled"
    assert cfg["github"]["enforce_issue_binding"] is True
    assert cfg["github"]["require_sub_issues_per_wave"] is True


def test_init_auto_force_preserves_explicit_user_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "auto_preserve_repo", "https://github.com/acme/origin.git")
    cfg_path = repo / ".ops" / "fractalpus.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "custom_top_level": {"keep": 42},
                "github": {
                    "repo": "custom/override",
                    "enforce_issue_binding": False,
                    "require_sub_issues_per_wave": False,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    rc = _run_fractalpus_init(repo, monkeypatch, tmp_path, "--auto", "--force")
    assert rc == 0

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["custom_top_level"] == {"keep": 42}
    assert cfg["github"]["repo"] == "custom/override"
    assert cfg["github"]["enforce_issue_binding"] is False
    assert cfg["github"]["require_sub_issues_per_wave"] is False


def test_init_auto_explicit_github_repo_overrides_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "auto_explicit_repo", "https://github.com/acme/origin.git")

    rc = _run_fractalpus_init(
        repo,
        monkeypatch,
        tmp_path,
        "--auto",
        "--github-repo",
        "explicit/slug",
    )
    assert rc == 0

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert cfg["github"]["repo"] == "explicit/slug"


# ---------------------------------------------------------------------------
# 3. Issue #51 — release.yml, assets/logo.svg Wheel Bundling, Loader & Docs
# ---------------------------------------------------------------------------


def test_release_yml_installs_setuptools_wheel_and_checks_logo_svg() -> None:
    release_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "setuptools>=77.0.3" in release_yml
    assert re.search(r'pip install\b[^\n]*\bbuild\b[^\n]*\bwheel\b', release_yml), (
        "Expected release.yml pip install step to include build, setuptools>=77.0.3, and wheel"
    )
    assert ".[dev]" in release_yml
    assert "check_release_parity.py" in release_yml
    assert "organ_activation_audit" in release_yml
    assert '"assets/logo.svg"' in release_yml


def test_pyproject_bundles_assets_logo_svg() -> None:
    data_files = _read_data_files(REPO_ROOT / "pyproject.toml")
    assert data_files.get("share/fractalpus/assets") == ["assets/logo.svg"]
    assert (REPO_ROOT / "assets" / "logo.svg").is_file()


def test_load_script_module_wrappers_wheel_safe_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. All 4 wrappers succeed cleanly in live checkout.
    assert fractalpus_cli._try_load_config_module(repo_dir=tmp_path) is not None
    assert fractalpus_cli._try_load_migrations_module() is not None
    assert fractalpus_cli._try_load_profiler_module() is not None
    assert fractalpus_cli._try_load_rsi_metrics_module() is not None

    # 2. Simulate installed wheel share dir (no <plugin_root>/scripts dir): must NOT pollute sys.path.
    fake_wheel_share = tmp_path / "share" / "fractalpus"
    fake_wheel_share.mkdir(parents=True)
    missing_scripts_dir = str(fake_wheel_share / "scripts")
    original_sys_path = list(sys.path)
    monkeypatch.setattr(sys, "path", list(original_sys_path))
    monkeypatch.delenv("FRACTALPUS_ROOT", raising=False)

    mod = fractalpus_cli._load_script_module("repo_profiler", plugin_root=fake_wheel_share)
    assert mod is not None
    assert missing_scripts_dir not in sys.path

    # Even if package import fails temporarily, nonexistent scripts dir is still skipped.
    real_import = __import__("importlib").import_module

    def _fail_pkg_import(name: str, package: str | None = None) -> Any:
        if name == "scripts.repo_profiler":
            raise ImportError("simulated wheel import failure")
        return real_import(name, package)

    monkeypatch.setattr("importlib.import_module", _fail_pkg_import)
    mod2 = fractalpus_cli._load_script_module("repo_profiler", plugin_root=fake_wheel_share)
    assert mod2 is not None
    assert missing_scripts_dir not in sys.path

    # 3. FRACTALPUS_ROOT override loads from <override>/scripts/<module>.py directly.
    override_root = tmp_path / "override_root"
    override_scripts = override_root / "scripts"
    override_scripts.mkdir(parents=True)
    marker_file = override_scripts / "rsi_metrics.py"
    marker_file.write_text('OVERRIDE_SENTINEL = "from_env_root"\n', encoding="utf-8")
    override_mod_key = "_fractalpus_override_rsi_metrics"
    monkeypatch.setenv("FRACTALPUS_ROOT", str(override_root))
    try:
        loaded_override = fractalpus_cli._try_load_rsi_metrics_module()
        assert loaded_override is not None
        assert getattr(loaded_override, "OVERRIDE_SENTINEL", None) == "from_env_root"
        assert Path(loaded_override.__file__).resolve() == marker_file.resolve()
    finally:
        sys.modules.pop(override_mod_key, None)


def test_live_build_wheel_and_sdist_bundle_logo_svg(tmp_path: Path) -> None:
    if importlib.util.find_spec("build") is None:
        pytest.skip("build package not installed")

    repo_copy = tmp_path / "repo_copy"
    shutil.copytree(
        REPO_ROOT,
        repo_copy,
        ignore=shutil.ignore_patterns(
            ".git",
            ".ops",
            ".pytest_cache",
            "__pycache__",
            "build",
            "dist",
            "*.egg-info",
            "*.pyc",
        ),
    )

    dist_dir = tmp_path / "dist"
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(dist_dir)],
        cwd=str(repo_copy),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"build failed:\n{proc.stdout}\n{proc.stderr}"

    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    assert len(wheels) == 1, wheels
    assert len(sdists) == 1, sdists

    with zipfile.ZipFile(wheels[0], "r") as zf:
        whl_names = [n.replace("\\", "/") for n in zf.namelist()]
        assert any(
            n.endswith(".data/data/share/fractalpus/assets/logo.svg") for n in whl_names
        ), "assets/logo.svg missing from wheel data files"

    with tarfile.open(sdists[0], "r:gz") as tf:
        sdist_names = [n.replace("\\", "/") for n in tf.getnames()]
        assert any(
            n.endswith("/assets/logo.svg") for n in sdist_names
        ), "assets/logo.svg missing from sdist"


def test_core_docs_mention_hygiene_autodetect_and_logo_bundling() -> None:
    for rel_doc in CORE_DOCS:
        text = (REPO_ROOT / rel_doc).read_text(encoding="utf-8")
        assert "check_public_hygiene.py" in text, f"{rel_doc} missing check_public_hygiene.py"
        assert "github.repo" in text and "auto-detect" in text.lower(), (
            f"{rel_doc} missing github.repo auto-detection note"
        )
        assert "assets/logo.svg" in text and "share/fractalpus/assets/logo.svg" in text, (
            f"{rel_doc} missing assets/logo.svg wheel bundling note"
        )
