"""Behavioral tests proving zero double ``.lock.lock`` files across hooks and ledgers."""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.comms import coalescer
from fractalpus.octopus_ledger import emitter
from hooks.guards import _state


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("state.json", "state.json.lock"),
        ("state.json.lock", "state.json.lock"),
        ("state.json.LOCK", "state.json.LOCK"),
        (".topology_l2_state.json", ".topology_l2_state.json.lock"),
        (".topology_l2_state.json.lock", ".topology_l2_state.json.lock"),
        (".hidden", ".hidden.lock"),
        (".hidden.lock", ".hidden.lock"),
    ],
)
def test_lock_path_helpers_are_idempotent(tmp_path: Path, raw: str, expected: str) -> None:
    p = tmp_path / raw
    exp = tmp_path / expected

    # hooks/guards/_state.py
    assert _state._ensure_lock_path(p) == exp
    assert _state._ensure_lock_path(_state._ensure_lock_path(p)) == exp

    # fractalpus/comms/coalescer.py
    assert coalescer._ensure_lock_path(p) == exp
    assert coalescer._ensure_lock_path(coalescer._ensure_lock_path(p)) == exp

    # fractalpus/octopus_ledger/emitter.py
    assert emitter._ledger_lock_path(str(p)) == str(exp)
    assert emitter._ledger_lock_path(emitter._ledger_lock_path(str(p))) == str(exp)


def test_l2_state_lock_path_never_double_appends(tmp_path: Path) -> None:
    payload = {"artifactDirectoryPath": str(tmp_path / "art")}
    first = _state._l2_state_lock_path(payload)
    assert first.name == ".topology_l2_state.json.lock"
    assert _state._ensure_lock_path(first) == first

    def _bump(state: dict) -> tuple[bool, int]:
        val = int(state.get("l3_delegations") or 0) + 1
        state["l3_delegations"] = val
        return True, val

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: _state._modify_l2_state(payload, _bump), range(8)))

    double_locks = list(tmp_path.rglob("*.lock.lock"))
    assert double_locks == []


def test_ledger_lock_never_creates_double_lock(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger = ops_dir / "capability_ledger.jsonl"
    already_lock = ops_dir / "capability_ledger.jsonl.lock"

    # Passing either the ledger path or an already-locked path must not create *.lock.lock
    with emitter._ledger_lock(str(ledger)):
        pass
    with emitter._ledger_lock(str(already_lock)):
        pass

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda i: emitter.record_organ_activation(
                    "test.ah2.double_lock",
                    phase="ah2",
                    ops_dir=ops_dir,
                    detail={"i": i},
                ),
                range(8),
            )
        )

    assert list(tmp_path.rglob("*.lock.lock")) == []


def test_coalescer_fallback_append_never_creates_double_lock(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    bb = ops_dir / "blackboard.jsonl"
    bb_lock = ops_dir / "blackboard.jsonl.lock"

    coalescer._fallback_append_jsonl_locked(bb, {"k": 1}, lock_timeout_s=2.0)
    coalescer._fallback_append_jsonl_locked(bb_lock, {"k": 2}, lock_timeout_s=2.0)

    assert list(tmp_path.rglob("*.lock.lock")) == []


def test_state_py_isolated_hook_canary() -> None:
    """hooks/guards/_state.py must remain 100% pure stdlib under python -I -S -B."""
    repo_root = Path(__file__).resolve().parent.parent
    script = (
        f"import sys; sys.path.insert(0, {str(repo_root)!r}); "
        "from pathlib import Path; "
        "import hooks.guards._state as s; "
        "p = Path('foo.json.lock'); "
        "assert s._ensure_lock_path(p) == p; "
        "assert s._ensure_lock_path(Path('foo.json')).name == 'foo.json.lock'"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"isolated import failed: {proc.stderr or proc.stdout}"
