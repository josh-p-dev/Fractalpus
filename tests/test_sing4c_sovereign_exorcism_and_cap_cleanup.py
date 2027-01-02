"""SING-4C (#9736): Verify sovereign exorcism and invented-cap cleanup."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from fractalpus.anti_sandbag_auditor import audit_pcp_contracts

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_hyper_squad_runner_remains_importable() -> None:
    mod = importlib.import_module("fractalpus.sovereign.hyper_squad_runner")
    assert mod is not None


@pytest.mark.parametrize(
    "module_name,rel_path",
    [
        (
            "fractalpus.sovereign.mojo_kernel_bridge",
            "fractalpus/sovereign/mojo_kernel_bridge.py",
        ),
        (
            "fractalpus.sovereign.blood_subtractive_parity_gate",
            "fractalpus/sovereign/blood_subtractive_parity_gate.py",
        ),
    ],
)
def test_exorcised_bridges_are_absent(module_name: str, rel_path: str) -> None:
    assert not (REPO_ROOT / rel_path).exists()
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module_name)


def test_pcp_contracts_pass_anti_sandbag_audit() -> None:
    result = audit_pcp_contracts(REPO_ROOT)
    assert result.get("ok") is True or not result.get("findings"), result


def test_research_scout_has_no_invented_tab_cap_or_clamp() -> None:
    scout_path = REPO_ROOT / "scripts" / "ghost_hands_research_scout.py"
    source = scout_path.read_text(encoding="utf-8")
    assert "DEFAULT_MAX_TABS" not in source
    assert "_clamp_max_concurrency" not in source
    assert "DEFAULT_CONCURRENCY_BUDGET: int | None = None" in source
