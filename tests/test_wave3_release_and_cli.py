"""End-to-end tests for Wave-3 wheel bundling parity, hard release CI assertions, and SemVer parity."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
PLUGIN_JSON_PATH = REPO_ROOT / "plugin.json"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
RELEASE_YML_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

WAVE2_SKILLS = (
    "chief-of-staff",
    "ops-delegate",
    "research-plan",
    "rsi-loop",
)

SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)


def _discover_skill_names() -> list[str]:
    skills_dir = REPO_ROOT / "skills"
    return sorted(
        p.parent.name for p in skills_dir.glob("*/SKILL.md") if p.is_file()
    )


def _read_pyproject_version(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if _tomllib is not None:
        return str(_tomllib.loads(text)["project"]["version"]).strip()

    in_project = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project:
            match = re.match(r'^version\s*=\s*"([^"]+)"\s*$', stripped)
            if match:
                return match.group(1).strip()
    raise AssertionError("Could not find [project].version in pyproject.toml")


def _read_data_files(path: Path) -> dict[str, list[str]]:
    text = path.read_text(encoding="utf-8")
    if _tomllib is not None:
        raw = _tomllib.loads(text)["tool"]["setuptools"]["data-files"]
        return {str(k): [str(v) for v in vals] for k, vals in raw.items()}

    # Minimal Python 3.10 parser for [tool.setuptools.data-files] string-array entries.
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
            items = re.findall(r'"([^"]+)"', buf)
            data_files[current_key] = items
            current_key = None
            buf = ""
    assert current_key is None, f"Unterminated data-files entry for {current_key!r}"
    return data_files


def _extract_inspection_step(workflow_text: str) -> str:
    marker = "- name: Inspect zero-dependency wheel and sdist"
    start = workflow_text.find(marker)
    assert start != -1, f"Missing step {marker!r} in release.yml"
    next_step = workflow_text.find("\n      - name:", start + len(marker))
    return workflow_text[start:] if next_step == -1 else workflow_text[start:next_step]


def test_pyproject_data_files_cover_all_disk_skills() -> None:
    skill_names = _discover_skill_names()
    assert len(skill_names) == 13, f"Expected 13 skills on disk, got {len(skill_names)}: {skill_names}"
    for wave2 in WAVE2_SKILLS:
        assert wave2 in skill_names, f"Missing Wave-2 skill on disk: {wave2}"

    data_files = _read_data_files(PYPROJECT_PATH)
    for name in skill_names:
        target = f"share/fractalpus/skills/{name}"
        expected_glob = f"skills/{name}/*.md"
        assert target in data_files, f"Missing data-files entry {target!r} in pyproject.toml"
        assert expected_glob in data_files[target], (
            f"Expected {expected_glob!r} under {target!r}, got {data_files[target]!r}"
        )


def test_release_workflow_uses_hard_assertions_and_full_manifest() -> None:
    workflow_text = RELEASE_YML_PATH.read_text(encoding="utf-8")
    step_text = _extract_inspection_step(workflow_text)

    assert "::warning::" not in step_text, "release.yml inspection step must not emit soft ::warning::"
    assert "assert not missing_whl_data" in step_text
    assert "assert not missing_sdist_data" in step_text
    assert '.data/data/share/fractalpus/{rel}' in step_text
    assert 'replace("\\\\", "/")' in step_text

    skill_names = _discover_skill_names()
    assert len(skill_names) == 13
    for required in (
        "scripts/rsi_metrics.py",
        "hooks.json",
        "rules/AGENTS.md",
        "pcp/base.md",
        *(f"skills/{name}/SKILL.md" for name in skill_names),
        *(f"skills/{name}/SKILL.md" for name in WAVE2_SKILLS),
    ):
        assert required in step_text, f"Missing {required!r} in release.yml inspection step"


def test_live_build_wheel_and_sdist_bundling_parity(tmp_path: Path) -> None:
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

    skill_names = _discover_skill_names()
    assert len(skill_names) == 13
    expected_data = [
        "plugin.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "hooks.json",
        "rules/AGENTS.md",
        "pcp/base.md",
        *(f"skills/{name}/SKILL.md" for name in skill_names),
    ]
    forbidden_markers = ("/.ops/", "__pycache__/", ".pyc")

    with zipfile.ZipFile(wheels[0], "r") as zf:
        whl_names = [n.replace("\\", "/") for n in zf.namelist()]
        leaked = [n for n in whl_names if n.startswith(".ops/") or any(m in n for m in forbidden_markers)]
        assert leaked == [], f"Leaked forbidden entries in wheel: {leaked}"
        assert "scripts/rsi_metrics.py" in whl_names

        for rel in expected_data:
            suffix = f".data/data/share/fractalpus/{rel}"
            assert any(n.endswith(suffix) for n in whl_names), f"Missing {suffix!r} in wheel"

        meta_files = [n for n in whl_names if n.endswith(".dist-info/METADATA")]
        assert len(meta_files) == 1, meta_files
        headers = zf.read(meta_files[0]).decode("utf-8").split("\n\n", 1)[0].splitlines()
        runtime_reqs = [
            line for line in headers if line.startswith("Requires-Dist:") and "; extra ==" not in line
        ]
        assert runtime_reqs == [], f"Wheel declares runtime dependencies: {runtime_reqs}"

    with tarfile.open(sdists[0], "r:gz") as tf:
        sdist_names = [n.replace("\\", "/") for n in tf.getnames()]
        leaked_sdist = [n for n in sdist_names if any(m in n for m in forbidden_markers)]
        assert leaked_sdist == [], f"Leaked forbidden entries in sdist: {leaked_sdist}"
        assert any(n.endswith("/scripts/rsi_metrics.py") for n in sdist_names)

        for rel in expected_data:
            assert any(n.endswith(f"/{rel}") for n in sdist_names), f"Missing /{rel!r} in sdist"


def test_dynamic_semver_version_parity() -> None:
    pyproject_version = _read_pyproject_version(PYPROJECT_PATH)
    plugin_version = str(json.loads(PLUGIN_JSON_PATH.read_text(encoding="utf-8"))["version"]).strip()

    assert SEMVER_RE.match(pyproject_version), f"Invalid SemVer in pyproject.toml: {pyproject_version!r}"
    assert plugin_version == pyproject_version, (
        f"plugin.json version {plugin_version!r} != pyproject.toml version {pyproject_version!r}"
    )

    changelog = CHANGELOG_PATH.read_text(encoding="utf-8")
    assert f"## [{pyproject_version}]" in changelog, (
        f"Missing changelog heading '## [{pyproject_version}]' in CHANGELOG.md"
    )
