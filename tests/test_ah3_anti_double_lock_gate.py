"""Tests for idempotent `.lock` path helpers and anti-double-lock regression gate."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from pathlib import Path

import pytest

from fractalpus.bus import merkle_s0
from fractalpus.comms import directory as comms_directory
from fractalpus.merkle_provenance import ledger as merkle_ledger

_LOCK_HELPERS: list[tuple[str, Callable[[str | Path], Path]]] = [
    ("bus.merkle_s0._idempotent_lock_path", merkle_s0._idempotent_lock_path),
    ("merkle_provenance.ledger._idempotent_lock_path", merkle_ledger._idempotent_lock_path),
    ("comms.directory._sidecar_lock_path", comms_directory._sidecar_lock_path),
]

_SAMPLE_NAMES: list[str] = [
    "events.jsonl",
    "state.json",
    "no_suffix",
    "already.lock",
    "UPPER.LOCK",
    ".hidden.lock",
    ".HIDDEN.LOCK",
    "nested.jsonl.lock",
]


def _find_double_lock_files(root: Path) -> list[Path]:
    return [
        p
        for p in root.rglob("*")
        if p.name.lower().endswith(".lock.lock")
    ]


@pytest.mark.parametrize("name,helper", _LOCK_HELPERS, ids=[h[0] for h in _LOCK_HELPERS])
@pytest.mark.parametrize("filename", _SAMPLE_NAMES)
def test_lock_helper_is_idempotent(
    tmp_path: Path,
    name: str,
    helper: Callable[[str | Path], Path],
    filename: str,
) -> None:
    target = tmp_path / filename
    once = helper(target)
    twice = helper(once)
    assert twice == once, f"{name} is not idempotent for {filename!r}: {once} -> {twice}"
    assert once.name.lower().endswith(".lock")
    assert not once.name.lower().endswith(".lock.lock")


@pytest.mark.parametrize(
    "filename",
    [
        "bus_directory.json.lock",
        ".bus_directory.json.lock",
        "inbox.jsonl.LOCK",
        ".inbox.jsonl.LOCK",
        "foo.lock",
    ],
)
def test_comms_sidecar_lock_path_never_creates_dot_lock_lock(
    tmp_path: Path,
    filename: str,
) -> None:
    target = tmp_path / filename
    result = comms_directory._sidecar_lock_path(target)
    assert result == target
    assert not result.name.lower().endswith(".lock.lock")
    assert not (result.parent / f".{target.name}.lock").exists()


def test_comms_sidecar_lock_path_formats_dotfile_for_normal_target(tmp_path: Path) -> None:
    target = tmp_path / "bus_directory.json"
    result = comms_directory._sidecar_lock_path(target)
    assert result == tmp_path / ".bus_directory.json.lock"
    assert comms_directory._sidecar_lock_path(result) == result


def test_bus_merkle_chain_and_state_store_no_double_lock(tmp_path: Path) -> None:
    for suffix in ("chain.jsonl", "chain.jsonl.lock"):
        chain_path = tmp_path / suffix
        chain = merkle_s0.MerkleProvenanceChain(chain_path)
        assert not chain.lock_path.name.lower().endswith(".lock.lock")
        if suffix.endswith(".lock"):
            assert chain.lock_path == chain_path
        else:
            receipt = chain.append("test.event", {"ok": True}, actor="ah3")
            assert receipt["seq"] == 0

    for state_name in ("state.json", "state.json.lock"):
        state_path = tmp_path / state_name
        store = merkle_s0.BusStateStore(state_path)
        assert not store.lock_path.name.lower().endswith(".lock.lock")
        assert not store.chain.lock_path.name.lower().endswith(".lock.lock")
        if state_name.endswith(".lock"):
            assert store.lock_path == state_path
        else:
            res = store.transition("slot-1", "pending", holder="ah3")
            assert res["ok"] is True

    assert _find_double_lock_files(tmp_path) == []


def test_merkle_ledger_and_hook_receipt_no_double_lock(tmp_path: Path) -> None:
    for name in ("ledger.jsonl", "ledger.jsonl.lock"):
        ledger_path = tmp_path / name
        ledger = merkle_ledger.MerkleProvenanceLedger(ledger_path)
        assert not ledger._lock_path.name.lower().endswith(".lock.lock")
        if name.endswith(".lock"):
            assert ledger._lock_path == ledger_path
        else:
            entry = ledger.record_tool_call("ah3", "pytest", "smoke check", exit_code=0)
            assert entry.seq == 0

    for name in ("hook.jsonl", "hook.jsonl.lock"):
        hook_path = tmp_path / name
        if name.endswith(".lock"):
            assert merkle_ledger._idempotent_lock_path(hook_path) == hook_path
        else:
            entry = merkle_ledger.append_hook_provenance_receipt(
                hook_path,
                tool_name="ruff",
                summary="lint check",
                exit_code=0,
                actor="ah3",
            )
            assert entry.seq == 0

    assert _find_double_lock_files(tmp_path) == []


def test_comms_directory_locked_append_and_lock_paths_no_double_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(comms_directory, "_hook_append_jsonl_locked", None)

    for name in ("events.jsonl", "events.jsonl.lock"):
        target = tmp_path / name
        comms_directory._append_jsonl_locked(target, {"kind": "ping", "name": name})

    ops_dir = tmp_path / "ops"
    dir_lock = comms_directory._directory_lock_path(ops_dir)
    inbox_lock = comms_directory._inbox_lock_file("agent-alpha", ops_dir)
    journal_lock = comms_directory._rotation_journal_lock_file(ops_dir)

    for lock_path in (dir_lock, inbox_lock, journal_lock):
        assert lock_path.name.lower().endswith(".lock")
        assert not lock_path.name.lower().endswith(".lock.lock")
        assert comms_directory._sidecar_lock_path(lock_path) == lock_path

    assert _find_double_lock_files(tmp_path) == []


def _node_appends_lock_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr) and node.values:
        last = node.values[-1]
        if isinstance(last, ast.Constant) and isinstance(last.value, str):
            return last.value.lower().endswith(".lock")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        right = node.right
        if isinstance(right, ast.Constant) and isinstance(right.value, str):
            return right.value.lower().endswith(".lock")
    return False


@pytest.mark.parametrize(
    "module,helper_name",
    [
        (merkle_s0, "_idempotent_lock_path"),
        (merkle_ledger, "_idempotent_lock_path"),
        (comms_directory, "_sidecar_lock_path"),
    ],
)
def test_no_unconditional_lock_concatenation_outside_helper(
    module: object,
    helper_name: str,
) -> None:
    source = inspect.getsource(module)  # type: ignore[arg-type]
    tree = ast.parse(source)
    offenders: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._scope: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._scope.append(node.name)
            if node.name != helper_name:
                self.generic_visit(node)
            self._scope.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._scope.append(node.name)
            if node.name != helper_name:
                self.generic_visit(node)
            self._scope.pop()

        def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
            if _node_appends_lock_literal(node):
                offenders.append(f"{'.'.join(self._scope) or '<module>'}:{ast.unparse(node)}")
            self.generic_visit(node)

        def visit_BinOp(self, node: ast.BinOp) -> None:
            if _node_appends_lock_literal(node):
                offenders.append(f"{'.'.join(self._scope) or '<module>'}:{ast.unparse(node)}")
            self.generic_visit(node)

    _Visitor().visit(tree)
    assert offenders == [], (
        f"Unconditional `.lock` concatenation found outside {helper_name}: {offenders}"
    )
