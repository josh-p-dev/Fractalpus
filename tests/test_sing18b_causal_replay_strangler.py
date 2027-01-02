"""Behavioral, parity, LOC, and circular-import tests for SING-18B (#9804)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fractalpus import causal_replay, causal_replay_cells
from fractalpus.causal_replay_cells import (
    blame_ledger,
    scm_and_ope,
    squad_synergy,
    wave_attribution,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "fractalpus" / "causal_replay.py"
BASELINE_FACADE_LOC = 2641
MAX_FACADE_LOC = 1100


def test_facade_loc_reduction() -> None:
    """causal_replay.py facade must be <= 1,100 lines (>= 58% reduction from 2,641)."""
    loc = len(FACADE_PATH.read_text(encoding="utf-8").splitlines())
    assert loc <= MAX_FACADE_LOC, f"causal_replay.py has {loc} lines (target <= {MAX_FACADE_LOC})"
    reduction = (BASELINE_FACADE_LOC - loc) / BASELINE_FACADE_LOC
    assert reduction >= 0.58, f"expected >= 58% reduction, got {reduction:.1%}"


def test_cell_symbol_identity_parity() -> None:
    """Every extracted public and private symbol re-exports identically from causal_replay."""
    mapping = [
        (scm_and_ope, scm_and_ope.__all__),
        (wave_attribution, wave_attribution.__all__),
        (squad_synergy, squad_synergy.__all__),
        (blame_ledger, blame_ledger.__all__),
    ]
    for cell_mod, names in mapping:
        for name in names:
            assert hasattr(causal_replay, name), f"facade missing {name}"
            assert getattr(causal_replay, name) is getattr(cell_mod, name), name
            assert getattr(causal_replay_cells, name) is getattr(cell_mod, name), name

    for pub in (
        "CausalSCM",
        "OPEResult",
        "DoublyRobustOPE",
        "VouchAuditReceipt",
        "VouchContract",
        "evaluate_routing_policy_dr_ope",
        "WaveAttributionEntry",
        "WaveCausalAttributionReport",
        "attribute_wave_outcome",
        "attribute_wave_cohort",
        "SquadMemberAttributionV1",
        "SquadSynergyAttributionV1",
        "attribute_squad_synergy",
        "compute_failure_signature",
        "build_retire_causal_blame_record",
        "append_causal_blame_record",
        "load_causal_blame_records",
        "main",
    ):
        assert pub in causal_replay.__all__, f"{pub} missing from __all__"


def test_zero_circular_imports_in_fresh_subprocesses() -> None:
    """Importing any causal_replay_cells module standalone must never import causal_replay."""
    repo_str = str(REPO_ROOT)
    for module_name in (
        "fractalpus.causal_replay_cells",
        "fractalpus.causal_replay_cells.scm_and_ope",
        "fractalpus.causal_replay_cells.wave_attribution",
        "fractalpus.causal_replay_cells.squad_synergy",
        "fractalpus.causal_replay_cells.blame_ledger",
    ):
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-I",
                "-c",
                (
                    f"import sys; sys.path.insert(0, {repo_str!r}); "
                    f"import {module_name}; "
                    "assert 'fractalpus.causal_replay' not in sys.modules, "
                    f"'{module_name} imported causal_replay!'"
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
            cwd=repo_str,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout

    proc_facade = subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-c",
            f"import sys; sys.path.insert(0, {repo_str!r}); import fractalpus.causal_replay",
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=repo_str,
    )
    assert proc_facade.returncode == 0, proc_facade.stderr or proc_facade.stdout


def test_self_test_and_blame_ledger_roundtrip(tmp_path: Path) -> None:
    """Built-in self-test exits 0 and blame ledger round-trips sanitized records."""
    assert causal_replay.main(["--self-test"]) == 0

    sig_a = causal_replay.compute_failure_signature(
        failure_category="ci_failure",
        failure_source="retire",
        error_signals=[{"kind": "assertion", "summary": "failed at foo.py:12 addr 0x1234abcd"}],
    )
    sig_b = causal_replay.compute_failure_signature(
        failure_category="ci_failure",
        failure_source="retire",
        error_signals=[{"kind": "assertion", "summary": "failed at foo.py:99 addr 0xdeadbeef"}],
    )
    assert sig_a == sig_b
    assert sig_a.startswith("sig-")

    rec = causal_replay.build_retire_causal_blame_record(
        conversation_id="cid-sing18b",
        wave_id="sing18b-9804",
        role="builder",
        level="L3",
        outcome_verified=True,
        verified_pass=False,
        ci_passed=False,
    )
    assert rec["actual_defect"] is True
    assert rec["counterfactual_reproduced"] is True

    path = causal_replay.append_causal_blame_record(tmp_path, rec)
    loaded = causal_replay.load_causal_blame_records(tmp_path, conversation_id="cid-sing18b")
    assert path.is_file()
    assert len(loaded) == 1
    assert loaded[0]["blame_id"] == rec["blame_id"]


def test_facade_monkeypatch_compatibility(tmp_path: Path, monkeypatch: object) -> None:
    """Monkeypatching facade constants/callables propagates into extracted cells at call time."""
    from fractalpus.causal_replay_cells.scm_and_ope import OPEResult

    mp = monkeypatch  # pytest.MonkeyPatch

    # 1. Facade CAUSAL_BLAME_LEDGER_FILENAME override must redirect append & load.
    custom_name = "custom_blame_override.jsonl"
    mp.setattr(causal_replay, "CAUSAL_BLAME_LEDGER_FILENAME", custom_name)  # type: ignore[attr-defined]
    rec = causal_replay.build_retire_causal_blame_record(
        conversation_id="cid-override",
        wave_id="sing18b-override",
        role="builder",
        level="L3",
        outcome_verified=True,
        verified_pass=False,
        ci_passed=False,
    )
    written_path = causal_replay.append_causal_blame_record(tmp_path, rec)
    assert written_path.name == custom_name
    assert (tmp_path / custom_name).is_file()
    assert not (tmp_path / "causal_blame.jsonl").exists()
    loaded = causal_replay.load_causal_blame_records(tmp_path, conversation_id="cid-override")
    assert len(loaded) == 1
    assert loaded[0]["blame_id"] == rec["blame_id"]

    # 2. Facade evaluate_routing_policy_dr_ope override must be honored by both cells.
    calls: list[str] = []

    def fake_dr_ope(
        _traces: object,
        policy: dict[str, str],
        **_kwargs: object,
    ) -> OPEResult:
        calls.append(policy.get("default", ""))
        return OPEResult(
            ips=0.5,
            snips=0.5,
            dm=0.5,
            dr=0.5,
            ess=99.0,
            ci_low=0.4,
            ci_high=0.6,
            standard_error=0.05,
            verdict="PASS",
            n_traces=5,
            clipping_rate=0.0,
            reason="facade_override_sentinel",
        )

    mp.setattr(causal_replay, "evaluate_routing_policy_dr_ope", fake_dr_ope)  # type: ignore[attr-defined]
    traces = [
        causal_replay.LoggedTrace(
            trace_id=f"tr-{i}",
            context={"state": "default"},
            action="ov_x",
            propensity=0.5,
            reward=1.0,
            outcome_pred=0.5,
        )
        for i in range(5)
    ]

    wave_rep = causal_replay.attribute_wave_outcome(
        {
            "wave_id": "w-mp",
            "outcome": 0.9,
            "baseline_outcome": 0.5,
            "task_complexity": "high",
            "specialization_overlay": "ov_x",
        },
        historical_traces=traces,
    )
    assert wave_rep.confounding_adjusted is True
    assert wave_rep.dr_ope_summary is not None
    assert wave_rep.dr_ope_summary["reason"] == "facade_override_sentinel"
    assert len(calls) == 1

    squad_rep = causal_replay.attribute_squad_synergy(
        [
            {
                "squad_id": "sq-mp",
                "outcome": 0.9,
                "members": [
                    {"member_id": "m1", "base_role": "arch", "overlay_id": "ov_x"},
                    {"member_id": "m2", "base_role": "impl", "overlay_id": "ov_y"},
                ],
            }
            for _ in range(3)
        ],
        [
            {"member_id": "m1", "base_role": "arch", "overlay_id": "ov_x", "outcome": 0.7},
            {"member_id": "m2", "base_role": "impl", "overlay_id": "ov_y", "outcome": 0.6},
        ],
        historical_traces=traces,
    )
    assert squad_rep.confounding_adjusted is True
    assert squad_rep.dr_ope_summary is not None
    assert squad_rep.dr_ope_summary["reason"] == "facade_override_sentinel"
    assert len(calls) == 2
