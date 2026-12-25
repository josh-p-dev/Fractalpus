"""Concurrency and thread-safety regression tests for scripts/_sibling_loader.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
import sys
import threading
from types import ModuleType
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
_HELPER_PATH = SCRIPTS_DIR / "_sibling_loader.py"


def _load_helper_instance(alias: str) -> ModuleType:
    """Load scripts/_sibling_loader.py under an explicit sys.modules alias."""
    spec = importlib.util.spec_from_file_location(alias, _HELPER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(alias, None)
        raise
    return mod


_HELPER = _load_helper_instance("_sibling_loader_thread_safety_under_test")
load_sibling_module = _HELPER.load_sibling_module


def test_concurrent_load_never_exposes_partial_module(tmp_path: Path) -> None:
    """16 concurrent callers wait for exec_module() and run module body once."""
    cache_key = f"_test_conc_slow_{uuid.uuid4().hex}"
    count_file = tmp_path / "exec_count.txt"
    mod_file = tmp_path / "slow_sibling.py"
    mod_file.write_text(
        "import time\n"
        "from pathlib import Path\n"
        f"_count_path = Path({str(count_file)!r})\n"
        "with _count_path.open('a', encoding='utf-8') as _f:\n"
        "    _f.write('1\\n')\n"
        "time.sleep(0.05)\n"
        "SENTINEL_ATTR = 'ready'\n",
        encoding="utf-8",
    )

    workers = 16
    barrier = threading.Barrier(workers)

    def _worker() -> tuple[ModuleType, str]:
        barrier.wait(timeout=5.0)
        mod = load_sibling_module(
            "slow_sibling",
            base_dir=tmp_path,
            cache_name=cache_key,
        )
        return mod, mod.SENTINEL_ATTR

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_worker) for _ in range(workers)]
            results = [fut.result(timeout=10.0) for fut in futures]

        first_mod = results[0][0]
        assert all(mod is first_mod for mod, _ in results)
        assert all(attr == "ready" for _, attr in results)
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        sys.modules.pop(cache_key, None)


def test_exec_failure_rolls_back_and_retry_succeeds(tmp_path: Path) -> None:
    """A failing exec_module leaves no poison in sys.modules and allows retry."""
    cache_key = f"_test_conc_rollback_{uuid.uuid4().hex}"
    mod_file = tmp_path / "flaky_sibling.py"
    mod_file.write_text(
        "PARTIAL = True\n"
        "raise RuntimeError('intentional init failure')\n",
        encoding="utf-8",
    )

    try:
        with pytest.raises(RuntimeError, match="intentional init failure"):
            load_sibling_module("flaky_sibling", base_dir=tmp_path, cache_name=cache_key)
        assert cache_key not in sys.modules

        # Fix the module on disk and verify subsequent load succeeds cleanly.
        mod_file.write_text("SENTINEL_ATTR = 'recovered'\n", encoding="utf-8")
        recovered = load_sibling_module("flaky_sibling", base_dir=tmp_path, cache_name=cache_key)
        assert recovered.SENTINEL_ATTR == "recovered"
        assert sys.modules[cache_key] is recovered
    finally:
        sys.modules.pop(cache_key, None)


def test_same_thread_reentrant_circular_load_does_not_deadlock(tmp_path: Path) -> None:
    """Per-key RLock permits same-thread re-entrant sibling imports (A -> B -> A)."""
    suffix = uuid.uuid4().hex
    key_a = f"_test_reentrant_a_{suffix}"
    key_b = f"_test_reentrant_b_{suffix}"
    helper_alias = _HELPER.__name__

    (tmp_path / "mod_a.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "STAGE_1 = 'a_started'\n"
        f"_loader = sys.modules[{helper_alias!r}].load_sibling_module\n"
        f"MOD_B = _loader('mod_b', base_dir=Path({str(tmp_path)!r}), cache_name={key_b!r})\n"
        "STAGE_2 = 'a_finished'\n",
        encoding="utf-8",
    )
    (tmp_path / "mod_b.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"_loader = sys.modules[{helper_alias!r}].load_sibling_module\n"
        f"MOD_A = _loader('mod_a', base_dir=Path({str(tmp_path)!r}), cache_name={key_a!r})\n"
        "OBSERVED_STAGE_1 = MOD_A.STAGE_1\n"
        "B_READY = True\n",
        encoding="utf-8",
    )

    try:
        mod_a = load_sibling_module("mod_a", base_dir=tmp_path, cache_name=key_a)
        assert mod_a.STAGE_1 == "a_started"
        assert mod_a.STAGE_2 == "a_finished"
        assert mod_a.MOD_B.B_READY is True
        assert mod_a.MOD_B.MOD_A is mod_a
        assert mod_a.MOD_B.OBSERVED_STAGE_1 == "a_started"
    finally:
        sys.modules.pop(key_a, None)
        sys.modules.pop(key_b, None)


def test_concurrent_load_across_distinct_helper_aliases(tmp_path: Path) -> None:
    """Separate helper aliases share the process-wide per-key lock registry."""
    alias_1 = f"_test_helper_alias_1_{uuid.uuid4().hex}"
    alias_2 = f"_test_helper_alias_2_{uuid.uuid4().hex}"
    cache_key = f"_test_dual_alias_target_{uuid.uuid4().hex}"
    count_file = tmp_path / "dual_exec_count.txt"
    (tmp_path / "shared_target.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        f"with Path({str(count_file)!r}).open('a', encoding='utf-8') as _f:\n"
        "    _f.write('1\\n')\n"
        "time.sleep(0.05)\n"
        "SENTINEL_ATTR = 'dual_ready'\n",
        encoding="utf-8",
    )

    try:
        helper_1 = _load_helper_instance(alias_1)
        helper_2 = _load_helper_instance(alias_2)
        workers = 12
        barrier = threading.Barrier(workers)

        def _worker(idx: int) -> tuple[ModuleType, str]:
            loader = helper_1 if idx % 2 == 0 else helper_2
            barrier.wait(timeout=5.0)
            mod = loader.load_sibling_module(
                "shared_target",
                base_dir=tmp_path,
                cache_name=cache_key,
            )
            return mod, mod.SENTINEL_ATTR

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_worker, i) for i in range(workers)]
            results = [fut.result(timeout=10.0) for fut in futures]

        first_mod = results[0][0]
        assert all(mod is first_mod for mod, _ in results)
        assert all(val == "dual_ready" for _, val in results)
        assert len(count_file.read_text(encoding="utf-8").splitlines()) == 1
    finally:
        sys.modules.pop(cache_key, None)
        sys.modules.pop(alias_1, None)
        sys.modules.pop(alias_2, None)


def test_parallel_jev_receipts_fresh_key_loads_without_attribute_error() -> None:
    """Concurrent cold loads of scripts/jev_receipts.py expose DEFAULT_RECEIPT_LEDGER_PATH."""
    workers = 8
    rounds = 3
    for _ in range(rounds):
        cache_key = f"_test_jev_receipts_parallel_{uuid.uuid4().hex}"
        barrier = threading.Barrier(workers)

        def _worker() -> tuple[ModuleType, Path]:
            barrier.wait(timeout=5.0)
            mod = load_sibling_module(
                "jev_receipts",
                base_dir=SCRIPTS_DIR,
                cache_name=cache_key,
            )
            return mod, mod.DEFAULT_RECEIPT_LEDGER_PATH

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_worker) for _ in range(workers)]
                results = [fut.result(timeout=15.0) for fut in futures]

            first_mod = results[0][0]
            assert all(mod is first_mod for mod, _ in results)
            assert all(isinstance(path, Path) for _, path in results)
        finally:
            sys.modules.pop(cache_key, None)
