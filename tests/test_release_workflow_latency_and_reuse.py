"""Behavioral tests for release.yml latency budgets and native Blood reuse."""

from __future__ import annotations

import ast
import inspect
import re
import subprocess
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _parse_workflow_yaml(text: str) -> dict[str, Any]:
    """Parse release.yml using PyYAML if available, else a minimal stdlib fallback."""
    try:
        import yaml  # type: ignore[import-untyped]

        data = yaml.safe_load(text)
        assert isinstance(data, dict)
        return data
    except ImportError:
        pass

    # Stdlib fallback parser sufficient for jobs -> <job> -> steps -> {name, id, if, uses, timeout-minutes, run}
    jobs: dict[str, dict[str, Any]] = {}
    lines = text.splitlines()
    in_jobs = False
    current_job: str | None = None
    in_steps = False
    current_step: dict[str, Any] | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))

        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            in_steps = False
            current_step = None
            i += 1
            continue

        if not in_jobs:
            i += 1
            continue

        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1].strip()
            jobs[current_job] = {"steps": []}
            in_steps = False
            current_step = None
            i += 1
            continue

        if current_job is None:
            i += 1
            continue

        if indent == 4 and stripped == "steps:":
            in_steps = True
            current_step = None
            i += 1
            continue

        if indent == 4:
            in_steps = False
            current_step = None
            i += 1
            continue

        if in_steps and indent == 6 and stripped.startswith("- "):
            current_step = {}
            jobs[current_job]["steps"].append(current_step)
            rest = stripped[2:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                current_step[k.strip()] = _unquote(v.strip())
            i += 1
            continue

        if in_steps and current_step is not None and indent == 8 and ":" in stripped:
            k, v = stripped.split(":", 1)
            key = k.strip()
            val = v.strip()
            if val in ("|", "|-", "|+", ">", ">-"):
                block_lines: list[str] = []
                i += 1
                while i < len(lines):
                    bline = lines[i]
                    if not bline.strip():
                        block_lines.append("")
                        i += 1
                        continue
                    bindent = len(bline) - len(bline.lstrip(" "))
                    if bindent <= 8:
                        break
                    block_lines.append(bline)
                    i += 1
                current_step[key] = textwrap.dedent("\n".join(block_lines))
                continue
            if key == "timeout-minutes":
                try:
                    current_step[key] = int(val)
                except ValueError:
                    current_step[key] = val
            else:
                current_step[key] = _unquote(val)
            i += 1
            continue

        i += 1

    return {"jobs": jobs}


def _load_workflow() -> dict[str, Any]:
    assert RELEASE_WORKFLOW.is_file(), f"Missing workflow file: {RELEASE_WORKFLOW}"
    return _parse_workflow_yaml(RELEASE_WORKFLOW.read_text(encoding="utf-8"))


def _extract_python_heredocs(run_script: str) -> list[str]:
    """Extract all <<'PY' ... PY embedded Python blocks from a step run script."""
    pattern = re.compile(r"<<'PY'\r?\n(.*?)\r?\n[ \t]*PY(?:\r?\n|$)", re.DOTALL)
    return [textwrap.dedent(match.group(1)) for match in pattern.finditer(run_script)]


def _get_step(workflow: dict[str, Any], job_name: str, *, step_id: str | None = None, step_name: str | None = None) -> dict[str, Any]:
    job = workflow["jobs"][job_name]
    for step in job.get("steps", []):
        if step_id is not None and step.get("id") == step_id:
            return step
        if step_name is not None and step.get("name") == step_name:
            return step
    raise AssertionError(f"Step not found in {job_name}: id={step_id!r}, name={step_name!r}")


def _load_collect_unified_native_paths() -> Callable[..., list[str]]:
    """Extract and compile collect_unified_native_paths from the native_reuse step without running reuse()."""
    workflow = _load_workflow()
    step = _get_step(workflow, "build-native-blood", step_id="native_reuse")
    run_script = step.get("run", "")
    assert isinstance(run_script, str) and run_script.strip(), "native_reuse step missing run script"
    heredocs = _extract_python_heredocs(run_script)
    assert heredocs, "native_reuse step has no embedded <<'PY' script"

    source = heredocs[0]
    tree = ast.parse(source, filename="release.yml:native_reuse")

    # Keep imports and function definitions only (skip top-level env reads and reuse() invocation).
    safe_body: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef))
    ]

    filtered_module = ast.Module(body=safe_body, type_ignores=[])
    ast.fix_missing_locations(filtered_module)

    namespace: dict[str, Any] = {}
    exec(compile(filtered_module, "release.yml:native_reuse", "exec"), namespace)  # noqa: S102
    fn = namespace.get("collect_unified_native_paths")
    assert callable(fn), "collect_unified_native_paths function not found in native_reuse step"
    return fn


def _invoke_collect(fn: Callable[..., list[str]], repo_root: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Call collect_unified_native_paths whether it accepts repo_root or uses cwd."""
    sig = inspect.signature(fn)
    if len(sig.parameters) == 0:
        monkeypatch.chdir(repo_root)
        return list(fn())
    return list(fn(repo_root))


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_temp_native_repo(tmp_path: Path) -> Path:
    """Create a real git repository mirroring the fractalpus-native workspace layout."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    native = repo / "fractalpus-native"
    (native / "workspace.blood").parent.mkdir(parents=True, exist_ok=True)
    (native / "workspace.blood").write_text(
        textwrap.dedent(
            """\
            Workspace {
              members: [
                ".",
                "sys_ffi",
                "cli",
                "autopilot",
              ],
              toolchain: "0.0.23",
            }
            """
        ),
        encoding="utf-8",
    )

    (native / "cli" / "src").mkdir(parents=True)
    (native / "cli" / "package.blood").write_text(
        textwrap.dedent(
            """\
            Package {
                name: "fractalpus_cli"
                version: "0.1.0"
                entry: "fractalpus_cli.main"
                deps: [
                    Dep { name: "autopilot", source: .Path { path: "../autopilot" }, caps: [] }
                    Dep { name: "sys_ffi", source: .Path { path: "../sys_ffi" }, caps: [] }
                ]
            }
            """
        ),
        encoding="utf-8",
    )
    (native / "cli" / "src" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    (native / "sys_ffi" / "src").mkdir(parents=True)
    (native / "sys_ffi" / "package.blood").write_text('Package { name: "sys_ffi" version: "0.1.0" deps: [] }\n', encoding="utf-8")
    (native / "sys_ffi" / "src" / "lib.blood").write_text("pub fn ping() -> i32 { 1 }\n", encoding="utf-8")

    (native / "autopilot" / "src").mkdir(parents=True)
    (native / "autopilot" / "package.blood").write_text(
        'Package { name: "autopilot" version: "0.1.0" deps: [ Dep { name: "sys_ffi", source: .Path { path: "../sys_ffi" }, caps: [] } ] }\n',
        encoding="utf-8",
    )
    (native / "autopilot" / "src" / "lib.blood").write_text("pub fn tick() -> i32 { 1 }\n", encoding="utf-8")

    (native / "scripts").mkdir(parents=True)
    (native / "scripts" / "build_windowless_pe.py").write_text("# windowless pe builder\n", encoding="utf-8")

    (native / "toolchain").mkdir(parents=True)
    (native / "toolchain" / "bootstrap_blood.py").write_text("# bootstrap\n", encoding="utf-8")

    # Standalone non-member *_s0 crates
    (native / "conflict_cone_s0" / "src").mkdir(parents=True)
    (native / "conflict_cone_s0" / "package.blood").write_text('Package { name: "conflict_cone_s0" }\n', encoding="utf-8")
    (native / "conflict_cone_s0" / "src" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    (native / "squad_spec_s0" / "src").mkdir(parents=True)
    (native / "squad_spec_s0" / "package.blood").write_text('Package { name: "squad_spec_s0" }\n', encoding="utf-8")
    (native / "squad_spec_s0" / "src" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "tag", "v1.0.0")
    return repo


# ---------------------------------------------------------------------------
# 1. Artifact Upload/Download Timeouts & Embedded Python Syntax
# ---------------------------------------------------------------------------


def test_all_artifact_steps_have_strict_timeout_minutes() -> None:
    """Every upload-artifact and download-artifact step must have timeout-minutes == 3 (1..5), with >= 8 steps."""
    workflow = _load_workflow()
    jobs = workflow.get("jobs", {})
    assert isinstance(jobs, dict) and jobs, "Workflow has no jobs"

    artifact_steps: list[tuple[str, str, Any]] = []
    for job_name, job_cfg in jobs.items():
        if not isinstance(job_cfg, dict):
            continue
        for step in job_cfg.get("steps", []):
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses", ""))
            if uses.startswith(("actions/upload-artifact", "actions/download-artifact")):
                step_label = str(step.get("name") or uses)
                timeout = step.get("timeout-minutes")
                artifact_steps.append((job_name, step_label, timeout))

    assert len(artifact_steps) >= 8, (
        f"Expected at least 8 upload/download-artifact steps across release.yml, found {len(artifact_steps)}: "
        f"{artifact_steps}"
    )

    for job_name, step_label, timeout in artifact_steps:
        assert isinstance(timeout, int) and not isinstance(timeout, bool), (
            f"Step {job_name} / {step_label!r} missing integer timeout-minutes (got {timeout!r})"
        )
        assert 1 <= timeout <= 5, (
            f"Step {job_name} / {step_label!r} timeout-minutes={timeout} outside [1, 5]"
        )
        assert timeout == 3, (
            f"Step {job_name} / {step_label!r} expected timeout-minutes=3, got {timeout}"
        )


def test_build_native_blood_embedded_python_heredocs_parse_cleanly() -> None:
    """Every <<'PY' ... PY embedded Python script in build-native-blood must parse cleanly with ast.parse."""
    workflow = _load_workflow()
    job = workflow["jobs"]["build-native-blood"]
    heredoc_count = 0
    for step in job.get("steps", []):
        run_script = step.get("run")
        if not isinstance(run_script, str):
            continue
        for idx, code in enumerate(_extract_python_heredocs(run_script)):
            heredoc_count += 1
            step_name = step.get("name", "<unnamed>")
            ast.parse(code, filename=f"build-native-blood:{step_name}#{idx}")

    assert heredoc_count >= 4, f"Expected >= 4 embedded Python heredocs in build-native-blood, found {heredoc_count}"


# ---------------------------------------------------------------------------
# 2. Dynamic collect_unified_native_paths Behavioral Tests
# ---------------------------------------------------------------------------


def test_collect_unified_native_paths_against_real_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """collect_unified_native_paths on the real repo includes workspace/cli/deps/scripts/toolchain and excludes standalone *_s0."""
    collect_fn = _load_collect_unified_native_paths()
    paths = _invoke_collect(collect_fn, REPO_ROOT, monkeypatch)
    path_set = set(paths)

    expected_present = {
        "fractalpus-native/workspace.blood",
        "fractalpus-native/cli/",
        "fractalpus-native/sys_ffi/",
        "fractalpus-native/autopilot/",
        "fractalpus-native/scripts/build_windowless_pe.py",
        "fractalpus-native/toolchain/",
    }
    missing = expected_present - path_set
    assert not missing, f"collect_unified_native_paths missing expected entries: {sorted(missing)}; got {paths}"

    assert "fractalpus-native/" not in path_set, "Must not include bare fractalpus-native/ catch-all"
    assert "fractalpus-native" not in path_set, "Must not include bare fractalpus-native catch-all"
    assert "fractalpus-native/conflict_cone_s0/" not in path_set, (
        "Must not include standalone non-member fractalpus-native/conflict_cone_s0/"
    )
    assert "fractalpus-native/squad_spec_s0/" not in path_set, (
        "Must not include standalone non-member fractalpus-native/squad_spec_s0/"
    )


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus-native/conflict_cone_s0/src/main.blood",
        "fractalpus-native/squad_spec_s0/package.blood",
    ],
)
def test_git_diff_ignores_standalone_non_member_s0_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
) -> None:
    """Changing only a standalone non-member *_s0 crate produces an EMPTY git diff against watch_paths."""
    repo = _init_temp_native_repo(tmp_path)
    collect_fn = _load_collect_unified_native_paths()
    watch_paths = _invoke_collect(collect_fn, repo, monkeypatch)

    target = repo / rel_path
    target.write_text(target.read_text(encoding="utf-8") + "// unrelated standalone edit\n", encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"edit {rel_path}")

    diff = _git(repo, "diff", "--name-only", "refs/tags/v1.0.0..HEAD", "--", *watch_paths).strip()
    assert diff == "", f"Expected empty diff for standalone non-member edit {rel_path}, got: {diff!r}"


@pytest.mark.parametrize(
    "rel_path",
    [
        "fractalpus-native/sys_ffi/src/lib.blood",
        "fractalpus-native/autopilot/src/lib.blood",
        "fractalpus-native/cli/src/main.blood",
        "fractalpus-native/workspace.blood",
        "fractalpus-native/scripts/build_windowless_pe.py",
    ],
)
def test_git_diff_triggers_rebuild_for_unified_native_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str,
) -> None:
    """Changing any unified native CLI dependency, workspace.blood, or windowless PE builder produces NON-EMPTY diff."""
    repo = _init_temp_native_repo(tmp_path)
    collect_fn = _load_collect_unified_native_paths()
    watch_paths = _invoke_collect(collect_fn, repo, monkeypatch)

    target = repo / rel_path
    target.write_text(target.read_text(encoding="utf-8") + "\n// trigger rebuild\n", encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"edit {rel_path}")

    diff = _git(repo, "diff", "--name-only", "refs/tags/v1.0.0..HEAD", "--", *watch_paths).strip()
    assert diff != "", f"Expected non-empty diff for {rel_path}, but git diff was empty (watch_paths={watch_paths})"
    assert rel_path in diff.splitlines(), f"Expected {rel_path} in diff output, got: {diff!r}"


def test_collect_unified_native_paths_fails_closed_on_missing_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing workspace.blood must raise ValueError (fail closed)."""
    repo = _init_temp_native_repo(tmp_path)
    (repo / "fractalpus-native" / "workspace.blood").unlink()
    collect_fn = _load_collect_unified_native_paths()

    with pytest.raises(ValueError):
        _invoke_collect(collect_fn, repo, monkeypatch)


def test_collect_unified_native_paths_fails_closed_on_malformed_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed workspace.blood without a valid members list must raise ValueError."""
    repo = _init_temp_native_repo(tmp_path)
    (repo / "fractalpus-native" / "workspace.blood").write_text("Workspace { broken }\n", encoding="utf-8")
    collect_fn = _load_collect_unified_native_paths()

    with pytest.raises(ValueError):
        _invoke_collect(collect_fn, repo, monkeypatch)


def test_collect_unified_native_paths_fails_closed_on_missing_cli_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing cli/package.blood must raise ValueError."""
    repo = _init_temp_native_repo(tmp_path)
    (repo / "fractalpus-native" / "cli" / "package.blood").unlink()
    collect_fn = _load_collect_unified_native_paths()

    with pytest.raises(ValueError):
        _invoke_collect(collect_fn, repo, monkeypatch)


def test_collect_unified_native_paths_fails_closed_on_broken_path_dep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A .Path dependency pointing to a non-existent directory must raise ValueError."""
    repo = _init_temp_native_repo(tmp_path)
    (repo / "fractalpus-native" / "cli" / "package.blood").write_text(
        textwrap.dedent(
            """\
            Package {
                name: "fractalpus_cli"
                version: "0.1.0"
                deps: [
                    Dep { name: "ghost_dep", source: .Path { path: "../does_not_exist" }, caps: [] }
                ]
            }
            """
        ),
        encoding="utf-8",
    )
    collect_fn = _load_collect_unified_native_paths()

    with pytest.raises(ValueError):
        _invoke_collect(collect_fn, repo, monkeypatch)


# ---------------------------------------------------------------------------
# 3. Windows fractalpus-nativew-windows-x86_64.exe Reuse Contract Test
# ---------------------------------------------------------------------------


def test_windows_windowless_binary_reuse_contract() -> None:
    """native_reuse must verify and stage fractalpus-nativew.exe on Windows, and the build step must be gated."""
    workflow = _load_workflow()
    reuse_step = _get_step(workflow, "build-native-blood", step_id="native_reuse")
    reuse_script = str(reuse_step.get("run", ""))

    assert "fractalpus-nativew-windows-x86_64.exe" in reuse_script, (
        "native_reuse must download and verify fractalpus-nativew-windows-x86_64.exe on Windows"
    )
    assert "hmac.compare_digest" in reuse_script, (
        "native_reuse must verify SHA-256 digests with hmac.compare_digest"
    )
    assert "build_windowless_pe.py" in reuse_script and "--verify" in reuse_script, (
        "native_reuse must run build_windowless_pe.py --verify on the reused Windows windowless binary"
    )
    assert "subsystem" in reuse_script and "2" in reuse_script, (
        "native_reuse must assert subsystem == 2 for the reused Windows windowless binary"
    )
    assert "fractalpus-nativew.exe" in reuse_script and "dist-native" in reuse_script, (
        "native_reuse must stage both fractalpus-nativew-windows-x86_64.exe and fractalpus-nativew.exe in dist-native/"
    )

    win_build_step = _get_step(
        workflow,
        "build-native-blood",
        step_name="Build & verify windowless Windows Blood binary (fractalpus-nativew.exe)",
    )
    condition = str(win_build_step.get("if", "")).strip()
    assert condition == "steps.native_reuse.outputs.reused != 'true' && runner.os == 'Windows'", (
        f"Windowless Windows build step must be gated on native_reuse != 'true' && runner.os == 'Windows', "
        f"got: {condition!r}"
    )
