"""Behavioral tests for contextual Thompson sampling auto-transmission."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus import auto_transmission as at
from fractalpus import gear_shifting as gs
from fractalpus import jev_adapter
from fractalpus.budget.ledger import BudgetLedger
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
)


class _FakeResp:
    """Minimal HTTP response shim for ``opener`` injection."""

    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def _make_jev_opener(payload: dict[str, Any]) -> Any:
    raw = json.dumps(payload).encode("utf-8")

    def _opener(req: Any, timeout: float = 1.4) -> _FakeResp:  # noqa: ARG001
        return _FakeResp(raw)

    return _opener


def _base_cfg() -> dict[str, Any]:
    return {
        "banned_models": {
            "universal_substrings": [
                "flash_lite",
                "flash-lite",
                "claude",
                "anthropic",
                "opus",
                "sonnet",
                "haiku",
                "hydrogen",
            ],
            "child_only_substrings": ["neon-xhigh"],
        },
        "models": {
            "l0": "gemini-4-neon-xhigh",
            "l1": "gemini-4-neon-high",
            "l2": "gemini-4-neon-high",
            "l3": "gemini-4-neon-high",
            "worker": "gemini-helium-high",
            "allowed_l0_models": ["gemini-4-neon-xhigh"],
            "allowed_child_models": [
                "gemini-4-neon-high",
                "gemini-helium-high",
                "gemini-helium-medium",
                "gemini-helium-low",
            ],
        },
        "gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "overdrive"},
        "gears": {
            "eco": {
                "models": {
                    "l1": ["gemini-helium-high"],
                    "l2": ["gemini-helium-medium"],
                    "l3": ["gemini-helium-low"],
                    "worker": ["gemini-helium-low"],
                }
            },
            "cruise": {
                "models": {
                    "l1": ["gemini-4-neon-high"],
                    "l2": ["gemini-4-neon-high"],
                    "l3": ["gemini-helium-medium"],
                    "worker": ["gemini-helium-high"],
                }
            },
            "high": {
                "models": {
                    "l1": ["gemini-4-neon-high"],
                    "l2": ["gemini-4-neon-high"],
                    "l3": ["gemini-4-neon-high"],
                    "worker": ["gemini-4-neon-high"],
                }
            },
            "overdrive": {
                "models": {
                    "l1": ["gemini-4-neon-high"],
                    "l2": ["gemini-4-neon-high"],
                    "l3": ["gemini-4-neon-high"],
                    "worker": ["gemini-4-neon-high"],
                }
            },
        },
        "jev": {"enabled": True, "live_hooks": {"route_model": True}},
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )


def test_empirical_posterior_shift_and_pareto_dominance() -> None:
    bandit = ContextualThompsonBandit()
    ctx = {
        "level": "worker",
        "role": "builder",
        "complexity_bucket": "medium",
        "repo_stack": "python",
    }
    for i in range(13):
        bandit.observe(
            BanditObservation(
                gear="eco",
                pass_at_1=(i < 12),
                cost_usd=0.01,
                latency_s=5.0,
                **ctx,
            )
        )
    for i in range(10):
        bandit.observe(
            BanditObservation(
                gear="high",
                pass_at_1=(i < 4),
                cost_usd=0.50,
                latency_s=45.0,
                **ctx,
            )
        )

    sel = bandit.select(seed=42, **ctx)
    assert sel.has_empirical_evidence is True
    assert sel.source == "thompson_empirical"
    assert sel.selected_gear == "eco"
    assert sel.gear_posteriors["eco"]["mean_pass_prob"] > sel.gear_posteriors["high"]["mean_pass_prob"]
    assert "high" in sel.dominated_gears
    assert "eco" in sel.pareto_frontier


def test_cold_start_fallback_on_empty_ops_dir(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    sel = bandit.select(
        level="worker",
        role="builder",
        complexity_bucket="medium",
        repo_stack="python",
        seed=7,
    )
    assert sel.has_empirical_evidence is False
    assert sel.source == "thompson_prior"
    assert sel.observations == 0


def test_hard_safety_rails_banned_models_clamping_and_no_fanout_cap(tmp_path: Path) -> None:
    banned_tokens = ("hydrogen", "flash_lite", "claude", "opus", "sonnet", "haiku", "anthropic")
    cfg = _base_cfg()
    cfg["gear_state"]["min_gear"] = "eco"
    cfg["gear_state"]["max_gear"] = "cruise"
    for gdef in cfg["gears"].values():
        gdef["models"]["worker"] = [
            "claude-opus-4",
            "gemini-flash_lite",
            "gemini-hydrogen-high",
            "anthropic-sonnet-4",
            "gemini-haiku-3",
            "gemini-helium-low",
        ]

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    resolved = gs.resolve_gear_with_bandit(
        cfg,
        requested_gear="overdrive",
        override=False,
        level="worker",
        role="builder",
        complexity_bucket="critical",
        repo_stack="python",
        ops_dir=ops_dir,
        seed=1,
    )
    assert resolved["gear"] == "cruise"
    assert resolved["clamped"] is True
    assert resolved["fanout_cap"] is None
    for model in resolved["models"]["worker"]:
        low = model.lower()
        assert not any(tok in low for tok in banned_tokens), f"banned model leaked: {model}"

    decision = at.select_transmission_gear_and_model(
        level="worker",
        role="builder",
        title="Simple docs fix",
        owned_globs=["docs/README.md"],
        cfg=cfg,
        use_jev=False,
        use_bandit=True,
        bandit_seed=1,
        ops_dir=ops_dir,
        emit_ledger=False,
    )
    assert decision.gear in {"eco", "cruise"}
    assert not any(tok in decision.selected_model.lower() for tok in banned_tokens)


def test_budget_ledger_sqlite_and_jsonl_ingestion(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger = BudgetLedger(ops_dir / "budget_ledger.db", default_cap_usd=10.0)
    try:
        handle = ledger.reserve("agent-1", "dogfood_run", 0.25)
        committed_usd = 0.042
        ledger.commit(handle.reservation_id, committed_usd)
    finally:
        ledger.close()

    _write_jsonl(
        ops_dir / "tier_outcomes.jsonl",
        [
            {
                "active_gear": "eco",
                "level": "worker",
                "role": "builder",
                "model": "gemini-helium-low",
                "outcome_verified": True,
                "pr_number": 1001,
                "candidate_sha": "sha1001",
                "first_pass_ci": True,
                "merged": True,
                "reward_scalar": 1.0,
                "wall_seconds": 12.0,
                "budget_reservation_id": handle.reservation_id,
                "conversation_id": "conv-123",
                "risk_tier": "low",
            }
        ],
    )
    _write_jsonl(
        ops_dir / "specialization" / "role_outcomes.jsonl",
        [
            {
                "role_id": "builder",
                "task_family": "python",
                "conversation_id": "conv-123",
                "outcome_verified": True,
                "pr_number": 1001,
                "ci_passed": True,
                "verified_pass": True,
                "first_pass_merge": True,
                "latency_sec": 12.0,
            }
        ],
    )
    _write_jsonl(
        ops_dir / "role_outcomes.jsonl",
        [
            {
                "gear": "cruise",
                "level": "worker",
                "role": "verifier",
                "complexity_bucket": "medium",
                "repo_stack": "rust",
                "outcome_verified": True,
                "pr_number": 1002,
                "pass_at_1": True,
                "verified_pass": True,
                "cost_usd": 0.08,
                "wall_seconds": 18.0,
            }
        ],
    )

    bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
    sel_eco = bandit.select(
        level="worker",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
        seed=5,
    )
    assert sel_eco.has_empirical_evidence is True
    assert sel_eco.observations > 0
    assert sel_eco.gear_posteriors["eco"]["mean_cost_usd"] == pytest.approx(committed_usd, rel=1e-3)

    sel_standalone = bandit.select(
        level="worker",
        role="verifier",
        complexity_bucket="medium",
        repo_stack="rust",
        seed=5,
    )
    assert sel_standalone.has_empirical_evidence is True
    assert sel_standalone.gear_posteriors["cruise"]["mean_cost_usd"] == pytest.approx(0.08, rel=1e-3)


def test_live_transmission_receipt_warm_and_cold_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _base_cfg()
    cold_ops = tmp_path / "cold" / ".ops"
    cold_ops.mkdir(parents=True)

    cold_det = at.select_transmission_gear_and_model(
        level="worker",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        use_bandit=True,
        bandit_seed=3,
        ops_dir=cold_ops,
        emit_ledger=True,
    )
    assert cold_det.source == "deterministic_fallback"
    assert cold_det.bandit_source == "thompson_prior"
    assert cold_det.routing_engine == "thompson_prior"
    assert cold_det.selected_gear == cold_det.gear
    assert cold_det.context_key is not None

    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    opener = _make_jev_opener(
        {
            "id": "jev-call-99",
            "model": "jev-1.16.0",
            "answers": {
                "gear": {
                    "value": "cruise",
                    "confidence": 0.91,
                    "rationale": "standard edit",
                },
            },
        }
    )
    cold_jev = at.select_transmission_gear_and_model(
        level="worker",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=True,
        opener=opener,
        use_bandit=True,
        bandit_seed=3,
        ops_dir=cold_ops,
        emit_ledger=True,
    )
    assert cold_jev.source == "jev_hosted"

    warm_ops = tmp_path / "warm" / ".ops"
    _write_jsonl(
        warm_ops / "role_outcomes.jsonl",
        [
            {
                "gear": "eco",
                "level": "worker",
                "role": "builder",
                "complexity_bucket": "medium",
                "repo_stack": "python",
                "outcome_verified": True,
                "pr_number": 2000 + idx,
                "pass_at_1": True,
                "verified_pass": True,
                "cost_usd": 0.01,
                "wall_seconds": 4.0,
            }
            for idx in range(5)
        ],
    )
    ledger_path = warm_ops / "routing_ledger.jsonl"
    warm_dec = at.select_transmission_gear_and_model(
        level="worker",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        use_bandit=True,
        bandit_seed=3,
        ops_dir=warm_ops,
        ledger_path=ledger_path,
        emit_ledger=True,
    )
    assert warm_dec.source == "deterministic_fallback"
    assert warm_dec.bandit_source == "thompson_empirical"
    assert warm_dec.routing_engine == "thompson_empirical"

    assert ledger_path.exists()
    entry = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[-1])
    for field in (
        "context_key",
        "posterior_mean",
        "sampled_utility",
        "selected_gear",
        "selected_model",
        "jev_call_id",
        "source",
        "bandit_source",
        "routing_engine",
    ):
        assert field in entry


def test_hierarchical_backoff_uses_wildcard_repo_stack() -> None:
    bandit = ContextualThompsonBandit()
    for _ in range(4):
        bandit.observe(
            BanditObservation(
                gear="eco",
                level="worker",
                role="builder",
                complexity_bucket="medium",
                repo_stack="python",
                pass_at_1=True,
                cost_usd=0.01,
                latency_s=3.0,
            )
        )

    sel = bandit.select(
        level="worker",
        role="builder",
        complexity_bucket="medium",
        repo_stack="rust",
        seed=11,
    )
    assert sel.has_empirical_evidence is True
    assert sel.source == "thompson_empirical"
    assert sel.observations >= 4
    assert sel.resolved_backoff_key.endswith("|*")
