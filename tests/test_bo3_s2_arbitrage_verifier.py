"""Behavioral tests for live S2 :floor cost/latency arbitrage verifier (#8200)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.routing import s2_arbitrage_verifier as verifier_mod
from fractalpus.routing.s2_arbitrage_verifier import (
    ArbitrageSLOPolicy,
    check_model_allowed,
    verify_s2_arbitrage_decision,
)
from fractalpus.routing.s2_floor_arbitrage import S2FloorArbitrageActivator


def _fake_config_loader(*, banned_exact: set[str], banned_subs: tuple[str, ...]) -> SimpleNamespace:
    def load_config(*, repo_root: Path | None = None) -> dict[str, object]:
        return {"repo_root": str(repo_root) if repo_root else ""}

    def is_model_banned(
        slug: str, *, cfg: dict[str, object] | None = None
    ) -> tuple[bool, str | None]:
        return (slug in banned_exact, "exact" if slug in banned_exact else None)

    def resolve_banned_substrings(
        *, cfg: dict[str, object] | None = None
    ) -> tuple[str, ...]:
        return banned_subs

    return SimpleNamespace(
        load_config=load_config,
        is_model_banned=is_model_banned,
        resolve_banned_substrings=resolve_banned_substrings,
    )


def test_verify_allows_healthy_model_and_writes_atomic_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        verifier_mod,
        "load_plugin_script",
        lambda _name: _fake_config_loader(banned_exact=set(), banned_subs=("blocked-sub",)),
    )
    receipt_file = tmp_path / "receipts" / "verify.json"
    result = verify_s2_arbitrage_decision(
        model_slug="provider/s2-candidate:floor",
        workload="log_compression",
        latency_ms=120.5,
        cost_usd=0.001,
        fallback_healthy=True,
        policy=ArbitrageSLOPolicy(max_latency_ms=500.0, max_cost_usd=0.01),
        repo_root=tmp_path,
        receipt_path=receipt_file,
    )
    assert result.ok is True
    assert result.banned_model is False
    assert result.slo_violations == ()
    assert result.receipt_path == str(receipt_file)
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["ok"] is True
    assert persisted["model_slug"] == "provider/s2-candidate:floor"
    assert persisted["workload"] == "log_compression"


def test_verify_rejects_banned_model_and_slo_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        verifier_mod,
        "load_plugin_script",
        lambda _name: _fake_config_loader(
            banned_exact={"vendor/denied:exact"},
            banned_subs=("legacy-ban",),
        ),
    )
    allowed, reason = check_model_allowed("vendor/denied:exact", repo_root=tmp_path)
    assert allowed is False
    assert "model_banned_by_config" in reason

    result = verify_s2_arbitrage_decision(
        model_slug="vendor/legacy-ban-model",
        workload="hook_triage",
        latency_ms=900.0,
        cost_usd=0.05,
        fallback_healthy=False,
        policy=ArbitrageSLOPolicy(max_latency_ms=300.0, max_cost_usd=0.01),
        repo_root=tmp_path,
    )
    assert result.ok is False
    assert result.banned_model is True
    assert any("model_matches_banned_substring" in v for v in result.slo_violations)
    assert "fallback_unhealthy" in result.slo_violations
    assert any(v.startswith("latency_slo_exceeded:") for v in result.slo_violations)
    assert any(v.startswith("cost_slo_exceeded:") for v in result.slo_violations)


def test_s2_floor_activator_rejects_banned_model_via_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        verifier_mod,
        "load_plugin_script",
        lambda _name: _fake_config_loader(
            banned_exact={"vendor/banned-floor:floor"},
            banned_subs=(),
        ),
    )
    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        model_slug="vendor/banned-floor:floor",
    )
    outcome = activator.dispatch("log_compression", "compress this log")
    assert outcome["routed"] is False
    assert outcome["arbitrage_verification"]["banned_model"] is True
    assert outcome["arbitrage_verification"]["ok"] is False
