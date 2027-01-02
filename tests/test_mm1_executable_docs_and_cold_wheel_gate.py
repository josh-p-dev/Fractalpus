"""MM-1 (#9968): Unmocked tests for executable docs & cold-wheel isolated gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from fractalpus.vitals.verify_docs_and_cold_wheel import (
    DEFAULT_DOC_SOURCES,
    SCHEMA_VERSION,
    build_stripped_env,
    build_wheel_zipfile_offline,
    check_cold_wheel,
    discover_source_cells_packages,
    execute_documented_commands,
    extract_commands_from_sources,
    extract_json_mcp_commands,
    extract_python_emitted_commands,
    extract_shell_commands,
    init_empty_git_repo,
    main,
    run_gate,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_minimal_wheel(wheel_path: Path, files: dict[str, str]) -> Path:
    """Create a valid minimal ``.whl`` archive strictly offline using stdlib ``zipfile``."""
    wheel_path.parent.mkdir(parents=True, exist_ok=True)
    dist_info = "fractalpus-0.0.1.dist-info"
    all_files = {
        **files,
        f"{dist_info}/METADATA": "Metadata-Version: 2.1\nName: fractalpus\nVersion: 0.0.1\n",
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nGenerator: mm1-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist_info}/RECORD": "",
    }
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in all_files.items():
            zf.writestr(arcname, content.encode("utf-8"))
    return wheel_path


def _repo_python_env(tmp_path: Path) -> tuple[dict[str, str], Path]:
    empty_repo = init_empty_git_repo(tmp_path / "empty_git_repo")
    env = build_stripped_env(tmp_path / "venv_unused", tmp_path / "sandbox_home")
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env, empty_repo


def test_extracts_all_default_sources_including_json_mcp_and_emitter() -> None:
    scanned, commands, errors = extract_commands_from_sources(REPO_ROOT)
    assert errors == []
    assert tuple(scanned) == DEFAULT_DOC_SOURCES
    kinds = {cmd.kind for cmd in commands}
    assert {"shell", "json_mcp"}.issubset(kinds)
    argvs = {cmd.argv for cmd in commands}
    assert ("fractalpus", "mcp", "serve") in argvs
    # ONB-TRUTH-2 (#9973) replaced broken `fractalpus hook run ...` emitter
    # commands with direct `python hooks/...` paths; ensure they do not regress.
    assert ("fractalpus", "hook", "run", "session_start") not in argvs
    assert ("fractalpus", "hook", "run", "pre_tool_use") not in argvs


def test_extractors_handle_shell_json_mcp_and_python_ast() -> None:
    md = (
        "```bash\n"
        "fractalpus bogus-flag\n"
        "python3 -m fractalpus status --repo .\n"
        "```\n"
        '{"mcpServers": {"fractalpus": {"command": "fractalpus", "args": ["mcp", "serve"]}}}\n'
    )
    shell_cmds = extract_shell_commands(md, "README.md")
    assert [c.argv for c in shell_cmds] == [
        ("fractalpus", "bogus-flag"),
        ("fractalpus", "status", "--repo", "."),
    ]
    mcp_cmds = extract_json_mcp_commands(md, "README.md")
    assert [c.argv for c in mcp_cmds] == [("fractalpus", "mcp", "serve")]

    py_src = 'CMD = "fractalpus hook run session_start"\n'
    py_cmds = extract_python_emitted_commands(py_src, "emitter.py")
    assert [c.argv for c in py_cmds] == [("fractalpus", "hook", "run", "session_start")]


def test_synthetic_broken_flag_fails_closed(tmp_path: Path) -> None:
    doc = "```bash\nfractalpus bogus-flag\n```\n"
    cmds = extract_shell_commands(doc, "synthetic.md")
    assert len(cmds) == 1
    env, empty_repo = _repo_python_env(tmp_path)

    results = execute_documented_commands(
        cmds,
        python_exe=Path(sys.executable),
        env=env,
        cwd=empty_repo,
        timeout_s=45.0,
    )
    assert len(results) == 1
    assert results[0].skipped is False
    assert results[0].returncode == 2
    assert results[0].passed is False
    assert "EC=2" in results[0].reason


def test_synthetic_json_mcp_bogus_flag_fails_closed(tmp_path: Path) -> None:
    snippet = '{"command": "fractalpus", "args": ["--bogus-mm1-flag"]}\n'
    cmds = extract_json_mcp_commands(snippet, "mcp.md")
    assert [c.argv for c in cmds] == [("fractalpus", "--bogus-mm1-flag")]
    env, empty_repo = _repo_python_env(tmp_path)

    results = execute_documented_commands(
        cmds,
        python_exe=Path(sys.executable),
        env=env,
        cwd=empty_repo,
        timeout_s=45.0,
    )
    assert len(results) == 1
    assert results[0].skipped is False
    assert results[0].returncode == 2
    assert results[0].passed is False


def test_synthetic_wheel_missing_cells_subpackage_fails_closed(tmp_path: Path) -> None:
    src_repo = tmp_path / "src_repo"
    (src_repo / "fractalpus" / "alpha_cells").mkdir(parents=True)
    (src_repo / "fractalpus" / "beta_cells").mkdir(parents=True)
    (src_repo / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (src_repo / "fractalpus" / "alpha_cells" / "__init__.py").write_text("", encoding="utf-8")
    (src_repo / "fractalpus" / "beta_cells" / "__init__.py").write_text("", encoding="utf-8")

    # Wheel intentionally omits fractalpus.beta_cells.
    whl = _write_minimal_wheel(
        tmp_path / "fractalpus-0.0.1-py3-none-any.whl",
        {
            "fractalpus/__init__.py": "",
            "fractalpus/__main__.py": "raise SystemExit(0)\n",
            "fractalpus/alpha_cells/__init__.py": "",
        },
    )

    result = check_cold_wheel(src_repo, wheel_path=whl, timeout_s=15.0)
    assert result.site_packages_isolated is True
    assert result.cells_parity.missing_in_wheel == ("fractalpus.beta_cells",)
    assert "fractalpus.beta_cells" in result.cells_parity.import_errors
    assert result.cells_parity.passed is False
    assert result.passed is False
    assert any("beta_cells" in err for err in result.errors)


def test_stripped_env_excludes_native_binary_dirs(tmp_path: Path) -> None:
    venv_dir = tmp_path / "venv"
    scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    (scripts_dir / bin_name).write_bytes(b"")

    env = build_stripped_env(venv_dir, tmp_path / "home")
    assert shutil.which("fractalpus-native", path=env["PATH"]) is None
    assert shutil.which("fractalpus-native.exe", path=env["PATH"]) is None
    assert str(scripts_dir) not in env["PATH"].split(os.pathsep)


def test_real_repo_cold_wheel_builds_offline_and_reports_honestly(tmp_path: Path) -> None:
    wheel_path = build_wheel_zipfile_offline(REPO_ROOT, tmp_path / "wheels")
    assert wheel_path.is_file()
    assert wheel_path.suffix == ".whl"

    source_cells = discover_source_cells_packages(REPO_ROOT)
    assert len(source_cells) > 0

    report = run_gate(
        REPO_ROOT,
        wheel_path=wheel_path,
        run_cold_wheel=True,
        execute_commands=False,
        timeout_s=30.0,
    )
    assert report.schema_version == SCHEMA_VERSION
    assert report.cold_wheel is not None
    assert report.cold_wheel.site_packages_isolated is True
    assert report.cold_wheel.fractalpus_file != ""
    assert str(REPO_ROOT).lower() not in report.cold_wheel.fractalpus_file.lower()
    # Gate status and exit code must be strictly fail-closed.
    assert report.passed == (len(report.errors) == 0)
    assert report.exit_code == (0 if report.passed else 1)


def test_cli_exit_code_fails_closed_on_missing_source(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.vitals.verify_docs_and_cold_wheel",
            "--repo-root",
            str(tmp_path),
            "--skip-cold-wheel",
            "--skip-commands",
            "--json",
        ],
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["passed"] is False
    assert payload["status"] == "fail"
    assert len(payload["errors"]) == len(DEFAULT_DOC_SOURCES)


def test_main_direct_invocation_returns_int(tmp_path: Path) -> None:
    rc = main(
        [
            "--repo-root",
            str(tmp_path),
            "--skip-cold-wheel",
            "--skip-commands",
        ]
    )
    assert rc == 1


def test_commands_entrypoint_dispatches_docs_cold_wheel(tmp_path: Path, capsys: object) -> None:
    import argparse

    from fractalpus.commands import docs_cold_wheel_cmd

    assert docs_cold_wheel_cmd.COMMAND_SPEC.name == "docs-cold-wheel"
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd")
    docs_cold_wheel_cmd.COMMAND_SPEC.register_parser(sub)
    parsed = parser.parse_args(
        [
            "docs-cold-wheel",
            "--repo-root",
            str(tmp_path),
            "--skip-cold-wheel",
            "--skip-commands",
            "--json",
        ]
    )
    rc = parsed.func(parsed)
    assert rc == 1
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    payload = json.loads(captured.out)
    assert payload["passed"] is False
    assert payload["status"] == "fail"
    assert len(payload["errors"]) == len(DEFAULT_DOC_SOURCES)
