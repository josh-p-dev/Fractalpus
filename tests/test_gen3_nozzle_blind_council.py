"""Behavioral tests for the blind-council smartscript nozzle and declarative pack."""

from __future__ import annotations

import argparse
import copy
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts.nozzles import blind_council
from fractalpus.smartscripts.nozzles.blind_council import (
    NOZZLE_CLI_NAME,
    NOZZLE_ID,
    NOZZLE_SUMMARY,
    check_context_airlock,
    compute_receipt_signature,
    handle_cli,
    register_subparser,
    run_blind_council,
    verify_receipt_signature,
)
from fractalpus.smartscripts import pack_loader


class _FakeClient:
    """Thread-safe fake client mimicking OpenRouter / LLM text calls."""

    def __init__(
        self,
        *,
        barrier: threading.Barrier | None = None,
        lens_reply_fn=None,
        synthesis_payload: dict[str, Any] | None = None,
    ) -> None:
        self.barrier = barrier
        self.lens_reply_fn = lens_reply_fn
        self.synthesis_payload = synthesis_payload or {
            "agreements": ["Shared agreement on isolating lenses before synthesis."],
            "conflicts": ["Tension between speed and exhaustive verification."],
            "skeptic_challenges": ["Verify offline fallback honesty under missing keys."],
            "recommended_actions": ["Ship bounded receipts with HMAC verification."],
        }
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []

    def ask_text(self, prompt: str, *, system: str = "", model: str = "", **kwargs: Any) -> str:
        combined = f"{system}\n{prompt}"
        is_synthesis = (
            "CrossExamSynthesisV1" in combined
            or "recommended_actions" in combined
            or "agreements" in combined
            and "conflicts" in combined
        )
        with self._lock:
            self.calls.append(
                {
                    "prompt": prompt,
                    "system": system,
                    "model": model,
                    "kwargs": dict(kwargs),
                    "is_synthesis": is_synthesis,
                }
            )
        if is_synthesis:
            return json.dumps(self.synthesis_payload)

        if self.barrier is not None:
            self.barrier.wait()

        if self.lens_reply_fn is not None:
            return self.lens_reply_fn(prompt, system, model)

        return f"MEMO_FROM::{model or 'default'}::analysis"


def _six_lenses() -> list[dict[str, str]]:
    return [
        {"id": "lens-alpha", "role": "Alpha Architect", "focus": "MARKER_ALPHA_ONLY"},
        {"id": "lens-beta", "role": "Beta Economist", "focus": "MARKER_BETA_ONLY"},
        {"id": "lens-gamma", "role": "Gamma Operator", "focus": "MARKER_GAMMA_ONLY"},
        {"id": "lens-delta", "role": "Delta Security", "focus": "MARKER_DELTA_ONLY"},
        {"id": "lens-epsilon", "role": "Epsilon Maintainer", "focus": "MARKER_EPSILON_ONLY"},
        {"id": "lens-zeta", "role": "Zeta Skeptic", "focus": "MARKER_ZETA_ONLY"},
    ]


def test_exports_and_constants() -> None:
    assert NOZZLE_ID == "depot://org/blind-council"
    assert NOZZLE_CLI_NAME == "blind-council"
    assert isinstance(NOZZLE_SUMMARY, str) and NOZZLE_SUMMARY.strip()
    assert callable(check_context_airlock)
    assert callable(compute_receipt_signature)
    assert callable(verify_receipt_signature)


def test_blind_isolation_no_sibling_leakage() -> None:
    lenses = _six_lenses()[:4]
    marker_to_output = {
        lens["focus"]: f"SECRET_OUTPUT_{lens['id'].upper()}" for lens in lenses
    }

    def reply(prompt: str, system: str, _model: str) -> str:
        combined = f"{system}\n{prompt}"
        for marker, output in marker_to_output.items():
            if marker in combined:
                return output
        return "UNKNOWN_LENS_OUTPUT"

    client = _FakeClient(lens_reply_fn=reply)
    result = run_blind_council(
        question="Should we adopt blind council cross-examination?",
        lenses=lenses,
        client=client,
        dry_run=False,
    )

    assert result["status"] in {"ok", "completed", "success"}
    lens_calls = [c for c in client.calls if not c["is_synthesis"]]
    assert len(lens_calls) == len(lenses)

    for call in lens_calls:
        combined = f"{call['system']}\n{call['prompt']}"
        own_markers = [lens["focus"] for lens in lenses if lens["focus"] in combined]
        assert len(own_markers) == 1, f"Expected exactly 1 own marker, got {own_markers}"
        for marker, sibling_output in marker_to_output.items():
            if marker != own_markers[0]:
                assert marker not in combined
                assert sibling_output not in combined


def test_unbounded_parallel_execution_six_lenses() -> None:
    lenses = _six_lenses()
    assert len(lenses) == 6
    barrier = threading.Barrier(6, timeout=5.0)
    client = _FakeClient(barrier=barrier)

    result = run_blind_council(
        question="Verify all 6 lenses execute concurrently without clamping.",
        lenses=lenses,
        client=client,
        dry_run=False,
    )

    lens_calls = [c for c in client.calls if not c["is_synthesis"]]
    assert len(lens_calls) == 6
    assert not barrier.broken
    assert result["sidebar_tabs_spawned"] == 0


def test_s0_airlock_redaction_and_forbidden_paths(tmp_path: Path) -> None:
    fake_secrets = [
        "sk-proj-" + "1234567890abcdefghij",
        "ghp_" + "abcdefghijklmnopqrstuvwxyz123456",
        "API_KEY=supersecretvalue123",
    ]
    safe_ctx = tmp_path / "notes.md"
    safe_ctx.write_text(
        f"Context notes with leak {fake_secrets[1]} and {fake_secrets[2]}.\n",
        encoding="utf-8",
    )
    forbidden_env = tmp_path / ".env"
    forbidden_env.write_text("SECRET_ENV_VALUE=should_never_be_read\n", encoding="utf-8")
    forbidden_secrets = tmp_path / "secrets.json"
    forbidden_secrets.write_text('{"token": "never_read_me"}', encoding="utf-8")

    client = _FakeClient()
    result = run_blind_council(
        question=f"Review key {fake_secrets[0]} safely.",
        context_files=[str(safe_ctx), str(forbidden_env), str(forbidden_secrets)],
        lenses=_six_lenses()[:2],
        client=client,
        dry_run=False,
    )

    assert len(client.calls) >= 2
    for call in client.calls:
        outbound = f"{call['system']}\n{call['prompt']}"
        for secret in fake_secrets:
            assert secret not in outbound
        assert "should_never_be_read" not in outbound
        assert "never_read_me" not in outbound

    blocked = result.get("blocked_context_files", [])
    assert any(".env" in str(p) for p in blocked)
    assert any("secrets.json" in str(p) for p in blocked)


def test_offline_missing_key_honesty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(blind_council, "resolve_openrouter_key", lambda *a, **kw: None)

    result = run_blind_council(
        question="Offline honesty check.",
        client=None,
        dry_run=False,
        codex_available=False,
    )

    assert result["status"] == "intelligence_unavailable"
    assert result["sidebar_tabs_spawned"] == 0
    assert verify_receipt_signature(result) is True


def test_synthesis_schema_and_hmac_receipt_tamper_detection() -> None:
    client = _FakeClient()
    result = run_blind_council(
        question="Synthesize agreements and conflicts.",
        lenses=_six_lenses()[:3],
        client=client,
        dry_run=False,
    )

    assert result["schema_version"] == "CrossExamSynthesisV1"
    assert result["receipt_schema"] == "do.receipt.v1"
    assert result["nozzle_id"] == "depot://org/blind-council"
    assert result["sidebar_tabs_spawned"] == 0

    synthesis = result["synthesis"]
    assert "agreements" in synthesis
    assert "conflicts" in synthesis
    assert "skeptic_challenges" in synthesis
    assert "recommended_actions" in synthesis
    assert isinstance(result["markdown"], str) and result["markdown"].strip()

    assert verify_receipt_signature(result) is True

    tampered = copy.deepcopy(result)
    tampered["nozzle_id"] = "depot://org/tampered"
    assert verify_receipt_signature(tampered) is False


def test_astra_fallback_honesty() -> None:
    client = _FakeClient()
    result = run_blind_council(
        question="Check Astra fallback when codex is unavailable.",
        include_astra=True,
        codex_available=False,
        client=client,
        dry_run=False,
    )

    receipts = result.get("lens_receipts") or result.get("lenses") or []
    skeptic_entries = [
        entry
        for entry in receipts
        if isinstance(entry, dict) and entry.get("lens_id") == "skeptic-redteam"
    ]
    assert skeptic_entries, f"Expected skeptic-redteam receipt in {receipts}"
    skeptic = skeptic_entries[0]
    assert skeptic.get("backend") != "astra"
    fallback_reason = skeptic.get("backend_fallback_reason")
    assert isinstance(fallback_reason, str) and fallback_reason.strip()


def test_declarative_pack_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    if hasattr(pack_loader, "clear_pack_cache"):
        pack_loader.clear_pack_cache()
    worktree_packs = Path(__file__).resolve().parents[1] / "smartscripts" / "packs"
    monkeypatch.setattr(pack_loader, "get_packs_dir", lambda: worktree_packs)
    pack = pack_loader.load_declarative_pack("blind-council")

    assert pack["id"] == "blind-council"
    assert pack["uri"] == "depot://org/blind-council"
    assert pack["nozzle_module"] == "fractalpus.smartscripts.nozzles.blind_council"
    assert pack["schema_version"] == "smartscript.v2.1"
    assert pack["mutates_when_apply"] is False


def test_cli_contract_dry_run_json(capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    register_subparser(sub)

    args = parser.parse_args(
        ["blind-council", "--question", "Test q", "--dry-run", "--json"]
    )
    rc = handle_cli(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["status"] == "dry_run"
    assert payload["sidebar_tabs_spawned"] == 0
    assert verify_receipt_signature(payload) is True
