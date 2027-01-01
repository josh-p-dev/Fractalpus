"""Tests for FT-1 #9023: Pure-Blood S0 deterministic wave DAG cycle & file-overlap verifier crate."""

from __future__ import annotations

import heapq
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "dag_topo_s0"
WORKSPACE_FILE = NATIVE_ROOT / "workspace.blood"
CLI_PKG_FILE = NATIVE_ROOT / "cli" / "package.blood"
CLI_HEALTH_FILE = NATIVE_ROOT / "cli" / "health.blood"
LOCATOR_SCRIPT = NATIVE_ROOT / "toolchain" / "blood_locator.py"

EXPECTED_CAPS = "[.Env, .Fs, .Stdio]"
_FORBIDDEN_SRC_RE = re.compile(r"\b(?:unsafe|extern)\b|std\.Unsafe")


def _find_blood() -> str | None:
    if not LOCATOR_SCRIPT.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR_SCRIPT), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    return path if path and Path(path).is_file() else None


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def _python_kahns_oracle(nodes: list[dict[str, Any]]) -> list[str]:
    """Reference Kahn's topological sort with deterministic lexicographic tie-breaking."""
    node_ids = {str(n["id"]).strip() for n in nodes}
    indegree: dict[str, int] = {nid: 0 for nid in node_ids}
    adjacency: dict[str, set[str]] = {nid: set() for nid in node_ids}

    for node in nodes:
        nid = str(node["id"]).strip()
        for raw_dep in node.get("depends_on", []):
            dep = str(raw_dep).strip()
            if nid not in adjacency[dep]:
                adjacency[dep].add(nid)
                indegree[nid] += 1

    heap = [nid for nid, deg in indegree.items() if deg == 0]
    heapq.heapify(heap)
    order: list[str] = []

    while heap:
        current = heapq.heappop(heap)
        order.append(current)
        for nxt in adjacency[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(order) != len(node_ids):
        raise ValueError("CYCLE_DETECTED")
    return order


def _run_cli(
    binary_path: Path,
    args: list[str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary_path), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def binary_path(tmp_path_factory: pytest.TempPathFactory) -> Generator[Path, None, None]:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")
    if not (CRATE_DIR / "package.blood").is_file():
        pytest.fail(f"crate manifest missing: {CRATE_DIR / 'package.blood'}")

    build_dir = tmp_path_factory.mktemp("dag_topo_s0_build")
    iso_db = build_dir / "blood_db"
    exe_name = "dag_topo_s0.exe" if sys.platform == "win32" else "dag_topo_s0"
    out_exe = build_dir / exe_name

    preexisting_target = (CRATE_DIR / "target").exists()
    preexisting_blood = (CRATE_DIR / ".blood").exists()
    try:
        proc = subprocess.run(
            [blood, "--db", str(iso_db), "build", "--release", "-o", str(out_exe)],
            cwd=str(CRATE_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(
                f"blood build --release failed ({proc.returncode}):\n"
                f"stdout={proc.stdout}\n"
                f"stderr={proc.stderr}"
            )
        if not out_exe.is_file():
            pytest.fail(f"blood build --release succeeded but output binary missing: {out_exe}")
        yield out_exe
    finally:
        if not preexisting_target:
            shutil.rmtree(CRATE_DIR / "target", ignore_errors=True)
        if not preexisting_blood:
            shutil.rmtree(CRATE_DIR / ".blood", ignore_errors=True)
        shutil.rmtree(build_dir, ignore_errors=True)


def test_crate_structure_manifest_and_registration() -> None:
    assert (CRATE_DIR / ".gitignore").is_file(), f"missing crate .gitignore under {CRATE_DIR}"
    assert (CRATE_DIR / "package.blood").is_file(), f"missing crate manifest under {CRATE_DIR}"
    blood_files = sorted(CRATE_DIR.rglob("*.blood"))
    assert blood_files, f"expected .blood files under {CRATE_DIR}"
    blood_relpaths = {p.relative_to(CRATE_DIR).as_posix() for p in blood_files}
    assert "src/main.blood" in blood_relpaths
    assert "src/topo.blood" in blood_relpaths
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in blood_relpaths)

    manifest = (CRATE_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "dag_topo_s0"' in manifest
    assert 'version: "0.1.0"' in manifest
    assert 'entry: "dag_topo_s0.main"' in manifest
    assert f"caps: {EXPECTED_CAPS}" in manifest

    src_files = sorted((CRATE_DIR / "src").glob("*.blood"))
    assert src_files, "expected Blood source files under src/"
    for src_file in src_files:
        code = _strip_line_comments(src_file.read_text(encoding="utf-8"))
        match = _FORBIDDEN_SRC_RE.search(code)
        assert match is None, f"forbidden token {match.group(0)!r} in {src_file.name}"

    ws_text = WORKSPACE_FILE.read_text(encoding="utf-8")
    assert ws_text.count('"dag_topo_s0"') == 1

    cli_pkg_text = CLI_PKG_FILE.read_text(encoding="utf-8")
    dep_lines = [line for line in cli_pkg_text.splitlines() if 'name: "dag_topo_s0"' in line]
    assert len(dep_lines) == 1
    assert 'path: "../dag_topo_s0"' in dep_lines[0]
    assert f"caps: {EXPECTED_CAPS}" in dep_lines[0]

    cli_health_text = CLI_HEALTH_FILE.read_text(encoding="utf-8")
    assert cli_health_text.count('"dag_topo_s0"') == 1


def test_version_self_test_and_cli_usage(binary_path: Path) -> None:
    for flag in ("--version", "-V", "version"):
        ver = _run_cli(binary_path, [flag])
        assert ver.returncode == 0, f"{flag} failed: {ver.stderr}"
        assert ver.stdout.strip() == "dag_topo_s0 0.1.0"

    st = _run_cli(binary_path, ["self-test"])
    assert st.returncode == 0, f"self-test failed: {st.stderr}"
    payload = json.loads(st.stdout)
    assert payload["ok"] is True
    assert payload["crate"] == "dag_topo_s0"
    assert payload["version"] == "0.1.0"

    for bad_args in ([], ["unknown-cmd"], ["verify"]):
        bad = _run_cli(binary_path, bad_args)
        assert bad.returncode == 2, f"expected exit 2 for {bad_args}, got {bad.returncode}"


@pytest.mark.parametrize(
    ("case_name", "nodes"),
    [
        ("empty", []),
        (
            "single_node",
            [{"id": "alpha", "depends_on": [], "owned_globs": ["src/alpha.py"]}],
        ),
        (
            "linear_chain",
            [
                {"id": "c", "depends_on": ["b"], "owned_globs": ["src/c.py"]},
                {"id": "b", "depends_on": ["a"], "owned_globs": ["src/b.py"]},
                {"id": "a", "depends_on": [], "owned_globs": ["src/a.py"]},
            ],
        ),
        (
            "diamond_lex_tiebreak",
            [
                {"id": "root", "depends_on": [], "owned_globs": ["src/root.py"]},
                {"id": "zeta", "depends_on": ["root"], "owned_globs": ["src/zeta.py"]},
                {"id": "alpha", "depends_on": ["root"], "owned_globs": ["src/alpha.py"]},
                {"id": "mid", "depends_on": ["root"], "owned_globs": ["src/mid.py"]},
                {"id": "leaf", "depends_on": ["zeta", "alpha", "mid"], "owned_globs": ["src/leaf.py"]},
            ],
        ),
        (
            "disconnected_interleaved_tiebreak",
            [
                {"id": "d", "depends_on": ["b"], "owned_globs": ["pkg/d/**"]},
                {"id": "c", "depends_on": [], "owned_globs": ["pkg/c/**"]},
                {"id": "b", "depends_on": [], "owned_globs": ["pkg/b/**"]},
                {"id": "a", "depends_on": ["c"], "owned_globs": ["pkg/a/**"]},
            ],
        ),
        (
            "duplicate_edges_and_disjoint_globs",
            [
                {"id": "py_job", "depends_on": [], "owned_globs": ["src/*.py"]},
                {"id": "md_job", "depends_on": ["py_job", "py_job"], "owned_globs": ["src/*.md"]},
                {"id": "docs_job", "depends_on": [], "owned_globs": ["docs/**"]},
            ],
        ),
    ],
)
def test_acyclic_topo_order_parity_with_python_oracle(
    binary_path: Path,
    case_name: str,
    nodes: list[dict[str, Any]],
) -> None:
    expected_order = _python_kahns_oracle(nodes)
    proc = _run_cli(binary_path, ["verify-json"], stdin_text=json.dumps({"nodes": nodes}))
    assert proc.returncode == 0, f"{case_name} failed: stdout={proc.stdout} stderr={proc.stderr}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is True
    assert resp["error_code"] == ""
    assert resp["conflicts"] == []
    assert resp["topo_order"] == expected_order


@pytest.mark.parametrize(
    ("case_name", "nodes"),
    [
        (
            "self_loop",
            [{"id": "a", "depends_on": ["a"], "owned_globs": ["a.py"]}],
        ),
        (
            "two_cycle",
            [
                {"id": "a", "depends_on": ["b"], "owned_globs": ["a.py"]},
                {"id": "b", "depends_on": ["a"], "owned_globs": ["b.py"]},
            ],
        ),
        (
            "three_cycle",
            [
                {"id": "a", "depends_on": ["c"], "owned_globs": ["a.py"]},
                {"id": "b", "depends_on": ["a"], "owned_globs": ["b.py"]},
                {"id": "c", "depends_on": ["b"], "owned_globs": ["c.py"]},
            ],
        ),
        (
            "disconnected_component_cycle",
            [
                {"id": "ok1", "depends_on": [], "owned_globs": ["ok1.py"]},
                {"id": "ok2", "depends_on": ["ok1"], "owned_globs": ["ok2.py"]},
                {"id": "x", "depends_on": ["y"], "owned_globs": ["x.py"]},
                {"id": "y", "depends_on": ["x"], "owned_globs": ["y.py"]},
            ],
        ),
    ],
)
def test_cycle_detection_cases(
    binary_path: Path,
    case_name: str,
    nodes: list[dict[str, Any]],
) -> None:
    proc = _run_cli(binary_path, ["verify-json"], stdin_text=json.dumps({"nodes": nodes}))
    assert proc.returncode == 1, f"{case_name}: expected exit 1, got {proc.returncode}: {proc.stdout}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is False
    assert resp["error_code"] == "CYCLE_DETECTED"
    assert resp["topo_order"] == []


@pytest.mark.parametrize(
    ("case_name", "glob_a", "glob_b"),
    [
        ("exact_file_match", "src/app.py", "src/app.py"),
        ("normalized_exact_match", "src\\app.py", "./src//app.py"),
        ("dir_prefix_no_trailing_slash", "src/a", "src/a/foo.py"),
        ("dir_prefix_with_trailing_slash", "src/a/", "src/a/b.py"),
        ("star_wildcard_overlap", "src/*.py", "src/a*.py"),
        ("question_wildcard_overlap", "src/a?c.py", "src/abc.py"),
        ("doublestar_vs_file", "src/**", "src/a/b.py"),
        ("doublestar_vs_doublestar", "src/a/**", "src/a/b/**"),
        ("doublestar_ext_vs_literal", "src/**/*.py", "src/pkg/mod.py"),
    ],
)
def test_glob_overlap_detection_cases(
    binary_path: Path,
    case_name: str,
    glob_a: str,
    glob_b: str,
) -> None:
    payload = {
        "nodes": [
            {"id": "node_b", "depends_on": [], "owned_globs": [glob_b]},
            {"id": "node_a", "depends_on": [], "owned_globs": [glob_a]},
        ]
    }
    proc = _run_cli(binary_path, ["verify-json"], stdin_text=json.dumps(payload))
    assert proc.returncode == 1, f"{case_name}: expected exit 1, got {proc.returncode}: {proc.stdout}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is False
    assert resp["error_code"] == "GLOB_OVERLAP"
    assert resp["topo_order"] == []
    assert len(resp["conflicts"]) >= 1
    first = resp["conflicts"][0]
    assert first["node_a"] <= first["node_b"]


def test_structural_errors_malformed_input_and_verify_file(
    binary_path: Path,
    tmp_path: Path,
) -> None:
    unknown_dep = {
        "nodes": [
            {"id": "a", "depends_on": ["missing"], "owned_globs": ["a.py"]},
        ]
    }
    proc_unknown = _run_cli(binary_path, ["verify-json"], stdin_text=json.dumps(unknown_dep))
    assert proc_unknown.returncode == 1
    resp_unknown = json.loads(proc_unknown.stdout)
    assert resp_unknown["ok"] is False
    assert resp_unknown["error_code"] == "UNKNOWN_DEPENDENCY"
    assert resp_unknown["topo_order"] == []

    dup_id = {
        "nodes": [
            {"id": "dup", "depends_on": [], "owned_globs": ["a.py"]},
            {"id": "dup", "depends_on": [], "owned_globs": ["b.py"]},
        ]
    }
    proc_dup = _run_cli(binary_path, ["verify-json"], stdin_text=json.dumps(dup_id))
    assert proc_dup.returncode == 1
    resp_dup = json.loads(proc_dup.stdout)
    assert resp_dup["ok"] is False
    assert resp_dup["error_code"] == "DUPLICATE_NODE_ID"
    assert resp_dup["topo_order"] == []

    for label, raw in [
        ("empty_stdin", ""),
        ("invalid_json", "not-json"),
        ("empty_obj", "{}"),
        ("wrong_schema", json.dumps({"nodes": "bad"})),
    ]:
        proc_bad = _run_cli(binary_path, ["verify-json"], stdin_text=raw)
        assert proc_bad.returncode == 1, f"{label}: expected exit 1, got {proc_bad.returncode}"
        resp_bad = json.loads(proc_bad.stdout)
        assert resp_bad["ok"] is False
        assert resp_bad["error_code"] == "MALFORMED_INPUT"

    missing_file = _run_cli(binary_path, ["verify", str(tmp_path / "does_not_exist.json")])
    assert missing_file.returncode == 1

    valid_file = tmp_path / "valid_dag.json"
    valid_nodes = [
        {"id": "build", "depends_on": ["lint"], "owned_globs": ["dist/**"]},
        {"id": "lint", "depends_on": [], "owned_globs": ["src/**"]},
    ]
    valid_file.write_text(json.dumps({"nodes": valid_nodes}), encoding="utf-8")
    proc_file_ok = _run_cli(binary_path, ["verify", str(valid_file)])
    assert proc_file_ok.returncode == 0
    resp_file_ok = json.loads(proc_file_ok.stdout)
    assert resp_file_ok["ok"] is True
    assert resp_file_ok["topo_order"] == ["lint", "build"]

    conflict_file = tmp_path / "conflict_dag.json"
    conflict_nodes = [
        {"id": "a", "depends_on": [], "owned_globs": ["src/shared.py"]},
        {"id": "b", "depends_on": [], "owned_globs": ["src/shared.py"]},
    ]
    conflict_file.write_text(json.dumps({"nodes": conflict_nodes}), encoding="utf-8")
    proc_file_bad = _run_cli(binary_path, ["verify", str(conflict_file)])
    assert proc_file_bad.returncode == 1
    assert json.loads(proc_file_bad.stdout)["error_code"] == "GLOB_OVERLAP"
