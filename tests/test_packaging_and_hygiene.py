"""Tests for public hygiene scanning and packaging."""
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

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None


def _win_user_path(username: str, *, double_backslash: bool = False) -> str:
    sep = chr(92) * (2 if double_backslash else 1)
    return f"C:{sep}Users{sep}{username}{sep}project"


def _posix_user_path(prefix: str, username: str) -> str:
    return f"/{prefix}/{username}/project"


def _ipv4(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


def _copy_manifest_repo(dest: Path) -> Path:
    """Copy minimal manifest/config/preset files into a clean synthetic temp repo."""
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


def _run_hygiene_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS_DIR / "check_public_hygiene.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def _parse_pyproject_metadata(path: Path) -> dict[str, object]:
    """Read key [project] fields using tomllib on 3.11+ or stdlib regexes on 3.10."""
    text = path.read_text(encoding="utf-8")
    if _tomllib is not None:
        data = _tomllib.loads(text)
        project = data["project"]
        return {
            "version": project["version"],
            "requires_python": project["requires-python"],
            "dependencies": project["dependencies"],
            "scripts": project["scripts"],
        }

    version = check_public_hygiene._parse_pyproject_version_fallback(text)
    req_py_match = re.search(r'(?m)^\s*requires-python\s*=\s*"([^"]+)"\s*$', text)
    deps_match = re.search(r"(?m)^\s*dependencies\s*=\s*\[\s*\]\s*$", text)
    script_match = re.search(r'(?m)^\s*fractalpus\s*=\s*"([^"]+)"\s*$', text)
    return {
        "version": version,
        "requires_python": req_py_match.group(1) if req_py_match else None,
        "dependencies": [] if deps_match else None,
        "scripts": {"fractalpus": script_match.group(1)} if script_match else {},
    }


# ---------------------------------------------------------------------------
# 1. scripts/check_public_hygiene.py (Issue #9)
# ---------------------------------------------------------------------------


def test_live_repo_hygiene_scan_and_cli_json() -> None:
    report = check_public_hygiene.scan_repo(REPO_ROOT)
    assert report["ok"] is True, report["findings"]
    blocking = [f for f in report["findings"] if f.get("severity") != "warning"]
    assert blocking == [], blocking
    assert report["files_scanned"] > 0
    assert report["parity"]["ok"] is True
    assert report["parity"]["version_match"] is True
    assert report["parity"]["schema_version_match"] is True

    proc = _run_hygiene_cli("--repo", str(REPO_ROOT), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    payload_blocking = [f for f in payload["findings"] if f.get("severity") != "warning"]
    assert payload_blocking == [], payload_blocking
    assert payload["parity"]["ok"] is True


def test_only_violations_clean_repo() -> None:
    text_proc = _run_hygiene_cli("--repo", str(REPO_ROOT), "--only-violations")
    assert text_proc.returncode == 0, text_proc.stdout + text_proc.stderr
    assert text_proc.stdout == ""

    json_proc = _run_hygiene_cli("--repo", str(REPO_ROOT), "--json", "--only-violations")
    assert json_proc.returncode == 0, json_proc.stdout + json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload == {"ok": True, "findings": []}


def test_only_violations_with_finding(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "repo")
    (repo / "leak.txt").write_text(f"path={_win_user_path('alice')}\n", encoding="utf-8")

    text_proc = _run_hygiene_cli("--repo", str(repo), "--only-violations")
    assert text_proc.returncode == 1
    assert "[hygiene:windows_user_path]" in text_proc.stdout
    assert "leak.txt:1:" in text_proc.stdout
    assert "schema_version:" not in text_proc.stdout
    assert "files_scanned:" not in text_proc.stdout

    json_proc = _run_hygiene_cli("--repo", str(repo), "--json", "--only-violations")
    assert json_proc.returncode == 1
    payload = json.loads(json_proc.stdout)
    assert payload["ok"] is False
    assert len(payload["findings"]) >= 1
    assert "parity" not in payload
    assert "files_scanned" not in payload


def test_hygiene_personal_path_detection_and_placeholders() -> None:
    sample_leaks = "\n".join([
        f"win_single={_win_user_path('alice')}",
        f'win_double="{_win_user_path("bob", double_backslash=True)}"',
        f"macos={_posix_user_path('Users', 'carol')}",
        f"linux={_posix_user_path('home', 'dave')}",
    ])
    findings = check_public_hygiene.scan_file_text("sample.txt", sample_leaks)
    rules = [f["rule"] for f in findings]
    assert rules.count("windows_user_path") == 2
    assert rules.count("macos_user_path") == 1
    assert rules.count("linux_home_path") == 1

    safe_placeholders: list[str] = []
    for name in ("<user>", "username", "runner", "runneradmin"):
        safe_placeholders.append(_win_user_path(name))
        safe_placeholders.append(_win_user_path(name, double_backslash=True))
        safe_placeholders.append(_posix_user_path("Users", name))
        safe_placeholders.append(_posix_user_path("home", name))
    assert check_public_hygiene.scan_file_text("docs.md", "\n".join(safe_placeholders)) == []


def test_hygiene_secret_detection_and_redaction() -> None:
    # Construct synthetic secrets dynamically so this test file stays clean.
    synthetic_cases = (
        ("github_pat", "ghp_" + "A" * 24),
        ("github_fine_grained_pat", "github_pat_" + "B" * 24),
        ("openai_api_key", "sk-" + "C" * 24),
        ("openai_api_key", "sk-proj-" + "D" * 24),
        ("google_api_key", "AIzaSy" + "E" * 33),
        ("huggingface_token", "hf_" + "F" * 24),
        ("aws_access_key", "AKIA" + "0123456789ABCDEF"),
        ("slack_token", "xoxb-" + "G" * 16),
        ("private_key_header", "-----BEGIN " + "PRIVATE KEY-----"),
    )
    content = "\n".join(f"item_{i}={secret}" for i, (_, secret) in enumerate(synthetic_cases))
    findings = check_public_hygiene.scan_file_text("secrets.txt", content)

    expected_rules = [rule for rule, _ in synthetic_cases]
    actual_rules = [f["rule"] for f in findings]
    for rule in set(expected_rules):
        assert actual_rules.count(rule) == expected_rules.count(rule), (rule, actual_rules)

    for finding, (_, raw_secret) in zip(findings, synthetic_cases):
        assert finding["match"] != raw_secret
        assert raw_secret not in json.dumps(finding)
        assert "..." in finding["match"] or finding["match"] == "<redacted>"


def test_hygiene_rfc1918_ip_detection_and_boundaries() -> None:
    private_ips = [
        _ipv4(10, 0, 0, 1),
        _ipv4(192, 168, 1, 42),
        _ipv4(172, 16, 5, 9),
        _ipv4(172, 31, 255, 1),
    ]
    findings = check_public_hygiene.scan_file_text("net.conf", "\n".join(private_ips))
    assert [f["rule"] for f in findings] == ["rfc1918_ip"] * len(private_ips)
    assert [f["match"] for f in findings] == private_ips

    non_private_ips = [
        _ipv4(172, 15, 0, 1),
        _ipv4(172, 32, 0, 1),
        _ipv4(192, 168, 999, 1),
        _ipv4(8, 8, 8, 8),
    ]
    assert check_public_hygiene.scan_file_text("public.conf", "\n".join(non_private_ips)) == []


def test_hygiene_skips_binary_null_and_non_utf8_files(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "binary_repo")
    leak = ("ghp_" + "Z" * 24).encode("ascii")
    (repo / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n" + leak)
    (repo / "nul_bytes.txt").write_bytes(b"header\x00" + leak)
    (repo / "bad_utf8.txt").write_bytes(b"\xff\xfe\x80" + leak)

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []


def test_parity_version_mismatch_and_invalid_semver(tmp_path: Path) -> None:
    # Version mismatch
    mismatch_repo = _copy_manifest_repo(tmp_path / "ver_mismatch")
    plugin = json.loads((mismatch_repo / "plugin.json").read_text(encoding="utf-8"))
    plugin["version"] = "9.9.9"
    (mismatch_repo / "plugin.json").write_text(json.dumps(plugin, indent=2), encoding="utf-8")

    proc = _run_hygiene_cli("--repo", str(mismatch_repo), "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert any(f["rule"] == "version_mismatch" for f in data["findings"])

    # Invalid SemVer
    bad_semver_repo = _copy_manifest_repo(tmp_path / "bad_semver")
    plugin["version"] = "v1.0"
    (bad_semver_repo / "plugin.json").write_text(json.dumps(plugin, indent=2), encoding="utf-8")

    proc_bad = _run_hygiene_cli("--repo", str(bad_semver_repo), "--json")
    assert proc_bad.returncode == 1
    bad_data = json.loads(proc_bad.stdout)
    assert any(f["rule"] == "invalid_semver" for f in bad_data["findings"])


def test_parity_python310_toml_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _copy_manifest_repo(tmp_path / "py310_fallback")
    monkeypatch.setattr(check_public_hygiene, "_tomllib", None)

    version, err = check_public_hygiene._read_pyproject_version(repo / "pyproject.toml")
    assert err is None
    expected = json.loads((repo / "plugin.json").read_text(encoding="utf-8"))["version"]
    assert version == expected

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True, report["findings"]
    assert report["parity"]["pyproject_version"] == expected


def test_parity_schema_version_and_validation_errors(tmp_path: Path) -> None:
    # schema_version mismatch
    sv_repo = _copy_manifest_repo(tmp_path / "sv_mismatch")
    cfg = json.loads((sv_repo / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg["schema_version"] = "9.9"
    (sv_repo / "fractalpus.config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    proc_sv = _run_hygiene_cli("--repo", str(sv_repo), "--json")
    assert proc_sv.returncode == 1
    assert any(f["rule"] == "schema_version_mismatch" for f in json.loads(proc_sv.stdout)["findings"])

    # additionalProperties: false inside models
    extra_repo = _copy_manifest_repo(tmp_path / "extra_key")
    cfg = json.loads((extra_repo / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg["models"]["unexpected_tier"] = "some-model"
    (extra_repo / "fractalpus.config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    proc_extra = _run_hygiene_cli("--repo", str(extra_repo), "--json")
    assert proc_extra.returncode == 1
    assert any(f["rule"] == "schema_additional_property" for f in json.loads(proc_extra.stdout)["findings"])

    # Invalid enum
    enum_repo = _copy_manifest_repo(tmp_path / "bad_enum")
    cfg = json.loads((enum_repo / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg["models"]["peer_sniper_effort"] = "extreme"
    (enum_repo / "fractalpus.config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    proc_enum = _run_hygiene_cli("--repo", str(enum_repo), "--json")
    assert proc_enum.returncode == 1
    assert any(f["rule"] == "schema_enum_mismatch" for f in json.loads(proc_enum.stdout)["findings"])

    # Below minimum
    min_repo = _copy_manifest_repo(tmp_path / "bad_min")
    cfg = json.loads((min_repo / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg["shift_budgets"]["yellow_steps"] = 0
    (min_repo / "fractalpus.config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    proc_min = _run_hygiene_cli("--repo", str(min_repo), "--json")
    assert proc_min.returncode == 1
    assert any(f["rule"] == "schema_minimum_violation" for f in json.loads(proc_min.stdout)["findings"])

    # Type mismatch: bool supplied where integer is required
    type_repo = _copy_manifest_repo(tmp_path / "bad_type")
    cfg = json.loads((type_repo / "fractalpus.config.json").read_text(encoding="utf-8"))
    cfg["shift_budgets"]["yellow_steps"] = True
    (type_repo / "fractalpus.config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    proc_type = _run_hygiene_cli("--repo", str(type_repo), "--json")
    assert proc_type.returncode == 1
    assert any(f["rule"] == "schema_type_mismatch" for f in json.loads(proc_type.stdout)["findings"])


def _copy_doc_sync_full_repo(dest: Path) -> Path:
    """Copy manifests plus full doc-sync surface (including pcp/levels) into a temp repo."""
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

    for sub in ("roles", "levels"):
        sub_dest = dest / "pcp" / sub
        sub_dest.mkdir(parents=True, exist_ok=True)
        for md_file in sorted((REPO_ROOT / "pcp" / sub).glob("*.md")):
            shutil.copy2(md_file, sub_dest / md_file.name)

    for skill_md in sorted((REPO_ROOT / "skills").glob("*/SKILL.md")):
        dst = dest / "skills" / skill_md.parent.name / "SKILL.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_md, dst)

    for cmd_dir_rel in ("fractalpus/commands", "fractalpus/commands/cli_cells"):
        src_dir = REPO_ROOT / cmd_dir_rel
        if src_dir.is_dir():
            dst_dir = dest / cmd_dir_rel
            dst_dir.mkdir(parents=True, exist_ok=True)
            for py_file in sorted(src_dir.glob("*.py")):
                shutil.copy2(py_file, dst_dir / py_file.name)

    return dest


def test_hygiene_cli_exit_2_on_missing_repo(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    proc = _run_hygiene_cli("--repo", str(missing))
    assert proc.returncode == 2
    assert "does not exist" in proc.stderr


def test_level_registry_parity_live_and_drift_detection(tmp_path: Path) -> None:
    # Live repo passes with pcp/levels/*.md synced to VALID_LEVELS.
    report = check_public_hygiene.scan_repo(REPO_ROOT)
    expected_levels = sorted(p.stem for p in (REPO_ROOT / "pcp" / "levels").glob("*.md"))
    assert expected_levels
    assert report["doc_sync"]["pcp_levels"] == expected_levels
    assert not [f for f in report["findings"] if f["rule"] in ("level_registry_mismatch", "missing_or_empty_pcp_levels")]

    # Extra level file not in VALID_LEVELS -> level_registry_mismatch.
    extra_file_repo = _copy_doc_sync_full_repo(tmp_path / "extra_level_file")
    (extra_file_repo / "pcp" / "levels" / "l4.md").write_text("# L4\n", encoding="utf-8")
    extra_findings = check_public_hygiene.check_doc_sync_parity(extra_file_repo)
    mismatches = [f for f in extra_findings if f["rule"] == "level_registry_mismatch"]
    assert len(mismatches) == 1
    assert "missing=['l4']" in mismatches[0]["message"]

    # Mutated VALID_LEVELS missing one level and adding "l9" -> level_registry_mismatch.
    mutated_const_repo = _copy_doc_sync_full_repo(tmp_path / "mutated_valid_levels")
    pcp_py = mutated_const_repo / "scripts" / "pcp_engine.py"
    pcp_src = pcp_py.read_text(encoding="utf-8")
    removed_level = "l3"
    replaced, count = re.subn(
        r'(VALID_LEVELS\s*=\s*\([^)]*)"' + removed_level + r'"',
        r'\1"l9"',
        pcp_src,
        count=1,
    )
    assert count == 1 and replaced != pcp_src
    pcp_py.write_text(replaced, encoding="utf-8")
    const_findings = check_public_hygiene.check_doc_sync_parity(mutated_const_repo)
    const_mismatches = [f for f in const_findings if f["rule"] == "level_registry_mismatch"]
    assert len(const_mismatches) == 1
    assert f"missing=['{removed_level}']" in const_mismatches[0]["message"]
    assert "extra=['l9']" in const_mismatches[0]["message"]

    # Empty pcp/levels directory -> missing_or_empty_pcp_levels.
    empty_levels_repo = _copy_doc_sync_full_repo(tmp_path / "empty_levels")
    for md_file in (empty_levels_repo / "pcp" / "levels").glob("*.md"):
        md_file.unlink()
    empty_findings = check_public_hygiene.check_doc_sync_parity(empty_levels_repo)
    assert any(f["rule"] == "missing_or_empty_pcp_levels" for f in empty_findings)


def test_plugin_and_pyproject_version_parity() -> None:
    """Verify plugin.json and pyproject.toml version parity.

    Exorcism refactor: removed the brittle CHANGELOG.md heading prose assertion
    because changelog prose headings are advisory warnings unless --strict-docs
    is explicitly enabled.
    """
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    meta = _parse_pyproject_metadata(REPO_ROOT / "pyproject.toml")
    expected_ver = meta["version"]
    assert isinstance(expected_ver, str) and expected_ver
    assert plugin["version"] == expected_ver
    assert meta["version"] == expected_ver


def _introduce_all_doc_drift(repo: Path) -> str:
    """Introduce drift across all 6 demoted doc/prose rules in a synthetic repo."""
    version, err = check_public_hygiene._read_pyproject_version(repo / "pyproject.toml")
    assert err is None and version

    # 1-3. Remove one CLI subcommand, one PCP role, and one skill mention from llms.txt.
    llms_path = repo / "llms.txt"
    llms_text = llms_path.read_text(encoding="utf-8")
    cli_commands, cli_err = check_public_hygiene._discover_cli_subcommands(repo)
    assert cli_err is None and cli_commands
    target_cmd = next(
        cmd for cmd in cli_commands if re.search(rf"fractalpus\s+{re.escape(cmd)}\b", llms_text)
    )
    llms_text = re.sub(
        rf"fractalpus\s+{re.escape(target_cmd)}\b",
        "fractalpus __removed_cmd__",
        llms_text,
    )

    pcp_roles, roles_err = check_public_hygiene._discover_pcp_roles(repo)
    assert roles_err is None and pcp_roles
    target_role = next(
        role for role in pcp_roles if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(role)}(?![A-Za-z0-9_-])", llms_text)
    )
    llms_text = re.sub(
        rf"(?<![A-Za-z0-9_-]){re.escape(target_role)}(?![A-Za-z0-9_-])",
        "__removed_role__",
        llms_text,
    )

    skills, skills_err = check_public_hygiene._discover_skills(repo)
    assert skills_err is None and skills
    target_skill = next(
        skill for skill in skills if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(skill)}(?![A-Za-z0-9_-])", llms_text)
    )
    llms_text = re.sub(
        rf"(?<![A-Za-z0-9_-]){re.escape(target_skill)}(?![A-Za-z0-9_-])",
        "__removed_skill__",
        llms_text,
    )
    llms_path.write_text(llms_text, encoding="utf-8")

    # 4. Remove the live version string from README.md (doc_missing_version).
    readme_path = repo / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    assert version in readme_text
    readme_path.write_text(readme_text.replace(version, "0.0.0-drifted"), encoding="utf-8")

    # 5. Remove ## [<version>] from CHANGELOG.md (changelog_missing_version).
    changelog_path = repo / "CHANGELOG.md"
    changelog_text = changelog_path.read_text(encoding="utf-8")
    changelog_path.write_text(
        changelog_text.replace(f"## [{version}]", "## [0.0.0-drifted]"),
        encoding="utf-8",
    )

    # 6. Delete docs/AGENT-SETUP.md (missing_doc_file).
    (repo / "docs" / "AGENT-SETUP.md").unlink()
    return version


def test_doc_drift_warns_by_default_and_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)
    repo = _copy_doc_sync_full_repo(tmp_path / "doc_drift_warn")
    _introduce_all_doc_drift(repo)

    env = dict(os.environ)
    env.pop("FRACTALPUS_STRICT_DOC_PARITY", None)
    proc = _run_hygiene_cli("--repo", str(repo), "--json", env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True

    demoted_rules = {
        "doc_missing_cli_command",
        "doc_missing_pcp_role",
        "doc_missing_skill",
        "doc_missing_version",
        "changelog_missing_version",
        "missing_doc_file",
    }
    findings_by_rule: dict[str, list[dict[str, object]]] = {}
    for finding in payload["findings"]:
        findings_by_rule.setdefault(finding["rule"], []).append(finding)
    for rule in demoted_rules:
        assert rule in findings_by_rule, f"Expected warning rule {rule!r} in findings"
        assert all(f.get("severity") == "warning" for f in findings_by_rule[rule]), findings_by_rule[rule]

    warning_rules = {w["rule"] for w in payload["warnings"]}
    assert demoted_rules.issubset(warning_rules), warning_rules

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is True


def test_doc_drift_fails_with_strict_docs_and_strict_alias_and_env(tmp_path: Path) -> None:
    repo = _copy_doc_sync_full_repo(tmp_path / "doc_drift_strict")
    version, err = check_public_hygiene._read_pyproject_version(repo / "pyproject.toml")
    assert err is None and version

    # Introduce doc drift: missing CHANGELOG heading, deleted core doc, missing README version.
    changelog_path = repo / "CHANGELOG.md"
    changelog_path.write_text(
        changelog_path.read_text(encoding="utf-8").replace(f"## [{version}]", "## [0.0.0-drifted]"),
        encoding="utf-8",
    )
    (repo / "docs" / "AGENT-SETUP.md").unlink()
    readme_path = repo / "README.md"
    readme_path.write_text(
        readme_path.read_text(encoding="utf-8").replace(version, "0.0.0-drifted"),
        encoding="utf-8",
    )

    clean_env = dict(os.environ)
    clean_env.pop("FRACTALPUS_STRICT_DOC_PARITY", None)

    # --strict-docs
    proc_strict_docs = _run_hygiene_cli("--repo", str(repo), "--json", "--strict-docs", env=clean_env)
    assert proc_strict_docs.returncode == 1, proc_strict_docs.stdout + proc_strict_docs.stderr
    payload_strict_docs = json.loads(proc_strict_docs.stdout)
    assert payload_strict_docs["ok"] is False
    doc_findings = [
        f
        for f in payload_strict_docs["findings"]
        if f["rule"] in {"changelog_missing_version", "missing_doc_file", "doc_missing_version"}
    ]
    assert len(doc_findings) >= 3
    assert all(f.get("severity") != "warning" for f in doc_findings), doc_findings

    # --strict (backwards-compatible alias)
    proc_strict_alias = _run_hygiene_cli("--repo", str(repo), "--json", "--strict", env=clean_env)
    assert proc_strict_alias.returncode == 1, proc_strict_alias.stdout + proc_strict_alias.stderr
    payload_strict_alias = json.loads(proc_strict_alias.stdout)
    assert payload_strict_alias["ok"] is False

    # FRACTALPUS_STRICT_DOC_PARITY=1
    strict_env = dict(clean_env)
    strict_env["FRACTALPUS_STRICT_DOC_PARITY"] = "1"
    proc_env = _run_hygiene_cli("--repo", str(repo), "--json", env=strict_env)
    assert proc_env.returncode == 1, proc_env.stdout + proc_env.stderr
    payload_env = json.loads(proc_env.stdout)
    assert payload_env["ok"] is False


def test_github_ref_type_tag_does_not_fail_on_doc_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.delenv("FRACTALPUS_STRICT_DOC_PARITY", raising=False)

    repo = _copy_doc_sync_full_repo(tmp_path / "doc_drift_tag")
    version, err = check_public_hygiene._read_pyproject_version(repo / "pyproject.toml")
    assert err is None and version

    changelog_path = repo / "CHANGELOG.md"
    changelog_path.write_text(
        changelog_path.read_text(encoding="utf-8").replace(f"## [{version}]", "## [0.0.0-drifted]"),
        encoding="utf-8",
    )
    (repo / "docs" / "AGENT-SETUP.md").unlink()
    readme_path = repo / "README.md"
    readme_path.write_text(
        readme_path.read_text(encoding="utf-8").replace(version, "0.0.0-drifted"),
        encoding="utf-8",
    )

    tag_env = dict(os.environ)
    tag_env["GITHUB_REF_TYPE"] = "tag"
    tag_env.pop("FRACTALPUS_STRICT_DOC_PARITY", None)

    proc = _run_hygiene_cli("--repo", str(repo), "--json", env=tag_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    warning_rules = {w["rule"] for w in payload["warnings"]}
    assert {"changelog_missing_version", "missing_doc_file", "doc_missing_version"}.issubset(warning_rules)


def test_security_and_version_mismatch_hard_fail_without_strict_docs(tmp_path: Path) -> None:
    clean_env = dict(os.environ)
    clean_env.pop("FRACTALPUS_STRICT_DOC_PARITY", None)

    # 1. Secret leak
    secret_repo = _copy_manifest_repo(tmp_path / "secret_leak")
    (secret_repo / "leak.txt").write_text("token=" + "ghp_" + "X" * 24 + "\n", encoding="utf-8")
    proc_secret = _run_hygiene_cli("--repo", str(secret_repo), "--json", env=clean_env)
    assert proc_secret.returncode == 1
    assert json.loads(proc_secret.stdout)["ok"] is False

    # 2. Private path
    path_repo = _copy_manifest_repo(tmp_path / "private_path")
    (path_repo / "path.txt").write_text(_win_user_path("alice") + "\n", encoding="utf-8")
    proc_path = _run_hygiene_cli("--repo", str(path_repo), "--json", env=clean_env)
    assert proc_path.returncode == 1
    assert json.loads(proc_path.stdout)["ok"] is False

    # 3. Hard Privacy Rail artifact (.ops/captures/foo.png)
    capture_repo = _copy_manifest_repo(tmp_path / "privacy_capture")
    capture_file = capture_repo / ".ops" / "captures" / "foo.png"
    capture_file.parent.mkdir(parents=True, exist_ok=True)
    capture_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    proc_capture = _run_hygiene_cli("--repo", str(capture_repo), "--json", env=clean_env)
    assert proc_capture.returncode == 1
    assert json.loads(proc_capture.stdout)["ok"] is False

    # 4. Version mismatch (plugin.json != pyproject.toml)
    mismatch_repo = _copy_manifest_repo(tmp_path / "version_mismatch")
    plugin = json.loads((mismatch_repo / "plugin.json").read_text(encoding="utf-8"))
    plugin["version"] = "9.9.9"
    (mismatch_repo / "plugin.json").write_text(json.dumps(plugin, indent=2), encoding="utf-8")
    proc_mismatch = _run_hygiene_cli("--repo", str(mismatch_repo), "--json", env=clean_env)
    assert proc_mismatch.returncode == 1
    mismatch_payload = json.loads(proc_mismatch.stdout)
    assert mismatch_payload["ok"] is False
    assert any(f["rule"] == "version_mismatch" for f in mismatch_payload["findings"])


# ---------------------------------------------------------------------------
# 2. Packaging Smoke Tests (Issue #10)
# ---------------------------------------------------------------------------


def test_packaging_metadata_zero_deps_and_version_parity() -> None:
    meta = _parse_pyproject_metadata(REPO_ROOT / "pyproject.toml")
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))

    deps = meta["dependencies"]
    assert isinstance(deps, list)
    sanctioned_prefixes = ("smartscript-depot",)
    assert all(
        isinstance(dep, str) and dep.lower().startswith(sanctioned_prefixes)
        for dep in deps
    ), f"Unexpected third-party runtime dependencies: {deps}"
    scripts = meta["scripts"]
    assert isinstance(scripts, dict)
    assert scripts.get("fractalpus") == "fractalpus.cli:main"
    assert meta["version"] == plugin["version"]


def test_wheel_data_files_include_hooks_and_scripts() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if _tomllib is not None:
        data_files = _tomllib.loads(pyproject_text)["tool"]["setuptools"]["data-files"]
        assert data_files.get("share/fractalpus/hooks") == ["hooks/*.py"]
        assert data_files.get("share/fractalpus/scripts") == ["scripts/*.py"]
    else:
        assert '"share/fractalpus/hooks" = ["hooks/*.py"]' in pyproject_text
        assert '"share/fractalpus/scripts" = ["scripts/*.py"]' in pyproject_text


def test_live_sdist_and_wheel_build_smoke(tmp_path: Path) -> None:
    if importlib.util.find_spec("build") is None:
        pytest.skip("build package not installed")

    dist_dir = tmp_path / "dist"
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel", "--outdir", str(dist_dir)],
        cwd=str(REPO_ROOT),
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

    forbidden = ("/.ops/", "__pycache__/", ".pyc")
    expected_hooks = sorted(p.name for p in (REPO_ROOT / "hooks").glob("*.py"))
    expected_scripts = sorted(p.name for p in (REPO_ROOT / "scripts").glob("*.py"))
    assert expected_hooks, "expected hooks/*.py files"
    assert expected_scripts, "expected scripts/*.py files"

    with zipfile.ZipFile(wheels[0], "r") as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]
        assert len(names) == len(set(names)), "Wheel contains duplicate zip entries"
        leaked = [n for n in names if n.startswith(".ops/") or any(m in n for m in forbidden)]
        assert leaked == [], leaked
        assert "fractalpus/cli.py" in names
        assert "fractalpus/_plugin_root/scripts/fractalpus_cli.py" in names
        license_bytes = (REPO_ROOT / "LICENSE").read_bytes()
        assert zf.read("fractalpus/_plugin_root/LICENSE") == license_bytes
        legacy_licenses = [n for n in names if n.endswith(".data/data/share/fractalpus/LICENSE")]
        assert len(legacy_licenses) == 1, legacy_licenses
        assert zf.read(legacy_licenses[0]) == license_bytes
        mcp_config = (REPO_ROOT / "mcp_config.json").read_bytes()
        assert zf.read("fractalpus/_plugin_root/mcp_config.json") == mcp_config
        assert zf.read(legacy_licenses[0].removesuffix("LICENSE") + "mcp_config.json") == mcp_config
        for hook_name in expected_hooks:
            assert f"fractalpus/_plugin_root/hooks/{hook_name}" in names
            assert any(
                ".data/data/share/fractalpus/hooks/" in n and n.endswith(f"/{hook_name}")
                for n in names
            ), f"Missing share/fractalpus/hooks/{hook_name} in wheel"
        for script_name in expected_scripts:
            assert f"fractalpus/_plugin_root/scripts/{script_name}" in names
            assert any(
                ".data/data/share/fractalpus/scripts/" in n and n.endswith(f"/{script_name}")
                for n in names
            ), f"Missing share/fractalpus/scripts/{script_name} in wheel"
        colliding = [n for n in names if n.startswith(("scripts/", "hooks/"))]
        assert colliding == [], f"Wheel leaks top-level colliding packages: {colliding}"

        meta_files = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(meta_files) == 1, meta_files
        headers = zf.read(meta_files[0]).decode("utf-8").split("\n\n", 1)[0].splitlines()
        runtime_reqs = [
            line for line in headers
            if line.startswith("Requires-Dist:") and "; extra ==" not in line
        ]
        unexpected_reqs = [
            req for req in runtime_reqs
            if not req.removeprefix("Requires-Dist:").strip().lower().startswith("smartscript-depot")
        ]
        assert unexpected_reqs == [], unexpected_reqs

        ep_files = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        assert len(ep_files) == 1, ep_files
        ep_text = zf.read(ep_files[0]).decode("utf-8")
        assert "fractalpus = fractalpus.cli:main" in ep_text

    with tarfile.open(sdists[0], "r:gz") as tf:
        sdist_names = tf.getnames()
        member = tf.extractfile(f"{sdists[0].name.removesuffix('.tar.gz')}/mcp_config.json")
        assert member is not None and member.read() == mcp_config
        leaked_sdist = [n for n in sdist_names if any(m in n for m in forbidden)]
        assert leaked_sdist == [], leaked_sdist
        assert any(n.endswith("/scripts/fractalpus_cli.py") for n in sdist_names)
        assert any(n.endswith("/fractalpus/cli.py") for n in sdist_names)


# ---------------------------------------------------------------------------
# 4. AG-6.3 Web Cockpit UI Asset Guard (NC-6.4)
# ---------------------------------------------------------------------------


def _init_git_repo(repo: Path) -> None:
    """Initialize an isolated git repo with an initial commit inside tmp_path."""
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


def test_ag63_clean_synthetic_repo_passes(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "clean")
    _init_git_repo(repo)

    proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["findings"] == []


@pytest.mark.parametrize("staged", [False, True])
def test_ag63_web_cockpit_index_html_fails_closed(tmp_path: Path, staged: bool) -> None:
    repo = _copy_manifest_repo(tmp_path / ("cockpit_staged" if staged else "cockpit_untracked"))
    _init_git_repo(repo)

    target = repo / "web" / "cockpit" / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("<html><body>cockpit</body></html>\n", encoding="utf-8")
    if staged:
        subprocess.run(
            ["git", "add", "web/cockpit/index.html"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )

    proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "web/cockpit/index.html"
        for f in payload["findings"]
    ), payload["findings"]


def test_ag63_fractalpus_cockpit_app_js_fails_closed(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "cockpit_js")
    _init_git_repo(repo)

    target = repo / "fractalpus" / "cockpit" / "app.js"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("console.log('cockpit');\n", encoding="utf-8")

    proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "fractalpus/cockpit/app.js"
        for f in payload["findings"]
    ), payload["findings"]


def test_ag63_ui_dashboard_tsx_fails_closed(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "ui_tsx")
    _init_git_repo(repo)

    target = repo / "ui" / "dashboard.tsx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("export function Dashboard() { return null; }\n", encoding="utf-8")

    proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "ui/dashboard.tsx"
        for f in payload["findings"]
    ), payload["findings"]


def test_ag63_binary_cockpit_logo_png_fails_closed(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "cockpit_png")
    _init_git_repo(repo)

    target = repo / "web" / "cockpit" / "logo.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "web/cockpit/logo.png"
        for f in payload["findings"]
    ), payload["findings"]


def test_ag63_cul_lab_allowlist_is_exact_and_case_sensitive(tmp_path: Path) -> None:
    # Exact allowlisted path passes.
    ok_repo = _copy_manifest_repo(tmp_path / "cul_ok")
    _init_git_repo(ok_repo)
    allowed = ok_repo / "docs" / "ghost-hands" / "Fractalpus-Ghost-Hands-Lab.html"
    allowed.parent.mkdir(parents=True, exist_ok=True)
    allowed.write_text("<html><body>CUL Lab</body></html>\n", encoding="utf-8")

    ok_proc = _run_hygiene_cli("--repo", str(ok_repo), "--json")
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    ok_payload = json.loads(ok_proc.stdout)
    assert ok_payload["ok"] is True
    assert ok_payload["findings"] == []

    # Wrong-case path is NOT allowlisted and fails closed.
    bad_repo = _copy_manifest_repo(tmp_path / "cul_wrong_case")
    _init_git_repo(bad_repo)
    wrong_case = bad_repo / "docs" / "ghost-hands" / "fractalpus-ghost-hands-lab.html"
    wrong_case.parent.mkdir(parents=True, exist_ok=True)
    wrong_case.write_text("<html><body>CUL Lab</body></html>\n", encoding="utf-8")

    bad_proc = _run_hygiene_cli("--repo", str(bad_repo), "--json")
    assert bad_proc.returncode == 1, bad_proc.stdout + bad_proc.stderr
    bad_payload = json.loads(bad_proc.stdout)
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "docs/ghost-hands/fractalpus-ghost-hands-lab.html"
        for f in bad_payload["findings"]
    ), bad_payload["findings"]


def test_ag63_non_git_dir_degrades_gracefully(tmp_path: Path) -> None:
    repo = _copy_manifest_repo(tmp_path / "non_git")
    assert not (repo / ".git").exists()

    clean_proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr
    clean_payload = json.loads(clean_proc.stdout)
    assert clean_payload["ok"] is True
    assert clean_payload["findings"] == []

    target = repo / "web" / "cockpit" / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("<html><body>cockpit</body></html>\n", encoding="utf-8")

    bloat_proc = _run_hygiene_cli("--repo", str(repo), "--json")
    assert bloat_proc.returncode == 1, bloat_proc.stdout + bloat_proc.stderr
    bloat_payload = json.loads(bloat_proc.stdout)
    assert any(
        f["kind"] == "web_cockpit_ui_bloat"
        and f["rule"] == "AG-6.3"
        and f["path"] == "web/cockpit/index.html"
        for f in bloat_payload["findings"]
    ), bloat_payload["findings"]


# ---------------------------------------------------------------------------
# 5. Upgrade CUL binary auto-refresh (#1950)
# ---------------------------------------------------------------------------


def _make_upgrade_args(**overrides: object) -> object:
    import argparse

    defaults: dict[str, object] = {
        "from_github": True,
        "auto_upgrade": False,
        "latest": False,
        "check": False,
        "dry_run": False,
        "skip_ghost_hands_binaries": False,
        "skip_native_binaries": True,
        "no_smartscripts": True,
        "ref": "v3.5.0",
        "json": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _isolate_upgrade_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path]:
    """Isolate upgrade tests from the live host repo, home dir, and plugin state."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    plugins = home / ".gemini" / "config" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    return repo, plugins, home


def _fake_cli_emitting(payload: dict[str, object], rc: int = 0) -> object:
    import types

    def _cmd_upgrade(_args: object) -> int:
        print(json.dumps(payload, indent=2))
        return rc

    return types.SimpleNamespace(
        cmd_upgrade=_cmd_upgrade,
        get_plugin_version=lambda: "3.4.1",
    )


def test_upgrade_from_github_refreshes_ghost_hands_binaries_with_target_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import upgrade_cmd
    from fractalpus.ghost_hands import binary_installer

    _isolate_upgrade_env(tmp_path, monkeypatch)
    calls: list[dict[str, object]] = []

    def _fake_install(*, version: str | None = None, force: bool = False, **_kw: object) -> dict[str, object]:
        calls.append({"version": version, "force": force})
        return {"ok": True, "supported": True, "status": "installed", "tag": version}

    monkeypatch.setattr(
        upgrade_cmd,
        "get_cli_module",
        lambda: _fake_cli_emitting({"status": "upgraded", "installed_version": "3.5.0"}),
    )
    monkeypatch.setattr(binary_installer, "resolve_platform_support", lambda: {"supported": True, "status": "supported"})
    monkeypatch.setattr(binary_installer, "install_ghost_hands_binaries", _fake_install)

    rc = upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="v3.5.0"))
    assert rc == 0
    assert calls == [{"version": "v3.5.0", "force": True}]
    out = json.loads(capsys.readouterr().out)
    assert out["ghost_hands_binaries_refresh"] == "refreshed"
    assert out["ghost_hands_binaries_tag"] == "v3.5.0"


def test_upgrade_from_github_branch_ref_uses_installed_version_tag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import upgrade_cmd
    from fractalpus.ghost_hands import binary_installer

    _isolate_upgrade_env(tmp_path, monkeypatch)
    calls: list[dict[str, object]] = []

    def _fake_install(*, version: str | None = None, force: bool = False, **_kw: object) -> dict[str, object]:
        calls.append({"version": version, "force": force})
        return {"ok": True, "supported": True, "status": "installed", "tag": version}

    monkeypatch.setattr(
        upgrade_cmd,
        "get_cli_module",
        lambda: _fake_cli_emitting({"status": "upgraded", "installed_version": "3.5.0"}),
    )
    monkeypatch.setattr(binary_installer, "resolve_platform_support", lambda: {"supported": True, "status": "supported"})
    monkeypatch.setattr(binary_installer, "install_ghost_hands_binaries", _fake_install)

    rc = upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="main"))
    assert rc == 0
    assert calls == [{"version": "v3.5.0", "force": True}]
    out = json.loads(capsys.readouterr().out)
    assert out["ghost_hands_binaries_refresh"] == "refreshed"
    assert out["ghost_hands_binaries_tag"] == "v3.5.0"


def test_upgrade_from_github_warns_offline_without_aborting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import upgrade_cmd
    from fractalpus.ghost_hands import binary_installer

    _isolate_upgrade_env(tmp_path, monkeypatch)

    def _boom(*, version: str | None = None, force: bool = False, **_kw: object) -> dict[str, object]:
        raise binary_installer.BinaryInstallerError("network unreachable")

    monkeypatch.setattr(
        upgrade_cmd,
        "get_cli_module",
        lambda: _fake_cli_emitting({"status": "upgraded", "installed_version": "3.5.0"}),
    )
    monkeypatch.setattr(binary_installer, "resolve_platform_support", lambda: {"supported": True, "status": "supported"})
    monkeypatch.setattr(binary_installer, "install_ghost_hands_binaries", _boom)

    rc = upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="v3.5.0"))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ghost_hands_binaries_refresh"] == "warn_offline_fallback"
    assert "network unreachable" in out["ghost_hands_binaries_warning"]


def test_upgrade_cul_refresh_skips_non_windows_and_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.commands import upgrade_cmd
    from fractalpus.ghost_hands import binary_installer

    _isolate_upgrade_env(tmp_path, monkeypatch)
    called = False

    def _should_not_run(**_kw: object) -> dict[str, object]:
        nonlocal called
        called = True
        return {"ok": True}

    monkeypatch.setattr(
        upgrade_cmd,
        "get_cli_module",
        lambda: _fake_cli_emitting({"status": "upgraded", "installed_version": "3.5.0"}),
    )
    monkeypatch.setattr(
        binary_installer,
        "resolve_platform_support",
        lambda: {"supported": False, "status": "unsupported_platform", "reason": "linux not supported"},
    )
    monkeypatch.setattr(binary_installer, "install_ghost_hands_binaries", _should_not_run)

    # Non-Windows skips cleanly
    assert upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="v3.5.0")) == 0
    assert json.loads(capsys.readouterr().out)["ghost_hands_binaries_refresh"] == "skipped_non_windows"

    # --skip-cul-binaries skips cleanly
    assert upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="v3.5.0", skip_ghost_hands_binaries=True)) == 0
    assert json.loads(capsys.readouterr().out)["ghost_hands_binaries_refresh"] == "skipped_flag"

    # --dry-run does not attempt refresh
    assert upgrade_cmd.cmd_upgrade(_make_upgrade_args(ref="v3.5.0", dry_run=True)) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert "ghost_hands_binaries_refresh" not in dry_out
    assert called is False
