"""Adversarial behavioral tests for SING-31A (#9830).

Covers:
1. Strangler-Fig line budget on ``fractalpus/mcp_server/tools.py`` (<= 700 LOC).
2. Cold isolated import (`python -I`) keeps heavy tool-cell modules and organs lazy.
3. Backward compatibility of all 9 built-in MCP tool names, schemas, and lazy exports.
4. Structured traceback-free ``{"ok": False, "error": ..., "remediation_hint": ...}``
   responses across unknown tools, missing/invalid args, privacy/traversal errors,
   and runtime failures.
5. Per-group lazy import isolation on first invocation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.mcp_server import tools as mcp_tools
from fractalpus.mcp_server.tools import (
    MCPToolError,
    build_tool_error_payload,
    call_tool,
    call_tool_safe,
    infer_remediation_hint,
    list_tools,
    register_mcp_tool,
    sanitize_error_message,
    unregister_mcp_tool,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_BUILTIN_TOOLS = {
    "fractalpus_status",
    "fractalpus_doctor",
    "fractalpus_capabilities",
    "fractalpus_architect_scan",
    "fractalpus_exorcise",
    "fractalpus_smartscript_run",
    "fractalpus_vitals",
    "fractalpus_memory_query",
    "fractalpus_do",
}

HEAVY_TOOL_CELLS = [
    "fractalpus.mcp_server.tool_cells.core_ops",
    "fractalpus.mcp_server.tool_cells.audit_memory",
    "fractalpus.mcp_server.tool_cells.smartscript_do",
]

HEAVY_DOWNSTREAM_ORGANS = [
    "fractalpus.status_reader",
    "fractalpus.doctor",
    "fractalpus.vitals",
    "fractalpus.capability_discovery",
    "fractalpus.architect",
    "fractalpus.exorcist",
    "fractalpus.smartscripts.runtime",
    "fractalpus.rsi.consult",
    "fractalpus.do_router",
]


def _run_isolated(code: str) -> dict[str, object]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Isolated import failed (rc={proc.returncode}): {proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout.strip())


def test_tools_facade_line_budget_and_cell_layout() -> None:
    tools_path = REPO_ROOT / "fractalpus" / "mcp_server" / "tools.py"
    total_lines = len(tools_path.read_text(encoding="utf-8").splitlines())
    assert total_lines <= 700, f"Expected tools.py <= 700 LOC, got {total_lines}"

    cells_dir = REPO_ROOT / "fractalpus" / "mcp_server" / "tool_cells"
    assert (cells_dir / "__init__.py").is_file(), "Missing tool_cells/__init__.py"
    from fractalpus.mcp_server.tool_cells.registry import (
        BUILTIN_TOOL_DEFS,
        LAZY_EXPORTS,
    )

    referenced_modules = {mod for *_, mod, _ in BUILTIN_TOOL_DEFS} | {mod for mod, _ in LAZY_EXPORTS.values()}
    assert referenced_modules, "Expected registered tool-cell modules"
    for mod_name in sorted(referenced_modules):
        filename = f"{mod_name.rsplit('.', 1)[-1]}.py"
        assert (cells_dir / filename).is_file(), f"Missing tool cell: {filename}"


def test_cold_isolated_import_is_lazy_and_cycle_free() -> None:
    # With -I, sys.path omits cwd; add REPO_ROOT explicitly so we test this worktree.
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import fractalpus.mcp_server.tools as t; "
        f"heavy = {HEAVY_TOOL_CELLS + HEAVY_DOWNSTREAM_ORGANS!r}; "
        "loaded = [m for m in heavy if m in sys.modules]; "
        "print(json.dumps({'registered': sorted(t._TOOL_REGISTRY), 'loaded': loaded}))"
    )
    payload = _run_isolated(code)
    assert payload["loaded"] == [], f"Eagerly imported heavy modules: {payload['loaded']}"
    assert EXPECTED_BUILTIN_TOOLS.issubset(set(payload["registered"]))  # type: ignore[arg-type]


def test_first_tool_call_loads_only_its_owning_cell(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "from pathlib import Path; "
        "from fractalpus.mcp_server import tools; "
        f"res = tools.call_tool('fractalpus_memory_query', {{'query': 'scar'}}, repo_root=Path({str(repo)!r})); "
        f"cells = {HEAVY_TOOL_CELLS!r}; "
        "loaded_cells = [m for m in cells if m in sys.modules]; "
        "print(json.dumps({'ok': isinstance(res, dict), 'loaded_cells': loaded_cells}))"
    )
    payload = _run_isolated(code)
    assert payload["ok"] is True
    assert payload["loaded_cells"] == ["fractalpus.mcp_server.tool_cells.audit_memory"]


def test_builtin_tool_names_schemas_and_lazy_exports_preserved() -> None:
    all_tools = list_tools(stage=0)
    by_name = {t["name"]: t for t in all_tools}
    assert EXPECTED_BUILTIN_TOOLS.issubset(by_name)

    for name in EXPECTED_BUILTIN_TOOLS:
        entry = by_name[name]
        assert isinstance(entry["description"], str) and entry["description"].strip()
        schema = entry["inputSchema"]
        assert schema["type"] == "object"
        assert "repo_root" in schema["properties"]
        assert schema.get("additionalProperties") is False

    assert "intent" in by_name["fractalpus_do"]["inputSchema"]["required"]
    assert callable(mcp_tools._tool_fractalpus_smartscript_run)
    assert callable(mcp_tools._tool_fractalpus_do)


def test_structured_error_payloads_and_remediation_hints(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)

    # 1. Unknown tool -> structured dict via call_tool_safe, exception with hint via call_tool.
    unknown = call_tool_safe("no_such_mcp_tool_sing31a", {}, repo_root=repo)
    assert unknown["ok"] is False
    assert "no_such_mcp_tool_sing31a" in unknown["error"]
    assert "tools/list" in unknown["remediation_hint"]
    assert unknown["code"] == "UNKNOWN_TOOL"
    assert "Traceback" not in unknown["error"]

    with pytest.raises(MCPToolError) as exc_info:
        call_tool("no_such_mcp_tool_sing31a", {}, repo_root=repo)
    assert "tools/list" in exc_info.value.remediation_hint

    # 2. Missing required argument (`intent` on fractalpus_do).
    missing = call_tool_safe("fractalpus_do", {}, repo_root=repo)
    assert missing["ok"] is False
    assert "intent" in missing["error"]
    assert missing["code"] == "MISSING_REQUIRED_ARGUMENT"
    assert "inputSchema" in missing["remediation_hint"]

    # 3. Non-dict arguments.
    bad_args = call_tool_safe("fractalpus_status", ["not", "an", "object"], repo_root=repo)  # type: ignore[arg-type]
    assert bad_args["ok"] is False
    assert bad_args["code"] == "INVALID_ARGUMENTS"
    assert bad_args["remediation_hint"]

    # 4. Path traversal & Hard Privacy Rail.
    traversal = call_tool_safe(
        "fractalpus_do",
        {"intent": "read", "target_paths": ["../escape.py"]},
        repo_root=repo,
    )
    assert traversal["ok"] is False
    assert "workspace root" in traversal["remediation_hint"].lower()

    privacy = call_tool_safe(
        "fractalpus_do",
        {"intent": "read", "target_paths": [".env"]},
        repo_root=repo,
    )
    assert privacy["ok"] is False
    assert "credential" in privacy["remediation_hint"].lower() or ".env" in privacy["remediation_hint"].lower()

    # 5. Failing tool raising RuntimeError with embedded traceback text.
    tool_name = "test_sing31a_boom"
    register_mcp_tool(name=tool_name, description="Raises synthetic traceback.")(
        lambda _args, _root: (_ for _ in ()).throw(
            RuntimeError(
                "boom\nTraceback (most recent call last):\n  File 'fake.py', line 9, in run\nRuntimeError: inner failure"
            )
        )
    )
    try:
        boom = call_tool(tool_name, {}, repo_root=repo, return_error_payload=True)
    finally:
        unregister_mcp_tool(tool_name)
    assert boom["ok"] is False
    assert "Traceback (most recent call last):" not in boom["error"]
    assert "inner failure" in boom["error"]
    assert boom["remediation_hint"]

    # 6. Unknown Gen-3 organ on fractalpus_do includes remediation_hint.
    bad_organ = call_tool_safe(
        "fractalpus_do",
        {"intent": "inspect", "organ": "nonexistent_organ_sing31a"},
        repo_root=repo,
    )
    assert bad_organ["ok"] is False
    assert bad_organ["code"] == "UNKNOWN_ORGAN"
    assert "organ='list'" in bad_organ["remediation_hint"]


def test_sanitize_and_build_error_payload_strip_tracebacks() -> None:
    raw = (
        "Tool crashed\n"
        "Traceback (most recent call last):\n"
        '  File "a.py", line 1, in <module>\n'
        "ValueError: bad input value"
    )
    cleaned = sanitize_error_message(raw)
    assert "Traceback" not in cleaned
    assert "bad input value" in cleaned

    payload = build_tool_error_payload(ImportError("No module named 'optional_dep'"), tool_name="demo_tool")
    assert payload["ok"] is False
    assert payload["tool"] == "demo_tool"
    assert "optional dependency" in payload["remediation_hint"].lower()

    hint = infer_remediation_hint("Permission denied: locked", tool_name="demo_tool", exc=PermissionError())
    assert "permissions" in hint.lower()
