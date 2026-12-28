"""Behavioral tests for ``fractalpus.auto_transmission``."""

from __future__ import annotations

import copy
import json
import os
from typing import Any

import pytest

from fractalpus import auto_transmission as at
from fractalpus import jev_adapter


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


def _make_jev_opener(payload: dict[str, Any] | bytes) -> Any:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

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
            ],
        },
        "gear_state": {"min_gear": "eco", "max_gear": "overdrive"},
        "gears": {
            "eco": {"models": {"l1": ["gemini-helium-high"], "l2": ["gemini-helium-high"], "l3": ["gemini-helium-high"], "worker": ["gemini-helium-high"]}},
            "cruise": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-helium-high"], "worker": ["gemini-helium-high"]}},
            "high": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-4-neon-high"], "worker": ["gemini-4-neon-high"]}},
            "overdrive": {"models": {"l1": ["gemini-4-neon-high"], "l2": ["gemini-4-neon-high"], "l3": ["gemini-4-neon-high"], "worker": ["gemini-4-neon-high"]}},
        },
        "jev": {"enabled": True, "live_hooks": {"route_model": True}},
    }


@pytest.mark.parametrize("level", ["l1", "l2", "l3", "worker"])
def test_deterministic_gear_shifting_across_levels(level: str, tmp_path: Any) -> None:
    cfg = _base_cfg()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cases = [
        ("eco", "Fix README typo", ["docs/README.md"], 0),
        ("cruise", "Add helper parser", ["src/parser.py"], 0),
        ("high", "Update hook guard", ["hooks/guard.py"], 0),
        ("overdrive", "Retry security isolation", ["hooks/guard.py"], 2),
    ]
    for expected_gear, title, globs, retries in cases:
        sig = at.extract_task_signals(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
        )
        gear, rationale, _ = at.deterministic_gear_score(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
            signals=sig,
        )
        assert gear == expected_gear
        assert rationale.startswith("deterministic:")

        decision = at.select_transmission_gear_and_model(
            level=level,
            role="builder",
            title=title,
            owned_globs=globs,
            retry_count=retries,
            cfg=cfg,
            use_jev=False,
            emit_ledger=False,
            ops_dir=ops_dir,
        )
        assert decision.gear == expected_gear
        assert decision.source == "deterministic_fallback"
        assert decision.jev_call_id is None
        assert decision.selected_model in decision.tier_range


def test_mocked_jev_hosted_unwraps_answers_gear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    payload = {
        "model": "jev-1.16.0",
        "answers": {
            "gear": {
                "choice": "high",
                "probabilities": {"eco": 0.05, "cruise": 0.1, "high": 0.8, "overdrive": 0.05},
                "rationale": "elevated risk",
            }
        },
    }
    decision = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Refactor routing module",
        owned_globs=["src/router.py"],
        cfg=_base_cfg(),
        use_jev=True,
        emit_ledger=False,
        opener=_make_jev_opener(payload),
    )
    assert decision.source == "jev_hosted"
    assert decision.gear == "high"
    assert decision.confidence is None or 0.0 <= decision.confidence <= 1.0
    assert "elevated risk" in decision.rationale


def test_banned_models_hard_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    cfg = copy.deepcopy(_base_cfg())
    poisoned = ["hydrogen-alpha", "gemini-flash_lite", "claude-opus-4", "gemini-4-neon-xhigh"]
    cfg["gears"]["overdrive"]["models"]["worker"] = list(poisoned)
    cfg["gears"]["overdrive"]["models"]["l2"] = list(poisoned)
    cfg["gears"]["high"]["models"]["worker"] = list(poisoned)

    payload = {
        "model": "jev-1.16.0",
        "answers": {
            "gear": {
                "choice": "overdrive",
                "probabilities": {"eco": 0.0, "cruise": 0.0, "high": 0.1, "overdrive": 0.9},
                "rationale": "critical change",
            }
        },
    }
    for level in ("worker", "l2"):
        decision = at.select_transmission_gear_and_model(
            level=level,
            role="builder",
            title="Critical immutable_rails update",
            owned_globs=["hooks/immutable_rails.py"],
            cfg=cfg,
            use_jev=True,
            emit_ledger=False,
            opener=_make_jev_opener(payload),
        )
        low = decision.selected_model.lower()
        assert "hydrogen" not in low
        assert "flash_lite" not in low
        assert "claude" not in low
        assert "neon-xhigh" not in low
        assert decision.dropped_banned


def test_explicit_pin_allowed_and_banned() -> None:
    cfg = _base_cfg()
    allowed = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        explicit_model="gemini-4-neon-high",
        emit_ledger=False,
    )
    assert allowed.source == "explicit_pin"
    assert allowed.selected_model == "gemini-4-neon-high"
    assert allowed.clamped is False

    banned = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Add helper parser",
        owned_globs=["src/parser.py"],
        cfg=cfg,
        use_jev=False,
        explicit_model="claude-opus-4",
        emit_ledger=False,
    )
    assert banned.source == "explicit_pin"
    assert banned.selected_model != "claude-opus-4"
    assert banned.clamped is True
    assert "claude-opus-4" in banned.dropped_banned


def test_fail_open_on_exception_and_invalid_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "test-key")
    monkeypatch.setattr(jev_adapter, "is_configured", lambda: True)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    def _boom(req: Any, timeout: float = 1.4) -> Any:  # noqa: ARG001
        raise RuntimeError("network down")

    for bad_opener in (_boom, _make_jev_opener(b"{not valid json")):
        decision = at.select_transmission_gear_and_model(
            level="worker",
            role="builder",
            title="Update helper",
            owned_globs=["src/helper.py"],
            cfg=_base_cfg(),
            use_jev=True,
            emit_ledger=False,
            opener=bad_opener,
            ops_dir=ops_dir,
        )
        assert decision.source == "deterministic_fallback"
        assert decision.jev_call_id is None


@pytest.mark.skipif(not os.environ.get("JEV_API_KEY"), reason="JEV_API_KEY not set")
def test_live_jev_auto_transmission_smoke() -> None:
    decision = at.select_transmission_gear_and_model(
        level="l2",
        role="builder",
        title="Fix hook security check",
        owned_globs=["hooks/guard.py"],
        use_jev=True,
        emit_ledger=False,
    )
    assert decision.source == "jev_hosted"
    assert decision.jev_call_id
    assert decision.gear in {"eco", "cruise", "high", "overdrive"}
    assert decision.latency_ms < 1500


def test_org_bus_route_model_engages_auto_transmission(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus._paths import load_plugin_script

    org_bus = load_plugin_script("org_bus")

    org_bus.reset_dispatch_policy_state()
    model_high = org_bus.route_model_for_role(
        "l2", "builder", explicit="", requested_gear=None, title="Fix hook guard", owned_globs=["hooks/guard.py"], use_jev=False
    )
    tx_high = org_bus.get_last_dispatch_policy().get("auto_transmission")
    assert tx_high and tx_high["gear"] == "high" and tx_high["selected_model"] == model_high

    org_bus.reset_dispatch_policy_state()
    org_bus.route_model_for_role(
        "l2", "builder", explicit="auto", requested_gear=None, title="Fix README typo", owned_globs=["docs/README.md"], use_jev=False
    )
    tx_eco = org_bus.get_last_dispatch_policy().get("auto_transmission")
    assert tx_eco and tx_eco["gear"] == "eco"

    org_bus.reset_dispatch_policy_state()
    model_pin = org_bus.route_model_for_role(
        "l2", "builder", explicit="gemini-4-neon-high", requested_gear=None, title="Fix hook guard", owned_globs=["hooks/guard.py"], use_jev=False
    )
    assert model_pin == "gemini-4-neon-high"
    assert "auto_transmission" not in org_bus.get_last_dispatch_policy()


def test_jev_adapter_imports_cleanly_in_standalone_plugin_without_budget_ledger(
    tmp_path: Any,
) -> None:
    """Importing scripts/jev_adapter.py without fractalpus/budget/ledger.py never raises FileNotFoundError."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    standalone_scripts = tmp_path / "scripts"
    standalone_scripts.mkdir(parents=True)
    for name in ("jev_adapter.py", "_sibling_loader.py", "summary_emitter.py", "jev_receipts.py"):
        shutil.copy2(repo_root / "scripts" / name, standalone_scripts / name)

    probe = (
        "import importlib.util, json, sys\n"
        f"path = {str(standalone_scripts / 'jev_adapter.py')!r}\n"
        "spec = importlib.util.spec_from_file_location('standalone_jev_adapter', path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['standalone_jev_adapter'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "print(json.dumps({\n"
        "    'default_model': mod.DEFAULT_MODEL,\n"
        "    'cost': mod._estimate_cost_usd(1000, 100),\n"
        "    'has_is_configured': callable(mod.is_configured),\n"
        "}))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c", probe],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout.strip())
    assert data["default_model"] == jev_adapter.DEFAULT_MODEL
    assert data["has_is_configured"] is True
    assert data["cost"] is None


def test_jev_features_decouples_complexity_and_cognitive_depth_from_file_count() -> None:
    """P0 #3692: 200-file mechanical rename must NOT get inflated complexity or cognitive_depth."""
    from fractalpus.jev_features import (
        extract_routing_feature_vector,
        extract_topology_features,
    )

    small_rename = {
        "title": "rename foo to bar across 2 files",
        "file_count": 2,
    }
    large_rename = {
        "title": "rename foo to bar across 200 files",
        "file_count": 200,
    }
    topo_small = extract_topology_features(small_rename)
    topo_large = extract_topology_features(large_rename)

    # cognitive_depth is completely decoupled from file_count
    assert topo_large["cognitive_depth"] == topo_small["cognitive_depth"]
    assert topo_large["cognitive_depth"] < 0.35

    # file_count is a smooth non-saturating log observation (200 > 20, not clipped at 20)
    topo_20 = extract_topology_features({"title": "rename foo to bar", "file_count": 20})
    assert topo_large["file_count"] > topo_20["file_count"] > topo_small["file_count"]
    assert topo_20["file_count"] < 1.0

    # complexity_score is completely decoupled from file_count
    vec_small = extract_routing_feature_vector(small_rename)
    vec_large = extract_routing_feature_vector(large_rename)
    assert vec_large.complexity_score == vec_small.complexity_score
    assert vec_large.complexity_score < 0.25
    assert vec_large.schema_version == "1.0"


def test_jev_features_high_coupling_cycle_two_files_scores_high() -> None:
    """P0 #3692: 2-file high-coupling distributed/concurrency/cycle task scores HIGH complexity."""
    from fractalpus.jev_features import (
        extract_routing_feature_vector,
        extract_topology_features,
    )

    hard_two_file = {
        "title": "Fix distributed concurrency protocol lock invariant",
        "file_count": 2,
        "edges": [("a.py", "b.py"), ("b.py", "a.py")],
    }
    topo = extract_topology_features(hard_two_file)
    vec = extract_routing_feature_vector(hard_two_file)

    assert vec.has_cycle is True
    assert topo["cognitive_depth"] >= 0.6
    assert vec.complexity_score >= 0.75


def test_auto_transmission_keyword_matching_uses_whole_words_not_substrings() -> None:
    """P0 #3692: 'rust' must never false-match inside 'trust', 'robust', 'cluster', 'frustrating', or squad/boilerplate metadata."""
    sig = at.extract_task_signals(
        level="l2",
        role="builder",
        title="Fix trusted robust cluster frustration in Python",
        brief_text=(
            "Ensure untrusted inputs do not cause frustrating cluster failures.\n"
            "Metadata: rust-win32-cul-squad overlay.\n"
            "## Pre-Flight Organism Context\n"
            "### SmartScripts\n"
            "- rust-check: Run cargo check across Rust targets ($0 local verification).\n"
            "- rust-test: Run Rust cargo test suite ($0 local verification).\n"
        ),
        owned_globs=["fractalpus/autopilot.py"],
    )
    assert "rust" not in sig["complexity_keywords"]
    assert sig["complexity_keywords"] == []

    real_rust = at.extract_task_signals(
        level="l2",
        role="builder",
        title="Fix Rust borrow checker error in parser",
        brief_text="Update the Rust implementation.",
        owned_globs=["crates/foo/src/lib.rs"],
    )
    assert "rust" in real_rust["complexity_keywords"]


