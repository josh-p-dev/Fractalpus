"""GL-1 (#9142) adversarial falsification tests for production INVENTED_CAP eradication."""

from __future__ import annotations

import inspect
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from fractalpus.anti_sandbag_auditor import audit_pcp_contracts
from fractalpus.bridges import ssdepot_v021_bridge
from fractalpus.cli_fastpath import _HandsBootstrapAdapter
from fractalpus.consolidation.sleep_engine_cells.sleep_orchestrator import (
    run_sleep_consolidation,
)
from fractalpus.consolidation.sleep_engine_cells.wave_planner import (
    generate_next_wave_plan,
)
from fractalpus.ghost_hands_pool import (
    HeadlessBrowserCdpDriver,
    LocalDesktopExclusiveDriver,
    VirtualDisplayContainerDriver,
)


def test_cli_fastpath_dispatch_hands_browse_has_no_static_max_tabs_default() -> None:
    sig = inspect.signature(_HandsBootstrapAdapter.dispatch_hands_browse)
    assert sig.parameters["max_tabs"].default is None


def test_sleep_orchestrator_has_no_static_max_next_wave_lanes_default() -> None:
    sig = inspect.signature(run_sleep_consolidation)
    assert sig.parameters["max_next_wave_lanes"].default is None


def test_wave_planner_has_no_static_max_lanes_default() -> None:
    sig = inspect.signature(generate_next_wave_plan)
    assert sig.parameters["max_lanes"].default is None


def test_ghost_hands_pool_drivers_use_resource_governed_defaults() -> None:
    expected_cpu = max(1, os.cpu_count() or 1)

    for cls in (HeadlessBrowserCdpDriver, VirtualDisplayContainerDriver):
        sig = inspect.signature(cls.__init__)
        assert sig.parameters["max_concurrency"].default is None
        default_driver = cls()
        assert default_driver.max_concurrency == expected_cpu
        override_driver = cls(max_concurrency=512)
        assert override_driver.max_concurrency == 512

    excl_sig = inspect.signature(LocalDesktopExclusiveDriver.__init__)
    assert excl_sig.parameters["max_concurrency"].default is None
    excl = LocalDesktopExclusiveDriver()
    assert excl.max_concurrency == 1
    assert LocalDesktopExclusiveDriver(max_concurrency=1).max_concurrency == 1
    with pytest.raises(ValueError, match="strictly requires max_concurrency == 1"):
        LocalDesktopExclusiveDriver(max_concurrency=2)


def test_ssdepot_bridge_omits_max_tokens_when_unset_and_honors_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_budget_kwargs: list[dict[str, object]] = []

    class _FakeBudget:
        def __init__(self, **kwargs: object) -> None:
            captured_budget_kwargs.append(dict(kwargs))

    class _FakeEngine:
        def __init__(self, store: object) -> None:
            self.store = store

        def resolve_with_receipt(self, need: object, grant: object) -> SimpleNamespace:
            return SimpleNamespace(
                receipt={"ok": True},
                slice=SimpleNamespace(signals=()),
            )

    root_mod = ModuleType("smartscript_depot")
    root_mod.__version__ = "0.9.9"  # type: ignore[attr-defined]
    context_pkg = ModuleType("smartscript_depot.context")
    descend_mod = ModuleType("smartscript_depot.context.descend")
    descend_mod.ContextDescendEngine = _FakeEngine  # type: ignore[attr-defined]
    contracts_mod = ModuleType("smartscript_depot.context.contracts")
    contracts_mod.ContextBudget = _FakeBudget  # type: ignore[attr-defined]
    contracts_mod.ContextNeed = lambda **kw: kw  # type: ignore[attr-defined]
    contracts_mod.ContextGrant = lambda **kw: kw  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "smartscript_depot", root_mod)
    monkeypatch.setitem(sys.modules, "smartscript_depot.context", context_pkg)
    monkeypatch.setitem(sys.modules, "smartscript_depot.context.descend", descend_mod)
    monkeypatch.setitem(
        sys.modules, "smartscript_depot.context.contracts", contracts_mod
    )
    monkeypatch.setitem(
        sys.modules, "smartscript_depot.context.obsidian_store", None
    )

    res_default = ssdepot_v021_bridge.descend_context(query="test default")
    assert res_default["ok"] is True
    assert "max_tokens" not in captured_budget_kwargs[-1]

    res_explicit = ssdepot_v021_bridge.descend_context(
        query="test explicit", max_tokens=4096
    )
    assert res_explicit["ok"] is True
    assert captured_budget_kwargs[-1]["max_tokens"] == 4096


def test_pcp_l2_satisfies_maximum_effective_parallelism_contract() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    result = audit_pcp_contracts(repo_root)
    assert result["passed"] is True, f"pcp_contracts failed: {result}"
    l2_violations = [
        v for v in result.get("violations", []) if "l2.md" in str(v.get("file", ""))
    ]
    assert l2_violations == []
