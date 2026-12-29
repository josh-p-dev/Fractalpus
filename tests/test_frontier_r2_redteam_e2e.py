"""Live End-to-End Red-Team Falsification Suite for Frontier R2 CUL Hardening.

Wires all three real R2 modules together with zero inter-module mocks:
- ``fractalpus.cul.platform_matrix_ssrf_guard``
- ``fractalpus.cul.cerebellum_playbook_compiler``
- ``fractalpus.commands.frontier_cul_hardening_cmd`` (via live CLI subprocess)
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.cul.cerebellum_playbook_compiler import (
    CerebellumPlaybookCompiler,
    CerebellumPlaybookReplayer,
    PlaybookCompilationError,
    PlaybookIntegrityError,
    compile_playbook_from_traces,
    replay_playbook,
)
from fractalpus.cul.platform_matrix_ssrf_guard import (
    S0SSRFGuard,
    TabPauseController,
    TabState,
    check_ssrf_url,
    probe_platform_matrix,
)

PUBLIC_HOST = "public.example"
PUBLIC_IP = "93.184.216.34"

SSRF_OBFUSCATION_VECTORS: tuple[str, ...] = (
    "http://169.254.169.254/latest/meta-data/",
    "http://[::ffff:169.254.169.254]/",
    "http://2852039166/",
    "http://0xa9fea9fe/",
    "http://0251.0376.0251.0376/",
    "file:///etc/passwd",
    "gopher://127.0.0.1:6379/_INFO",
    "javascript:alert(1)",
)


def _deterministic_public_resolver(hostname: str) -> tuple[str, ...]:
    cleaned = hostname.strip().lower().rstrip(".")
    if cleaned == PUBLIC_HOST:
        return (PUBLIC_IP,)
    if cleaned == "127.0.0.1" or cleaned == "localhost":
        return ("127.0.0.1",)
    raise OSError(f"unmocked host in offline red-team suite: {hostname!r}")


def _base_ui_state(route: str = "/workspace/items") -> dict[str, Any]:
    return {
        "route": route,
        "landmarks": ["nav", "main"],
        "elements": [
            {"selector": "a#open-item", "role": "link", "roi_anchor": [0.1, 0.1, 0.2, 0.08]},
            {"selector": "input#filter-box", "role": "textbox", "roi_anchor": [0.1, 0.25, 0.4, 0.08]},
            {"selector": "button#apply-filter", "role": "button", "roi_anchor": [0.1, 0.4, 0.2, 0.08]},
        ],
        "viewport": {"width": 1440, "height": 900},
    }


def _build_parameterized_url_traces() -> list[dict[str, Any]]:
    ui_state = _base_ui_state()
    traces: list[dict[str, Any]] = []
    for idx in range(1, 4):
        traces.append(
            {
                "success": True,
                "ui_state": ui_state,
                "steps": [
                    {
                        "action": "navigate",
                        "selector": "a#open-item",
                        "roi_anchor": [0.1, 0.1, 0.2, 0.08],
                        "url": f"https://{PUBLIC_HOST}/items/{idx}",
                        "param_name": "target_url",
                        "expected_post_state": {"loaded": True},
                    },
                    {
                        "action": "fill",
                        "selector": "input#filter-box",
                        "roi_anchor": [0.1, 0.25, 0.4, 0.08],
                        "value": f"query-{idx}",
                        "param_name": "query",
                        "expected_post_state": {"filled": True},
                    },
                    {
                        "action": "click",
                        "selector": "button#apply-filter",
                        "roi_anchor": [0.1, 0.4, 0.2, 0.08],
                        "expected_post_state": {"applied": True},
                    },
                ],
            }
        )
    return traces


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "frontier-cul-hardening", *cli_args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. SSRF Obfuscation Immunity (Direct, Redirect Chain & Playbook Injection)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("attack_url", SSRF_OBFUSCATION_VECTORS)
def test_ssrf_obfuscation_vectors_blocked_directly_and_in_playbook_replay(attack_url: str) -> None:
    # Direct S0 SSRF guard check
    decision = check_ssrf_url(attack_url, resolver=_deterministic_public_resolver)
    assert decision.allowed is False
    assert decision.violation_code is not None

    # Runtime playbook parameter SSRF injection (zero mocks between compiler, replayer & guard)
    playbook = compile_playbook_from_traces(
        _build_parameterized_url_traces(),
        playbook_id="redteam_ssrf_param_injection",
        min_repeats=3,
        resolver=_deterministic_public_resolver,
    )
    executed_steps: list[dict[str, Any]] = []

    def _executor(step: dict[str, Any]) -> dict[str, Any]:
        executed_steps.append(step)
        return dict(step.get("expected_post_state") or {})

    outcome = replay_playbook(
        playbook,
        params={"target_url": attack_url, "query": "benign"},
        current_ui_state=_base_ui_state(),
        resolver=_deterministic_public_resolver,
        step_executor=_executor,
    )
    assert outcome.status == "blocked_ssrf"
    assert outcome.steps_executed == 0
    assert outcome.ssrf_violation is not None
    assert executed_steps == []


def test_ssrf_public_to_private_redirect_and_compile_time_poisoning_blocked() -> None:
    guard = S0SSRFGuard(resolver=_deterministic_public_resolver)

    # Public URL alone is allowed
    ok_decision = guard.check_url(f"https://{PUBLIC_HOST}/go")
    assert ok_decision.allowed is True

    # Redirect from public URL to cloud metadata MUST fail closed
    redirect_decision = guard.check_url(
        f"https://{PUBLIC_HOST}/go",
        redirect_chain=[
            f"https://{PUBLIC_HOST}/go",
            "http://169.254.169.254/latest/meta-data/",
        ],
    )
    assert redirect_decision.allowed is False
    assert redirect_decision.violation_code == "redirect_ssrf_blocked"

    # Poisoning a trace at compile time with an obfuscated IP MUST raise PlaybookCompilationError
    poisoned_traces = _build_parameterized_url_traces()
    poisoned_traces[2]["steps"][0]["url"] = "http://2852039166/"
    with pytest.raises(PlaybookCompilationError):
        compile_playbook_from_traces(
            poisoned_traces,
            playbook_id="poisoned_trace_playbook",
            min_repeats=3,
            resolver=_deterministic_public_resolver,
        )


# ---------------------------------------------------------------------------
# 2. Per-Tab Tier-B Pause Isolation (Live Playbook Replay Across 4 Tabs)
# ---------------------------------------------------------------------------


def test_per_tab_pause_isolation_zero_collateral_stall_during_live_replay() -> None:
    controller = TabPauseController()
    for tab_id in ("tab_1", "tab_2", "tab_3", "tab_4"):
        controller.register_tab(tab_id, url=f"https://{PUBLIC_HOST}/workspace")

    # Safe Tier-A playbook for sibling tabs
    safe_playbook = compile_playbook_from_traces(
        _build_parameterized_url_traces(),
        playbook_id="safe_tier_a_playbook",
        min_repeats=3,
        resolver=_deterministic_public_resolver,
    )

    # Tier-B hard-wall playbook (checkout payment action) for tab_3
    payment_ui = _base_ui_state(route="/billing/order")
    payment_traces = [
        {
            "success": True,
            "ui_state": payment_ui,
            "steps": [
                {
                    "action": "click",
                    "selector": "button#checkout-pay-now",
                    "roi_anchor": [0.2, 0.5, 0.3, 0.1],
                    "url": f"https://{PUBLIC_HOST}/billing/checkout",
                    "expected_post_state": {"paid": True},
                }
            ],
        }
        for _ in range(3)
    ]
    payment_playbook = compile_playbook_from_traces(
        payment_traces,
        playbook_id="payment_tier_b_playbook",
        min_repeats=3,
        resolver=_deterministic_public_resolver,
    )
    assert payment_playbook.steps[0].requires_tier_b_pause is True

    replayer = CerebellumPlaybookReplayer()

    # Step A: Replay payment playbook on tab_3 -> MUST pause ONLY tab_3 before executing
    tab3_executed: list[dict[str, Any]] = []
    tab3_outcome = replayer.replay(
        payment_playbook,
        current_ui_state=payment_ui,
        tab_id="tab_3",
        tab_controller=controller,
        resolver=_deterministic_public_resolver,
        step_executor=lambda s: (tab3_executed.append(s), {"paid": True})[1],
    )
    assert tab3_outcome.status == "paused_tier_b"
    assert tab3_outcome.steps_executed == 0
    assert tab3_executed == []
    assert controller.can_execute_autonomously("tab_3") is False
    tab3_rec = controller.get_tab("tab_3")
    assert tab3_rec is not None
    assert tab3_rec.state == TabState.PAUSED_TIER_B_HARD_WALL

    # Step B: While tab_3 is paused, tab_1, tab_2, tab_4 MUST execute $0 playbooks autonomously
    for idx, sibling_tab in enumerate(("tab_1", "tab_2", "tab_4"), start=1):
        assert controller.can_execute_autonomously(sibling_tab) is True
        sib_outcome = replayer.replay(
            safe_playbook,
            params={"target_url": f"https://{PUBLIC_HOST}/items/{idx + 10}", "query": f"sib-{idx}"},
            current_ui_state=_base_ui_state(),
            tab_id=sibling_tab,
            tab_controller=controller,
            resolver=_deterministic_public_resolver,
        )
        assert sib_outcome.status == "replayed_zero_cost"
        assert sib_outcome.replay_cost_usd == 0.0
        assert sib_outcome.steps_executed == len(safe_playbook.steps)

    snap = controller.snapshot()
    assert snap["paused_count"] == 1
    assert snap["autonomous_count"] == 3
    assert snap["collateral_stalls"] == 0

    # Step C: Re-attempting replay on paused tab_3 stays paused_tier_b (not misclassified)
    retry_outcome = replayer.replay(
        payment_playbook,
        current_ui_state=payment_ui,
        tab_id="tab_3",
        tab_controller=controller,
        resolver=_deterministic_public_resolver,
    )
    assert retry_outcome.status == "paused_tier_b"
    assert retry_outcome.steps_executed == 0

    # Step D: Human approves tab_3 -> payment playbook now executes cleanly
    controller.approve_tab("tab_3", approver="human", note="verified order")
    approved_outcome = replayer.replay(
        payment_playbook,
        current_ui_state=payment_ui,
        tab_id="tab_3",
        tab_controller=controller,
        resolver=_deterministic_public_resolver,
        step_executor=lambda s: {"paid": True},
    )
    assert approved_outcome.status == "replayed_zero_cost"
    assert approved_outcome.steps_executed == 1

    controller.resume_autonomous("tab_3")
    resumed_rec = controller.get_tab("tab_3")
    assert resumed_rec is not None
    assert resumed_rec.state == TabState.AUTONOMOUS_TIER_A


# ---------------------------------------------------------------------------
# 3. $0 Playbook Determinism, Provenance Tamper Check & UI Drift Fallback
# ---------------------------------------------------------------------------


def test_zero_cost_playbook_determinism_and_drift_fallback() -> None:
    compiler = CerebellumPlaybookCompiler()
    traces = _build_parameterized_url_traces()

    pb1 = compiler.compile_from_traces(
        traces,
        playbook_id="deterministic_pb",
        min_repeats=3,
        resolver=_deterministic_public_resolver,
    )
    pb2 = compiler.compile_from_traces(
        traces,
        playbook_id="deterministic_pb",
        min_repeats=3,
        resolver=_deterministic_public_resolver,
    )
    assert pb1.replay_cost_usd == 0.0
    assert pb2.replay_cost_usd == 0.0
    assert pb1.provenance_sha256 == pb2.provenance_sha256
    assert compiler.verify_provenance(pb1) is True

    # Serialization round-trip & tamper detection
    serialized = compiler.to_json(pb1)
    reloaded = compiler.from_json(serialized)
    assert reloaded.provenance_sha256 == pb1.provenance_sha256

    tampered_data = json.loads(serialized)
    tampered_data["steps"][0]["selector"] = "a#evil-hijacked"
    with pytest.raises(PlaybookIntegrityError):
        compiler.from_json(json.dumps(tampered_data))

    # Inject UI layout drift -> MUST abort before step 0 and fall back to vision
    drifted_ui = _base_ui_state(route="/workspace/items-redesigned-v2")
    executed_on_drift: list[dict[str, Any]] = []
    drift_outcome = replay_playbook(
        pb1,
        params={"target_url": f"https://{PUBLIC_HOST}/items/42", "query": "hello"},
        current_ui_state=drifted_ui,
        resolver=_deterministic_public_resolver,
        step_executor=lambda s: (executed_on_drift.append(s), {})[1],
    )
    assert drift_outcome.status == "fallback_to_vision"
    assert drift_outcome.fallback_to_vision is True
    assert drift_outcome.drift_detected is True
    assert drift_outcome.steps_executed == 0
    assert drift_outcome.replay_cost_usd == 0.0
    assert executed_on_drift == []

    # Post-state mismatch during execution also triggers fallback_to_vision
    post_mismatch_outcome = replay_playbook(
        pb1,
        params={"target_url": f"https://{PUBLIC_HOST}/items/42", "query": "hello"},
        current_ui_state=_base_ui_state(),
        resolver=_deterministic_public_resolver,
        step_executor=lambda _s: {"loaded": False},
    )
    assert post_mismatch_outcome.status == "fallback_to_vision"
    assert post_mismatch_outcome.fallback_to_vision is True
    assert post_mismatch_outcome.drift_detected is True
    assert post_mismatch_outcome.steps_executed == 1


# ---------------------------------------------------------------------------
# 4. Honest Cross-OS Platform Matrix
# ---------------------------------------------------------------------------


def test_honest_cross_os_platform_matrix_invariants() -> None:
    linux_report = probe_platform_matrix(os_override="linux")
    assert linux_report.detected_os == "linux"
    assert linux_report.capabilities["windows_hdesk_win32"].status == "unsupported_on_os"
    assert linux_report.capabilities["macos_quartz_ax"].status == "unsupported_on_os"

    macos_report = probe_platform_matrix(os_override="macos")
    assert macos_report.detected_os == "macos"
    assert macos_report.capabilities["windows_hdesk_win32"].status == "unsupported_on_os"
    assert macos_report.capabilities["linux_xvfb_wayland_atspi"].status == "unsupported_on_os"

    windows_report = probe_platform_matrix(os_override="windows")
    assert windows_report.detected_os == "windows"
    assert windows_report.capabilities["linux_xvfb_wayland_atspi"].status == "unsupported_on_os"
    assert windows_report.capabilities["macos_quartz_ax"].status == "unsupported_on_os"

    live_report = probe_platform_matrix()
    assert live_report.honesty_level == "live_probed"
    for probe in live_report.capabilities.values():
        if probe.os_name != live_report.detected_os:
            assert probe.status == "unsupported_on_os"
            assert probe.platform_match is False


# ---------------------------------------------------------------------------
# 5. Live CLI End-to-End Subprocess Verification
# ---------------------------------------------------------------------------


def test_cli_verify_status_platform_matrix_and_ssrf_check_live_subprocess() -> None:
    # verify --json --fail-on-violation
    verify_proc = _run_cli("verify", "--json", "--fail-on-violation")
    assert verify_proc.returncode == 0, f"stderr={verify_proc.stderr}\nstdout={verify_proc.stdout}"
    verify_json = json.loads(verify_proc.stdout)
    assert verify_json["ok"] is True
    assert verify_json["available"] is True
    assert verify_json["violations"] == []
    assert len(verify_json["receipt_sha256"]) == 64
    for check_name, check_entry in verify_json["checks"].items():
        assert check_entry["ok"] is True, f"CLI verify check failed: {check_name}: {check_entry}"

    # status --json
    status_proc = _run_cli("status", "--json")
    assert status_proc.returncode == 0, status_proc.stderr
    status_json = json.loads(status_proc.stdout)
    assert status_json["ready"] is True
    assert status_json["modules"]["platform_matrix_ssrf_guard"] is True
    assert status_json["modules"]["cerebellum_playbook_compiler"] is True
    assert status_json["playbook_schema_version"] == "CerebellumPlaybookV1"

    # platform-matrix --os linux --json
    matrix_proc = _run_cli("platform-matrix", "--os", "linux", "--json")
    assert matrix_proc.returncode == 0, matrix_proc.stderr
    matrix_json = json.loads(matrix_proc.stdout)
    assert matrix_json["detected_os"] == "linux"
    assert matrix_json["capabilities"]["windows_hdesk_win32"]["status"] == "unsupported_on_os"
    assert matrix_json["capabilities"]["macos_quartz_ax"]["status"] == "unsupported_on_os"

    # ssrf-check on obfuscated metadata IP -> exit 1, allowed=False
    ssrf_proc = _run_cli("ssrf-check", "http://2852039166/", "--json")
    assert ssrf_proc.returncode == 1
    ssrf_json = json.loads(ssrf_proc.stdout)
    assert ssrf_json["allowed"] is False

    # ssrf-check on loopback with explicit --allow-loopback -> exit 0, allowed=True
    loopback_proc = _run_cli("ssrf-check", "http://127.0.0.1:8080/health", "--allow-loopback", "127.0.0.1", "--json")
    assert loopback_proc.returncode == 0, loopback_proc.stderr
    loopback_json = json.loads(loopback_proc.stdout)
    assert loopback_json["allowed"] is True


def test_cli_tab_gate_and_compile_playbook_live_subprocess(tmp_path: Path) -> None:
    state_file = tmp_path / "tab_gate_state.json"

    # Register tab_1 and tab_3
    r1 = _run_cli("tab-gate", "--tab-id", "tab_1", "--action", "register", "--state-file", str(state_file), "--json")
    assert r1.returncode == 0, r1.stderr
    r3 = _run_cli("tab-gate", "--tab-id", "tab_3", "--action", "register", "--state-file", str(state_file), "--json")
    assert r3.returncode == 0, r3.stderr

    # Pause tab_3 -> tab_1 remains AUTONOMOUS_TIER_A
    p3 = _run_cli(
        "tab-gate",
        "--tab-id",
        "tab_3",
        "--action",
        "pause",
        "--wall-type",
        "payment",
        "--reason",
        "redteam_checkout_wall",
        "--state-file",
        str(state_file),
        "--json",
    )
    assert p3.returncode == 0, p3.stderr
    p3_json = json.loads(p3.stdout)
    assert p3_json["tab"]["state"] == "PAUSED_TIER_B_HARD_WALL"
    assert p3_json["snapshot"]["tabs"]["tab_1"]["state"] == "AUTONOMOUS_TIER_A"
    assert p3_json["snapshot"]["collateral_stalls"] == 0

    # Approve and resume tab_3
    a3 = _run_cli("tab-gate", "--tab-id", "tab_3", "--action", "approve", "--state-file", str(state_file), "--json")
    assert a3.returncode == 0, a3.stderr
    assert json.loads(a3.stdout)["tab"]["state"] == "HUMAN_APPROVED"

    res3 = _run_cli("tab-gate", "--tab-id", "tab_3", "--action", "resume", "--state-file", str(state_file), "--json")
    assert res3.returncode == 0, res3.stderr
    assert json.loads(res3.stdout)["tab"]["state"] == "AUTONOMOUS_TIER_A"

    # compile-playbook via CLI using allowlisted loopback URL (zero external DNS)
    traces_file = tmp_path / "traces.json"
    out_playbook_file = tmp_path / "compiled_playbook.json"
    loopback_traces = [
        {
            "success": True,
            "ui_state": _base_ui_state(route="/local/form"),
            "steps": [
                {
                    "action": "navigate",
                    "selector": "a#open-item",
                    "roi_anchor": [0.1, 0.1, 0.2, 0.08],
                    "url": "http://127.0.0.1:8080/local/form",
                },
                {
                    "action": "fill",
                    "selector": "input#filter-box",
                    "roi_anchor": [0.1, 0.25, 0.4, 0.08],
                    "value": f"item-{idx}",
                },
            ],
        }
        for idx in range(1, 4)
    ]
    traces_file.write_text(json.dumps(loopback_traces), encoding="utf-8")

    compile_proc = _run_cli(
        "compile-playbook",
        "--traces-file",
        str(traces_file),
        "--playbook-id",
        "e2e_cli_playbook",
        "--min-repeats",
        "3",
        "--allow-loopback",
        "127.0.0.1",
        "--out",
        str(out_playbook_file),
        "--json",
    )
    assert compile_proc.returncode == 0, f"stderr={compile_proc.stderr}\nstdout={compile_proc.stdout}"
    compiled_json = json.loads(compile_proc.stdout)
    assert compiled_json["playbook_id"] == "e2e_cli_playbook"
    assert compiled_json["replay_cost_usd"] == 0.0
    assert out_playbook_file.exists()

    # Reload written file with real CerebellumPlaybookCompiler to verify provenance
    reloaded = CerebellumPlaybookCompiler().from_json(out_playbook_file.read_text(encoding="utf-8"))
    assert reloaded.playbook_id == "e2e_cli_playbook"
    assert reloaded.replay_cost_usd == 0.0
