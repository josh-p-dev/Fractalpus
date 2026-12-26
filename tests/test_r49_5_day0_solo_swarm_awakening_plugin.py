"""Behavioral, schema, and parity tests for Rev 49 Octopus-5 Antigravity and Codex integration."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JSON = REPO_ROOT / "plugin.json"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_public_hygiene  # noqa: E402

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

REQUIRED_TOP_LEVEL_KEYS: frozenset[str] = frozenset({
    "name",
    "displayName",
    "version",
    "logo",
    "author",
    "repository",
    "description",
    "suggestedPrompts",
})

_SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def _load_plugin_json() -> dict[str, object]:
    raw = PLUGIN_JSON.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert isinstance(data, dict), "plugin.json must be a JSON object"
    return data


def _read_pyproject_version(path: Path) -> str:
    """Derive [project].version dynamically via tomllib (3.11+) or regex fallback."""
    text = path.read_text(encoding="utf-8")
    if _tomllib is not None:
        data = _tomllib.loads(text)
        project = data.get("project")
        assert isinstance(project, dict), "pyproject.toml missing [project] table"
        version = project.get("version")
        assert isinstance(version, str) and version.strip(), (
            "pyproject.toml missing valid [project].version"
        )
        return version.strip()

    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    version_re = re.compile(r'^\s*version\s*=\s*(?:"([^"]+)"|\'([^\']+)\')\s*(?:#.*)?$')
    in_project = False
    for line in text.splitlines():
        sec_match = section_re.match(line)
        if sec_match:
            in_project = sec_match.group(1).strip() == "project"
            continue
        if in_project:
            ver_match = version_re.match(line)
            if ver_match:
                val = ver_match.group(1) if ver_match.group(1) is not None else ver_match.group(2)
                assert val and val.strip()
                return val.strip()
    raise AssertionError("Could not locate [project].version in pyproject.toml")


def test_plugin_json_has_required_top_level_keys() -> None:
    data = _load_plugin_json()
    missing = sorted(REQUIRED_TOP_LEVEL_KEYS - set(data.keys()))
    assert not missing, f"plugin.json missing required top-level keys: {missing}"


def test_plugin_json_version_matches_pyproject_and_is_semver() -> None:
    data = _load_plugin_json()
    plugin_version = data.get("version")
    assert isinstance(plugin_version, str) and plugin_version.strip()
    pyproject_version = _read_pyproject_version(PYPROJECT_TOML)
    assert _SEMVER_RE.match(plugin_version), f"Invalid SemVer in plugin.json: {plugin_version!r}"
    assert _SEMVER_RE.match(pyproject_version), (
        f"Invalid SemVer in pyproject.toml: {pyproject_version!r}"
    )
    assert plugin_version == pyproject_version, (
        f"plugin.json version {plugin_version!r} != pyproject.toml version {pyproject_version!r}"
    )


def test_mcp_config_mounts_local_living_mcp_server() -> None:
    assert "mcpServers" not in _load_plugin_json()
    config = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["fractalpus"]
    assert server["command"] == "fractalpus"
    assert server["args"] == ["mcp", "serve"]
    assert server["env"]["PYTHONUTF8"] == "1"
    assert server.get("disabled", False) is False
    assert not {"url", "serverUrl", "httpUrl"}.intersection(server)


def test_antigravity_discovers_one_living_mcp_server() -> None:
    agy = shutil.which("agy")
    if agy is None:
        pytest.skip("Antigravity CLI is not installed")
    proc = subprocess.run(
        [agy, "plugin", "validate", ".", "--strict", "--json"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(proc.stdout)
    assert report["components"]["mcpServers"] == 1
    assert not report["findings"]


def test_stop_and_codex_session_end_run_the_octopus_hook(tmp_path: Path) -> None:
    hooks = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    stop = hooks["fractalpus-session-end-octopus"]
    assert stop["enabled"] is True and "SessionEnd" not in stop
    assert stop["Stop"][0]["command"] == "python ./hooks/session_end_octopus_hook.py"

    templates = REPO_ROOT / "templates"
    codex = json.loads((templates / "codex_hooks.json").read_text(encoding="utf-8"))["hooks"]
    handler = codex["SessionEnd"][0]["hooks"][0]
    assert handler["timeout"] == 1
    assert handler["command"] == codex["Stop"][0]["hooks"][0]["command"]
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".ops").mkdir()
    shutil.copyfile(templates / "codex_run_hook.py", tmp_path / ".codex" / "run_hook.py")
    payload = {"hook_event_name": "SessionEnd", "reason": "other", "cwd": str(tmp_path)}
    env = dict(os.environ, FRACTALPUS_ROOT=str(REPO_ROOT), FRACTALPUS_OPS_DIR=str(tmp_path / ".ops"))
    proc = subprocess.run(
        shlex.split(handler["command"]), input=json.dumps(payload), cwd=tmp_path,
        env=env, capture_output=True, text=True, timeout=handler["timeout"],
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["organ"] == "session_end_octopus_hook"
    assert result["event_type"] == "SessionEnd"


def test_plugin_json_description_highlights_octopus_v4_day0_and_living_mcp() -> None:
    data = _load_plugin_json()
    description = data.get("description")
    assert isinstance(description, str) and description.strip()
    assert "Octopus v4" in description
    assert "Dual-Scale" in description
    assert "Solo" in description
    assert "swarm" in description.lower()
    assert "#unlimited" in description
    assert "L0->L3" in description
    assert "Day-0" in description
    assert "Living MCP" in description


def test_plugin_json_suggested_prompts_cover_core_commands() -> None:
    data = _load_plugin_json()
    prompts = data.get("suggestedPrompts")
    assert isinstance(prompts, list) and len(prompts) <= 3
    assert all(isinstance(p, str) and p.strip() for p in prompts)
    combined = "\n".join(prompts)
    for cmd in ("/init-org", "/l0", "/pcp"):
        assert cmd in combined, f"suggestedPrompts missing command {cmd}"


def test_plugin_json_passes_public_hygiene_scan() -> None:
    text = PLUGIN_JSON.read_text(encoding="utf-8")
    findings = check_public_hygiene.scan_file_text("plugin.json", text)
    assert findings == [], f"Public hygiene violations in plugin.json: {findings}"
