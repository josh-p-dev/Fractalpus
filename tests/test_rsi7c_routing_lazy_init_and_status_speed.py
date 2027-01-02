"""Tests for RSI-7C (#9704): PEP 562 lazy routing init, leaf extraction, and status_cmd fix."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_ROUTING_EXPORTS = (
    "BANDIT_GEARS",
    "DEFAULT_STATE_RELATIVE_PATH",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M",
    "OPENROUTER_FLOOR_MODEL_ID",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M",
    "OPENROUTER_PROVIDER_SORT",
    "PRICING_TIERS",
    "SUBSCRIPTION_SUBSTRATES",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "ArbitrageDecision",
    "ArbitrageOutcome",
    "ArbitrageTaskSignal",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "CanonicalRouteRequest",
    "CanonicalRouteResult",
    "CanonicalRouter",
    "ContextualThompsonBandit",
    "DefaultS0SubstrateLayer",
    "GearPosterior",
    "S0SubstrateLayer",
    "S1SemanticAdvisorLayer",
    "S2BanditCreditLayer",
    "SemanticRouteAdvisor",
    "SubscriptionArbitrageRouter",
    "SubstrateCapacitySignal",
    "build_default_router",
    "estimate_hosted_jev_cost_usd",
    "infer_repo_stack",
    "normalize_complexity_bucket",
    "select_transmission_gear_and_model",
)


def _run_py(code: str, *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_routing_package_init_is_lazy_and_fast() -> None:
    code = (
        "import json, sys, time\n"
        "t0 = time.perf_counter()\n"
        "import fractalpus.routing\n"
        "ms = round((time.perf_counter() - t0) * 1000, 1)\n"
        "loaded = {\n"
        "    'canonical_router': 'fractalpus.routing.canonical_router' in sys.modules,\n"
        "    'subscription_arbitrage': 'fractalpus.routing.subscription_arbitrage' in sys.modules,\n"
        "    'thompson_bandit': 'fractalpus.routing.thompson_bandit' in sys.modules,\n"
        "}\n"
        "print(json.dumps({'ms': ms, 'loaded': loaded}))\n"
    )
    proc = _run_py(code)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip())
    assert data["ms"] < 1000.0, f"Lazy routing init too slow: {data['ms']}ms"
    assert not any(data["loaded"].values()), f"Eager submodule import detected: {data['loaded']}"


def test_complexity_bucket_leaf_is_zero_cycle_and_reexported() -> None:
    from fractalpus.routing import normalize_complexity_bucket as pkg_fn
    from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
        normalize_complexity_bucket as leaf_fn,
    )
    from fractalpus.routing.bandit_cells.models import (
        normalize_complexity_bucket as models_fn,
    )

    assert pkg_fn is leaf_fn
    assert models_fn is leaf_fn
    assert leaf_fn(None) == "medium"
    assert leaf_fn("eco") == "low"
    assert leaf_fn("CRUISE") == "medium"
    assert leaf_fn("high") == "high"
    assert leaf_fn("overdrive") == "critical"
    assert leaf_fn("unknown-label") == "medium"


def test_thompson_bandit_cold_import_eliminates_eager_package_tax() -> None:
    code = (
        "import json, sys, time\n"
        "t0 = time.perf_counter()\n"
        "import fractalpus.routing.thompson_bandit\n"
        "ms = round((time.perf_counter() - t0) * 1000, 1)\n"
        "loaded = {\n"
        "    'canonical_router': 'fractalpus.routing.canonical_router' in sys.modules,\n"
        "    'subscription_arbitrage': 'fractalpus.routing.subscription_arbitrage' in sys.modules,\n"
        "}\n"
        "print(json.dumps({'ms': ms, 'loaded': loaded}))\n"
    )
    proc = _run_py(code, timeout=60.0)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip())
    assert not any(data["loaded"].values()), (
        f"Importing thompson_bandit eagerly loaded sibling routing modules: {data['loaded']}"
    )


def test_concurrent_8_thread_import_stress_no_deadlock() -> None:
    worker_ids = list(range(8))
    barrier = threading.Barrier(len(worker_ids))
    errors: list[BaseException] = []

    def _worker(idx: int) -> str:
        try:
            barrier.wait(timeout=5.0)
            import fractalpus.routing as routing_mod
            from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
                normalize_complexity_bucket as leaf_fn,
            )
            from fractalpus.routing.bandit_cells.models import (
                normalize_complexity_bucket as models_fn,
            )

            assert routing_mod.normalize_complexity_bucket is leaf_fn
            assert models_fn is leaf_fn
            return f"ok-{idx}"
        except BaseException as exc:
            errors.append(exc)
            raise

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(worker_ids)) as pool:
        results = list(pool.map(_worker, worker_ids))
    elapsed_s = time.perf_counter() - t0

    assert not errors, f"Concurrent import errors: {errors}"
    assert results == [f"ok-{idx}" for idx in worker_ids]
    assert elapsed_s < 2.0, f"Concurrent import stress took {elapsed_s:.3f}s"


def test_all_previously_exported_symbols_importable_and_unknown_raises() -> None:
    import fractalpus.routing as routing_mod

    for name in EXPECTED_ROUTING_EXPORTS:
        assert name in routing_mod.__all__, f"Missing {name} from __all__"
        value = getattr(routing_mod, name)
        assert value is not None, f"Export {name} resolved to None"

    with pytest.raises(AttributeError):
        _ = routing_mod.definitely_does_not_exist_rsi7c

    directory = dir(routing_mod)
    for name in EXPECTED_ROUTING_EXPORTS:
        assert name in directory, f"Missing {name} from dir(fractalpus.routing)"


def test_status_cmd_json_uses_repo_dir_and_plugins_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.commands import status_cmd

    seen: dict[str, Any] = {}

    class _FakeCli:
        @staticmethod
        def _default_plugins_parent_dir() -> Path:
            return tmp_path / "plugins"

        @staticmethod
        def _collect_status(*, repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
            seen["repo_dir"] = repo_dir
            seen["plugins_dir"] = plugins_dir
            return {"ok": True, "repo": {"path": str(repo_dir)}}

    monkeypatch.setattr(status_cmd, "get_cli_module", lambda: _FakeCli())
    monkeypatch.setattr(
        status_cmd,
        "build_status_triage_overlay",
        lambda repo_root: {
            "scar_sniper_proposals": [],
            "degraded_organs_count": {"live": 0, "historical": 0, "total_organs": 0, "total_records": 0},
            "operator_status": {},
        },
    )

    args = argparse.Namespace(
        repo=str(tmp_path),
        plugins_dir=None,
        json=True,
        native=False,
        fast=False,
        tree=False,
        swarm=False,
        verbose=False,
        summary=False,
        watch=False,
        shifts_dir=None,
    )
    rc = status_cmd.cmd_status(args)
    assert rc == 0
    assert seen["repo_dir"] == tmp_path.resolve()
    assert seen["plugins_dir"] == tmp_path / "plugins"
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert "scar_sniper_proposals" in payload
    assert "degraded_organs_count" in payload
    assert "operator_status" in payload


def test_no_invented_caps_in_modified_sources() -> None:
    banned_tokens = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_")
    targets = (
        REPO_ROOT / "fractalpus" / "routing" / "__init__.py",
        REPO_ROOT / "fractalpus" / "routing" / "bandit_cells" / "complexity_bucket_leaf.py",
        REPO_ROOT / "fractalpus" / "routing" / "bandit_cells" / "models.py",
        REPO_ROOT / "fractalpus" / "commands" / "status_cmd.py",
    )
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            assert token not in text, f"Found banned token {token!r} in {path}"
