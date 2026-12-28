"""Regression tests for UNCORK-01: de-sandbagged config, memory, persona & pre-dispatch limits."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

from fractalpus.graveyard_cells import _constants as gy_const
from fractalpus.intel import pre_dispatch_squad
from fractalpus.memory_cone_injector import MAX_CONE_INJECTION_CHARS, inject_cone_memory
from fractalpus.rsi import consult as rsi_consult
from fractalpus.specialization import domain_synthesis, firewall, jev_scorer
from hooks import session_end_octopus_hook


REPO_ROOT = Path(__file__).resolve().parents[1]


class _CapturingFirewall:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def enforce(self, payload: dict[str, Any], metadata: dict[str, Any] | None = None) -> Any:
        self.calls.append({"payload": dict(payload), "metadata": metadata})

        class _Receipt:
            allowed = True
            violations = ()
            receipt_sha256 = "0" * 64

        return _Receipt()


def test_config_json_uncorked_defaults() -> None:
    cfg_path = REPO_ROOT / "fractalpus.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert cfg["embedded_llm"]["daily_budget_usd"] == 1000000.0
    assert cfg["supervisor"]["max_restarts"] == 10
    assert cfg["cul"]["max_lease_ttl_sec"] == 3600
    assert cfg["graveyard"]["inject_max_scars"] == 32
    assert cfg["graveyard"]["inject_max_chars"] == 16384


def test_specialization_firewall_and_synthesis_uncorked() -> None:
    fw = _CapturingFirewall()
    allowed, violations, _ = firewall._check_overlay_boundary_firewall(
        "rich_persona",
        "Deep domain engineering guidance.",
        firewall=fw,
    )
    assert allowed is True
    assert violations == ()
    assert fw.calls[0]["payload"]["max_chars"] == 4096

    # Explicit caller override still honored.
    fw_override = _CapturingFirewall()
    firewall._check_overlay_boundary_firewall(
        "short_persona",
        "Compact guidance.",
        metadata={"max_chars": 800},
        firewall=fw_override,
    )
    assert fw_override.calls[0]["payload"]["max_chars"] == 800

    # Pure-stdlib firewall without explicit max_chars allows rich overlays > 800 chars.
    rich_text = (
        "Operate as a rigorous systems specialist focused on reproducible verification, "
        "interface contracts, clear root-cause analysis, and clean minimal diffs. "
    ) * 14
    assert len(rich_text) > 1200
    allowed_std, violations_std, _ = firewall._check_overlay_boundary_firewall(
        "rich_stdlib_persona",
        rich_text,
    )
    assert allowed_std is True
    assert violations_std == ()

    # Explicit max_chars=800 still rejects >800 chars in pure-stdlib mode.
    allowed_cap, violations_cap, _ = firewall._check_overlay_boundary_firewall(
        "capped_stdlib_persona",
        rich_text,
        metadata={"max_chars": 800},
    )
    assert allowed_cap is False
    assert any("instructions_exceed_max_chars" in v for v in violations_cap)

    assert domain_synthesis._MAX_EVIDENCE_FILES == 64
    assert jev_scorer._MAX_TASK_TEXT_CHARS == 16000
    assert jev_scorer._MAX_FIELD_CHARS == 4000
    assert jev_scorer._MAX_ERROR_CHARS == 2000


def test_graveyard_memory_cone_and_session_end_uncorked() -> None:
    assert gy_const.MAX_ANTIBODY_ADVICE_CHARS == 1200
    assert gy_const.DEFAULT_MAX_INJECTED_SCARS == 32
    assert gy_const.DEFAULT_MAX_INJECTED_CHARS == 16384
    assert gy_const.DEFAULT_MAX_ACTIVE_SCARS == 5000
    assert gy_const.DEFAULT_MAX_ITEMS == 100
    assert gy_const.DEFAULT_MAX_CHARS == 32768
    assert gy_const.DEFAULT_MAX_MATCHES == 200

    assert MAX_CONE_INJECTION_CHARS == 8192
    cone_sig = inspect.signature(inject_cone_memory)
    assert cone_sig.parameters["max_chars"].default == 8192

    assert session_end_octopus_hook._MAX_TAIL_BYTES == 524288
    assert session_end_octopus_hook._MAX_TAIL_LINES == 2000
    assert session_end_octopus_hook._MAX_RECENT_ROLLUPS == 200
    assert session_end_octopus_hook._MAX_SCARS_PER_RUN == 256
    assert session_end_octopus_hook._MAX_PROMOTIONS_PER_RUN == 256


def test_pre_dispatch_squad_uncorked_behavior(tmp_path: Path) -> None:
    assert pre_dispatch_squad._MAX_FILES == 64
    assert pre_dispatch_squad._WALL_BUDGET_S == 0.075
    assert pre_dispatch_squad._MAX_PROMPT_EXCERPT_CHARS == 8192

    sig = inspect.signature(pre_dispatch_squad.build_pre_dispatch_squad_context)
    assert sig.parameters["max_ast_chars"].default == 12000

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    created_files: list[Path] = []
    for i in range(20):
        fp = pkg / f"mod_{i:02d}.py"
        fp.write_text(f"def fn_{i:02d}(x):\n    return x\n", encoding="utf-8")
        created_files.append(fp.resolve())

    import time

    collected = pre_dispatch_squad._collect_candidate_files(
        tmp_path.resolve(),
        ("pkg/*.py",),
        "",
        time.monotonic() + 5.0,
    )
    assert {p.resolve() for p in collected} == set(created_files)

    long_goal = "Objective detail. " * 180  # > 3000 chars
    ctx = pre_dispatch_squad.build_pre_dispatch_squad_context(
        "Raw section",
        prompt_text=long_goal,
        owned_globs=("pkg/*.py",),
        repo_root=tmp_path,
    )
    assert len(long_goal.strip()) > 3000
    assert long_goal.strip() in ctx
    assert "### Target File Signatures" in ctx


def test_rsi_consult_uncorked_and_explicit_override(tmp_path: Path) -> None:
    assert rsi_consult.MAX_TOTAL_CHARS == 12000
    assert rsi_consult.SCARS_CHAR_BUDGET == 6000
    assert rsi_consult.SMARTSCRIPTS_CHAR_BUDGET == 3500
    assert rsi_consult.PRIOR_ART_CHAR_BUDGET == 2500
    assert rsi_consult._MAX_SMARTSCRIPTS_FALLBACK_DIRS == 512
    assert rsi_consult._MAX_GRAVEYARD_FALLBACK_RECORDS == 2048

    sig = inspect.signature(rsi_consult.consult_context)
    assert sig.parameters["max_chars"].default == 12000

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    res = rsi_consult.consult_context(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        slot="s1",
        level="L3",
        role="builder",
        owned_globs=("pkg/*.py",),
        tags=("pytest",),
        brief_text="Run verification",
        max_chars=900,
    )
    assert len(res["prompt_block"]) <= 900
