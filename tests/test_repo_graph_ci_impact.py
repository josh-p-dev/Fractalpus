"""Tests for scripts.repo_graph CI impact mode, bare-stem/dynamic edges, and parse errors."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import repo_graph  # noqa: E402
from scripts.repo_graph import RepoGraph  # noqa: E402


def _write(path: Path, text: str, *, bump_mtime_ns: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_mtime_ns: int | None = None
    if bump_mtime_ns and path.exists():
        prev_mtime_ns = path.stat().st_mtime_ns
    path.write_text(text, encoding="utf-8")
    if bump_mtime_ns:
        st = path.stat()
        target_mtime = (
            max(st.st_mtime_ns, prev_mtime_ns + bump_mtime_ns)
            if prev_mtime_ns is not None
            else st.st_mtime_ns + bump_mtime_ns
        )
        os.utime(path, ns=(st.st_atime_ns, target_mtime))
    return path


def _make_basic_repo(root: Path) -> None:
    _write(root / "scripts" / "alpha.py", "def compute(x: int) -> int:\n    return x + 1\n")
    _write(
        root / "tests" / "test_alpha.py",
        "import alpha\n\ndef test_compute() -> None:\n    assert alpha.compute(1) == 2\n",
    )


def test_in_memory_db_creates_no_files_and_computes_impact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _make_basic_repo(repo)
    monkeypatch.chdir(cwd)

    with RepoGraph(":memory:", repo_root=repo) as graph:
        assert graph.build(repo) == 2
        res = graph.impact_tests(["scripts/alpha.py"])

    assert res["impacted_tests"] == ["tests/test_alpha.py"]
    assert "scripts/alpha.py" in res["impacted_files"]
    assert "tests/test_alpha.py" in res["impacted_files"]
    assert res["parse_errors"] == {}
    assert res["max_depth"] == 3
    assert not (repo / ".ops").exists()
    assert not (repo / ":memory:").exists()
    assert not (cwd / ":memory:").exists()
    assert list(cwd.iterdir()) == []


def test_open_for_impact_uses_memory_when_cache_absent(tmp_path: Path) -> None:
    _make_basic_repo(tmp_path)

    with RepoGraph.open_for_impact(tmp_path) as graph:
        res = graph.impact_tests(["scripts/alpha.py"])

    assert res["impacted_tests"] == ["tests/test_alpha.py"]
    assert res["parse_errors"] == {}
    assert not (tmp_path / ".ops").exists()
    assert not (tmp_path / ":memory:").exists()


def test_open_for_impact_persists_and_syncs_mod_add_delete(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".ops" / "cache"
    cache_dir.mkdir(parents=True)
    db_path = cache_dir / "code_graph.db"
    _make_basic_repo(tmp_path)
    _write(
        tmp_path / "tests" / "test_removed.py",
        "import alpha\n\ndef test_old() -> None:\n    assert alpha.compute(0) == 1\n",
    )
    beta = _write(tmp_path / "scripts" / "beta.py", "def b() -> int:\n    return 1\n")

    # First open builds and persists .ops/cache/code_graph.db
    with RepoGraph.open_for_impact(tmp_path) as graph:
        res0 = graph.impact_tests(["scripts/alpha.py"])
    assert db_path.is_file()
    assert set(res0["impacted_tests"]) == {"tests/test_alpha.py", "tests/test_removed.py"}

    # Modify beta.py to import alpha, add tests/test_added.py, delete tests/test_removed.py
    _write(
        beta,
        "import alpha\n\ndef b() -> int:\n    return alpha.compute(2)\n",
        bump_mtime_ns=2_000_000_000,
    )
    _write(
        tmp_path / "tests" / "test_added.py",
        "import beta\n\ndef test_added() -> None:\n    assert beta.b() == 3\n",
    )
    (tmp_path / "tests" / "test_removed.py").unlink()

    # Reopen should sync modified, added, and deleted files cleanly
    with RepoGraph.open_for_impact(tmp_path) as graph:
        res1 = graph.impact_tests(["scripts/alpha.py"])

    assert "scripts/beta.py" in res1["impacted_files"]
    assert "tests/test_added.py" in res1["impacted_tests"]
    assert "tests/test_alpha.py" in res1["impacted_tests"]
    assert "tests/test_removed.py" not in res1["impacted_tests"]
    assert "tests/test_removed.py" not in res1["impacted_files"]
    assert res1["parse_errors"] == {}

    # Warm steady-state reopen with zero changes completes in < 0.5s
    t_warm = time.perf_counter()
    with RepoGraph.open_for_impact(tmp_path) as graph:
        res_warm = graph.impact_tests(["scripts/alpha.py"])
    warm_elapsed = time.perf_counter() - t_warm
    assert res_warm["impacted_tests"] == res1["impacted_tests"]
    assert res_warm["parse_errors"] == {}
    assert warm_elapsed < 0.5, f"Expected warm steady-state < 0.5s, took {warm_elapsed:.3f}s"


def test_bare_stem_scripts_and_hooks_import_resolution(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "ci_router.py", "def route() -> str:\n    return 'ok'\n")
    _write(tmp_path / "hooks" / "guard_mod.py", "def check_fn() -> bool:\n    return True\n")
    _write(
        tmp_path / "tests" / "test_ci_router.py",
        "import ci_router\n\ndef test_route() -> None:\n    assert ci_router.route() == 'ok'\n",
    )
    _write(
        tmp_path / "tests" / "test_guard.py",
        "from guard_mod import check_fn\n\ndef test_guard() -> None:\n    assert check_fn()\n",
    )
    _write(
        tmp_path / "tests" / "test_guard_import.py",
        "import guard_mod\n\ndef test_guard_mod() -> None:\n    assert guard_mod.check_fn()\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        ci_res = graph.impact_tests(["scripts/ci_router.py"])
        guard_res = graph.impact_tests(["hooks/guard_mod.py"])

    assert ci_res["impacted_tests"] == ["tests/test_ci_router.py"]
    assert set(guard_res["impacted_tests"]) == {
        "tests/test_guard.py",
        "tests/test_guard_import.py",
    }


def test_bare_stem_disambiguation_scripts_vs_hooks(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "common.py", "KIND = 'scripts'\n")
    _write(tmp_path / "hooks" / "common.py", "KIND = 'hooks'\n")
    _write(tmp_path / "hooks" / "hook_user.py", "import common\nVAL = common.KIND\n")
    _write(tmp_path / "scripts" / "script_user.py", "import common\nVAL = common.KIND\n")
    _write(
        tmp_path / "tests" / "test_common.py",
        "import common\n\ndef test_kind() -> None:\n    assert common.KIND == 'scripts'\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        scripts_impact = graph.impact(["scripts/common.py"])
        hooks_impact = graph.impact(["hooks/common.py"])
        scripts_tests = graph.impact_tests(["scripts/common.py"])["impacted_tests"]
        hooks_tests = graph.impact_tests(["hooks/common.py"])["impacted_tests"]

    assert "scripts/script_user.py" in scripts_impact
    assert "hooks/hook_user.py" not in scripts_impact
    assert "hooks/hook_user.py" in hooks_impact
    assert "scripts/script_user.py" not in hooks_impact
    assert "tests/test_common.py" in scripts_tests
    assert "tests/test_common.py" not in hooks_tests


def test_dynamic_loader_spec_from_file_location_variants(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "foo.py", "def run() -> int:\n    return 1\n")
    _write(tmp_path / "scripts" / "bar_mod.py", "def run() -> int:\n    return 2\n")

    # 1. Inline ROOT / "scripts" / "foo.py"
    _write(
        tmp_path / "tests" / "test_foo_inline.py",
        "import importlib.util\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "spec = importlib.util.spec_from_file_location('foo', ROOT / 'scripts' / 'foo.py')\n"
        "def test_ok() -> None:\n    assert spec is not None\n",
    )
    # 2. Module-level SCRIPT_PATH variable passed to spec_from_file_location
    _write(
        tmp_path / "tests" / "test_foo_var.py",
        "import importlib.util\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "SCRIPT_PATH = ROOT / 'scripts' / 'foo.py'\n"
        "spec = importlib.util.spec_from_file_location('foo', SCRIPT_PATH)\n"
        "def test_ok() -> None:\n    assert spec is not None\n",
    )
    # 3. Fallback to string module name when path_arg is dynamic/unresolvable
    _write(
        tmp_path / "tests" / "test_bar_fallback.py",
        "import importlib.util\n"
        "def load(dynamic_var):\n"
        "    return importlib.util.spec_from_file_location('bar_mod', dynamic_var)\n"
        "def test_ok() -> None:\n    assert callable(load)\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        foo_res = graph.impact_tests(["scripts/foo.py"])
        bar_res = graph.impact_tests(["scripts/bar_mod.py"])

    assert set(foo_res["impacted_tests"]) == {
        "tests/test_foo_inline.py",
        "tests/test_foo_var.py",
    }
    assert bar_res["impacted_tests"] == ["tests/test_bar_fallback.py"]


def test_dynamic_loader_load_sibling_module(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "mod.py", "def value() -> int:\n    return 42\n")
    _write(
        tmp_path / "scripts" / "sibling_caller.py",
        "mod = load_sibling_module('mod')\nVAL = mod.value()\n",
    )
    _write(
        tmp_path / "tests" / "test_mod_sibling.py",
        "def test_value() -> None:\n"
        "    mod = load_sibling_module('mod')\n"
        "    assert mod.value() == 42\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        res = graph.impact_tests(["scripts/mod.py"])

    assert "scripts/sibling_caller.py" in res["impacted_files"]
    assert "tests/test_mod_sibling.py" in res["impacted_tests"]


def test_parse_errors_fail_closed_lifecycle(tmp_path: Path) -> None:
    target = _write(tmp_path / "scripts" / "target.py", "def ok() -> int:\n    return 1\n")
    _write(tmp_path / "scripts" / "broken_init.py", "def broken(:\n    pass\n")
    _write(
        tmp_path / "tests" / "test_target.py",
        "import target\n\ndef test_ok() -> None:\n    assert target.ok() == 1\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        # Initial build records SyntaxError
        assert "scripts/broken_init.py" in graph.last_parse_errors
        assert "SyntaxError" in graph.last_parse_errors["scripts/broken_init.py"]

        res_init = graph.impact_tests(["scripts/target.py"])
        assert "scripts/broken_init.py" in res_init["parse_errors"]
        assert "SyntaxError" in res_init["parse_errors"]["scripts/broken_init.py"]
        assert "scripts/target.py" not in res_init["parse_errors"]

        # Edit existing valid file to introduce a SyntaxError
        _write(target, "def broken(:\n    return 1\n", bump_mtime_ns=2_000_000_000)
        res_broken = graph.impact_tests(["scripts/target.py"])
        assert "scripts/target.py" in res_broken["parse_errors"]
        assert "SyntaxError" in res_broken["parse_errors"]["scripts/target.py"]

        # Fix SyntaxError -> cleared from parse_errors immediately on next impact_tests call
        _write(target, "def ok() -> int:\n    return 2\n", bump_mtime_ns=2_000_000_000)
        res_fixed = graph.impact_tests(["scripts/target.py"])
        assert "scripts/target.py" not in res_fixed["parse_errors"]
        assert res_fixed["impacted_tests"] == ["tests/test_target.py"]


def test_impact_tests_filtering_guarantees(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "core.py", "def ping() -> str:\n    return 'pong'\n")
    _write(
        tmp_path / "tests" / "test_prefix.py",
        "import core\n\ndef test_prefix() -> None:\n    assert core.ping() == 'pong'\n",
    )
    _write(
        tmp_path / "tests" / "suffix_test.py",
        "import core\n\ndef test_suffix() -> None:\n    assert core.ping() == 'pong'\n",
    )
    _write(
        tmp_path / "tests" / "fixtures" / "test_x.py",
        "import core\n\ndef test_fixture() -> None:\n    assert core.ping() == 'pong'\n",
    )
    _write(
        tmp_path / "tests" / "helpers.py",
        "import core\n\ndef call_ping() -> str:\n    return core.ping()\n",
    )
    gone_test = _write(
        tmp_path / "tests" / "test_gone.py",
        "import core\n\ndef test_gone() -> None:\n    assert core.ping() == 'pong'\n",
    )

    with RepoGraph(":memory:", repo_root=tmp_path) as graph:
        graph.build(tmp_path)
        # Delete test file from disk after build and before calling impact_tests
        gone_test.unlink()
        res = graph.impact_tests(["scripts/core.py"])

    assert res["impacted_tests"] == ["tests/suffix_test.py", "tests/test_prefix.py"]
    assert "tests/fixtures/test_x.py" not in res["impacted_tests"]
    assert "tests/helpers.py" not in res["impacted_tests"]
    assert "tests/test_gone.py" not in res["impacted_tests"]


def test_real_repo_ci_router_impact_fast_and_accurate() -> None:
    t0 = time.perf_counter()
    with RepoGraph.open_for_impact(REPO_ROOT, persist=False) as graph:
        res = graph.impact_tests(["scripts/ci_router.py"])
    elapsed = time.perf_counter() - t0

    assert "tests/test_ci_router.py" in res["impacted_tests"]
    assert "tests/test_ci_router_w12.py" in res["impacted_tests"]
    assert "scripts/ci_router.py" not in res["parse_errors"]
    # Cold persist=False build parses all ~644 files (bare ast.parse() alone is 4.5-6.6s on Windows).
    assert elapsed < 60.0, f"Expected < 60.0s, took {elapsed:.3f}s"


def test_cli_impact_tests_default_json_summary_and_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _make_basic_repo(repo)
    _write(repo / "scripts" / "syntax_bad.py", "def oops(:\n")
    monkeypatch.chdir(cwd)

    # Default (no --db) on temp repo without .ops/cache -> zero .ops pollution
    rc = repo_graph.main(["--repo", str(repo), "--impact-tests", "scripts/alpha.py"])
    assert rc == 0
    default_out = capsys.readouterr().out
    assert "impacted_files:" in default_out
    assert "impacted_tests:" in default_out
    assert "tests/test_alpha.py" in default_out
    assert "parse_errors:" in default_out
    assert "max_depth:" in default_out
    assert not (repo / ".ops").exists()
    assert not (repo / ":memory:").exists()
    assert not (cwd / ":memory:").exists()

    # --json output with --db :memory: (auto-builds on empty DB)
    rc = repo_graph.main(
        ["--repo", str(repo), "--db", ":memory:", "--impact-tests", "scripts/alpha.py", "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload.keys()) == {
        "impacted_files",
        "impacted_tests",
        "parse_errors",
        "max_depth",
    }
    assert payload["impacted_tests"] == ["tests/test_alpha.py"]
    assert "scripts/alpha.py" in payload["impacted_files"]
    assert "scripts/syntax_bad.py" in payload["parse_errors"]
    assert isinstance(payload["max_depth"], int)

    # --summary output with compact integer counts including parse_errors dict count
    rc = repo_graph.main(
        ["--repo", str(repo), "--db", ":memory:", "--impact-tests", "scripts/alpha.py", "--summary"]
    )
    assert rc == 0
    summary_raw = capsys.readouterr().out
    lines = summary_raw.splitlines()
    assert len(lines) == 1
    summary = json.loads(lines[0])
    assert set(summary.keys()) == {
        "impacted_files",
        "impacted_tests",
        "parse_errors",
        "max_depth",
    }
    assert all(isinstance(v, int) and not isinstance(v, bool) for v in summary.values())
    assert summary["impacted_tests"] == 1
    assert summary["parse_errors"] == 1
    assert summary["max_depth"] == 3
    assert not (repo / ".ops").exists()
    assert not (cwd / ":memory:").exists()


def test_fast_impact_tests_real_repo_ci_router_cold_and_fast() -> None:
    t0 = time.perf_counter()
    res = RepoGraph.fast_impact_tests(REPO_ROOT, ["scripts/ci_router.py"], max_depth=1)
    elapsed = time.perf_counter() - t0

    assert "tests/test_ci_router.py" in res["impacted_tests"]
    assert "tests/test_ci_router_w12.py" in res["impacted_tests"]
    assert "scripts/ci_router.py" in res["impacted_files"]
    assert "scripts/ci_router.py" not in res["parse_errors"]
    assert res["max_depth"] == 1
    assert elapsed < 3.0, f"Expected fast_impact_tests < 3.0s, took {elapsed:.3f}s"


def test_fast_impact_tests_creates_no_ops_pollution(tmp_path: Path) -> None:
    _make_basic_repo(tmp_path)

    res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/alpha.py"], max_depth=1)

    assert res["impacted_tests"] == ["tests/test_alpha.py"]
    assert "scripts/alpha.py" in res["impacted_files"]
    assert "tests/test_alpha.py" in res["impacted_files"]
    assert res["parse_errors"] == {}
    assert res["max_depth"] == 1
    assert not (tmp_path / ".ops").exists()
    assert not (tmp_path / ".ops" / "cache" / "code_graph.db").exists()


def test_fast_impact_tests_syntax_error_fail_closed(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "broken.py", "def oops(:\n    pass\n")
    _write(
        tmp_path / "tests" / "test_broken.py",
        "import broken\n\ndef test_ok() -> None:\n    assert True\n",
    )

    res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/broken.py"], max_depth=1)

    assert "scripts/broken.py" in res["parse_errors"]
    assert "SyntaxError" in res["parse_errors"]["scripts/broken.py"]
    assert not (tmp_path / ".ops").exists()


def test_fast_impact_tests_bare_stem_disambiguation_scripts_vs_hooks(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "common.py", "KIND = 'scripts'\n")
    _write(tmp_path / "hooks" / "common.py", "KIND = 'hooks'\n")
    _write(
        tmp_path / "tests" / "test_common.py",
        "import common\n\ndef test_kind() -> None:\n    assert common.KIND == 'scripts'\n",
    )

    scripts_res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/common.py"], max_depth=1)
    hooks_res = RepoGraph.fast_impact_tests(tmp_path, ["hooks/common.py"], max_depth=1)

    assert scripts_res["parse_errors"] == {}
    assert hooks_res["parse_errors"] == {}
    assert "tests/test_common.py" in scripts_res["impacted_tests"]
    assert "tests/test_common.py" not in hooks_res["impacted_tests"]
    assert not (tmp_path / ".ops").exists()


def test_fast_impact_tests_dynamic_loaders(tmp_path: Path) -> None:
    _write(tmp_path / "scripts" / "foo.py", "def run() -> int:\n    return 1\n")
    _write(tmp_path / "scripts" / "bar_mod.py", "def run() -> int:\n    return 2\n")
    _write(tmp_path / "scripts" / "mod.py", "def value() -> int:\n    return 42\n")

    # 1. Inline path spec_from_file_location
    _write(
        tmp_path / "tests" / "test_foo_inline.py",
        "import importlib.util\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "spec = importlib.util.spec_from_file_location('foo', ROOT / 'scripts' / 'foo.py')\n"
        "def test_ok() -> None:\n    assert spec is not None\n",
    )
    # 2. Variable path spec_from_file_location
    _write(
        tmp_path / "tests" / "test_foo_var.py",
        "import importlib.util\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "SCRIPT_PATH = ROOT / 'scripts' / 'foo.py'\n"
        "spec = importlib.util.spec_from_file_location('foo', SCRIPT_PATH)\n"
        "def test_ok() -> None:\n    assert spec is not None\n",
    )
    # 3. Module-name fallback spec_from_file_location
    _write(
        tmp_path / "tests" / "test_bar_fallback.py",
        "import importlib.util\n"
        "def load(dynamic_var):\n"
        "    return importlib.util.spec_from_file_location('bar_mod', dynamic_var)\n"
        "def test_ok() -> None:\n    assert callable(load)\n",
    )
    # 4. load_sibling_module("<stem>")
    _write(
        tmp_path / "tests" / "test_mod_sibling.py",
        "def test_value() -> None:\n"
        "    mod = load_sibling_module('mod')\n"
        "    assert mod.value() == 42\n",
    )

    foo_res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/foo.py"], max_depth=1)
    bar_res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/bar_mod.py"], max_depth=1)
    mod_res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/mod.py"], max_depth=1)

    assert foo_res["parse_errors"] == {}
    assert set(foo_res["impacted_tests"]) == {
        "tests/test_foo_inline.py",
        "tests/test_foo_var.py",
    }
    assert bar_res["parse_errors"] == {}
    assert bar_res["impacted_tests"] == ["tests/test_bar_fallback.py"]
    assert mod_res["parse_errors"] == {}
    assert mod_res["impacted_tests"] == ["tests/test_mod_sibling.py"]
    assert not (tmp_path / ".ops").exists()


def test_fast_impact_tests_test_only_short_circuit(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_foo.py", "def test_foo() -> None:\n    assert True\n")
    _write(tmp_path / "tests" / "test_other.py", "def test_other() -> None:\n    assert True\n")

    t0 = time.perf_counter()
    res = RepoGraph.fast_impact_tests(tmp_path, ["tests/test_foo.py"], max_depth=1)
    elapsed = time.perf_counter() - t0

    assert res["impacted_tests"] == ["tests/test_foo.py"]
    assert res["impacted_files"] == ["tests/test_foo.py"]
    assert res["parse_errors"] == {}
    assert res["max_depth"] == 1
    assert elapsed < 0.2, f"Expected test-only short-circuit < 0.2s, took {elapsed:.3f}s"
    assert not (tmp_path / ".ops").exists()


def test_fast_impact_tests_uses_warm_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_basic_repo(tmp_path)
    _write(
        tmp_path / "scripts" / "beta.py",
        "import alpha\n\ndef compute_twice(x: int) -> int:\n    return alpha.compute(alpha.compute(x))\n",
    )
    _write(
        tmp_path / "tests" / "test_beta.py",
        "import beta\n\ndef test_twice() -> None:\n    assert beta.compute_twice(1) == 3\n",
    )

    with RepoGraph.for_repo(tmp_path) as graph:
        graph.build(tmp_path)
    assert (tmp_path / ".ops" / "cache" / "code_graph.db").is_file()

    orig_for_repo = RepoGraph.for_repo
    for_repo_calls: list[Path] = []

    def _tracking_for_repo(repo_root: Path | str, *args: object, **kwargs: object) -> RepoGraph:
        for_repo_calls.append(Path(repo_root).resolve())
        return orig_for_repo(repo_root, *args, **kwargs)

    monkeypatch.setattr(RepoGraph, "for_repo", staticmethod(_tracking_for_repo))

    res = RepoGraph.fast_impact_tests(tmp_path, ["scripts/alpha.py"], max_depth=1)

    assert for_repo_calls == [tmp_path.resolve()]
    assert res["parse_errors"] == {}
    assert "tests/test_alpha.py" in res["impacted_tests"]
    assert res["max_depth"] == 1
