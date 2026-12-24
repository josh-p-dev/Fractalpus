"""Offline tests for Wave 18-A live symbol-guard hook contract (Epic #463)."""

from __future__ import annotations

import io
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

HOOK_SCRIPT = REPO_ROOT / "hooks" / "symbol_guard_hook.py"

ANTIGRAVITY_EDIT_TOOLS = (
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
)
CODEX_EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "apply_patch")
EXPECTED_EDIT_TOOLS = frozenset(ANTIGRAVITY_EDIT_TOOLS + CODEX_EDIT_TOOLS)
EXPECTED_CREATE_TOOLS = frozenset(("write_file", "write_to_file", "Write"))
EXPECTED_FINDING_KEYS = frozenset(
    ("kind", "symbol", "status", "reason", "suggestions", "callers", "impact_files")
)
VALID_FINDING_KINDS = frozenset(
    (
        "HALLUCINATED_PATH",
        "HALLUCINATED_SYMBOL",
        "IMPORTED_NOT_DEFINED",
        "LINE_OUT_OF_RANGE",
        "SIGNATURE_CHANGE",
    )
)
HEAVY_FAST_PATH_MODULES = (
    "repo_graph",
    "symbol_guard",
    "sqlite3",
    "ast",
    "pathlib",
    "re",
    "hashlib",
    "subprocess",
)
PREEXISTING_HOOK_GROUPS = (
    "fractalpus-session-mission",
    "fractalpus-universal-safety",
    "fractalpus-pcp-recovery",
    "fractalpus-shift-staleness",
    "fractalpus-topology-guard",
    "fractalpus-post-tool-use-done",
)


def _load_hook_module() -> Any:
    """Import ``hooks.symbol_guard_hook`` lazily so this module compiles standalone."""
    import hooks.symbol_guard_hook as mod  # type: ignore[import-not-found]

    return mod


def _make_repo(tmp_path: Path, files: dict[str, str], *, marker: str = ".git") -> Path:
    """Create an isolated synthetic repository under ``tmp_path``."""
    repo = tmp_path / "sample_repo"
    repo.mkdir(parents=True, exist_ok=True)
    if marker == ".git":
        (repo / ".git").mkdir(exist_ok=True)
    else:
        (repo / marker).write_text("[project]\nname = 'sample'\n", encoding="utf-8")
    for rel_path, content in files.items():
        full = repo / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    return repo


def _warm_repo_graph(repo: Path) -> Path:
    """Build ``<repo>/.ops/cache/code_graph.db`` and return its path."""
    from repo_graph import RepoGraph

    with RepoGraph.for_repo(repo) as graph:
        graph.build(repo)
    return repo / ".ops" / "cache" / "code_graph.db"


def _run_hook_subprocess(
    raw_stdin: str,
    *,
    event: str = "pre",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute ``hooks/symbol_guard_hook.py`` as a real subprocess."""
    return subprocess.run(
        [sys.executable, "-B", str(HOOK_SCRIPT), "--event", event],
        input=raw_stdin,
        text=True,
        capture_output=True,
        cwd=str(cwd or REPO_ROOT),
        timeout=10,
        check=False,
    )


def _assert_warning_envelope(result: dict[str, Any], *, expected_event: str) -> list[dict[str, Any]]:
    """Verify the standard warning envelope and finding schema."""
    assert isinstance(result.get("additionalContext"), str) and result["additionalContext"].strip()
    assert isinstance(result.get("systemMessage"), str) and result["systemMessage"].strip()

    sg = result.get("symbolGuard")
    assert isinstance(sg, dict)
    assert sg.get("status") == "warn"
    assert sg.get("event") == expected_event
    assert isinstance(sg.get("file"), str)
    assert isinstance(sg.get("elapsed_ms"), (int, float))

    findings = sg.get("findings")
    assert isinstance(findings, list) and len(findings) >= 1
    for finding in findings:
        assert isinstance(finding, dict)
        missing = EXPECTED_FINDING_KEYS - set(finding.keys())
        assert not missing, f"Finding missing keys: {sorted(missing)}"
        assert finding["kind"] in VALID_FINDING_KINDS
    return findings


def _build_tool_payload(
    tool_name: str,
    file_path: str,
    *,
    target: str | None = None,
    replacement: str | None = None,
    content: str | None = None,
    cwd: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Construct tool-specific payloads matching Antigravity and Codex schemas."""
    if tool_name == "edit_file":
        tool_input: dict[str, Any] = {
            "Path": file_path,
            "Target": target or "",
            "Replacement": replacement or "",
        }
    elif tool_name == "write_file":
        tool_input = {
            "Path": file_path,
            "Content": content if content is not None else (replacement or ""),
        }
    elif tool_name == "replace_file_content":
        tool_input = {
            "TargetFile": file_path,
            "TargetContent": target or "",
            "ReplacementContent": replacement or "",
        }
    elif tool_name == "multi_replace_file_content":
        tool_input = {
            "TargetFile": file_path,
            "ReplacementChunks": [
                {
                    "TargetContent": target or "",
                    "ReplacementContent": replacement or "",
                }
            ],
        }
    elif tool_name == "write_to_file":
        tool_input = {
            "TargetFile": file_path,
            "CodeContent": content if content is not None else (replacement or ""),
        }
    elif tool_name == "Edit":
        tool_input = {
            "file_path": file_path,
            "old_string": target or "",
            "new_string": replacement or "",
        }
    elif tool_name == "Write":
        tool_input = {
            "file_path": file_path,
            "content": content if content is not None else (replacement or ""),
        }
    elif tool_name == "MultiEdit":
        tool_input = {
            "file_path": file_path,
            "edits": [
                {
                    "old_string": target or "",
                    "new_string": replacement or "",
                }
            ],
        }
    elif tool_name == "apply_patch":
        rel = file_path
        if cwd:
            try:
                rel = str(Path(file_path).relative_to(cwd)).replace("\\", "/")
            except ValueError:
                rel = file_path
        old_lines = (target or "").splitlines()
        new_lines = (replacement if replacement is not None else (content or "")).splitlines()
        patch_lines = ["*** Begin Patch", f"*** Update File: {rel}", "@@"]
        patch_lines.extend(f"-{ln}" for ln in old_lines)
        patch_lines.extend(f"+{ln}" for ln in new_lines)
        patch_lines.append("*** End Patch")
        tool_input = {"command": "\n".join(patch_lines) + "\n"}
    else:
        tool_input = {"Path": file_path}

    if symbol is not None:
        tool_input["symbol"] = symbol

    payload: dict[str, Any] = {
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    if cwd is not None:
        payload["cwd"] = cwd
    return payload


# ---------------------------------------------------------------------------
# 1. Fast-path <2ms fail-open & zero heavy imports
# ---------------------------------------------------------------------------


def test_contract_constants() -> None:
    hook = _load_hook_module()
    assert hook.EDIT_TOOLS == EXPECTED_EDIT_TOOLS
    assert hook.CREATE_TOOLS == EXPECTED_CREATE_TOOLS
    assert hook.LOG_REL_PATH == ".ops/cache/symbol_guard_hook.log"
    assert hook.CACHE_DB_REL_PATH == ".ops/cache/code_graph.db"


def test_no_heavy_imports_on_module_load() -> None:
    check_code = (
        "import json, sys; "
        f"before = {{m for m in {HEAVY_FAST_PATH_MODULES!r} if m in sys.modules}}; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import hooks.symbol_guard_hook; "
        f"added = [m for m in {HEAVY_FAST_PATH_MODULES!r} if m in sys.modules and m not in before]; "
        "print(json.dumps(added))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", check_code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"Import failed: {proc.stderr}"
    loaded_heavy = json.loads(proc.stdout.strip())
    assert loaded_heavy == [], f"Heavy modules loaded at import time: {loaded_heavy}"


def test_fast_path_under_2ms_and_fail_open(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"README.md": "# hello\n", "config.json": "{}\n", "notes.txt": "ok\n"})
    outside_dir = tmp_path / "outside_no_repo"
    outside_dir.mkdir()
    outside_py = outside_dir / "scratch.py"
    outside_py.write_text("x = 1\n", encoding="utf-8")

    fast_payloads: list[Any] = [
        # Non-Python files inside a repo
        _build_tool_payload("edit_file", str(repo / "README.md"), target="# hello", replacement="# hi", cwd=str(repo)),
        _build_tool_payload("write_file", str(repo / "config.json"), content='{"a": 1}\n', cwd=str(repo)),
        _build_tool_payload("Edit", str(repo / "notes.txt"), target="ok", replacement="fine", cwd=str(repo)),
        # Non-repo Python file (outside any .git or pyproject.toml)
        _build_tool_payload("edit_file", str(outside_py), target="x = 1", replacement="x = 2", cwd=str(outside_dir)),
        # Non-edit tools
        {"tool_name": "read_file", "tool_input": {"Path": str(repo / "README.md")}, "cwd": str(repo)},
        {"tool_name": "run_command", "tool_input": {"CommandLine": "echo hi"}, "cwd": str(repo)},
        {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": str(repo)},
        {"tool_name": "search_web", "tool_input": {"query": "python"}, "cwd": str(repo)},
        # Malformed / empty / non-dict payloads
        None,
        [],
        "not-a-dict",
        42,
        {},
    ]

    # Warm one call before timing
    assert hook.handle_payload(fast_payloads[0], event_override="pre") == {}

    timings_ms: list[float] = []
    for _ in range(5):
        for payload in fast_payloads:
            t0 = time.perf_counter()
            out = hook.handle_payload(payload, event_override="pre")
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            assert out == {}, f"Expected fast-path empty dict for {payload!r}, got {out!r}"

    median_ms = statistics.median(timings_ms)
    print(f"fast_path median_ms={median_ms:.4f} max_ms={max(timings_ms):.4f}")
    assert median_ms < 2.0, f"Fast-path median {median_ms:.4f} ms exceeded 2.0 ms"


@pytest.mark.parametrize("bad_stdin", ["", "   \n", "{not valid json", "[]", '"hello"'])
def test_subprocess_malformed_stdin_exits_zero(bad_stdin: str) -> None:
    proc = _run_hook_subprocess(bad_stdin, event="pre")
    assert proc.returncode == 0
    assert json.loads(proc.stdout.strip() or "{}") == {}


# ---------------------------------------------------------------------------
# 2. Valid Python edit -> clean exit 0 + incremental code_graph.db update
# ---------------------------------------------------------------------------


def test_resolve_repo_root_markers(tmp_path: Path) -> None:
    hook = _load_hook_module()
    git_repo = _make_repo(tmp_path / "g", {"pkg/mod.py": "def f(): pass\n"}, marker=".git")
    pyproj_repo = _make_repo(
        tmp_path / "p", {"pkg/mod.py": "def g(): pass\n"}, marker="pyproject.toml"
    )
    orphan = tmp_path / "orphan" / "alone.py"
    orphan.parent.mkdir(parents=True)
    orphan.write_text("z = 0\n", encoding="utf-8")

    assert Path(hook.resolve_repo_root(str(git_repo / "pkg" / "mod.py"))).resolve() == git_repo.resolve()
    assert (
        Path(hook.resolve_repo_root(str(pyproj_repo / "pkg" / "mod.py"))).resolve()
        == pyproj_repo.resolve()
    )
    assert hook.resolve_repo_root(str(orphan), cwd=str(orphan.parent)) is None


def test_valid_python_edit_updates_code_graph_incrementally(tmp_path: Path) -> None:
    from repo_graph import RepoGraph

    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"mod.py": "def existing(x: int) -> int:\n    return x + 1\n"})
    db_path = _warm_repo_graph(repo)
    assert db_path.is_file()

    # Pre-edit check: valid target, unchanged signature
    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "mod.py"),
        target="def existing(x: int) -> int:\n    return x + 1\n",
        replacement=(
            "def existing(x: int) -> int:\n    return x + 1\n\n"
            "def brand_new_helper(y: int) -> int:\n    return y * 2\n"
        ),
        cwd=str(repo),
    )
    assert hook.handle_payload(pre_payload, event_override="pre") == {}

    # Write updated file to disk and run post-edit hook
    (repo / "mod.py").write_text(
        "def existing(x: int) -> int:\n    return x + 1\n\n"
        "def brand_new_helper(y: int) -> int:\n    return y * 2\n",
        encoding="utf-8",
    )
    post_payload = _build_tool_payload(
        "edit_file",
        str(repo / "mod.py"),
        target="def existing(x: int) -> int:\n    return x + 1\n",
        replacement=(
            "def existing(x: int) -> int:\n    return x + 1\n\n"
            "def brand_new_helper(y: int) -> int:\n    return y * 2\n"
        ),
        cwd=str(repo),
    )
    assert hook.handle_payload(post_payload, event_override="post") == {}

    with RepoGraph(db_path, repo_root=repo) as graph:
        hits = graph.search_bm25f("brand_new_helper")
        assert any(h.name == "brand_new_helper" and h.rel_path == "mod.py" for h in hits)


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_EDIT_TOOLS))
def test_all_edit_tool_schemas_accepted(tmp_path: Path, tool_name: str) -> None:
    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"alpha.py": "def alpha(a: int) -> int:\n    return a\n"})
    _warm_repo_graph(repo)

    payload = _build_tool_payload(
        tool_name,
        str(repo / "alpha.py"),
        target="def alpha(a: int) -> int:\n    return a\n",
        replacement="def alpha(a: int) -> int:\n    return a + 0\n",
        content="def alpha(a: int) -> int:\n    return a + 0\n",
        cwd=str(repo),
    )
    assert hook.handle_payload(payload, event_override="pre") == {}
    assert hook.handle_payload(payload, event_override="post") == {}


@pytest.mark.parametrize("tool_name", sorted(EXPECTED_CREATE_TOOLS))
def test_create_tools_do_not_emit_hallucinated_path(tmp_path: Path, tool_name: str) -> None:
    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"existing.py": "VALUE = 1\n"})
    new_file = repo / "created_module.py"
    assert not new_file.exists()

    payload = _build_tool_payload(
        tool_name,
        str(new_file),
        content="def created() -> int:\n    return 42\n",
        cwd=str(repo),
    )
    assert hook.handle_payload(payload, event_override="pre") == {}


# ---------------------------------------------------------------------------
# 3. Injected HALLUCINATED_SYMBOL, IMPORTED_NOT_DEFINED, HALLUCINATED_PATH
# ---------------------------------------------------------------------------


def test_injected_hallucinated_symbol_via_hint(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {"service.py": "def compute_total(x: int) -> int:\n    return x + 1\n"},
    )
    payload = _build_tool_payload(
        "edit_file",
        str(repo / "service.py"),
        target="return x + 1",
        replacement="return x + 2",
        cwd=str(repo),
        symbol="nonexistent_symbol",
    )
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    assert any(f["kind"] == "HALLUCINATED_SYMBOL" and f["symbol"] == "nonexistent_symbol" for f in findings)


def test_injected_hallucinated_symbol_via_target_def(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {"service.py": "def real_handler(v: int) -> int:\n    return v\n"},
    )
    payload = _build_tool_payload(
        "edit_file",
        str(repo / "service.py"),
        target="def nonexistent_fn(v: int) -> int:\n    return v\n",
        replacement="def nonexistent_fn(v: int) -> int:\n    return v + 1\n",
        cwd=str(repo),
    )
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    assert any(f["kind"] == "HALLUCINATED_SYMBOL" and f["symbol"] == "nonexistent_fn" for f in findings)


def test_injected_imported_not_defined(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "local_mod.py": "IMPORTED_ONLY_SYM = 99\n",
            "consumer.py": (
                "from local_mod import IMPORTED_ONLY_SYM\n\n"
                "def use_sym() -> int:\n"
                "    return IMPORTED_ONLY_SYM\n"
            ),
        },
    )
    payload = _build_tool_payload(
        "edit_file",
        str(repo / "consumer.py"),
        target="return IMPORTED_ONLY_SYM",
        replacement="return IMPORTED_ONLY_SYM + 1",
        cwd=str(repo),
        symbol="IMPORTED_ONLY_SYM",
    )
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    assert any(
        f["kind"] == "IMPORTED_NOT_DEFINED" and f["symbol"] == "IMPORTED_ONLY_SYM"
        for f in findings
    )


def test_injected_hallucinated_path_missing_file(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"real.py": "X = 1\n"})
    payload = _build_tool_payload(
        "edit_file",
        "does_not_exist.py",
        target="X = 1",
        replacement="X = 2",
        cwd=str(repo),
    )
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    assert any(f["kind"] == "HALLUCINATED_PATH" for f in findings)


def test_injected_hallucinated_path_traversal(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"real.py": "X = 1\n"})
    payload = _build_tool_payload(
        "edit_file",
        "../outside.py",
        target="X = 1",
        replacement="X = 2",
        cwd=str(repo),
    )
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    assert any(f["kind"] == "HALLUCINATED_PATH" for f in findings)


# ---------------------------------------------------------------------------
# 4. Signature change -> transitive callers from RepoGraph.impact(...)
# ---------------------------------------------------------------------------


def test_signature_change_reports_transitive_callers_pre_and_post(tmp_path: Path) -> None:
    hook = _load_hook_module()
    orig_c = "def leaf_compute(v: int) -> int:\n    return v + 1\n"
    new_c = "def leaf_compute(v: int, factor: int) -> int:\n    return (v + 1) * factor\n"
    repo = _make_repo(
        tmp_path,
        {
            "c.py": orig_c,
            "b.py": "from c import leaf_compute\n\ndef mid_step(x: int) -> int:\n    return leaf_compute(x) * 2\n",
            "a.py": "from b import mid_step\n\ndef top_entry(n: int) -> int:\n    return mid_step(n)\n",
        },
    )
    _warm_repo_graph(repo)

    # PRE mode: c.py on disk still has the original signature
    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "c.py"),
        target="def leaf_compute(v: int) -> int:",
        replacement="def leaf_compute(v: int, factor: int) -> int:",
        cwd=str(repo),
    )
    pre_result = hook.handle_payload(pre_payload, event_override="pre")
    pre_findings = _assert_warning_envelope(pre_result, expected_event="pre")
    sig_pre = [f for f in pre_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_pre, f"Expected SIGNATURE_CHANGE in pre findings: {pre_findings}"
    assert any("b.py::mid_step" in c for c in sig_pre[0]["callers"])
    impact_pre = set(sig_pre[0]["impact_files"])
    assert "a.py" in impact_pre and "b.py" in impact_pre

    # POST mode: write new signature to disk while code_graph.db holds the old baseline
    (repo / "c.py").write_text(new_c, encoding="utf-8")
    post_payload = _build_tool_payload(
        "edit_file",
        str(repo / "c.py"),
        target="def leaf_compute(v: int) -> int:",
        replacement="def leaf_compute(v: int, factor: int) -> int:",
        cwd=str(repo),
    )
    post_result = hook.handle_payload(post_payload, event_override="post")
    post_findings = _assert_warning_envelope(post_result, expected_event="post")
    sig_post = [f for f in post_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_post, f"Expected SIGNATURE_CHANGE in post findings: {post_findings}"
    assert any("b.py::mid_step" in c for c in sig_post[0]["callers"])
    impact_post = set(sig_post[0]["impact_files"])
    assert "a.py" in impact_post and "b.py" in impact_post


# ---------------------------------------------------------------------------
# 5. Internal exception injection -> fail-open exit 0 + logged error
# ---------------------------------------------------------------------------


def test_internal_exception_fails_open_and_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import symbol_guard

    hook = _load_hook_module()
    repo = _make_repo(tmp_path, {"mod.py": "def ok() -> int:\n    return 1\n"})
    payload = _build_tool_payload(
        "edit_file",
        str(repo / "mod.py"),
        target="def ok() -> int:\n    return 1\n",
        replacement="def ok() -> int:\n    return 2\n",
        cwd=str(repo),
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(symbol_guard, "validate_target", _boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    rc = hook.main(["--event", "pre"])
    captured = capsys.readouterr()

    assert rc == 0
    assert json.loads(captured.out.strip() or "{}") == {}
    assert "boom" in captured.err.lower()

    log_file = repo / hook.LOG_REL_PATH
    assert log_file.is_file(), f"Expected error log at {log_file}"
    assert "boom" in log_file.read_text(encoding="utf-8").lower()


# ---------------------------------------------------------------------------
# 6. hooks.json and templates/codex_hooks.json schema validation
# ---------------------------------------------------------------------------


def test_hooks_json_registers_symbol_guard_and_preserves_existing() -> None:
    data = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    for key in PREEXISTING_HOOK_GROUPS:
        assert key in data, f"Missing pre-existing hook group: {key}"

    entry = data.get("fractalpus-symbol-guard")
    assert isinstance(entry, dict), "Missing fractalpus-symbol-guard in hooks.json"
    assert entry.get("enabled") is True

    for phase, flag in (("PreToolUse", "--event pre"), ("PostToolUse", "--event post")):
        rules = entry.get(phase)
        assert isinstance(rules, list)
        by_matcher = {r.get("matcher"): r for r in rules if isinstance(r, dict)}
        for tool_name in ANTIGRAVITY_EDIT_TOOLS:
            assert tool_name in by_matcher, f"Missing {phase} matcher for {tool_name}"
            hooks_list = by_matcher[tool_name].get("hooks", [])
            assert any(
                isinstance(h, dict)
                and h.get("type") == "command"
                and "symbol_guard_hook.py" in str(h.get("command", ""))
                and flag in str(h.get("command", ""))
                and h.get("timeout") == 5
                for h in hooks_list
            ), f"Invalid {phase} hook entry for {tool_name}: {hooks_list}"


def test_codex_hooks_json_registers_symbol_guard_and_preserves_existing() -> None:
    data = json.loads((REPO_ROOT / "templates" / "codex_hooks.json").read_text(encoding="utf-8"))
    pre_rules = data.get("hooks", {}).get("PreToolUse", [])
    assert isinstance(pre_rules, list)

    def _hooks_matching(rules: list[Any], tool_name: str) -> list[dict[str, Any]]:
        return [
            h
            for r in rules
            if isinstance(r, dict) and tool_name in str(r.get("matcher", "")).split("|")
            for h in r.get("hooks", [])
            if isinstance(h, dict)
        ]

    bash_hooks = _hooks_matching(pre_rules, "Bash")
    assert any(
        "guard_universal_safety.py" in str(h.get("command", "")) for h in bash_hooks
    ), "Missing preserved guard_universal_safety.py Bash hook"

    for edit_tool in ("Edit", "Write", "MultiEdit"):
        edit_hooks = _hooks_matching(pre_rules, edit_tool)
        assert any(
            "fractal_topology_guard.py" in str(h.get("command", "")) for h in edit_hooks
        ), f"Missing preserved fractal_topology_guard.py {edit_tool} hook"
        assert any(
            "symbol_guard_hook.py" in str(h.get("command", ""))
            and ".codex/run_hook.py" in str(h.get("command", ""))
            and h.get("timeout") == 5
            for h in edit_hooks
        ), f"Missing symbol_guard_hook.py {edit_tool} hook with timeout=5"

    apply_patch_hooks = _hooks_matching(pre_rules, "apply_patch")
    assert any(
        "symbol_guard_hook.py" in str(h.get("command", ""))
        and ".codex/run_hook.py" in str(h.get("command", ""))
        and h.get("timeout") == 5
        for h in apply_patch_hooks
    ), "Missing symbol_guard_hook.py apply_patch hook with timeout=5"


def test_hooks_json_registers_all_three_fail_open_hooks() -> None:
    data = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    for key in PREEXISTING_HOOK_GROUPS:
        assert key in data, f"Missing pre-existing hook group: {key}"

    # 1. fractalpus-symbol-guard (PreToolUse + PostToolUse on 5 edit tools)
    assert data.get("fractalpus-symbol-guard", {}).get("enabled") is True

    # 2. fractalpus-dogfood-telemetry (PostToolUse on 5 edit tools + run_command)
    telemetry = data.get("fractalpus-dogfood-telemetry")
    assert isinstance(telemetry, dict), "Missing fractalpus-dogfood-telemetry in hooks.json"
    assert telemetry.get("enabled") is True
    telemetry_post = telemetry.get("PostToolUse")
    assert isinstance(telemetry_post, list)
    tel_by_matcher = {r.get("matcher"): r for r in telemetry_post if isinstance(r, dict)}
    for tool_name in (*ANTIGRAVITY_EDIT_TOOLS, "run_command"):
        assert tool_name in tel_by_matcher, f"Missing dogfood telemetry PostToolUse matcher for {tool_name}"
        assert any(
            isinstance(h, dict)
            and h.get("type") == "command"
            and "dogfood_telemetry_hook.py" in str(h.get("command", ""))
            for h in tel_by_matcher[tool_name].get("hooks", [])
        ), f"Invalid dogfood telemetry PostToolUse hook for {tool_name}"

    # 3. fractalpus-wire-lexicon-guard (PreToolUse on send_message)
    lexicon = data.get("fractalpus-wire-lexicon-guard")
    assert isinstance(lexicon, dict), "Missing fractalpus-wire-lexicon-guard in hooks.json"
    assert lexicon.get("enabled") is True
    lexicon_pre = lexicon.get("PreToolUse")
    assert isinstance(lexicon_pre, list)
    lex_by_matcher = {r.get("matcher"): r for r in lexicon_pre if isinstance(r, dict)}
    assert "send_message" in lex_by_matcher, "Missing wire lexicon guard PreToolUse matcher for send_message"
    assert any(
        isinstance(h, dict)
        and h.get("type") == "command"
        and "wire_lexicon_guard.py" in str(h.get("command", ""))
        for h in lex_by_matcher["send_message"].get("hooks", [])
    ), "Invalid wire lexicon guard PreToolUse hook for send_message"


def test_codex_hooks_json_registers_all_three_fail_open_hooks() -> None:
    data = json.loads((REPO_ROOT / "templates" / "codex_hooks.json").read_text(encoding="utf-8"))
    hooks_cfg = data.get("hooks", {})
    pre_rules = hooks_cfg.get("PreToolUse", [])
    post_rules = hooks_cfg.get("PostToolUse", [])
    assert isinstance(pre_rules, list)
    assert isinstance(post_rules, list)

    def _hooks_for(rules: list[Any], matcher: str) -> list[dict[str, Any]]:
        required = set(matcher.split("|"))
        return [
            h
            for r in rules
            if isinstance(r, dict) and required.issubset(set(str(r.get("matcher", "")).split("|")))
            for h in r.get("hooks", [])
            if isinstance(h, dict)
        ]

    # Preserved pre-existing hooks
    assert any("guard_universal_safety.py" in str(h.get("command", "")) for h in _hooks_for(pre_rules, "Bash"))
    assert any("fractal_topology_guard.py" in str(h.get("command", "")) for h in _hooks_for(pre_rules, "Edit|Write|MultiEdit"))

    # 1. symbol_guard_hook.py (PreToolUse Edit|Write|MultiEdit + apply_patch)
    assert any(
        "symbol_guard_hook.py" in str(h.get("command", "")) and ".codex/run_hook.py" in str(h.get("command", ""))
        for h in _hooks_for(pre_rules, "Edit|Write|MultiEdit")
    ), "Missing symbol_guard_hook.py in codex PreToolUse Edit|Write|MultiEdit"
    assert any(
        "symbol_guard_hook.py" in str(h.get("command", ""))
        and ".codex/run_hook.py" in str(h.get("command", ""))
        and h.get("timeout") == 5
        for h in _hooks_for(pre_rules, "apply_patch")
    ), "Missing symbol_guard_hook.py in codex PreToolUse apply_patch with timeout=5"

    # 2. dogfood_telemetry_hook.py (PostToolUse Edit|Write|MultiEdit and Bash)
    for matcher in ("Edit|Write|MultiEdit", "Bash"):
        assert any(
            "dogfood_telemetry_hook.py" in str(h.get("command", "")) and ".codex/run_hook.py" in str(h.get("command", ""))
            for h in _hooks_for(post_rules, matcher)
        ), f"Missing dogfood_telemetry_hook.py in codex PostToolUse {matcher}"

    # 3. wire_lexicon_guard.py (PreToolUse send_message)
    assert any(
        "wire_lexicon_guard.py" in str(h.get("command", "")) and ".codex/run_hook.py" in str(h.get("command", ""))
        for h in _hooks_for(pre_rules, "send_message")
    ), "Missing wire_lexicon_guard.py in codex PreToolUse send_message"


# ---------------------------------------------------------------------------
# 7. Warm incremental latency budget (30-file synthetic repo)
# ---------------------------------------------------------------------------


def test_warm_incremental_latency_budget_30_files(tmp_path: Path) -> None:
    hook = _load_hook_module()
    files: dict[str, str] = {}
    for i in range(30):
        imp = f"from mod_{i - 1:02d} import fn_{i - 1:02d}\n\n" if i > 0 else ""
        call = f"fn_{i - 1:02d}(x)" if i > 0 else "x"
        files[f"mod_{i:02d}.py"] = f"{imp}def fn_{i:02d}(x: int) -> int:\n    return {call} + {i}\n"
    repo = _make_repo(tmp_path, files)
    _warm_repo_graph(repo)

    # One warm-up call so module imports & SQLite page cache are warm
    warmup = _build_tool_payload(
        "edit_file",
        str(repo / "mod_05.py"),
        target="return fn_04(x) + 5",
        replacement="return fn_04(x) + 5",
        cwd=str(repo),
    )
    assert hook.handle_payload(warmup, event_override="pre") == {}

    timings_ms: list[float] = []
    for idx in range(15):
        target_mod = repo / f"mod_{idx % 30:02d}.py"
        old_val = f"return {'x' if idx % 30 == 0 else f'fn_{(idx % 30) - 1:02d}(x)'} + {idx % 30}"
        new_val = old_val
        payload = _build_tool_payload(
            "edit_file",
            str(target_mod),
            target=old_val,
            replacement=new_val,
            cwd=str(repo),
        )
        t0 = time.perf_counter()
        out = hook.handle_payload(payload, event_override="pre")
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert out == {}

    median_ms = statistics.median(timings_ms)
    p95_ms = sorted(timings_ms)[int(len(timings_ms) * 0.95) - 1]
    print(f"warm_incremental_30_files median_ms={median_ms:.3f} p95_ms={p95_ms:.3f}")
    assert median_ms <= 15.0, f"Warm incremental median {median_ms:.3f} ms exceeded 15.0 ms"


# ---------------------------------------------------------------------------
# 8. Astra Pass-1 P1 regression tests
# ---------------------------------------------------------------------------


def test_codex_apply_patch_add_missing_import_and_envelope(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "local_mod.py": "REAL_SYM = 1\n",
            "api.py": "def serve(x: int) -> int:\n    return x\n",
            "caller.py": "from api import serve\n\ndef run() -> int:\n    return serve(1)\n",
        },
    )
    _warm_repo_graph(repo)

    # 1. Add File with missing import -> HALLUCINATED_SYMBOL + Codex hookSpecificOutput
    add_patch = (
        "*** Begin Patch\n"
        "*** Add File: new_consumer.py\n"
        "+from local_mod import MISSING_SYM\n"
        "+\n"
        "+def use_missing() -> int:\n"
        "+    return MISSING_SYM\n"
        "*** End Patch\n"
    )
    add_payload = {
        "tool_name": "apply_patch",
        "tool_input": {"command": add_patch},
        "cwd": str(repo),
    }
    add_result = hook.handle_payload(add_payload, event_override="pre")
    add_findings = _assert_warning_envelope(add_result, expected_event="pre")
    assert any(
        f["kind"] == "HALLUCINATED_SYMBOL" and f["symbol"] == "MISSING_SYM"
        for f in add_findings
    ), f"Expected HALLUCINATED_SYMBOL for MISSING_SYM, got: {add_findings}"
    assert add_result.get("hookSpecificOutput") == {
        "hookEventName": "PreToolUse",
        "additionalContext": add_result["additionalContext"],
    }

    # 2. Update File with breaking signature change -> SIGNATURE_CHANGE + callers
    update_patch = (
        "*** Begin Patch\n"
        "*** Update File: api.py\n"
        "@@\n"
        "-def serve(x: int) -> int:\n"
        "+def serve(x: int, mode: str) -> int:\n"
        "     return x\n"
        "*** End Patch\n"
    )
    update_payload = {
        "tool_name": "apply_patch",
        "tool_input": {"command": update_patch},
        "cwd": str(repo),
    }
    upd_result = hook.handle_payload(update_payload, event_override="pre")
    upd_findings = _assert_warning_envelope(upd_result, expected_event="pre")
    sig_findings = [f for f in upd_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_findings, f"Expected SIGNATURE_CHANGE for apply_patch update, got: {upd_findings}"
    assert any("caller.py" in c for c in sig_findings[0]["callers"])
    assert "caller.py" in sig_findings[0]["impact_files"]
    assert upd_result.get("hookSpecificOutput") == {
        "hookEventName": "PreToolUse",
        "additionalContext": upd_result["additionalContext"],
    }

    # 3. Fast-path non-.py apply_patch -> {}
    md_patch = (
        "*** Begin Patch\n"
        "*** Update File: README.md\n"
        "@@\n"
        "-old\n"
        "+new\n"
        "*** End Patch\n"
    )
    md_payload = {
        "tool_name": "apply_patch",
        "tool_input": {"command": md_patch},
        "cwd": str(repo),
    }
    assert hook.handle_payload(md_payload, event_override="pre") == {}


def test_post_rename_reports_original_callers_not_unrelated_same_name(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "a.py": "def f(x: int) -> int:\n    return x + 1\n",
            "b.py": "from a import f\n\ndef call(v: int) -> int:\n    return f(v)\n",
            "c.py": "def f(x: int) -> int:\n    return x * 2\n",
            "d.py": "from c import f\n\ndef other(v: int) -> int:\n    return f(v)\n",
        },
    )
    _warm_repo_graph(repo)

    # Rename a.py::f -> a.py::f_renamed on disk and run post hook
    (repo / "a.py").write_text("def f_renamed(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    post_payload = _build_tool_payload(
        "edit_file",
        str(repo / "a.py"),
        target="def f(x: int) -> int:",
        replacement="def f_renamed(x: int) -> int:",
        cwd=str(repo),
    )
    post_result = hook.handle_payload(post_payload, event_override="post")
    post_findings = _assert_warning_envelope(post_result, expected_event="post")
    sig_findings = [f for f in post_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_findings, f"Expected SIGNATURE_CHANGE on rename, got: {post_findings}"
    all_callers = [c for f in sig_findings for c in f["callers"]]
    assert any("b.py::call" in c for c in all_callers), f"Expected b.py::call in {all_callers}"
    assert not any("d.py::other" in c for c in all_callers), f"Unexpected d.py::other in {all_callers}"


def test_multiedit_lowercase_edits_detects_signature_change(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "mod.py": "def f(x):\n    return x\n",
            "consumer.py": "from mod import f\n\ndef use():\n    return f(1)\n",
        },
    )
    _warm_repo_graph(repo)

    payload = {
        "tool_name": "MultiEdit",
        "tool_input": {
            "file_path": str(repo / "mod.py"),
            "edits": [
                {"old_string": "def f(x):", "new_string": "def f(x, _tmp):"},
                {"old_string": "def f(x, _tmp):", "new_string": "def f(x, y):"},
            ],
        },
        "cwd": str(repo),
    }
    result = hook.handle_payload(payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    sig_findings = [f for f in findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_findings, f"Expected SIGNATURE_CHANGE for MultiEdit lowercase edits, got: {findings}"
    assert any("consumer.py" in c for c in sig_findings[0]["callers"])


def test_long_signature_change_beyond_160_chars_detected(tmp_path: Path) -> None:
    hook = _load_hook_module()
    params = [f"very_long_parameter_name_{i:02d}" for i in range(18)]
    old_params = ", ".join(params)
    new_params = ", ".join(params + ["required_extra_param"])
    assert len(old_params) > 160

    old_sig = f"def long_fn({old_params}):"
    new_sig = f"def long_fn({new_params}):"
    repo = _make_repo(
        tmp_path,
        {
            "long_mod.py": f"{old_sig}\n    return 1\n",
            "caller.py": "from long_mod import long_fn\n\ndef invoke():\n    return long_fn\n",
        },
    )
    _warm_repo_graph(repo)

    # PRE mode
    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "long_mod.py"),
        target=old_sig,
        replacement=new_sig,
        cwd=str(repo),
    )
    pre_result = hook.handle_payload(pre_payload, event_override="pre")
    pre_findings = _assert_warning_envelope(pre_result, expected_event="pre")
    assert any(f["kind"] == "SIGNATURE_CHANGE" for f in pre_findings), (
        f"Expected SIGNATURE_CHANGE in pre mode for >160 char signature, got: {pre_findings}"
    )

    # POST mode
    (repo / "long_mod.py").write_text(f"{new_sig}\n    return 1\n", encoding="utf-8")
    post_payload = _build_tool_payload(
        "edit_file",
        str(repo / "long_mod.py"),
        target=old_sig,
        replacement=new_sig,
        cwd=str(repo),
    )
    post_result = hook.handle_payload(post_payload, event_override="post")
    post_findings = _assert_warning_envelope(post_result, expected_event="post")
    assert any(f["kind"] == "SIGNATURE_CHANGE" for f in post_findings), (
        f"Expected SIGNATURE_CHANGE in post mode for >160 char signature, got: {post_findings}"
    )


def test_public_constructor_init_and_new_changes_report_class_callers(tmp_path: Path) -> None:
    hook = _load_hook_module()
    old_cls = (
        "class Client:\n"
        "    def __init__(self, tail):\n"
        "        self.tail = tail\n"
    )
    new_cls = (
        "class Client:\n"
        "    def __init__(self, tail, required):\n"
        "        self.tail = tail\n"
        "        self.required = required\n"
    )
    repo = _make_repo(
        tmp_path,
        {
            "client.py": old_cls,
            "consumer.py": "from client import Client\n\ndef make(value):\n    return Client(value)\n",
        },
    )
    _warm_repo_graph(repo)

    # PRE mode
    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "client.py"),
        target="def __init__(self, tail):",
        replacement="def __init__(self, tail, required):",
        cwd=str(repo),
    )
    pre_result = hook.handle_payload(pre_payload, event_override="pre")
    pre_findings = _assert_warning_envelope(pre_result, expected_event="pre")
    sig_pre = [f for f in pre_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_pre, f"Expected SIGNATURE_CHANGE for __init__ in pre mode, got: {pre_findings}"
    assert any("consumer.py" in c for c in sig_pre[0]["callers"]), (
        f"Expected consumer.py caller in pre mode, got: {sig_pre[0]['callers']}"
    )

    # POST mode
    (repo / "client.py").write_text(new_cls, encoding="utf-8")
    post_payload = _build_tool_payload(
        "edit_file",
        str(repo / "client.py"),
        target="def __init__(self, tail):",
        replacement="def __init__(self, tail, required):",
        cwd=str(repo),
    )
    post_result = hook.handle_payload(post_payload, event_override="post")
    post_findings = _assert_warning_envelope(post_result, expected_event="post")
    sig_post = [f for f in post_findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_post, f"Expected SIGNATURE_CHANGE for __init__ in post mode, got: {post_findings}"
    assert any("consumer.py" in c for c in sig_post[0]["callers"]), (
        f"Expected consumer.py caller in post mode, got: {sig_post[0]['callers']}"
    )


def test_incomplete_cold_build_rebuilds_graph_and_catches_untouched_caller(tmp_path: Path) -> None:
    from repo_graph import RepoGraph

    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "a.py": "def api(x: int) -> int:\n    return x\n",
            "b.py": "from a import api\n\ndef invoke(n: int) -> int:\n    return api(n)\n",
        },
    )
    # Create an incomplete code_graph.db containing ONLY a.py and NO build_complete marker
    db_path = repo / ".ops" / "cache" / "code_graph.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with RepoGraph(db_path, repo_root=repo) as graph:
        graph.update_incremental([repo / "a.py"])
        assert not graph.is_build_complete()

    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "a.py"),
        target="def api(x: int) -> int:",
        replacement="def api(x: int, extra: int) -> int:",
        cwd=str(repo),
    )
    result = hook.handle_payload(pre_payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")
    sig_findings = [f for f in findings if f["kind"] == "SIGNATURE_CHANGE"]
    assert sig_findings, f"Expected SIGNATURE_CHANGE after rebuilding incomplete graph, got: {findings}"
    assert any("b.py" in c for c in sig_findings[0]["callers"]) or "b.py" in sig_findings[0]["impact_files"]

    with RepoGraph(db_path, repo_root=repo) as graph:
        assert graph.is_build_complete() is True


def test_indented_init_signature_change_has_no_hallucinated_symbol(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "graph_mod.py": (
                "class RepoGraph:\n"
                "    def __init__(self, db_path, repo_root=None):\n"
                "        self.db_path = db_path\n"
                "        self.repo_root = repo_root\n"
            ),
            "caller.py": (
                "from graph_mod import RepoGraph\n\n"
                "def open_graph():\n"
                '    return RepoGraph("a.db")\n'
            ),
        },
    )
    _warm_repo_graph(repo)

    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "graph_mod.py"),
        target="    def __init__(self, db_path, repo_root=None):",
        replacement="    def __init__(self, required_arg, db_path, repo_root=None):",
        cwd=str(repo),
    )
    result = hook.handle_payload(pre_payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")

    sig_findings = [
        f
        for f in findings
        if f["kind"] == "SIGNATURE_CHANGE" and "RepoGraph.__init__" in f["symbol"]
    ]
    assert sig_findings, (
        f"Expected SIGNATURE_CHANGE for RepoGraph.__init__, got: {findings}"
    )
    assert any("caller.py" in c for c in sig_findings[0]["callers"]) or (
        "caller.py" in sig_findings[0]["impact_files"]
    ), f"Expected caller.py in callers/impact_files, got: {sig_findings[0]}"

    hallucinated = [f for f in findings if f["kind"] == "HALLUCINATED_SYMBOL"]
    assert not hallucinated, (
        f"Expected no HALLUCINATED_SYMBOL findings for indented __init__, got: {hallucinated}"
    )


def test_multiline_signature_edit_without_def_keyword_still_caught(tmp_path: Path) -> None:
    hook = _load_hook_module()
    repo = _make_repo(
        tmp_path,
        {
            "net.py": (
                "def connect(\n"
                "    host: str,\n"
                "    port: int = 8080,\n"
                ") -> None:\n"
                "    return None\n"
            ),
            "caller.py": (
                "from net import connect\n\n"
                "def start() -> None:\n"
                '    connect("localhost")\n'
            ),
        },
    )
    _warm_repo_graph(repo)

    pre_payload = _build_tool_payload(
        "edit_file",
        str(repo / "net.py"),
        target="    port: int = 8080,",
        replacement="    port: int,\n    timeout: float,",
        cwd=str(repo),
    )
    result = hook.handle_payload(pre_payload, event_override="pre")
    findings = _assert_warning_envelope(result, expected_event="pre")

    sig_findings = [
        f
        for f in findings
        if f["kind"] == "SIGNATURE_CHANGE" and f["symbol"].endswith("connect")
    ]
    assert sig_findings, (
        f"Expected SIGNATURE_CHANGE for connect on multiline param edit, got: {findings}"
    )
    assert any("caller.py" in c for c in sig_findings[0]["callers"]) or (
        "caller.py" in sig_findings[0]["impact_files"]
    ), f"Expected caller.py in callers/impact_files, got: {sig_findings[0]}"
