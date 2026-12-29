"""Behavioral hygiene tests for Issue #4418 (GAP-9 & GAP-10 hooks/sys.path/pre-invocation cure).

Covers all 4 deliverables of #4418:
1. Zero ``sys.path.insert`` calls in the 5 targeted production modules.
2. ``_hook_envelope`` adoption in ``hooks/native_cutover.py`` and
   ``hooks/session_start_consent_and_memory.py``, plus ``hook_daemon.py`` wiring
   in ``hooks.json`` with fail-closed fallback.
3. Accurate ``L1``/``L2``/``L3`` caller level resolution across both
   ``<ws>/.ops/shifts/`` and configured ``ops_runtime_dir`` (never misattributed as ``L0``).
4. Zero legacy ``tests/test_w*_*.py`` wave-snapshot test files and zero active
   ``cul`` remnants in ``docs/ghost-hands/README.md``.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

from hooks.guards import GuardContext
from hooks.guards._topology import resolve_caller_level
from hooks.guards.pre_invocation import check_pre_invocation

REPO_ROOT = Path(__file__).resolve().parent.parent

SYSPATH_TARGET_FILES: tuple[str, ...] = (
    "fractalpus/ci_local.py",
    "fractalpus/doctor.py",
    "fractalpus/library_compressor.py",
    "fractalpus/_paths.py",
    "fractalpus/organ_probes/_common.py",
)

_ARCHIVE_PATH_RE = re.compile(r"archive/research/cul/", re.IGNORECASE)
_ACTIVE_CUL_RE = re.compile(r"\bcul\b|culdclient", re.IGNORECASE)


def _find_sys_path_insert_lines(py_path: Path) -> list[int]:
    """Return 1-indexed line numbers of any ``sys.path.insert(...)`` calls in ``py_path``."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "insert"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        ):
            lines.append(getattr(node, "lineno", 0))
    return sorted(lines)


@pytest.mark.parametrize("rel_path", SYSPATH_TARGET_FILES)
def test_no_sys_path_insert_in_target_production_files(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    assert target.is_file(), f"Expected production file to exist: {rel_path}"
    offending = _find_sys_path_insert_lines(target)
    assert not offending, f"Found sys.path.insert call(s) in {rel_path} at line(s): {offending}"


def test_hook_envelope_adopted_in_cutover_and_session_start() -> None:
    for rel_path in (
        "hooks/native_cutover.py",
        "hooks/session_start_consent_and_memory.py",
    ):
        src = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "_hook_envelope" in src, f"{rel_path} must adopt hooks._hook_envelope"


def test_hooks_json_wires_hook_daemon_with_fallback() -> None:
    hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    commands: list[str] = []
    for section in hooks_cfg.values():
        if not isinstance(section, dict):
            continue
        for event_entries in section.values():
            if not isinstance(event_entries, list):
                continue
            for entry in event_entries:
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("command"), str):
                    commands.append(entry["command"])
                for sub in entry.get("hooks", []):
                    if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                        commands.append(sub["command"])

    daemon_cmds = [cmd for cmd in commands if "hook_daemon.py" in cmd]
    assert daemon_cmds, "hooks.json must wire hook_daemon.py for hook dispatch"
    for cmd in daemon_cmds:
        assert "dispatcher.py" in cmd or "||" in cmd, (
            f"hook_daemon.py wiring must retain a fallback path: {cmd!r}"
        )


@pytest.mark.parametrize("expected_level", ["L1", "L2", "L3"])
def test_resolve_caller_level_from_workspace_ops_shifts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_level: str,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_SHIFTS_DIR", raising=False)
    monkeypatch.delenv("PCP_SHIFTS_DIR", raising=False)

    cid = f"test-{expected_level.lower()}-ws-shifts"
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": expected_level, "status": "active"}),
        encoding="utf-8",
    )

    payload: dict[str, Any] = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "workspacePaths": [str(tmp_path)],
        "invocationNum": 1,
    }
    resolved = resolve_caller_level(payload, tmp_path)
    assert resolved == expected_level, f"Expected {expected_level}, got {resolved} from .ops/shifts"


@pytest.mark.parametrize("expected_level", ["L1", "L2", "L3"])
def test_resolve_caller_level_from_ops_runtime_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_level: str,
) -> None:
    monkeypatch.delenv("FRACTALPUS_LEVEL", raising=False)
    monkeypatch.delenv("PCP_LEVEL", raising=False)
    monkeypatch.delenv("FRACTALPUS_SHIFTS_DIR", raising=False)
    monkeypatch.delenv("PCP_SHIFTS_DIR", raising=False)

    ws_root = tmp_path / "repo"
    ops_rt = tmp_path / "ops-runtime"
    (ws_root / ".ops").mkdir(parents=True, exist_ok=True)
    rt_shifts = ops_rt / "shifts"
    rt_shifts.mkdir(parents=True, exist_ok=True)

    cid = f"test-{expected_level.lower()}-ops-rt"
    (rt_shifts / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": expected_level, "status": "active"}),
        encoding="utf-8",
    )
    (ws_root / ".ops" / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(ops_rt)}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_rt))

    payload: dict[str, Any] = {
        "conversationId": cid,
        "cwd": str(ws_root),
        "workspacePaths": [str(ws_root)],
        "invocationNum": 1,
    }
    resolved = resolve_caller_level(payload, ws_root)
    assert resolved == expected_level, f"Expected {expected_level}, got {resolved} from ops_runtime_dir"


def test_pre_invocation_preserves_l1_level_in_pulse(tmp_path: Path) -> None:
    ctx = GuardContext(
        payload={"conversationId": "cid-l1-pulse", "invocationNum": 0},
        ws_root=tmp_path,
        topo={"forbid_direct_code_edits_at": ["L0", "L1"], "l2_enforce_mode": "strict"},
        tool_name=None,
        args={},
        harness="antigravity",
        level="L1",
        velocity_tier="L",
        forbid_edit_levels={"L0", "L1"},
        law_val="org_bus:l2",
        l2_mode="strict",
        sniper_max_files=10,
    )
    resp = check_pre_invocation(ctx)
    assert isinstance(resp, dict)
    rendered = json.dumps(resp)
    assert "L1" in rendered
    assert "GUARD] L0 |" not in rendered


def test_no_legacy_wave_snapshot_test_files() -> None:
    pattern = re.compile(r"^test_w\d+[a-z]?_", re.IGNORECASE)
    legacy = sorted(
        p.name
        for p in (REPO_ROOT / "tests").glob("test_w*_*.py")
        if pattern.match(p.name)
    )
    assert not legacy, f"Legacy wave-snapshot test files must be retired: {legacy}"


def test_ghost_hands_readme_has_no_active_cul_remnants() -> None:
    readme = REPO_ROOT / "docs" / "ghost-hands" / "README.md"
    offending: list[str] = []
    for lineno, line in enumerate(readme.read_text(encoding="utf-8").splitlines(), start=1):
        scrubbed = _ARCHIVE_PATH_RE.sub("", line)
        if _ACTIVE_CUL_RE.search(scrubbed):
            offending.append(f"{lineno}: {line.strip()[:120]}")
    assert not offending, (
        "Active cul remnants found in docs/ghost-hands/README.md:\n" + "\n".join(offending)
    )
