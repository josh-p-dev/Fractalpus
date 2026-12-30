"""Real behavioral wiring tests for WN1-08 native_cutover and architect modules.

Verifies that:
1. All 6 Sovereign 209-Mind SquadProcess Blueprint native_cutover surfaces/events
   emit real ``DecisionContractV1`` + ``DecisionEffectV1`` (with ``behavioral_delta``)
   records to ``$FRACTALPUS_OPS_DIR/capability_ledger.jsonl`` on live execution.
2. ``manifest``, ``oracle_gate``, and ``native_cutover.__main__`` emit real
   ``invoked`` + ``effective`` telemetry on live execution.
3. All wired ``fractalpus.architect`` modules (``ast_conflict_cones``,
   ``contention_radar``, ``strangler_planner``, ``strangler_applier``,
   ``wave_compiler``, ``wave_partitioner``, and ``architect.__main__``) emit real
   ``DecisionContractV1`` + ``DecisionEffectV1`` records with ``behavioral_delta``.
4. Pillar-4 / Zero-Spoon preservation: no invented concurrency/tab/worker hard caps
   in the wired source packages and disjoint lanes are preserved without truncation.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.architect import (
    apply_strangler_split,
    modularize_repo,
    plan_strangler_split,
    scan_contention,
    strangler_applier,
)
from fractalpus.architect import __main__ as architect_cli
from fractalpus.architect.ast_conflict_cones import (
    analyze_conflict_cones,
    build_symbol_graph,
)
from fractalpus.architect.wave_compiler import compile_parallel_wave
from fractalpus.architect.wave_partitioner import partition_epic_wave
from fractalpus.octopus_ledger import emitter as ledger_emitter
from fractalpus.native_cutover import (
    NATIVE_CUTOVER_SURFACE_EVENTS,
    NativeBinaryInstaller,
    NativeCircuitBreaker,
    NativeCutoverManager,
    NativeHotPathDispatcher,
    OracleCutoverGate,
    record_native_invocation,
    rewrite_hooks_json,
    summarize_native_ledger,
)
from fractalpus.native_cutover import __main__ as native_cutover_cli
from fractalpus.native_cutover.circuit_breaker import CircuitState
from fractalpus.native_cutover.manifest import (
    SHA256SUMS_FILENAME,
    asset_name_for,
    build_domain_argv,
    canonical_domain_subcommand,
    is_unified_native_binary,
    resolve_host_platform,
    sha256_file,
    validate_oracle_target_report,
)
from fractalpus.native_cutover.oracle_gate import (
    CutoverGateSummary,
    TargetGateReport,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_BLUEPRINT_SURFACES: dict[str, tuple[str, str]] = {
    "circuit_breaker": (
        "bus_pre_dispatch",
        "native_cutover.circuit_breaker.state_transition",
    ),
    "dispatcher": (
        "bus_pre_dispatch",
        "native_hot_path_dispatch_verified",
    ),
    "hooks_rewriter": (
        "session_start",
        "hooks_config_rewrite_applied",
    ),
    "installer": (
        "session_start",
        "native_cutover.installer.verified",
    ),
    "ledger": (
        "session_start",
        "native_cutover_ledger_summarized",
    ),
    "manager": (
        "session_start",
        "native_cutover.manager.session_start.default_on_cutover_verified",
    ),
}

_FORBIDDEN_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]+|MAX_TABS|MAX_WORKERS|clamp_[a-z0-9_]*concurrency)\b"
)


@pytest.fixture
def isolated_ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    return ops_dir


def _read_ledger_events(ops_dir: Path) -> list[dict[str, Any]]:
    ledger_path = ops_dir / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        events.append(json.loads(stripped))
    return events


def _events_for_organ(events: list[dict[str, Any]], organ_id: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for evt in events:
        cap_id = str(evt.get("capability_id") or "")
        detail = evt.get("detail") if isinstance(evt.get("detail"), dict) else {}
        contract = detail.get("decision_contract") if isinstance(detail.get("decision_contract"), dict) else {}
        if cap_id == organ_id or contract.get("producer_id") == organ_id:
            matched.append(evt)
    return matched


def _assert_invoked_and_effective_contract(
    events: list[dict[str, Any]],
    organ_id: str,
    *,
    expected_surface: str | None = None,
    expected_event: str | None = None,
    require_effective: bool = True,
) -> None:
    organ_events = _events_for_organ(events, organ_id)
    assert organ_events, f"No capability_ledger events emitted for {organ_id}"

    stages = {str(e.get("stage") or e.get("state") or "").lower() for e in organ_events}
    assert "invoked" in stages, f"Missing invoked stage for {organ_id}; saw {stages}"
    if require_effective:
        assert "effective" in stages, f"Missing effective stage for {organ_id}; saw {stages}"

    def _matches_surface_event(evt: dict[str, Any]) -> bool:
        det = evt.get("detail") if isinstance(evt.get("detail"), dict) else {}
        if expected_surface is not None and det.get("surface") != expected_surface:
            return False
        if expected_event is not None and det.get("event") != expected_event:
            return False
        return True

    surface_events = [e for e in organ_events if _matches_surface_event(e)]
    assert surface_events, (
        f"No events for {organ_id} matched surface={expected_surface!r}, event={expected_event!r}"
    )

    candidate_effects = [
        e for e in surface_events if str(e.get("stage") or e.get("state") or "").lower() == "effective"
    ] if require_effective else surface_events
    assert candidate_effects, f"No matching effective event for {organ_id}"

    verified_contract_effect = False
    for evt in candidate_effects:
        det = evt.get("detail") if isinstance(evt.get("detail"), dict) else {}
        contract = det.get("decision_contract")
        effect = det.get("decision_effect")
        if not isinstance(contract, dict) or not isinstance(effect, dict):
            continue
        if contract.get("schema_version") != "DecisionContractV1":
            continue
        if contract.get("producer_id") != organ_id:
            continue
        if not contract.get("identified_consumer") or not contract.get("activation_mechanism"):
            continue
        if effect.get("schema_version") != "DecisionEffectV1":
            continue
        if effect.get("producer_id") != organ_id:
            continue
        delta = effect.get("behavioral_delta")
        if not isinstance(delta, dict):
            continue
        if not delta.get("receipt_id"):
            continue
        if require_effective and effect.get("claimed_state") != "EFFECTIVE":
            continue
        if require_effective and delta.get("changed") is not True:
            continue
        verified_contract_effect = True
        break

    assert verified_contract_effect, (
        f"No valid DecisionContractV1+DecisionEffectV1(behavioral_delta) found for {organ_id}"
    )


def _install_probe_binary(install_root: Path) -> Path:
    """Install a real SHA-256-verified probe executable inside ``install_root``."""
    install_root.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        native_exe = install_root / "fractalpus-native.cmd"
        native_exe.write_text(
            '@echo off\r\necho {"ok": true, "domain": "status", "source": "tmp_probe"}\r\n',
            encoding="utf-8",
        )
    else:
        native_exe = install_root / "fractalpus-native"
        native_exe.write_text(
            '#!/bin/sh\necho \'{"ok": true, "domain": "status", "source": "tmp_probe"}\'\n',
            encoding="utf-8",
        )
        native_exe.chmod(0o755)
    digest = sha256_file(native_exe)
    (install_root / SHA256SUMS_FILENAME).write_text(
        f"{digest}  {native_exe.name}\n",
        encoding="utf-8",
    )
    return native_exe


def _init_clean_git_repo(tmp_path: Path, name: str = "git_mini_repo") -> Path:
    repo = _create_mini_repo(tmp_path / name)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Fractalpus Test"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    assert (repo / ".gitignore").exists() is False
    return repo


def _git_status_porcelain(repo: Path) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _create_mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "mini_repo"
    pkg = repo / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "alpha.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n\n"
        "def double_add(a: int, b: int) -> int:\n"
        "    return add(a, b) * 2\n",
        encoding="utf-8",
    )
    (pkg / "beta.py").write_text(
        "from pkg.alpha import add\n\n"
        "def compute(x: int) -> int:\n"
        "    return add(x, 1)\n",
        encoding="utf-8",
    )
    (pkg / "gamma.py").write_text(
        "def standalone_value(v: int) -> int:\n"
        "    return v * 3\n",
        encoding="utf-8",
    )
    (pkg / "monolith.py").write_text(
        "def helper_one(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def helper_two(x: int) -> int:\n"
        "    return helper_one(x) + 2\n\n"
        "def helper_three(x: int) -> int:\n"
        "    return x * 10\n",
        encoding="utf-8",
    )
    return repo


# ---------------------------------------------------------------------------
# Blueprint registry check
# ---------------------------------------------------------------------------


def test_blueprint_surface_event_registry_matches_contract() -> None:
    for key, (surface, event) in _EXPECTED_BLUEPRINT_SURFACES.items():
        assert key in NATIVE_CUTOVER_SURFACE_EVENTS
        entry = NATIVE_CUTOVER_SURFACE_EVENTS[key]
        assert entry["surface"] == surface
        assert entry["event"] == event


# ---------------------------------------------------------------------------
# 1-6: Sovereign 209-Mind SquadProcess Blueprint native_cutover modules
# ---------------------------------------------------------------------------


def test_circuit_breaker_emits_invoked_and_effective(tmp_path: Path, isolated_ops: Path) -> None:
    now = [1000.0]
    cb = NativeCircuitBreaker(
        isolated_ops / "native_circuit_breaker.json",
        failure_threshold=2,
        cooldown_seconds=10.0,
        clock=lambda: now[0],
    )

    assert cb.allow_native("hooks") is True
    st1 = cb.record_failure("hooks", "boom_1")
    assert st1.state == CircuitState.CLOSED
    st2 = cb.record_failure("hooks", "boom_2")
    assert st2.state == CircuitState.OPEN
    assert cb.allow_native("hooks") is False

    now[0] += 15.0
    assert cb.allow_native("hooks") is True
    assert cb.get_state("hooks").state == CircuitState.HALF_OPEN

    closed = cb.record_success("hooks")
    assert closed.state == CircuitState.CLOSED
    tripped = cb.trip_open("hooks", "tamper_detected")
    assert tripped.state == CircuitState.OPEN
    cb.reset("hooks")
    assert cb.get_state("hooks").state == CircuitState.CLOSED

    events = _read_ledger_events(isolated_ops)
    surface, event = _EXPECTED_BLUEPRINT_SURFACES["circuit_breaker"]
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.circuit_breaker",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )


def test_dispatcher_emits_invoked_and_effective(
    tmp_path: Path,
    isolated_ops: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    repo = tmp_path / "disp_repo"
    repo.mkdir()
    install_root = tmp_path / "native_bin"
    # Build a real SHA-256-verified executable script inside tmp_path so
    # NativeHotPathDispatcher executes a genuine subprocess without mocks.
    _install_probe_binary(install_root)

    dispatcher = NativeHotPathDispatcher(
        repo,
        install_root=install_root,
        breaker_path=isolated_ops / "cb.json",
        verdict_path=isolated_ops / "missing_verdict.json",
        ledger_path=isolated_ops / "capability_ledger.jsonl",
        search_path=False,
    )
    res_native = dispatcher.dispatch(
        "status",
        ("--json",),
        fallback_fn=lambda: {"ok": True, "source": "fallback"},
    )
    assert res_native.used_native is True
    assert res_native.fallback_used is False
    assert res_native.value["ok"] is True

    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    res_fallback = dispatcher.dispatch(
        "status",
        ("--json",),
        fallback_fn=lambda: {"ok": True, "source": "fallback"},
    )
    assert res_fallback.used_native is False
    assert res_fallback.fallback_used is True
    assert res_fallback.reason == "env_opt_out"

    events = _read_ledger_events(isolated_ops)
    surface, event = _EXPECTED_BLUEPRINT_SURFACES["dispatcher"]
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.dispatcher",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )


def test_hooks_rewriter_emits_invoked_and_effective(tmp_path: Path, isolated_ops: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_config = {
        "fractalpus-session-mission": {
            "SessionStart": [{"type": "command", "command": "python ./hooks/session_start.py"}]
        },
        "fractalpus-pre-tool-use": {
            "PreToolUse": [{"type": "command", "command": "python ./hooks/pre_tool_use_dispatcher.py"}]
        },
        "fractalpus-pre-invocation": {
            "PreInvocation": [{"type": "command", "command": "python ./hooks/pre_invocation_dispatcher.py"}]
        },
    }
    hooks_path.write_text(json.dumps(hooks_config, indent=2), encoding="utf-8")

    fake_sha = "a" * 64
    res = rewrite_hooks_json(
        hooks_path,
        mode="native_shim",
        native_bin=tmp_path / "fractalpus-native",
        expected_sha256=fake_sha,
        breaker_path=isolated_ops / "cb.json",
        ops_dir=isolated_ops,
    )
    assert res.ok is True
    assert res.commands_rewritten >= 1

    rewritten = json.loads(hooks_path.read_text(encoding="utf-8"))
    # Preserved session mission hook must remain untouched.
    assert (
        rewritten["fractalpus-session-mission"]["SessionStart"][0]["command"]
        == "python ./hooks/session_start.py"
    )
    assert "native_hook_shim.py" in rewritten["fractalpus-pre-tool-use"]["PreToolUse"][0]["command"]

    events = _read_ledger_events(isolated_ops)
    surface, event = _EXPECTED_BLUEPRINT_SURFACES["hooks_rewriter"]
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.hooks_rewriter",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )


def test_installer_emits_invoked_and_effective(tmp_path: Path, isolated_ops: Path) -> None:
    platform_name = resolve_host_platform()
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    asset_name = asset_name_for("native", platform_name)
    binary_file = dist_dir / asset_name
    binary_file.write_bytes(b"fractalpus-native-test-payload-bytes")
    digest = sha256_file(binary_file)
    (dist_dir / SHA256SUMS_FILENAME).write_text(f"{digest}  {asset_name}\n", encoding="utf-8")

    installer = NativeBinaryInstaller(install_root=tmp_path / "install_root", ops_dir=isolated_ops)
    result = installer.install_from_dist(
        dist_dir,
        "0.0.1-test",
        platform_name=platform_name,
        targets=("native",),
        smoke_test=False,
        check_abi=False,
    )
    assert result.ok is True
    assert result.verified is True
    assert "native" in result.verified_hashes

    events = _read_ledger_events(isolated_ops)
    surface, event = _EXPECTED_BLUEPRINT_SURFACES["installer"]
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.installer",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )


def test_ledger_emits_invoked_and_effective(tmp_path: Path, isolated_ops: Path) -> None:
    ledger_path = isolated_ops / "capability_ledger.jsonl"
    record_native_invocation(
        tmp_path,
        target="hooks",
        phase="runtime",
        used_native=True,
        elapsed_ms=12.5,
        python_baseline_ms=60.0,
        binary_sha256="b" * 64,
        ledger_path=ledger_path,
    )
    summary = summarize_native_ledger(tmp_path, ledger_path=ledger_path)
    assert summary["invoked"] >= 1
    assert summary["effective"] >= 1
    assert summary["total_saved_ms"] > 0.0
    assert "hooks" in summary["by_target"]

    events = _read_ledger_events(isolated_ops)
    surface, event = _EXPECTED_BLUEPRINT_SURFACES["ledger"]
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.ledger",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )


def test_manager_emits_invoked_and_effective(
    tmp_path: Path,
    isolated_ops: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    empty_mgr = NativeCutoverManager(
        tmp_path,
        install_root=tmp_path / "mgr_bin_empty",
        breaker_path=isolated_ops / "mgr_cb_empty.json",
        verdict_path=isolated_ops / "mgr_verdict_empty.json",
        ledger_path=isolated_ops / "capability_ledger.jsonl",
        search_path=False,
    )
    empty_status = empty_mgr.status()
    assert empty_status["repo_root"] == str(tmp_path.resolve())
    assert empty_status["default_on_dispatch"]["verified_binary_ready"] is False
    assert "ledger" in empty_status

    surface, event = _EXPECTED_BLUEPRINT_SURFACES["manager"]
    empty_events = _events_for_organ(
        _read_ledger_events(isolated_ops),
        "fractalpus.native_cutover.manager",
    )
    empty_status_events = [
        e for e in empty_events if (e.get("detail") or {}).get("action") == "status"
    ]
    assert empty_status_events
    assert any(
        str(e.get("stage") or e.get("state") or "").lower() == "invoked"
        and (e.get("detail") or {}).get("decision_effect", {}).get("claimed_state") == "INVOKED"
        and (e.get("detail") or {}).get("decision_effect", {}).get("behavioral_delta", {}).get("changed") is False
        for e in empty_status_events
    )
    assert not any(
        str(e.get("stage") or e.get("state") or "").lower() == "effective"
        for e in empty_status_events
    )

    ready_bin = tmp_path / "mgr_bin_ready"
    _install_probe_binary(ready_bin)
    ready_ops = tmp_path / "ready_ops"
    ready_ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ready_ops))

    ready_mgr = NativeCutoverManager(
        tmp_path,
        install_root=ready_bin,
        breaker_path=ready_ops / "mgr_cb_ready.json",
        verdict_path=ready_ops / "mgr_verdict_ready.json",
        ledger_path=ready_ops / "capability_ledger.jsonl",
        search_path=False,
    )
    ready_status = ready_mgr.status()
    assert ready_status["default_on_dispatch"]["verified_binary_ready"] is True

    ready_events = _read_ledger_events(ready_ops)
    _assert_invoked_and_effective_contract(
        ready_events,
        "fractalpus.native_cutover.manager",
        expected_surface=surface,
        expected_event=event,
        require_effective=True,
    )
    ready_status_events = [
        e
        for e in _events_for_organ(ready_events, "fractalpus.native_cutover.manager")
        if (e.get("detail") or {}).get("action") == "status"
        and str(e.get("stage") or e.get("state") or "").lower() == "effective"
    ]
    assert ready_status_events
    ready_effect = ready_status_events[0]["detail"]["decision_effect"]
    assert ready_effect["claimed_state"] == "EFFECTIVE"
    assert ready_effect["behavioral_delta"]["changed"] is True


# ---------------------------------------------------------------------------
# Additional native_cutover modules: manifest, oracle_gate, __main__
# ---------------------------------------------------------------------------


def test_manifest_oracle_report_validation_and_helpers(isolated_ops: Path) -> None:
    assert is_unified_native_binary("fractalpus-native.exe") is True
    assert canonical_domain_subcommand("bus_comms") == "bus-comms"
    argv = build_domain_argv("fractalpus-native", "hooks", ["pre-tool-use"])
    assert argv[:2] == ["fractalpus-native", "hooks"]

    good_sha = "c" * 64
    targets_map = {
        "hooks": {
            "target": "hooks",
            "promoted": True,
            "binary_sha256": good_sha,
            "e_value": 25.0,
            "parity_rate": 1.0,
            "parity_exact_match": True,
            "vectors_evaluated": 128,
            "parity_total": 128,
            "expected_vectors": 128,
            "passed_vectors": 128,
            "parity_passed": 128,
            "parity_mismatches": 0,
            "partial_coverage": False,
        }
    }
    ok, reason, _trip = validate_oracle_target_report(
        targets_map,
        domain="hooks",
        actual_sha256=good_sha,
        e_value_threshold=20.0,
    )
    assert ok is True
    assert reason == "ok"

    bad_ok, bad_reason, _bad_trip = validate_oracle_target_report(
        {},
        domain="hooks",
        actual_sha256=good_sha,
        e_value_threshold=20.0,
    )
    assert bad_ok is False
    assert "missing" in bad_reason

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.manifest",
        expected_surface="session_start",
        expected_event="native_cutover.manifest.verified",
        require_effective=True,
    )


def test_oracle_gate_receipt_write_verify_and_tamper(tmp_path: Path, isolated_ops: Path) -> None:
    gate = OracleCutoverGate(tmp_path)
    report = TargetGateReport(
        target="hooks",
        candidate_path=str(tmp_path / "fractalpus-native"),
        binary_sha256="d" * 64,
        verdict="PROMOTE",
        promoted=True,
        pareto_dominates=True,
        parity_passed=128,
        parity_total=128,
        parity_rate=1.0,
        parity_exact_match=True,
        python_p50_ms=20.0,
        native_p50_ms=10.0,
        speedup_p50=2.0,
        e_value=24.0,
        e_value_threshold=20.0,
        gate_decision="PROMOTE",
        receipt_sha256="e" * 64,
        reasons=(),
        verdict_dict={"promoted": True, "e_value": 24.0},
        expected_vectors=128,
        partial_coverage=False,
        passed_vectors=128,
        parity_mismatches=0,
    )
    summary = CutoverGateSummary(
        schema_version="1.0",
        release_tag="v0.0.1-test",
        commit_sha="deadbeef",
        evaluated_utc="2026-12-27T00:00:00Z",
        promoted=True,
        e_value_threshold=20.0,
        reasons=(),
        targets={"hooks": report},
        binary_hashes={"hooks": "d" * 64},
    )
    receipt_path = tmp_path / "verdict.json"
    written = gate.write_verdict_receipt(summary, receipt_path)
    assert written == receipt_path
    assert receipt_path.is_file()

    verified = gate.load_and_verify_verdict_receipt(
        receipt_path,
        expected_binary_hashes={"hooks": "d" * 64},
    )
    assert verified["ok"] is True
    assert verified["promoted"] is True

    tampered = json.loads(receipt_path.read_text(encoding="utf-8"))
    tampered["release_tag"] = "tampered-tag"
    receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
    tampered_res = gate.load_and_verify_verdict_receipt(receipt_path)
    assert tampered_res["ok"] is False

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.oracle_gate",
        expected_surface="session_start",
        expected_event="native_cutover.oracle_gate.verdict_verified",
        require_effective=True,
    )


def test_native_cutover_cli_status_emits_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = native_cutover_cli.main(
        [
            "status",
            "--repo-root",
            str(tmp_path),
            "--install-root",
            str(tmp_path / "cli_bin"),
            "--breaker-path",
            str(isolated_ops / "cli_cb.json"),
            "--verdict-path",
            str(isolated_ops / "cli_verdict.json"),
            "--ledger-path",
            str(isolated_ops / "capability_ledger.jsonl"),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repo_root"] == str(tmp_path.resolve())

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.native_cutover.cli",
        expected_surface="session_start",
        expected_event="native_cutover.cli.command_completed",
        require_effective=True,
    )


# ---------------------------------------------------------------------------
# All wired fractalpus/architect/* modules
# ---------------------------------------------------------------------------


def test_architect_ast_conflict_cones_emits_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    repo = _create_mini_repo(tmp_path)
    graph = build_symbol_graph(repo)
    assert "pkg/alpha.py" in graph.get("files", {}) or graph.get("nodes")

    report = analyze_conflict_cones(repo, ["pkg/alpha.py", "pkg/gamma.py"])
    assert isinstance(report, dict)

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.ast_conflict_cones",
        require_effective=True,
    )


def test_architect_contention_radar_emits_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    repo = _create_mini_repo(tmp_path)
    report = scan_contention(repo, exclude_tests=True)
    assert "amdahl_serial_fraction_est" in report

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.contention_radar",
        require_effective=True,
    )


def test_architect_strangler_planner_and_applier_emit_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    repo = _create_mini_repo(tmp_path)
    plan = plan_strangler_split("pkg/monolith.py", repo_path=repo)
    assert plan["target_file"] == "pkg/monolith.py"

    mod_report = modularize_repo(repo, dry_run=True)
    assert isinstance(mod_report, dict)

    apply_res = apply_strangler_split("pkg/monolith.py", repo_path=repo, dry_run=False)
    assert apply_res.get("ok") is True
    assert apply_res.get("dry_run") is False

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.strangler_planner",
        require_effective=True,
    )
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.strangler_applier",
        require_effective=True,
    )


def test_architect_wave_compiler_and_partitioner_emit_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    repo = _create_mini_repo(tmp_path)
    partition = partition_epic_wave(
        repo,
        target_files=["pkg/alpha.py", "pkg/gamma.py"],
        include_tests=True,
    )
    assert partition.get("lanes") or partition.get("conversations")

    compiled = compile_parallel_wave(
        repo,
        target_files=["pkg/alpha.py", "pkg/gamma.py"],
        include_tests=True,
    )
    assert isinstance(compiled, dict)

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.wave_partitioner",
        require_effective=True,
    )
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.wave_compiler",
        require_effective=True,
    )


def test_architect_cli_subcommands_emit_telemetry(
    tmp_path: Path,
    isolated_ops: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _create_mini_repo(tmp_path)
    for argv in (
        ["scan", "--repo", str(repo), "--json"],
        ["plan", "pkg/monolith.py", "--repo", str(repo), "--json"],
        ["apply", "pkg/monolith.py", "--repo", str(repo), "--dry-run", "--json"],
        ["partition", "--repo", str(repo), "--target-file", "pkg/alpha.py", "--target-file", "pkg/gamma.py", "--json"],
        ["wave-compile", "--repo", str(repo), "--target-file", "pkg/alpha.py", "--target-file", "pkg/gamma.py", "--json"],
    ):
        rc = architect_cli.main(argv)
        out = capsys.readouterr().out
        assert rc == 0, f"architect CLI failed for {argv}: {out}"
        assert json.loads(out)

    events = _read_ledger_events(isolated_ops)
    _assert_invoked_and_effective_contract(
        events,
        "fractalpus.architect.cli",
        require_effective=True,
    )


# ---------------------------------------------------------------------------
# Pillar-4 / Zero-Spoon preservation checks
# ---------------------------------------------------------------------------


def test_pillar4_no_invented_hard_caps_in_wired_modules() -> None:
    offenders: list[str] = []
    for pkg_name in ("native_cutover", "architect"):
        pkg_dir = REPO_ROOT / "fractalpus" / pkg_name
        for py_file in sorted(pkg_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for match in _FORBIDDEN_CAP_RE.finditer(text):
                offenders.append(f"{pkg_name}/{py_file.name}: {match.group(0)}")
    assert not offenders, f"Invented hard caps detected: {offenders}"


def test_pillar4_wave_partitioner_preserves_all_disjoint_files(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    repo = tmp_path / "scaling_repo"
    pkg = repo / "cells"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    # Use enough independent modules to catch any hidden low cap (e.g. 4/8/16).
    file_rels: list[str] = []
    for idx in range(20):
        rel = f"cells/cell_{idx:02d}.py"
        (repo / rel).write_text(
            f"def cell_fn_{idx:02d}(value: int) -> int:\n    return value + {idx}\n",
            encoding="utf-8",
        )
        file_rels.append(rel)

    result = partition_epic_wave(repo, target_files=file_rels, include_tests=True)
    lanes = result.get("lanes") or result.get("conversations") or []
    assigned_files: set[str] = set()
    for lane in lanes:
        for path_key in ("owned_files", "files", "write_scope"):
            vals = lane.get(path_key)
            if isinstance(vals, list):
                assigned_files.update(str(v) for v in vals)
    assert set(file_rels).issubset(assigned_files), (
        f"Unassigned disjoint files: {sorted(set(file_rels) - assigned_files)}"
    )
    assert sys.version_info >= (3, 10)


# ---------------------------------------------------------------------------
# Focused behavioral regressions (lock-release, honesty, clean git, routing)
# ---------------------------------------------------------------------------


def test_breaker_releases_lock_before_emit_and_reports_honest_effectiveness(
    isolated_ops: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [2000.0]
    cb = NativeCircuitBreaker(
        isolated_ops / "cb_lock_check.json",
        failure_threshold=2,
        cooldown_seconds=10.0,
        clock=lambda: now[0],
    )
    lock_path = Path(f"{cb.state_path}.lock")
    observed: list[dict[str, Any]] = []
    real_record = ledger_emitter.record_organ_activation

    def _spy_record(organ_id: str, *args: Any, **kwargs: Any) -> Any:
        if organ_id == "fractalpus.native_cutover.circuit_breaker":
            assert not lock_path.exists(), (
                f"Breaker lock still held during emit: {kwargs.get('detail')}"
            )
            observed.append(
                {
                    "invoked": bool(kwargs.get("invoked")),
                    "effective": bool(kwargs.get("effective")),
                    "detail": dict(kwargs.get("detail") or {}),
                    "decision_effect": dict(kwargs.get("decision_effect") or {}),
                }
            )
        return real_record(organ_id, *args, **kwargs)

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _spy_record)

    cb.record_success("clean_target")
    cb.record_failure("svc", "err_1")
    cb.record_failure("svc", "err_2")
    now[0] += 15.0
    assert cb.allow_native("svc") is True
    cb.record_success("svc")
    cb.trip_open("svc", "manual_trip")
    cb.reset("svc")
    cb.reset(None)

    actions_seen = {item["detail"].get("action") for item in observed}
    assert {
        "record_failure",
        "open_to_half_open",
        "record_success",
        "reset",
    }.issubset(actions_seen)

    reset_subjects = {
        item["detail"].get("subject")
        for item in observed
        if item["detail"].get("action") == "reset"
    }
    assert {"svc", "all"}.issubset(reset_subjects)

    clean_success = [
        item
        for item in observed
        if item["detail"].get("action") == "record_success"
        and item["detail"].get("subject") == "clean_target"
    ]
    assert clean_success
    assert all(item["invoked"] is True and item["effective"] is False for item in clean_success)
    assert all(
        item["decision_effect"].get("claimed_state") == "INVOKED"
        and item["decision_effect"].get("behavioral_delta", {}).get("changed") is False
        for item in clean_success
    )

    real_transitions = [
        item
        for item in observed
        if (
            item["detail"].get("action") == "record_failure"
            and item["detail"].get("subject") == "svc"
        )
        or (
            item["detail"].get("action") == "record_success"
            and item["detail"].get("subject") == "svc"
        )
    ]
    assert real_transitions
    assert all(item["invoked"] is True and item["effective"] is True for item in real_transitions)
    assert all(
        item["decision_effect"].get("claimed_state") == "EFFECTIVE"
        and item["decision_effect"].get("behavioral_delta", {}).get("changed") is True
        for item in real_transitions
    )


def test_strangler_clean_git_preflight_and_dry_run_do_not_dirty_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)

    dry_repo = _init_clean_git_repo(tmp_path, name="dry_git_repo")
    mod_dry = modularize_repo(dry_repo, dry_run=True)
    assert mod_dry["git_clean"] is True
    assert _git_status_porcelain(dry_repo) == ""
    assert not (dry_repo / ".ops" / "capability_ledger.jsonl").exists()

    apply_dry = apply_strangler_split("pkg/monolith.py", repo_path=dry_repo, dry_run=True)
    assert apply_dry["dry_run"] is True
    assert _git_status_porcelain(dry_repo) == ""
    assert not (dry_repo / ".ops" / "capability_ledger.jsonl").exists()

    rc = strangler_applier.main(["--repo", str(dry_repo), "--dry-run", "--json"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert json.loads(out)["dry_run"] is True
    assert _git_status_porcelain(dry_repo) == ""
    assert not (dry_repo / ".ops" / "capability_ledger.jsonl").exists()

    apply_repo = _init_clean_git_repo(tmp_path, name="apply_git_repo")
    mod_live = modularize_repo(apply_repo, dry_run=False)
    assert mod_live["blocked_reason"] != "dirty_worktree"
    assert mod_live["git_clean"] is True


def test_native_cutover_cli_routes_ledger_to_repo_root_without_caller_cwd_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    caller_cwd = tmp_path / "caller_cwd"
    caller_cwd.mkdir()
    target = tmp_path / "target_repo"
    target.mkdir()
    monkeypatch.chdir(caller_cwd)

    rc = native_cutover_cli.main(
        [
            "status",
            "--repo-root",
            str(target),
            "--install-root",
            str(target / "bin"),
            "--breaker-path",
            str(target / ".ops" / "cb.json"),
            "--verdict-path",
            str(target / ".ops" / "verdict.json"),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["repo_root"] == str(target.resolve())

    target_ledger = target / ".ops" / "capability_ledger.jsonl"
    assert target_ledger.is_file()
    target_cli_events = _events_for_organ(
        _read_ledger_events(target / ".ops"),
        "fractalpus.native_cutover.cli",
    )
    assert target_cli_events

    caller_cli_events = _events_for_organ(
        _read_ledger_events(caller_cwd / ".ops"),
        "fractalpus.native_cutover.cli",
    )
    assert not caller_cli_events


def test_oracle_gate_distinguishes_receipt_written_from_verdict_verified(
    tmp_path: Path,
    isolated_ops: Path,
) -> None:
    gate = OracleCutoverGate(tmp_path)
    report = TargetGateReport(
        target="hooks",
        candidate_path=str(tmp_path / "fractalpus-native"),
        binary_sha256="d" * 64,
        verdict="PROMOTE",
        promoted=True,
        pareto_dominates=True,
        parity_passed=128,
        parity_total=128,
        parity_rate=1.0,
        parity_exact_match=True,
        python_p50_ms=20.0,
        native_p50_ms=10.0,
        speedup_p50=2.0,
        e_value=24.0,
        e_value_threshold=20.0,
        gate_decision="PROMOTE",
        receipt_sha256="e" * 64,
        reasons=(),
        verdict_dict={"promoted": True, "e_value": 24.0},
        expected_vectors=128,
        partial_coverage=False,
        passed_vectors=128,
        parity_mismatches=0,
    )
    summary = CutoverGateSummary(
        schema_version="1.0",
        release_tag="v0.0.1-test",
        commit_sha="deadbeef",
        evaluated_utc="2026-12-27T00:00:00Z",
        promoted=True,
        e_value_threshold=20.0,
        reasons=(),
        targets={"hooks": report},
        binary_hashes={"hooks": "d" * 64},
    )
    receipt_path = tmp_path / "verdict_sep.json"
    gate.write_verdict_receipt(summary, receipt_path)

    after_write = _events_for_organ(
        _read_ledger_events(isolated_ops),
        "fractalpus.native_cutover.oracle_gate",
    )
    after_write_names = {(e.get("detail") or {}).get("event") for e in after_write}
    assert "native_cutover.oracle_gate.receipt_written" in after_write_names
    assert "native_cutover.oracle_gate.verdict_verified" not in after_write_names

    verified = gate.load_and_verify_verdict_receipt(
        receipt_path,
        expected_binary_hashes={"hooks": "d" * 64},
    )
    assert verified["ok"] is True

    after_verify = _events_for_organ(
        _read_ledger_events(isolated_ops),
        "fractalpus.native_cutover.oracle_gate",
    )
    after_verify_names = {(e.get("detail") or {}).get("event") for e in after_verify}
    assert "native_cutover.oracle_gate.verdict_verified" in after_verify_names


def test_dispatcher_ledger_cache_invalidation_uses_real_import_fallback_and_passes_wiring_check(
    isolated_ops: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """emit_native_dispatch_ledger imports capability_discovery when absent and invalidates _LEDGER_CACHE."""
    from fractalpus.native_cutover.dispatcher import emit_native_dispatch_ledger

    ledger_path = isolated_ops / "capability_ledger.jsonl"
    resolved_key = str(ledger_path.resolve())

    monkeypatch.delitem(sys.modules, "fractalpus.capability_discovery", raising=False)
    assert "fractalpus.capability_discovery" not in sys.modules

    emit_native_dispatch_ledger(
        ledger_path,
        domain="hooks",
        used_native=True,
        elapsed_ms=2.5,
    )

    cap_mod = sys.modules.get("fractalpus.capability_discovery")
    assert cap_mod is not None, "Expected real importlib fallback to load fractalpus.capability_discovery"
    cache = getattr(cap_mod, "_LEDGER_CACHE", None)
    assert isinstance(cache, dict)

    cache[resolved_key] = (0, 0, [])
    emit_native_dispatch_ledger(
        ledger_path,
        domain="hooks",
        used_native=True,
        elapsed_ms=1.5,
    )
    assert resolved_key not in cache

    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_organ_wiring.py"), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, f"check_organ_wiring.py failed: {proc.stderr or proc.stdout}"
    payload = json.loads(proc.stdout)
    dispatcher_findings = [
        f
        for f in payload.get("findings", [])
        if str(f.get("file", "")).replace("\\", "/").endswith("fractalpus/native_cutover/dispatcher.py")
    ]
    assert dispatcher_findings == [], f"Unexpected dispatcher wiring findings: {dispatcher_findings}"

