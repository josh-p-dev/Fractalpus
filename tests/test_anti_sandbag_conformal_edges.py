"""Real behavioral edge-case tests for anti_sandbag_auditor and conformal_gate."""
from __future__ import annotations

import math

import pytest

from fractalpus import anti_sandbag_auditor as auditor
from fractalpus.conformal_gate import (
    ConformalGate,
    _clip,
    _python_conformal_holdout_fallback,
    compute_conformal_interval_checked,
)


def _base_state() -> dict:
    return ConformalGate(n_min=3).state_dict()


def test_clip_rejects_nan_and_inf_and_bool() -> None:
    assert _clip(0.5, 0.0, 1.0) == 0.5
    with pytest.raises(ValueError, match="finite"):
        _clip(math.nan, 0.0, 1.0)
    with pytest.raises(ValueError, match="finite"):
        _clip(math.inf, 0.0, 1.0)
    with pytest.raises(ValueError, match="finite"):
        _clip(True, 0.0, 1.0)  # type: ignore[arg-type]


def test_init_rejects_non_mapping_per_tier_alpha() -> None:
    with pytest.raises(ValueError, match="mapping"):
        ConformalGate(per_tier_alpha_target=[("unit_fix", 0.1)])  # type: ignore[arg-type]


def test_from_state_dict_rejects_malformed_and_tampered_inputs() -> None:
    with pytest.raises(ValueError, match="mapping"):
        ConformalGate.from_state_dict(["not", "a", "dict"])  # type: ignore[arg-type]

    missing = _base_state()
    del missing["n_min"]
    with pytest.raises(ValueError, match="missing required keys"):
        ConformalGate.from_state_dict(missing)

    bad_tiers = _base_state()
    bad_tiers["tiers"] = "bad"
    with pytest.raises(ValueError, match="tiers"):
        ConformalGate.from_state_dict(bad_tiers)

    bad_scores = _base_state()
    bad_scores["tiers"]["unit_fix"]["scores"] = [0.1, math.nan]
    with pytest.raises(ValueError, match="score"):
        ConformalGate.from_state_dict(bad_scores)

    bool_score = _base_state()
    bool_score["tiers"]["unit_fix"]["scores"] = [True]
    with pytest.raises(ValueError, match="score"):
        ConformalGate.from_state_dict(bool_score)

    str_scores = _base_state()
    str_scores["tiers"]["unit_fix"]["scores"] = "0.1"
    with pytest.raises(ValueError, match="sequence"):
        ConformalGate.from_state_dict(str_scores)

    bad_alpha = _base_state()
    bad_alpha["tiers"]["unit_fix"]["alpha"] = math.nan
    with pytest.raises(ValueError, match="alpha"):
        ConformalGate.from_state_dict(bad_alpha)

    bool_counter = _base_state()
    bool_counter["tiers"]["unit_fix"]["total_seen"] = True
    with pytest.raises(ValueError, match="non-negative integers"):
        ConformalGate.from_state_dict(bool_counter)

    neg_counter = _base_state()
    neg_counter["tiers"]["unit_fix"]["error_count"] = -1
    with pytest.raises(ValueError, match="non-negative integers"):
        ConformalGate.from_state_dict(neg_counter)


def test_threshold_for_fails_closed_on_corrupted_internal_state() -> None:
    gate = ConformalGate(n_min=2)
    gate.update("unit_fix", 0.2, False)
    gate.update("unit_fix", 0.4, False)
    gate._tiers["unit_fix"].scores.append(math.nan)
    with pytest.raises(ValueError, match="non-finite"):
        gate.threshold_for("unit_fix")

    gate_alpha = ConformalGate(n_min=2)
    gate_alpha.update("unit_fix", 0.2, False)
    gate_alpha.update("unit_fix", 0.4, False)
    gate_alpha._tiers["unit_fix"].alpha = math.inf
    with pytest.raises(ValueError, match="invalid alpha"):
        gate_alpha.threshold_for("unit_fix")


def test_evaluate_fails_closed_on_invalid_jev_status() -> None:
    gate = ConformalGate(n_min=2)
    gate.update("unit_fix", 0.1, False)
    gate.update("unit_fix", 0.2, False)

    dec_empty = gate.evaluate("unit_fix", 0.05, jev_status="   ")
    assert dec_empty.should_escalate is True
    assert dec_empty.jev_status == "invalid"

    dec_none = gate.evaluate("unit_fix", 0.05, jev_status=None)  # type: ignore[arg-type]
    assert dec_none.should_escalate is True
    assert dec_none.jev_status == "invalid"


def test_select_verification_tier_stays_finite_on_huge_score() -> None:
    gate = ConformalGate(n_min=2)
    gate.update("unit_fix", 0.1, False)
    gate.update("unit_fix", 0.2, False)
    dec = gate.select_verification_tier("unit_fix", 1e308, brier_ece=0.1, scar_proximity=0.1)
    assert dec.tier_level == 3
    assert dec.should_escalate is True
    assert math.isfinite(dec.effective_score)
    assert dec.reason == "nonconformity_severe"


def test_conformal_holdout_fallback_overflow_and_invalid_inputs() -> None:
    empty = _python_conformal_holdout_fallback({"residuals": [], "alpha": 0.1})
    assert empty["ok"] is False
    assert empty["error"] == "empty_calibration"

    bad_alpha = _python_conformal_holdout_fallback({"residuals": [0.1, 0.2], "alpha": 1.5})
    assert bad_alpha["ok"] is False
    assert bad_alpha["error"] == "invalid_alpha"

    bool_alpha = _python_conformal_holdout_fallback({"residuals": [0.1, 0.2], "alpha": True})
    assert bool_alpha["ok"] is False
    assert bool_alpha["error"] == "invalid_numeric_input"

    overflow = _python_conformal_holdout_fallback(
        {"residuals": [1e308, 1e308], "alpha": 0.1, "point_pred": 1e308, "observed_y": 0.0}
    )
    assert overflow["ok"] is False
    assert overflow["error"] == "numeric_overflow"


def test_compute_conformal_interval_checked_rejects_string_residuals() -> None:
    out = compute_conformal_interval_checked("123", 0.1, 0.0, 0.0)  # type: ignore[arg-type]
    assert out["result"]["ok"] is False
    assert out["result"]["error"] == "invalid_numeric_input"
    assert out["used_native"] is False


def test_audit_repo_and_main_fail_closed_on_malformed_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auditor, "_CELL_AUDIT_REPO", lambda *a, **kw: "not-a-dict")
    with pytest.raises(ValueError, match="must return a dict"):
        auditor.audit_repo(".", pcp_only=True)

    class _BadInquisition:
        def to_dict(self) -> dict:
            return {"intelligence_tier": ""}

    monkeypatch.setattr(auditor, "_CELL_AUDIT_REPO", lambda *a, **kw: {"passed": True, "summary": {}})
    monkeypatch.setattr(auditor, "run_frontier_inquisition", lambda *a, **kw: _BadInquisition())
    with pytest.raises(ValueError, match="intelligence_tier"):
        auditor.audit_repo(".", frontier=True, offline=True)

    monkeypatch.setattr(auditor, "audit_repo", lambda *a, **kw: {"passed": "yes", "summary": {}})
    rc = auditor.main(["--repo", ".", "--offline", "--json"])
    assert rc == 1
