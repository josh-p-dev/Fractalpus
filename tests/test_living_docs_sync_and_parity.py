"""Tests for living docs manifest, auto-sync generator, parity gate, and offline roadmap renderer."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from fractalpus import roadmap_sync

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
MANIFEST_REL = "docs/LIVING_DOCS_MANIFEST.json"
MANIFEST_PATH = REPO_ROOT / MANIFEST_REL
CHECK_PARITY_SCRIPT = SCRIPTS_DIR / "check_release_parity.py"
SYNC_LIVING_DOCS_SCRIPT = SCRIPTS_DIR / "sync_living_docs.py"

AUTOGEN_START = "<!-- FRACTALPUS:AUTOGEN:START -->"
AUTOGEN_END = "<!-- FRACTALPUS:AUTOGEN:END -->"
REMEDIATION_COMMAND = "python -B scripts/sync_living_docs.py --write"

REQUIRED_LIVING_DOCS: tuple[str, ...] = (
    "docs/CAPABILITIES-AND-ROADMAP.md",
    "docs/ARCHITECTURE.md",
    "docs/ROADMAP.md",
    "docs/AGENT-SETUP.md",
    "llms.txt",
)

EXPECTED_TOP_KEYS = {
    "status",
    "exit_code",
    "expected_version",
    "summary",
    "matches",
    "mismatches",
    "missing_files",
}
EXPECTED_SUMMARY_KEYS = {
    "total_checked",
    "matches",
    "mismatches",
    "missing_files",
    "exit_code",
}
PYPROJECT_VERSION_RE = re.compile(
    r'^\s*version\s*=\s*"(?P<version>\d+\.\d+\.\d+)"',
    re.MULTILINE,
)


def _load_check_release_parity() -> ModuleType:
    """Load scripts/check_release_parity.py without mutating sys.path."""
    key = "check_release_parity"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(key, CHECK_PARITY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def _load_sync_living_docs() -> ModuleType:
    """Load scripts/sync_living_docs.py lazily without mutating sys.path."""
    key = "sync_living_docs"
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    assert SYNC_LIVING_DOCS_SCRIPT.is_file(), (
        f"Missing required generator script: {SYNC_LIVING_DOCS_SCRIPT}"
    )
    spec = importlib.util.spec_from_file_location(key, SYNC_LIVING_DOCS_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def _run_module_main(module: ModuleType, argv: list[str]) -> SimpleNamespace:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            rc = module.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return SimpleNamespace(
        returncode=int(rc),
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
    )


def _run_sync(repo_root: Path, *extra_args: str) -> tuple[SimpleNamespace, dict]:
    mod = _load_sync_living_docs()
    proc = _run_module_main(mod, ["--repo-root", str(repo_root), *extra_args])
    data = json.loads(proc.stdout)
    return proc, data


def _run_parity(repo_root: Path, *extra_args: str) -> tuple[SimpleNamespace, dict]:
    mod = _load_check_release_parity()
    proc = _run_module_main(mod, ["--repo-root", str(repo_root), *extra_args])
    data = json.loads(proc.stdout)
    return proc, data


def _read_pyproject_version(repo_root: Path) -> str:
    text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    match = PYPROJECT_VERSION_RE.search(text)
    assert match is not None, f"Could not find version in {repo_root / 'pyproject.toml'}"
    return match.group("version")


def _next_minor_version(version: str) -> str:
    major, minor, _patch = (int(part) for part in version.split("."))
    return f"{major}.{minor + 1}.0"


def _copy_living_docs_fixture(tmp_path: Path) -> Path:
    """Copy real release manifests, manifest config, living docs, and optional metadata into tmp_path."""
    file_rels = (
        "pyproject.toml",
        "plugin.json",
        "README.md",
        "CHANGELOG.md",
        MANIFEST_REL,
        *REQUIRED_LIVING_DOCS,
        "scripts/fractalpus_cli.py",
    )
    for rel in file_rels:
        src = REPO_ROOT / rel
        if src.is_file():
            dst = tmp_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    for dir_rel in ("pcp", "skills"):
        src_dir = REPO_ROOT / dir_rel
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                tmp_path / dir_rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                dirs_exist_ok=True,
            )
    return tmp_path


def _prepare_clean_fixture(tmp_path: Path) -> Path:
    repo = _copy_living_docs_fixture(tmp_path)
    proc, data = _run_sync(repo, "--write", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert data["status"] == "ok"
    return repo


def _bump_release_manifests(repo: Path, old_version: str, new_version: str) -> None:
    pyproject_path = repo / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    updated_pyproject, count = re.subn(
        rf'^(\s*version\s*=\s*"){re.escape(old_version)}(")',
        rf"\g<1>{new_version}\g<2>",
        pyproject_text,
        count=1,
        flags=re.MULTILINE,
    )
    assert count == 1, f"Failed to bump pyproject.toml from {old_version} to {new_version}"
    pyproject_path.write_text(updated_pyproject, encoding="utf-8")

    plugin_path = repo / "plugin.json"
    plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
    plugin_data["version"] = new_version
    plugin_path.write_text(json.dumps(plugin_data, indent=2) + "\n", encoding="utf-8")

    readme_path = repo / "README.md"
    readme_text = readme_path.read_text(encoding="utf-8")
    readme_text = readme_text.replace(f"Version: {old_version}", f"Version: {new_version}")
    readme_text = readme_text.replace(f"version-{old_version}", f"version-{new_version}")
    readme_text = readme_text.replace(
        f"releases/download/v{old_version}/fractalpus-{old_version}-py3-none-any.whl",
        f"releases/download/v{new_version}/fractalpus-{new_version}-py3-none-any.whl",
    )
    readme_path.write_text(readme_text, encoding="utf-8")

    changelog_path = repo / "CHANGELOG.md"
    changelog_text = changelog_path.read_text(encoding="utf-8")
    new_entry = (
        f"## [{new_version}] - 2026-12-26\n\n"
        "### Added\n"
        f"- Test bump from {old_version} to {new_version}.\n\n"
    )
    if "## [Unreleased]" in changelog_text:
        updated_changelog = re.sub(
            r"(## \[Unreleased\]\s*\n)",
            rf"\1\n{new_entry}",
            changelog_text,
            count=1,
        )
    else:
        updated_changelog = f"# Changelog\n\n## [Unreleased]\n\n{new_entry}" + changelog_text
    changelog_path.write_text(updated_changelog, encoding="utf-8")


def _assert_parity_schema(data: dict, returncode: int) -> None:
    assert set(data.keys()) == EXPECTED_TOP_KEYS
    assert set(data["summary"].keys()) == EXPECTED_SUMMARY_KEYS
    assert data["exit_code"] == returncode
    assert data["summary"]["exit_code"] == returncode
    assert data["summary"]["matches"] == len(data["matches"])
    assert data["summary"]["mismatches"] == len(data["mismatches"])
    assert data["summary"]["missing_files"] == len(data["missing_files"])
    assert data["summary"]["total_checked"] == len(data["matches"]) + len(data["mismatches"])
    for item in data["matches"]:
        assert "hint" not in item, f"Match item must not include hint: {item}"
    for item in data["mismatches"]:
        assert isinstance(item.get("line"), int) and item["line"] >= 1, f"Bad line: {item}"
        assert isinstance(item.get("hint"), str) and item["hint"].strip(), f"Missing hint: {item}"


# ---------------------------------------------------------------------------
# Section 1 — Manifest schema & completeness (docs/LIVING_DOCS_MANIFEST.json)
# ---------------------------------------------------------------------------


def test_manifest_top_level_schema_and_truth_invariants() -> None:
    assert MANIFEST_PATH.is_file(), f"Missing manifest: {MANIFEST_PATH}"
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    assert manifest["schema_version"] == "1.0"
    assert manifest["generator"] == "scripts/sync_living_docs.py"
    assert manifest["remediation_command"] == REMEDIATION_COMMAND
    assert manifest["version_source"] == "pyproject.toml"

    truth_invariants = manifest.get("truth_invariants")
    assert isinstance(truth_invariants, dict)
    forbidden = truth_invariants.get("forbidden_phrases")
    assert isinstance(forbidden, list) and len(forbidden) >= 2

    compiled_patterns: list[re.Pattern[str]] = []
    for entry in forbidden:
        assert isinstance(entry, dict)
        assert isinstance(entry.get("id"), str) and entry["id"].strip()
        assert isinstance(entry.get("pattern"), str) and entry["pattern"].strip()
        assert isinstance(entry.get("reason"), str) and entry["reason"].strip()
        compiled_patterns.append(re.compile(entry["pattern"]))

    assert any(p.search("local Jev") for p in compiled_patterns), (
        "truth_invariants.forbidden_phrases must block 'local Jev'"
    )
    assert any(p.search("$0 Jev") for p in compiled_patterns), (
        "truth_invariants.forbidden_phrases must block '$0 Jev'"
    )


def test_manifest_registers_all_five_living_docs() -> None:
    assert MANIFEST_PATH.is_file(), f"Missing manifest: {MANIFEST_PATH}"
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    docs = manifest.get("docs")
    assert isinstance(docs, list)

    by_path = {entry["path"]: entry for entry in docs if isinstance(entry, dict) and "path" in entry}
    assert set(REQUIRED_LIVING_DOCS).issubset(by_path.keys()), (
        f"Missing required living docs in manifest: {set(REQUIRED_LIVING_DOCS) - set(by_path.keys())}"
    )

    escaped_ver = re.escape(_read_pyproject_version(REPO_ROOT))
    for rel_path in REQUIRED_LIVING_DOCS:
        entry = by_path[rel_path]
        assert entry.get("required") is True, f"{rel_path} must have required=True"

        header = entry.get("expected_version_header")
        assert isinstance(header, dict), f"{rel_path} missing expected_version_header"
        header_pattern = header.get("pattern")
        assert isinstance(header_pattern, str) and header_pattern.strip()
        compiled_header = re.compile(header_pattern, re.MULTILINE)
        assert "version" in compiled_header.groupindex, (
            f"{rel_path} expected_version_header.pattern must define (?P<version>...)"
        )
        assert isinstance(header.get("template"), str) and "{version}" in header["template"]
        assert isinstance(header.get("v_prefix"), bool)

        autogen_blocks = entry.get("autogen_blocks")
        assert isinstance(autogen_blocks, list) and len(autogen_blocks) >= 1, (
            f"{rel_path} must declare at least one autogen block"
        )
        for block in autogen_blocks:
            assert isinstance(block, dict)
            assert block.get("start_marker") == AUTOGEN_START
            assert block.get("end_marker") == AUTOGEN_END
            assert isinstance(block.get("id"), str) and block["id"].strip()
            assert isinstance(block.get("generator"), str) and block["generator"].strip()

        stale_headings = entry.get("forbidden_stale_live_headings")
        assert isinstance(stale_headings, list) and len(stale_headings) >= 1, (
            f"{rel_path} must declare forbidden_stale_live_headings"
        )
        for rule in stale_headings:
            assert isinstance(rule, dict)
            pattern = rule.get("pattern")
            assert isinstance(pattern, str) and pattern.strip()
            re.compile(pattern.replace("{version}", escaped_ver), re.MULTILINE)


# ---------------------------------------------------------------------------
# Section 2 — Live repo parity
# ---------------------------------------------------------------------------


def test_live_repo_sync_living_docs_check_passes() -> None:
    proc, data = _run_sync(REPO_ROOT, "--check", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert data["mismatches"] == []
    assert set(REQUIRED_LIVING_DOCS).issubset(set(data["docs_checked"]))


def test_live_repo_check_release_parity_dry_run_passes_with_living_docs() -> None:
    proc, data = _run_parity(REPO_ROOT, "--dry-run", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert data["status"] == "ok"
    assert data["mismatches"] == []

    matched_files = {item["file"] for item in data["matches"]}
    assert set(REQUIRED_LIVING_DOCS).issubset(matched_files), (
        f"Expected all 5 living docs in matches; missing {set(REQUIRED_LIVING_DOCS) - matched_files}"
    )


# ---------------------------------------------------------------------------
# Section 3 — Idempotency (temp fixture copy)
# ---------------------------------------------------------------------------


def test_sync_living_docs_write_is_strictly_idempotent(tmp_path: Path) -> None:
    repo = _copy_living_docs_fixture(tmp_path)

    first_proc, first_data = _run_sync(repo, "--write", "--json")
    assert first_proc.returncode == 0, first_proc.stdout + first_proc.stderr
    assert first_data["status"] == "ok"

    snapshot = {rel: (repo / rel).read_bytes() for rel in REQUIRED_LIVING_DOCS}

    second_proc, second_data = _run_sync(repo, "--write", "--json")
    assert second_proc.returncode == 0, second_proc.stdout + second_proc.stderr
    assert second_data["status"] == "ok"
    assert second_data["updated_files"] == []

    for rel, before_bytes in snapshot.items():
        assert (repo / rel).read_bytes() == before_bytes, f"Non-idempotent rewrite on {rel}"

    check_proc, check_data = _run_sync(repo, "--check", "--json")
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr
    assert check_data["status"] == "ok"
    assert check_data["mismatches"] == []


# ---------------------------------------------------------------------------
# Section 4 — Version bump -> FAIL CLOSED -> --write heals -> PASS
# ---------------------------------------------------------------------------


def test_version_bump_fails_closed_then_write_heals_and_passes(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    old_version = _read_pyproject_version(repo)
    new_version = _next_minor_version(old_version)

    _bump_release_manifests(repo, old_version, new_version)

    fail_proc, fail_data = _run_parity(repo, "--json")
    assert fail_proc.returncode == 1, fail_proc.stdout + fail_proc.stderr
    _assert_parity_schema(fail_data, fail_proc.returncode)
    assert fail_data["status"] == "mismatch"
    assert fail_data["expected_version"] == new_version

    mismatched_files = {item["file"] for item in fail_data["mismatches"]}
    assert set(REQUIRED_LIVING_DOCS).issubset(mismatched_files), (
        f"Expected mismatches for all 5 living docs; missing "
        f"{set(REQUIRED_LIVING_DOCS) - mismatched_files}"
    )

    living_mismatches = [
        item for item in fail_data["mismatches"] if str(item.get("label", "")).startswith("living_doc.")
    ]
    assert living_mismatches, "Expected living_doc.* mismatch entries"
    for item in living_mismatches:
        assert REMEDIATION_COMMAND in item["hint"], (
            f"Living-doc mismatch hint missing remediation command: {item}"
        )

    heal_proc, heal_data = _run_sync(repo, "--write", "--json")
    assert heal_proc.returncode == 0, heal_proc.stdout + heal_proc.stderr
    assert heal_data["status"] == "ok"
    assert heal_data["expected_version"] == new_version
    assert set(REQUIRED_LIVING_DOCS).issubset(set(heal_data["updated_files"]))

    check_proc, check_data = _run_sync(repo, "--check", "--json")
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr
    assert check_data["status"] == "ok"
    assert check_data["mismatches"] == []

    pass_proc, pass_data = _run_parity(repo, "--dry-run", "--json")
    assert pass_proc.returncode == 0, pass_proc.stdout + pass_proc.stderr
    _assert_parity_schema(pass_data, pass_proc.returncode)
    assert pass_data["status"] == "ok"
    assert pass_data["mismatches"] == []
    assert pass_data["expected_version"] == new_version


# ---------------------------------------------------------------------------
# Section 5 — Negative controls (fail-closed anti-drift & honesty invariants)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target_rel",
    ("docs/CAPABILITIES-AND-ROADMAP.md", "docs/ROADMAP.md"),
)
def test_negative_corrupt_autogen_block_fails_closed(tmp_path: Path, target_rel: str) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    target = repo / target_rel
    text = target.read_text(encoding="utf-8")
    assert AUTOGEN_START in text and AUTOGEN_END in text
    start_idx = text.index(AUTOGEN_START)
    end_idx = text.index(AUTOGEN_END, start_idx)
    corrupted = text[:end_idx] + "CORRUPTED_DRIFT_LINE\n" + text[end_idx:]
    target.write_text(corrupted, encoding="utf-8")

    proc, data = _run_parity(repo, "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert data["status"] == "mismatch"

    hits = [item for item in data["mismatches"] if item["file"] == target_rel]
    assert hits, f"Expected mismatch on {target_rel}"
    assert any(REMEDIATION_COMMAND in item["hint"] for item in hits)


def test_negative_stale_live_heading_in_agent_setup_fails_closed(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    target = repo / "docs/AGENT-SETUP.md"
    target.write_text(
        target.read_text(encoding="utf-8")
        + "\n### Control Plane & Runtime Config Sections (Live in `v2.3.0`)\n",
        encoding="utf-8",
    )

    proc, data = _run_parity(repo, "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    hits = [item for item in data["mismatches"] if item["file"] == "docs/AGENT-SETUP.md"]
    assert hits, "Expected fail-closed mismatch for stale 'Live in `v2.3.0`' heading"
    assert any(REMEDIATION_COMMAND in item["hint"] for item in hits)


@pytest.mark.parametrize("phrase", ("local Jev", "$0 Jev"))
def test_negative_forbidden_dishonesty_phrases_fail_closed(tmp_path: Path, phrase: str) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    target_rel = "docs/CAPABILITIES-AND-ROADMAP.md"
    target = repo / target_rel
    target.write_text(
        target.read_text(encoding="utf-8") + f"\nNote: powered by {phrase} runtime.\n",
        encoding="utf-8",
    )

    sync_proc, sync_data = _run_sync(repo, "--check", "--json")
    assert sync_proc.returncode == 1, sync_proc.stdout + sync_proc.stderr
    assert sync_data["exit_code"] == 1
    assert any(item["file"] == target_rel for item in sync_data["mismatches"])

    parity_proc, parity_data = _run_parity(repo, "--json")
    assert parity_proc.returncode == 1, parity_proc.stdout + parity_proc.stderr
    _assert_parity_schema(parity_data, parity_proc.returncode)
    hits = [item for item in parity_data["mismatches"] if item["file"] == target_rel]
    assert hits, f"Expected parity mismatch for forbidden phrase {phrase!r}"
    assert any(REMEDIATION_COMMAND in item["hint"] for item in hits)


def test_negative_missing_autogen_end_marker_fails_closed(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    target_rel = "docs/ARCHITECTURE.md"
    target = repo / target_rel
    text = target.read_text(encoding="utf-8")
    assert AUTOGEN_END in text
    target.write_text(text.replace(AUTOGEN_END, "", 1), encoding="utf-8")

    proc, data = _run_parity(repo, "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert any(item["file"] == target_rel for item in data["mismatches"])


def test_negative_deleted_required_living_doc_fails_closed(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    (repo / "docs/ROADMAP.md").unlink()

    proc, data = _run_parity(repo, "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert any(item["file"] == "docs/ROADMAP.md" for item in data["mismatches"])


def test_negative_expected_version_override_propagates_to_living_docs(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)

    proc, data = _run_parity(repo, "--expected-version", "9.9.9", "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert data["expected_version"] == "9.9.9"

    living_files = {
        item["file"]
        for item in data["mismatches"]
        if str(item.get("label", "")).startswith("living_doc.")
    }
    assert set(REQUIRED_LIVING_DOCS).issubset(living_files), (
        f"Expected --expected-version override to flag all 5 living docs; "
        f"missing {set(REQUIRED_LIVING_DOCS) - living_files}"
    )


def test_negative_corrupt_manifest_json_fails_closed(tmp_path: Path) -> None:
    repo = _prepare_clean_fixture(tmp_path)
    (repo / MANIFEST_REL).write_text("{not valid json", encoding="utf-8")

    proc, data = _run_parity(repo, "--json")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert data["status"] == "mismatch"

    manifest_errors = [
        item for item in data["mismatches"] if item.get("label") == "living_doc.manifest_error"
    ]
    assert len(manifest_errors) == 1
    err = manifest_errors[0]
    assert err["file"] == MANIFEST_REL
    assert err["line"] == 1
    assert REMEDIATION_COMMAND in err["hint"]


def test_minimal_fixture_without_manifest_skips_living_docs_cleanly(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "3.3.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "3.3.0"}),
        encoding="utf-8",
    )
    assert not (tmp_path / MANIFEST_REL).exists()

    proc, data = _run_parity(tmp_path, "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _assert_parity_schema(data, proc.returncode)
    assert data["status"] == "ok"
    assert data["summary"]["missing_files"] == 4
    assert set(data["missing_files"]) == {
        "README.md",
        "llms.txt",
        "docs/AGENT-SETUP.md",
        "CHANGELOG.md",
    }

    strict_proc, strict_data = _run_parity(tmp_path, "--strict-exit", "--json")
    assert strict_proc.returncode == 2, strict_proc.stdout + strict_proc.stderr
    _assert_parity_schema(strict_data, strict_proc.returncode)
    assert strict_data["status"] == "warning"
    assert strict_data["summary"]["missing_files"] == 4


# ---------------------------------------------------------------------------
# Section 6 — Offline determinism of fractalpus.roadmap_sync
# ---------------------------------------------------------------------------


def test_render_living_roadmap_block_is_offline_and_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid(*_args, **_kwargs):
        raise AssertionError("offline test: subprocess/network forbidden")

    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(roadmap_sync, "run_gh", _forbid)

    first = roadmap_sync.render_living_roadmap_block("3.3.0")
    second = roadmap_sync.render_living_roadmap_block("3.3.0")

    assert isinstance(first, str) and first.strip()
    assert first == second
    assert "flowchart LR" in first
    assert "v3.3.0" in first
    assert "v3.4.0" in first
    lowered = first.lower()
    assert "local jev" not in lowered
    assert "$0 jev" not in lowered
