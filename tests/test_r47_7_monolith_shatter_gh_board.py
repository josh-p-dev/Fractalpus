"""Cellular architecture and parity tests for the shattered ``scripts/gh_board.py``."""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GH_BOARD_PATH = REPO_ROOT / "scripts" / "gh_board.py"
BOARD_CELLS_DIR = REPO_ROOT / "fractalpus" / "board_cells"


def _import_facade_and_alias() -> tuple[Any, Any]:
    """Import ``scripts.gh_board`` and ``gh_board`` cleanly and return both."""
    scripts_dir = str(REPO_ROOT / "scripts")
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    pkg_mod = importlib.import_module("scripts.gh_board")
    bare_mod = importlib.import_module("gh_board")
    return pkg_mod, bare_mod


# ---------------------------------------------------------------------------
# 1. Size & Cellular Architecture Gates
# ---------------------------------------------------------------------------


def test_gh_board_facade_size_and_lf_endings() -> None:
    raw = GH_BOARD_PATH.read_bytes()
    assert b"\r\n" not in raw, "scripts/gh_board.py must use LF line endings only"
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) < 250, f"scripts/gh_board.py has {len(lines)} lines (expected < 250)"


def test_board_cells_package_structure_size_and_lf_endings() -> None:
    assert BOARD_CELLS_DIR.is_dir(), "fractalpus/board_cells/ directory must exist"
    assert (BOARD_CELLS_DIR / "__init__.py").is_file()
    assert (BOARD_CELLS_DIR / "_common.py").is_file()

    py_files = sorted(BOARD_CELLS_DIR.glob("*.py"))
    domain_cells = [p for p in py_files if not p.name.startswith("_")]
    assert len(domain_cells) >= 3, f"Expected domain cell modules in {BOARD_CELLS_DIR}, found {domain_cells}"

    for py_file in py_files:
        raw = py_file.read_bytes()
        assert b"\r\n" not in raw, f"{py_file.name} must use LF line endings only"
        line_count = len(raw.decode("utf-8").splitlines())
        assert line_count < 550, f"{py_file.name} has {line_count} lines (ceiling < 550)"


def test_board_cells_dynamic_discovery_without_hardcoded_registry() -> None:
    import fractalpus.board_cells as board_cells

    discovered = list(board_cells.discover_cell_names())
    on_disk = sorted(
        p.stem
        for p in BOARD_CELLS_DIR.glob("*.py")
        if not p.name.startswith("_")
    )
    assert discovered, "discover_cell_names() must return a non-empty list"
    assert sorted(discovered) == on_disk, (
        f"discover_cell_names() {sorted(discovered)!r} != on-disk cells {on_disk!r}"
    )

    # Verify __init__.py does not hardcode a static registry list of cell filenames.
    init_source = (BOARD_CELLS_DIR / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(init_source)
    on_disk_set = set(on_disk)
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            str_elts = {
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
            overlap = str_elts & on_disk_set
            assert len(overlap) < max(2, len(on_disk_set) // 2), (
                f"fractalpus/board_cells/__init__.py appears to hardcode cell names: {sorted(overlap)}"
            )


def test_active_scar_hygiene_no_duplicate_model_slug() -> None:
    files = [GH_BOARD_PATH, *sorted(BOARD_CELLS_DIR.glob("*.py"))]
    occurrences = sum(
        p.read_text(encoding="utf-8").count("GPT-6.3")
        for p in files
    )
    assert occurrences <= 1, f"Expected 'GPT-6.3' at most once across facade + cells, found {occurrences}"


# ---------------------------------------------------------------------------
# 2. Module Alias Unification & Export Parity
# ---------------------------------------------------------------------------


def test_module_alias_unification_and_core_export_parity() -> None:
    import fractalpus.board_cells as board_cells

    pkg_mod, bare_mod = _import_facade_and_alias()
    assert pkg_mod is bare_mod
    assert sys.modules["scripts.gh_board"] is sys.modules["gh_board"]

    core_exports = (
        "run_gh",
        "graphql",
        "resolve_repo",
        "link_subissue",
        "transition_issue",
        "analyze_board_drift",
        "validate_wave_plan",
        "apply_wave_plan",
        "find_epic_glob_overlaps",
        "format_pr_closes_lines",
        "cmd_audit",
        "cmd_close",
        "main",
        "STANDARD_LABELS",
        "VALID_STATUSES",
        "_load_org_config",
        "_build_parser",
        "_run_self_test",
    )
    for name in core_exports:
        assert hasattr(pkg_mod, name), f"scripts.gh_board missing export {name!r}"
        facade_obj = getattr(pkg_mod, name)
        resolved_obj = board_cells.resolve_symbol(name)
        assert facade_obj is resolved_obj, (
            f"Export mismatch for {name!r}: facade {facade_obj!r} vs resolve_symbol {resolved_obj!r}"
        )


# ---------------------------------------------------------------------------
# 3. Monkeypatch Propagation Across Cells (Real Behavioral Tests)
# ---------------------------------------------------------------------------


def test_monkeypatch_run_gh_propagates_to_graphql_and_resolve_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gh_board, _ = _import_facade_and_alias()

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["api", "graphql"]:
            payload = json.loads(stdin_text or "{}")
            return json.dumps({"data": {"viewer": {"login": "octocat"}, "echo": payload.get("variables", {})}})
        if args[:2] == ["repo", "view"]:
            return json.dumps({"nameWithOwner": "acme/fractal-demo"})
        raise AssertionError(f"Unexpected gh args: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)
    monkeypatch.setattr(gh_board.config_loader, "resolve_github_repo", lambda explicit="", cwd=None: "")

    gql_data = gh_board.graphql("query { viewer { login } }", {"x": 42})
    assert gql_data["data"]["viewer"]["login"] == "octocat"
    assert gql_data["data"]["echo"] == {"x": 42}

    repo = gh_board.resolve_repo("", cwd=tmp_path)
    assert repo == "acme/fractal-demo"


def test_monkeypatch_run_gh_propagates_to_lease_comments_and_paginated_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_board, _ = _import_facade_and_alias()

    lease_body = '<!-- fractalpus:lease {"owner":"l2-worker","branch":"feat/demo","status":"active"} -->\n- lease'

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[0] == "api" and "repos/acme/demo/issues?state=open" in args[1]:
            return json.dumps([[{"number": 101, "comments": 1}]])
        if args[0] == "api" and "repos/acme/demo/issues/101/comments" in args[1]:
            return json.dumps([[{"id": 555, "body": lease_body}]])
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "issues": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "number": 202,
                                        "title": "Sample issue",
                                        "body": "Body text",
                                        "state": "OPEN",
                                        "url": "https://github.com/acme/demo/issues/202",
                                        "createdAt": "2026-01-01T00:00:00Z",
                                        "updatedAt": "2026-01-02T00:00:00Z",
                                        "labels": {"nodes": [{"name": "status:ready"}]},
                                        "parent": None,
                                        "subIssues": {
                                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                                            "nodes": [],
                                        },
                                        "comments": {"nodes": []},
                                    }
                                ],
                            }
                        }
                    }
                }
            )
        raise AssertionError(f"Unexpected gh args: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    leases = gh_board.list_issue_lease_comments("acme/demo")
    assert len(leases) == 1
    assert leases[0]["issue"] == 101
    assert leases[0]["comment_id"] == 555
    assert leases[0]["payload"]["owner"] == "l2-worker"

    issues = gh_board.fetch_paginated_issues("acme/demo")
    assert len(issues) == 1
    assert issues[0]["number"] == 202
    assert issues[0]["title"] == "Sample issue"


def test_monkeypatch_run_gh_propagates_to_cmd_pr_closes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh_board, _ = _import_facade_and_alias()

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "issue": {
                                "subIssues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {"number": 301, "state": "OPEN"},
                                        {"number": 302, "state": "OPEN"},
                                    ],
                                }
                            },
                            "i_300": {
                                "subIssues": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {"number": 301, "state": "OPEN"},
                                        {"number": 302, "state": "OPEN"},
                                    ],
                                }
                            },
                        }
                    }
                }
            )
        raise AssertionError(f"Unexpected gh args: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    ns = argparse.Namespace(
        repo="acme/demo",
        issue=300,
        recursive=False,
        include_closed=False,
        keyword="Closes",
        format="text",
        json=False,
    )
    rc = gh_board.cmd_pr_closes(ns)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Closes #300" in out
    assert "Closes #301" in out
    assert "Closes #302" in out


def test_monkeypatch_graphql_propagates_to_link_subissue_and_fetch_native_subissues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_board, _ = _import_facade_and_alias()

    def fake_graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "addSubIssue" in query:
            return {"data": {"addSubIssue": {"issue": {"number": 10}, "subIssue": {"number": 11}}}}
        return {
            "data": {
                "repository": {
                    "i_10": {
                        "subIssues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"number": 11, "state": "OPEN"}],
                        }
                    },
                    "issue": {
                        "subIssues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"number": 11, "state": "OPEN"}],
                        }
                    },
                }
            }
        }

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        # If fetch_native_subissues uses run_gh for page 1, signal hasNextPage=True
        # so it delegates to fetch_paginated_subissues -> graphql.
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "i_10": {
                            "subIssues": {
                                "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"},
                                "nodes": [],
                            }
                        }
                    }
                }
            }
        )

    monkeypatch.setattr(gh_board, "graphql", fake_graphql)
    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)

    link_res = gh_board.link_subissue("P_NODE", "C_NODE", epic_number=10, child_number=11)
    assert link_res == {"linked": True, "already_linked": False}

    subissues = gh_board.fetch_native_subissues("acme/demo", [10])
    assert subissues == {10: [{"number": 11, "state": "OPEN"}]}


def test_monkeypatch_resolve_repo_propagates_to_cmd_link_and_cmd_audit(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh_board, _ = _import_facade_and_alias()

    monkeypatch.setattr(gh_board, "resolve_repo", lambda explicit="", cwd=None: "acme/propagated")

    def fake_run_gh(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["issue", "view"]:
            num = int(args[2])
            return json.dumps({"id": f"NODE_{num}", "number": num, "title": f"Issue {num}", "labels": [], "url": ""})
        if args[:2] == ["issue", "list"]:
            return json.dumps([])
        if args[:2] == ["pr", "list"]:
            return json.dumps([])
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "issues": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [],
                            }
                        }
                    }
                }
            )
        raise AssertionError(f"Unexpected gh args: {args}")

    monkeypatch.setattr(gh_board, "run_gh", fake_run_gh)
    monkeypatch.setattr(
        gh_board,
        "link_subissue",
        lambda parent_id, child_id, **kwargs: {"linked": True, "already_linked": False},
    )

    link_ns = argparse.Namespace(repo="", epic=10, issue=11, replace_parent=False)
    assert gh_board.cmd_link(link_ns) == 0
    link_out = json.loads(capsys.readouterr().out)
    assert link_out["repo"] == "acme/propagated"
    assert link_out["epic"] == 10
    assert link_out["sub_issue"] == 11
    assert link_out["linked"] is True

    audit_ns = argparse.Namespace(
        repo="",
        stale_hours=48,
        ops_dir="",
        strict=False,
        summary=True,
        json=True,
    )
    assert gh_board.cmd_audit(audit_ns) == 0
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["repo"] == "acme/propagated"
    assert audit_out["total"] == 0


# ---------------------------------------------------------------------------
# 4. Zero-PYTHONPATH Subprocess CLI Parity
# ---------------------------------------------------------------------------


def test_zero_pythonpath_subprocess_cli_self_test() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-B", str(GH_BOARD_PATH), "--self-test"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "PASS: portable gh_board self-test verified" in proc.stdout


# ---------------------------------------------------------------------------
# 5. Isolated Installed-Wheel Subprocess Test
# ---------------------------------------------------------------------------


def _build_simulated_wheel_for_gh_board(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real simulated wheel site-packages/ without site-packages/scripts."""
    site_packages = tmp_path / "site-packages"
    pkg_dir = site_packages / "fractalpus"
    plugin_root = pkg_dir / "_plugin_root"
    bundled_scripts = plugin_root / "scripts"
    bundled_scripts.mkdir(parents=True)

    (plugin_root / "fractalpus.config.json").write_text('{"schema_version": "1.0"}\n', encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        "from ._paths import get_plugin_root, get_scripts_dir\n",
        encoding="utf-8",
    )
    shutil.copy2(REPO_ROOT / "fractalpus" / "_paths.py", pkg_dir / "_paths.py")
    shutil.copy2(REPO_ROOT / "fractalpus" / "roadmap_sync.py", pkg_dir / "roadmap_sync.py")
    shutil.copytree(BOARD_CELLS_DIR, pkg_dir / "board_cells")

    for script_name in ("gh_board.py", "_sibling_loader.py", "config_loader.py"):
        shutil.copy2(REPO_ROOT / "scripts" / script_name, bundled_scripts / script_name)

    assert not (site_packages / "scripts").exists()
    return site_packages, bundled_scripts


def test_isolated_installed_wheel_subprocess_import_and_cli(tmp_path: Path) -> None:
    site_packages, bundled_scripts = _build_simulated_wheel_for_gh_board(tmp_path)
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()

    env = os.environ.copy()
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)
    env["PYTHONPATH"] = str(site_packages)

    probe = "\n".join(
        [
            "import importlib.util, json, pathlib, sys",
            f"sp = pathlib.Path({str(site_packages)!r})",
            "sys.path.insert(0, str(sp))",
            f"gh_path = pathlib.Path({str(bundled_scripts / 'gh_board.py')!r})",
            "spec = importlib.util.spec_from_file_location('gh_board', str(gh_path))",
            "mod = importlib.util.module_from_spec(spec)",
            "sys.modules['gh_board'] = mod",
            "spec.loader.exec_module(mod)",
            "import fractalpus.board_cells._common as bc_common",
            "rc = mod.main(['--self-test'])",
            "print(json.dumps({",
            "    'this_dir': str(bc_common._THIS_DIR.resolve()),",
            "    'rc': rc,",
            "}))",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert Path(data["this_dir"]) == bundled_scripts.resolve()
    assert data["rc"] == 0

    cli_proc = subprocess.run(
        [sys.executable, "-B", "-S", str(bundled_scripts / "gh_board.py"), "--self-test"],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_proc.returncode == 0, f"stdout:\n{cli_proc.stdout}\nstderr:\n{cli_proc.stderr}"
    assert "PASS: portable gh_board self-test verified" in cli_proc.stdout


# ---------------------------------------------------------------------------
# 6. fractalpus architect scan Verification
# ---------------------------------------------------------------------------


def test_architect_scan_no_longer_flags_gh_board_as_monolith() -> None:
    from fractalpus.architect import scan_contention

    report = scan_contention(REPO_ROOT, top_n=50, max_commits=0, exclude_tests=True)
    gh_board_records = [
        rec for rec in report.get("top_locks", [])
        if rec.get("path") == "scripts/gh_board.py"
    ]
    if gh_board_records:
        assert gh_board_records[0]["lines"] < 300, (
            f"architect scan still sees scripts/gh_board.py at {gh_board_records[0]['lines']} lines"
        )
    actual_lines = len(GH_BOARD_PATH.read_text(encoding="utf-8").splitlines())
    assert actual_lines < 300
