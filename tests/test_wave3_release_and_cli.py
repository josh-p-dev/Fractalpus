"""Wave 3 E2E tests for wheel bundling parity (#39), `fractalpus metrics` CLI (#40), and doc-drift guard."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tarfile
import types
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

PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
PLUGIN_JSON_PATH = REPO_ROOT / "plugin.json"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
RELEASE_YML_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"
_METRICS_CLI_SCRIPT = SCRIPTS_DIR / "fractalpus_cli.py"
_GENERATED_UTC_RE = re.compile(r"(\*\*Generated \(UTC\):\*\* `)[^`]+(`)")
DOC_PATHS = {
    "README.md": REPO_ROOT / "README.md",
    "llms.txt": REPO_ROOT / "llms.txt",
    "docs/AGENT-SETUP.md": REPO_ROOT / "docs" / "AGENT-SETUP.md",
}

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


# === Issue #39: Wheel bundling parity, hard release CI assertions, and SemVer parity ===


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
    assert len(skill_names) >= 18, f"Expected >= 18 skills on disk, got {len(skill_names)}: {skill_names}"
    assert "exorcise" in skill_names, f"Missing exorcise skill on disk: {skill_names}"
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
    assert "fractalpus/_plugin_root/{rel}" in step_text
    assert 'replace("\\\\", "/")' in step_text

    skill_names = _discover_skill_names()
    assert len(skill_names) >= 18, f"Expected >= 18 skills on disk, got {len(skill_names)}: {skill_names}"
    assert "exorcise" in skill_names, f"Missing exorcise skill on disk: {skill_names}"
    for required in (
        "fractalpus/_plugin_root/scripts/rsi_metrics.py",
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
    assert len(skill_names) >= 18, f"Expected >= 18 skills on disk, got {len(skill_names)}: {skill_names}"
    assert "exorcise" in skill_names, f"Missing exorcise skill on disk: {skill_names}"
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
        assert "fractalpus/_plugin_root/scripts/rsi_metrics.py" in whl_names
        colliding = [n for n in whl_names if n.startswith(("scripts/", "hooks/"))]
        assert colliding == [], f"Wheel leaks top-level colliding packages: {colliding}"

        for rel in expected_data:
            member = f"fractalpus/_plugin_root/{rel}"
            assert member in whl_names, f"Missing {member!r} in wheel"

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


# === Issue #40: fractalpus metrics CLI E2E ===


def _metrics_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_metrics_cli(
    args: list[str],
    *,
    cwd: Path | None = None,
    use_module: bool = False,
) -> subprocess.CompletedProcess[str]:
    if use_module:
        cmd = [sys.executable, "-B", "-m", "scripts.fractalpus_cli", "metrics", *args]
    else:
        cmd = [sys.executable, "-B", str(_METRICS_CLI_SCRIPT), "metrics", *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO_ROOT),
        env=_metrics_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _make_synthetic_ops_dir(base: Path) -> Path:
    ops = base / "ops_synthetic"
    ops.mkdir(parents=True, exist_ok=True)
    _write_json_file(
        ops / "MANIFEST_WAVE1.json",
        {
            "project_id": "proj-metrics-e2e",
            "conversations": [
                {
                    "slot": "l2_build_a",
                    "conversation_id": "cid-w1-a",
                    "effective_model_arg": "synth-model-l2-a",
                    "launch_utc": "2026-12-19T01:00:00Z",
                    "output_dir": str(ops / "wave1" / "l2_build_a"),
                    "pcp_level": "L2",
                    "pcp_role": "builder",
                },
                {
                    "slot": "l2_build_b",
                    "conversation_id": "cid-w1-b",
                    "effective_model_arg": "synth-model-l2-b",
                    "launch_utc": "2026-12-19T01:01:00Z",
                    "output_dir": str(ops / "wave1" / "l2_build_b"),
                    "pcp_level": "L2",
                    "pcp_role": "verifier",
                },
            ],
        },
    )
    _write_json_file(
        ops / "wave1" / "l2_build_a" / "DONE.json",
        {
            "slot": "l2_build_a",
            "status": "completed",
            "conversation_id": "cid-w1-a",
            "completed_utc": "2026-12-19T01:05:00Z",
            "issues": [40],
        },
    )
    _write_json_file(
        ops / "wave1" / "l2_build_b" / "DONE.json",
        {
            "slot": "l2_build_b",
            "status": "completed",
            "conversation_id": "cid-w1-b",
            "completed_utc": "2026-12-19T01:06:00Z",
        },
    )
    return ops


def _normalize_generated_ts(markdown: str) -> str:
    return _GENERATED_UTC_RE.sub(r"\1<TS>\2", markdown)


class TestFractalpusMetricsCLI:
    """Issue #40: E2E coverage for `fractalpus metrics`."""

    def test_metrics_json_synthetic_fixture(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json"])
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["conversations_total"] == 2
        assert data["overall"]["completed_done_count"] == 2
        assert "wave1" in data["waves"]
        assert data["waves"]["wave1"]["conversations_total"] == 2
        assert data["waves"]["wave1"]["completed_done_count"] == 2
        assert data["waves"]["wave1"]["wall_clock_seconds"] == 360.0

    def test_metrics_module_invocation_json(self, tmp_path: Path) -> None:
        """Exercises `from scripts import rsi_metrics` package-import path."""
        ops = _make_synthetic_ops_dir(tmp_path)
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json"], use_module=True)
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["completed_done_count"] == 2

    def test_metrics_markdown_and_default_match(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)
        proc_md = _run_metrics_cli(["--ops-dir", str(ops), "--markdown"])
        proc_default = _run_metrics_cli(["--ops-dir", str(ops)])

        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_default.returncode == 0, proc_default.stderr
        assert proc_md.stdout.startswith("# Fractalpus RSI Telemetry Report")
        assert "| `wave1` | 2 | 2 |" in proc_md.stdout
        assert _normalize_generated_ts(proc_default.stdout) == _normalize_generated_ts(proc_md.stdout)

    def test_metrics_empty_ops_dir(self, tmp_path: Path) -> None:
        empty_ops = tmp_path / "ops_empty"
        empty_ops.mkdir()

        proc_json = _run_metrics_cli(["--ops-dir", str(empty_ops), "--json"])
        assert proc_json.returncode == 0, proc_json.stderr
        data = json.loads(proc_json.stdout)
        assert data["schema_version"] == "1.0"
        assert data["overall"]["conversations_total"] == 0
        assert data["overall"]["completed_done_count"] == 0
        assert data["waves"] == {}

        proc_md = _run_metrics_cli(["--ops-dir", str(empty_ops), "--markdown"])
        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_md.stdout.startswith("# Fractalpus RSI Telemetry Report")
        assert "no wave directories detected" in proc_md.stdout

    def test_metrics_nonexistent_ops_dir(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist"
        proc = _run_metrics_cli(["--ops-dir", str(missing), "--json"])
        assert proc.returncode == 2
        assert proc.stderr.strip() != ""
        assert "does not exist" in proc.stderr

    def test_metrics_unconfigured_cwd(self, tmp_path: Path) -> None:
        isolated = tmp_path / "unconfigured_repo"
        isolated.mkdir()
        proc = _run_metrics_cli([], cwd=isolated)
        assert proc.returncode == 2
        assert proc.stderr.strip() != ""
        assert "--ops-dir is required" in proc.stderr

    def test_metrics_mutually_exclusive_flags(self, tmp_path: Path) -> None:
        ops = tmp_path / "ops"
        ops.mkdir()
        proc = _run_metrics_cli(["--ops-dir", str(ops), "--json", "--markdown"])
        assert proc.returncode == 2
        assert "not allowed with argument" in proc.stderr

    def test_metrics_missing_module_clean_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import fractalpus_cli

        monkeypatch.setattr(fractalpus_cli, "_try_load_rsi_metrics_module", lambda: None)
        ops = tmp_path / "ops"
        ops.mkdir()

        rc_text = fractalpus_cli.main(["metrics", "--ops-dir", str(ops)])
        captured_text = capsys.readouterr()
        assert rc_text == 1
        assert "rsi_metrics" in captured_text.err
        assert captured_text.out == ""

        rc_json = fractalpus_cli.main(["metrics", "--ops-dir", str(ops), "--json"])
        captured_json = capsys.readouterr()
        assert rc_json == 1
        err_payload = json.loads(captured_json.out)
        assert "error" in err_payload
        assert "rsi_metrics" in err_payload["error"]

    def test_metrics_module_without_main_clean_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from scripts import fractalpus_cli

        monkeypatch.setattr(
            fractalpus_cli,
            "_try_load_rsi_metrics_module",
            lambda: types.SimpleNamespace(),
        )
        ops = tmp_path / "ops"
        ops.mkdir()

        rc_text = fractalpus_cli.main(["metrics", "--ops-dir", str(ops)])
        captured_text = capsys.readouterr()
        assert rc_text == 1
        assert "rsi_metrics" in captured_text.err

        rc_json = fractalpus_cli.main(["metrics", "--ops-dir", str(ops), "--json"])
        captured_json = capsys.readouterr()
        assert rc_json == 1
        assert "error" in json.loads(captured_json.out)

    def test_metrics_out_writes_file(self, tmp_path: Path) -> None:
        ops = _make_synthetic_ops_dir(tmp_path)

        out_json = tmp_path / "reports" / "telemetry.json"
        proc_json = _run_metrics_cli(["--ops-dir", str(ops), "--json", "--out", str(out_json)])
        assert proc_json.returncode == 0, proc_json.stderr
        assert proc_json.stdout == ""
        assert out_json.is_file()
        parsed = json.loads(out_json.read_text(encoding="utf-8"))
        assert parsed["schema_version"] == "1.0"
        assert parsed["waves"]["wave1"]["completed_done_count"] == 2

        out_md = tmp_path / "reports" / "telemetry.md"
        proc_md = _run_metrics_cli(["--ops-dir", str(ops), "--markdown", "--out", str(out_md)])
        assert proc_md.returncode == 0, proc_md.stderr
        assert proc_md.stdout == ""
        assert out_md.is_file()
        content = out_md.read_text(encoding="utf-8")
        assert content.startswith("# Fractalpus RSI Telemetry Report")
        assert "| `wave1` | 2 | 2 |" in content


# === Wave-3 v1.1.0 Mechanical Doc-Drift Guards ===


def _read_docs() -> dict[str, str]:
    return {name: path.read_text(encoding="utf-8") for name, path in DOC_PATHS.items()}


def _discover_cli_subcommands() -> list[str]:
    parser = fractalpus_cli.build_parser()
    subcommands: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and isinstance(action.choices, dict):
            for name in action.choices:
                if not name.startswith("_") and name not in subcommands:
                    subcommands.append(name)
    assert subcommands, "Expected build_parser() to register at least one CLI subcommand"
    return sorted(subcommands)


def test_cli_subcommands_documented_without_drift() -> None:
    """Every registered CLI subcommand and `fractalpus metrics` must appear in core docs."""
    docs = _read_docs()
    subcommands = _discover_cli_subcommands()

    for doc_name, content in docs.items():
        missing = [cmd for cmd in subcommands if f"fractalpus {cmd}" not in content]
        assert not missing, f"{doc_name} is missing CLI subcommands: {missing}"
        assert "fractalpus metrics" in content, f"{doc_name} must document `fractalpus metrics`"


def test_version_and_changelog_parity() -> None:
    """Live version must match between plugin.json, pyproject.toml, and CHANGELOG.md."""
    plugin_data = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    plugin_version = str(plugin_data["version"]).strip()

    pyproject_version, err = check_public_hygiene._read_pyproject_version(REPO_ROOT / "pyproject.toml")
    assert err is None, f"Failed to read pyproject.toml version: {err}"
    assert pyproject_version == plugin_version, (
        f"Version mismatch: plugin.json={plugin_version!r} vs pyproject.toml={pyproject_version!r}"
    )

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    expected_heading = f"## [{plugin_version}]"
    assert expected_heading in changelog, (
        f"CHANGELOG.md is missing heading {expected_heading!r} for live version {plugin_version!r}"
    )


def test_all_skills_documented_in_core_docs() -> None:
    """Every bundled skill under skills/*/SKILL.md must be listed in llms.txt and core docs."""
    skill_names = sorted(p.parent.name for p in (REPO_ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_names) >= 18, f"Expected >= 18 bundled skills, found {len(skill_names)}: {skill_names}"
    assert "exorcise" in skill_names, f"Missing exorcise skill on disk: {skill_names}"

    docs = _read_docs()
    for doc_name in ("llms.txt", "README.md", "docs/AGENT-SETUP.md"):
        content = docs[doc_name]
        missing = [name for name in skill_names if name not in content]
        assert not missing, f"{doc_name} is missing bundled skills: {missing}"


def test_all_pcp_roles_documented_in_core_docs() -> None:
    """Every DRY role in pcp/roles/*.md must be documented in llms.txt, README.md, and AGENT-SETUP.md."""
    role_names = sorted(p.stem for p in (REPO_ROOT / "pcp" / "roles").glob("*.md"))
    assert len(role_names) >= 1 and len(role_names) == len(set(role_names)), (
        f"Expected non-empty unique PCP roles, found {len(role_names)}: {role_names}"
    )

    docs = _read_docs()
    for doc_name in ("llms.txt", "README.md", "docs/AGENT-SETUP.md"):
        content = docs[doc_name]
        missing = [role for role in role_names if role not in content]
        assert not missing, f"{doc_name} is missing PCP roles: {missing}"


def test_wave3_key_capabilities_documented() -> None:
    """Core docs must cover Wave-3+ capabilities, live version, and key runtime modules."""
    docs = _read_docs()
    live_version = fractalpus_cli.get_plugin_version()
    required_terms = (
        "fractalpus metrics",
        live_version,
        "fractal_topology_guard.py",
        "pcp_recovery_hook.py",
        "rsi_metrics.py",
        "pcp_engine.py",
    )
    for doc_name, content in docs.items():
        missing = [term for term in required_terms if term not in content]
        assert not missing, f"{doc_name} is missing Wave-3 terms: {missing}"
