"""Behavioral tests for GEN3 Track B4 smartscript_depot algebra & /do cutover."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import secrets
import sys
import time
from importlib.abc import MetaPathFinder
from pathlib import Path
from typing import Any

import pytest

from fractalpus import do_router
from fractalpus.do_cells import context_freshness, s0_precision_leaf, s1_router_cell


def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except ModuleNotFoundError:
        return False


HAS_SMARTSCRIPT_DEPOT_CORE: bool = all(
    _has_module(mod)
    for mod in (
        "smartscript_depot.core.algebra",
        "smartscript_depot.core.factory",
        "smartscript_depot.meta.do_router",
    )
)
HAS_SMARTSCRIPT_DEPOT_V021: bool = HAS_SMARTSCRIPT_DEPOT_CORE and _has_module(
    "smartscript_depot.context.descend"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DO_ROUTER_PATH = REPO_ROOT / "fractalpus" / "do_router.py"
CONTEXT_FRESHNESS_PATH = REPO_ROOT / "fractalpus" / "do_cells" / "context_freshness.py"

FORBIDDEN_CONTEXT_IMPORTS = (
    "fractalpus.do_router",
    "s0_precision_leaf",
    "s1_router_cell",
    "pin_rollback",
)

REQUIRED_DEPOT_RUNTIME_KEYS = frozenset(
    {
        "depot_available",
        "version",
        "DagExecutor",
        "PackRegistry",
        "ConstitutionKernel",
        "has_algebra",
        "algebra",
        "has_factory",
        "SmartScriptFactory",
        "has_meta_do_router",
        "DepotDoRouter",
    }
)


class _DepotImportBlocker(MetaPathFinder):
    """sys.meta_path finder that simulates an uninstalled smartscript_depot wheel."""

    def find_spec(
        self,
        fullname: str,
        path: Any = None,
        target: Any = None,
    ) -> Any:
        if fullname == "smartscript_depot" or fullname.startswith("smartscript_depot."):
            raise ImportError(f"Simulated missing package: {fullname}")
        return None


def _init_temp_repo(
    tmp_path: Path,
    head_sha: str = "1111111111111111111111111111111111111111",
) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text(f"{head_sha}\n", encoding="utf-8")
    (repo / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    return repo


def _reload_track_b4_modules() -> None:
    """Reload the 4 Track B4 modules in dependency order."""
    importlib.reload(s0_precision_leaf)
    importlib.reload(context_freshness)
    importlib.reload(s1_router_cell)
    importlib.reload(do_router)


def _high_confidence_answers_missing_fence() -> dict[str, Any]:
    return {
        "route_action": "ROUTE_TO_EXISTING",
        "existing_fit_confidence": 0.96,
        "composition_tractable": 0.90,
        "non_convergence_risk": 0.05,
        "friction_fuel_worth_harvesting": 0.10,
    }


def _percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


# ---------------------------------------------------------------------------
# 1. Live delegation test across all 4 modules
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not HAS_SMARTSCRIPT_DEPOT_V021,
    reason="smartscript-depot >=0.2.1 algebra/meta/context modules not installed",
)
def test_live_depot_delegation_across_all_four_modules(tmp_path: Path) -> None:
    kernel_mod = importlib.import_module("smartscript_depot.constitution.kernel")
    signing_key = secrets.token_hex(16)

    # do_router
    receipt = do_router.dispatch_do(
        "git status",
        ops_dir=tmp_path / ".ops",
        receipt_secret=signing_key,
    )
    assert receipt["route"] == "S0_FAST_PATH"
    assert receipt["depot_backend_active"] is True
    assert isinstance(receipt["depot_version"], str) and receipt["depot_version"].strip()
    assert receipt["algebra_pipeline"].startswith("smartscript_depot.algebra")
    assert kernel_mod.verify_receipt(receipt, signing_key) is True

    # s1_router_cell
    runtime = s1_router_cell.get_depot_runtime()
    assert REQUIRED_DEPOT_RUNTIME_KEYS <= set(runtime.keys())
    assert runtime["depot_available"] is True
    assert isinstance(runtime["version"], str) and runtime["version"].strip()
    assert runtime["has_algebra"] is True
    assert runtime["has_factory"] is True
    assert runtime["has_meta_do_router"] is True

    s1_res = s1_router_cell.classify_s1_answers(
        {
            **_high_confidence_answers_missing_fence(),
            "authority_fence_clear": 0.95,
        }
    )
    assert s1_res["route"] == "ROUTE_TO_EXISTING"
    assert s1_res["depot_backend_active"] is True
    assert isinstance(s1_res["depot_version"], str) and s1_res["depot_version"].strip()

    # context_freshness
    repo = _init_temp_repo(tmp_path)
    bundle = context_freshness.build_context_merkle(["alpha.py"], repo_root=repo)
    assert bundle["depot_backend_active"] is True
    assert isinstance(bundle["depot_version"], str) and bundle["depot_version"].strip()
    assert bundle["descent_uri"] == "depot://context/descend"

    verified = context_freshness.verify_context_freshness(bundle, repo_root=repo)
    assert verified["fresh"] is True
    assert verified["depot_backend_active"] is True
    assert isinstance(verified["depot_version"], str) and verified["depot_version"].strip()
    assert verified["descent_uri"] == "depot://context/descend"

    handled = context_freshness.handle({"context_bundle": bundle, "repo_root": repo})
    assert handled["ok"] is True
    assert handled["depot_backend_active"] is True
    assert handled["descent_uri"] == "depot://context/descend"

    # s0_precision_leaf
    s0_res = s0_precision_leaf.try_s0_fast_path({"intent": "git status"})
    assert s0_res is not None
    assert s0_res["route"] == "S0_FAST_PATH"
    assert s0_res["depot_backend_active"] is True
    assert isinstance(s0_res["depot_version"], str) and s0_res["depot_version"].strip()


# ---------------------------------------------------------------------------
# 2. do_router.py LOC gate
# ---------------------------------------------------------------------------


def test_do_router_loc_gate() -> None:
    lines = DO_ROUTER_PATH.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 250, f"do_router.py exceeded 250 LOC cap: {len(lines)} lines"


# ---------------------------------------------------------------------------
# 3. Graceful wheel fallback when smartscript_depot is unavailable
# ---------------------------------------------------------------------------


def test_graceful_wheel_fallback_without_smartscript_depot(tmp_path: Path) -> None:
    blocker = _DepotImportBlocker()
    saved_depot_modules = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "smartscript_depot" or name.startswith("smartscript_depot.")
    }
    signing_key = secrets.token_hex(16)
    repo = _init_temp_repo(tmp_path)

    sys.meta_path.insert(0, blocker)
    try:
        for name in list(saved_depot_modules):
            sys.modules.pop(name, None)

        _reload_track_b4_modules()

        # do_router fallback
        receipt = do_router.dispatch_do(
            "git status",
            ops_dir=tmp_path / ".ops",
            receipt_secret=signing_key,
        )
        assert receipt["route"] == "S0_FAST_PATH"
        assert receipt["depot_backend_active"] is False
        assert receipt["depot_version"] is None
        assert receipt["algebra_pipeline"] == "stdlib_fallback"

        # s1_router_cell fallback
        runtime = s1_router_cell.get_depot_runtime()
        assert REQUIRED_DEPOT_RUNTIME_KEYS <= set(runtime.keys())
        assert runtime["depot_available"] is False

        s1_res = s1_router_cell.classify_s1_answers(_high_confidence_answers_missing_fence())
        assert s1_res["route"] == "HOLD"
        assert s1_res["status"] == "hold"
        assert s1_res["scores"]["authority_fence_clear"] == 0.0
        assert s1_res["depot_backend_active"] is False
        assert s1_res["depot_version"] is None

        # s0_precision_leaf fallback
        s0_res = s0_precision_leaf.try_s0_fast_path({"intent": "git status"})
        assert s0_res is not None
        assert s0_res["route"] == "S0_FAST_PATH"
        assert s0_res["status"] == "s0_fast_path"
        assert s0_res["depot_backend_active"] is False
        assert s0_res["depot_version"] is None

        # context_freshness fallback detects mutation
        bundle = context_freshness.build_context_merkle(["alpha.py"], repo_root=repo)
        assert bundle["depot_backend_active"] is False
        assert bundle["depot_version"] is None

        (repo / "alpha.py").write_text("VALUE = 2\n", encoding="utf-8")
        stale = context_freshness.verify_context_freshness(bundle, repo_root=repo)
        assert stale["fresh"] is False
        assert stale["code"] == "CONTEXT_STALE"
        assert stale["stale_paths"] == ["alpha.py"]
        assert stale["depot_backend_active"] is False
        assert stale["depot_version"] is None
    finally:
        if blocker in sys.meta_path:
            sys.meta_path.remove(blocker)
        for name in list(sys.modules):
            if name == "smartscript_depot" or name.startswith("smartscript_depot."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_depot_modules)
        _reload_track_b4_modules()


# ---------------------------------------------------------------------------
# 4. s1_router_cell fail-closed HOLD when authority_fence_clear is missing
# ---------------------------------------------------------------------------


def test_s1_router_missing_authority_fence_fails_closed_when_depot_active() -> None:
    res = s1_router_cell.classify_s1_answers(_high_confidence_answers_missing_fence())
    assert res["depot_backend_active"] is HAS_SMARTSCRIPT_DEPOT_CORE
    assert res["scores"]["authority_fence_clear"] == 0.0
    assert res["route"] == "HOLD"
    assert res["status"] == "hold"


# ---------------------------------------------------------------------------
# 5. s0_precision_leaf steady-state 100-call p95 latency gate
# ---------------------------------------------------------------------------


def test_s0_precision_leaf_steady_state_p95_under_5ms() -> None:
    req = {"intent": "git status"}
    for _ in range(10):
        warm = s0_precision_leaf.try_s0_fast_path(req)
        assert warm is not None
        assert warm["depot_backend_active"] is HAS_SMARTSCRIPT_DEPOT_CORE

    latencies_ms: list[float] = []
    for _ in range(100):
        t0 = time.perf_counter()
        out = s0_precision_leaf.try_s0_fast_path(req)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert out is not None
        assert out["route"] == "S0_FAST_PATH"

    p95_ms = _percentile(latencies_ms, 95.0)
    assert p95_ms < 5.0, f"S0 fast path steady-state p95 too slow: {p95_ms:.3f}ms"


# ---------------------------------------------------------------------------
# 6. Public compatibility & context_freshness AST invariant
# ---------------------------------------------------------------------------


def test_do_router_facade_and_nested_scope_dispatch(tmp_path: Path) -> None:
    try:
        kernel_mod: Any = importlib.import_module("smartscript_depot.constitution.kernel")
    except ImportError:
        kernel_mod = None
    signing_key = secrets.token_hex(16)
    ops_dir = tmp_path / ".ops"
    repo = _init_temp_repo(tmp_path)

    router = do_router.DoRouter(
        ops_dir=ops_dir,
        repo_root=repo,
        receipt_secret=signing_key,
    )
    fast_receipt = router.dispatch("git status")
    assert fast_receipt["route"] == "S0_FAST_PATH"
    if kernel_mod is not None:
        assert kernel_mod.verify_receipt(fast_receipt, signing_key) is True

    seen_scopes: list[dict[str, Any]] = []

    def _stub_ask(state: dict[str, Any], _questions: list[dict[str, Any]]) -> dict[str, Any]:
        seen_scopes.append(dict(state.get("scope") or {}))
        return {
            **_high_confidence_answers_missing_fence(),
            "authority_fence_clear": 0.95,
        }

    nested_receipt = do_router.dispatch_do(
        "orchestrate multi-module verification",
        target_paths=["fractalpus/do_router.py"],
        dry_run=True,
        caller_tier="L2",
        caller_role="coordinator",
        ops_dir=ops_dir,
        repo_root=repo,
        ask_fn=_stub_ask,
        receipt_secret=signing_key,
    )
    assert seen_scopes == [{"target_paths": ["fractalpus/do_router.py"]}]
    assert nested_receipt["route"] == "ROUTE_TO_EXISTING"
    assert nested_receipt["depot_backend_active"] is HAS_SMARTSCRIPT_DEPOT_CORE
    if kernel_mod is not None:
        assert kernel_mod.verify_receipt(nested_receipt, signing_key) is True


def test_context_freshness_ast_does_not_import_forbidden_siblings() -> None:
    source = CONTEXT_FRESHNESS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CONTEXT_FRESHNESS_PATH))

    imported_targets: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_targets.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            imported_targets.append(mod_name)
            for alias in node.names:
                imported_targets.append(f"{mod_name}.{alias.name}" if mod_name else alias.name)

    for target in imported_targets:
        for forbidden in FORBIDDEN_CONTEXT_IMPORTS:
            assert forbidden not in target, (
                f"context_freshness.py unexpectedly imports forbidden target {target!r}"
            )
