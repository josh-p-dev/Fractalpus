"""Stage 4 S4-2 tests: 20-crate Blood `intel` crate, <=50-LOC native bridge & counterfactuals."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fractalpus.intel.native_bridge import native_redact_egress, native_route_cascade
from fractalpus.intel.triad import CognitiveTriad

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_native_bridge_is_razor_thin_under_50_loc() -> None:
    bridge = REPO_ROOT / "fractalpus" / "intel" / "native_bridge.py"
    non_empty = [ln for ln in bridge.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(non_empty) <= 50, f"native_bridge.py exceeded 50 LOC: {len(non_empty)}"


def test_workspace_blood_registers_intel_crate_20() -> None:
    ws = (REPO_ROOT / "fractalpus-native" / "workspace.blood").read_text(encoding="utf-8")
    assert '"intel"' in ws
    cli_pkg = (REPO_ROOT / "fractalpus-native" / "cli" / "package.blood").read_text(encoding="utf-8")
    assert 'name: "fractalpus_intel"' in cli_pkg


def test_native_bridge_circuit_breaker_falls_back_cleanly(monkeypatch) -> None:
    monkeypatch.setenv("FRACTALPUS_INTEL_DISABLE_NATIVE", "1")
    assert native_redact_egress("hello") is None
    assert native_route_cascade(deterministic=True) is None


def test_triad_uses_native_redact_default_on_and_falls_back() -> None:
    class _StubClient:
        def ask_text(self, prompt: str, **_kwargs):
            from fractalpus.intel.openrouter_client import IntelResult

            return IntelResult(ok=True, text=f"echo:{prompt}")

    triad = CognitiveTriad(openrouter_client=_StubClient())  # type: ignore[arg-type]
    with patch("fractalpus.intel.triad.native_redact_egress", return_value="NATIVE_SCRUBBED") as mock_nat:
        res = triad.run("raw secret text")
        assert mock_nat.called
        assert res.ok is True
        assert res.final_output == "echo:NATIVE_SCRUBBED"

    with patch("fractalpus.intel.triad.native_redact_egress", return_value=None):
        sk_fixture = "sk" + "-or-v1-fixture987654"
        res2 = triad.run(f"token={sk_fixture}")
        assert res2.ok is True
        assert sk_fixture not in res2.final_output
        assert "[REDACTED" in res2.final_output


def test_counterfactual_perturbation_outcomes_act_escalate_hold(monkeypatch, tmp_path: Path) -> None:
    """Counterfactual perturbation across act / escalate / hold via native_route_cascade."""

    def _fake_run(cmd, **_kwargs):
        class _P:
            returncode = 0
            stderr = ""

            def __init__(self, out: str) -> None:
                self.stdout = out

        nouls = cmd[cmd.index("--nouls") + 1] if "--nouls" in cmd else ""
        if "low_confidence" in nouls:
            payload = {"ok": True, "outcome": "hold", "target_layer": "human_or_parent_clarify"}
        elif "novel_architecture" in nouls:
            payload = {"ok": True, "outcome": "escalate", "target_layer": "agentic_l0_l4"}
        else:
            payload = {"ok": True, "outcome": "act", "target_layer": "blood_s0"}
        return _P(json.dumps(payload))

    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("stub", encoding="utf-8")
    monkeypatch.delenv("FRACTALPUS_INTEL_DISABLE_NATIVE", raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(fake_bin))
    with patch("fractalpus.intel.native_bridge.subprocess.run", side_effect=_fake_run):
        r_act = native_route_cascade(deterministic=True, nouls="")
        r_esc = native_route_cascade(deterministic=False, nouls="novel_architecture")
        r_hold = native_route_cascade(deterministic=False, nouls="low_confidence", confidence_bps=5000)

    assert r_act is not None and r_act["outcome"] == "act"
    assert r_esc is not None and r_esc["outcome"] == "escalate"
    assert r_hold is not None and r_hold["outcome"] == "hold"
    assert len({r_act["outcome"], r_esc["outcome"], r_hold["outcome"]}) == 3
