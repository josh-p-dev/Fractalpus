from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_router
import jev_gates
from fractalpus.cul.visual_qa_engine import (
    BlockedOriginError,
    KillSwitchError,
    VisualQaEngine,
)
from fractalpus.cul.visual_repair import (
    JevVisualPyramid,
    VisualRepairEngine,
    _demo_ask_pack_factory,
    run_visual_repair_demo,
)


# ---------------------------------------------------------------------------
# 1. scripts/jev_gates.py
# ---------------------------------------------------------------------------


def _make_mock_jev_transport(
    *,
    topology: str = "L2+L3",
    gear: str = "cruise",
    companion_noul: float = 0.91,
    model: str = "mock-jev-s1",
):
    """Return a jev_adapter-compatible opener callable."""

    def _opener(req: Any, timeout: float = 10.0) -> Any:
        payload = {
            "model": model,
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "answers": [
                                    {
                                        "id": "topology",
                                        "choice": topology,
                                        "probabilities": {topology: 0.92, "L0->L1->L2->L3": 0.08},
                                    },
                                    {"id": "recommended_gear", "choice": gear},
                                    {"id": "companion_noul", "noul": companion_noul},
                                ]
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40},
        }
        raw = json.dumps(payload).encode("utf-8")

        class _Resp:
            status = 200

            def read(self) -> bytes:
                return raw

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
                return False

        return _Resp()

    return _opener


def test_jev_gates_classify_ticket_topology_offline_and_transport_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Offline deterministic dry_run
    offline = jev_gates.classify_ticket_topology(
        title="Fix typo in README.md",
        body="Single file doc fix",
        files=["README.md"],
        live=False,
        transport=None,
    )
    assert offline["gate"] == "ticket_route"
    assert offline["mode"] == "dry_run"
    assert offline["jev_invoked"] is False
    assert offline["jev_status"] == "unavailable"
    assert offline["topology"] in jev_gates.VALID_TOPOLOGIES
    assert offline["gear"] in jev_gates.VALID_GEARS
    assert offline["ledger_written"] is False

    # Mocked Jev transport (non-live -> no ledger)
    class _MockDecision:
        status = "ok"
        attempts = 1
        fallback_reason = None
        requested_model = "mock-jev-s1"
        answered_model = "mock-jev-s1"
        latency_ms = 12
        input_tokens = 120
        state_digest = "abc123"
        answer = {
            "answers": [
                {
                    "id": "topology",
                    "choice": "L2+L3",
                    "probabilities": {"L2+L3": 0.92, "L0->L1->L2->L3": 0.08},
                },
                {"id": "recommended_gear", "choice": "cruise"},
                {"id": "companion_noul", "noul": 0.91},
            ]
        }

    monkeypatch.setattr(jev_gates.jev_adapter, "ask_pack", lambda *a, **kw: _MockDecision())

    transport_res = jev_gates.classify_ticket_topology(
        title="Implement cross-module router",
        body="Touches scripts/ci_router.py and scripts/jev_gates.py",
        files=["scripts/ci_router.py", "scripts/jev_gates.py"],
        live=False,
        transport=_make_mock_jev_transport(topology="L2+L3", gear="cruise", companion_noul=0.91),
    )
    assert transport_res["mode"] == "transport"
    assert transport_res["jev_invoked"] is True
    assert transport_res["jev_status"] == "ok"
    assert transport_res["topology"] in jev_gates.VALID_TOPOLOGIES
    assert transport_res["gear"] == "cruise"
    assert transport_res["escalate"] is False
    assert transport_res["ledger_written"] is False

    # Live + ledger emission
    _MockDecision.answer = {
        "answers": [
            {
                "id": "topology",
                "choice": "L0->L1->L2->L3",
                "probabilities": {"L0->L1->L2->L3": 0.92, "L2+L3": 0.08},
            },
            {"id": "recommended_gear", "choice": "overdrive"},
            {"id": "companion_noul", "noul": 0.88},
        ]
    }
    ledger_file = tmp_path / "routing_ledger.jsonl"
    live_res = jev_gates.classify_ticket_topology(
        title="Refactor auth",
        body="Multi-layer auth update",
        files=["fractalpus/auth.py"],
        live=True,
        transport=_make_mock_jev_transport(topology="L0->L1->L2->L3", gear="overdrive", companion_noul=0.88),
        ledger_path=ledger_file,
    )
    assert live_res["mode"] == "live"
    assert live_res["jev_status"] == "ok"
    assert live_res["topology"] in jev_gates.VALID_TOPOLOGIES
    assert live_res["ledger_written"] is True
    assert ledger_file.exists()
    records = [json.loads(line) for line in ledger_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 1
    assert records[0]["gate"] == "ticket_route"
    assert records[0]["topology"] in jev_gates.VALID_TOPOLOGIES


def test_jev_gates_benchmark_ticket_routing_at_least_20() -> None:
    summary = jev_gates.benchmark_ticket_routing(live=False, transport=None)
    assert summary["total_tickets"] >= 20
    assert 0.0 <= summary["topology_accuracy"] <= 1.0
    assert 0.0 <= summary["mean_brier"] <= 1.0
    assert len(summary["results"]) == summary["total_tickets"]


def test_jev_gates_cli_route_ticket_and_benchmark_tickets(capsys: pytest.CaptureFixture[str]) -> None:
    rc_route = jev_gates.main(
        [
            "route-ticket",
            "--title",
            "Add unit test for ci_router",
            "--files",
            "tests/test_ci_router.py",
        ]
    )
    assert rc_route == 0
    out_route = json.loads(capsys.readouterr().out)
    assert out_route["gate"] == "ticket_route"
    assert out_route["topology"] in jev_gates.VALID_TOPOLOGIES

    rc_bench = jev_gates.main(["benchmark-tickets", "--min-accuracy", "0.5"])
    assert rc_bench == 0
    out_bench = json.loads(capsys.readouterr().out)
    assert out_bench["total_tickets"] >= 20


# ---------------------------------------------------------------------------
# 2. scripts/ci_router.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expected_category", "check_name", "conclusion", "log_text"),
    [
        ("flake_runner_latency", "unit-tests", "TIMED_OUT", "Error: The hosted runner encountered an error and timed out."),
        ("public_hygiene", "hygiene", "FAILURE", "check_public_hygiene.py: leaked secret detected in config."),
        ("borax_p0_stub", "borax", "FAILURE", "borax_stub_audit.py: P0 stub NotImplementedError found."),
        (
            "python_unit_regression",
            "pytest",
            "FAILURE",
            'FAILED tests/test_sample.py::test_alpha - AssertionError: expected 1 == 2\n  File "tests/test_sample.py", line 42, in test_alpha',
        ),
        (
            "rust_compile_or_test",
            "cargo-test",
            "FAILURE",
            "error[E0308]: mismatched types\n --> src/lib.rs:19:5\ntest core::tests::smoke ... FAILED",
        ),
        (
            "dependency_env",
            "setup-env",
            "FAILURE",
            "ModuleNotFoundError: No module named 'nonexistent_pkg'",
        ),
    ],
)
def test_ci_router_classify_all_6_categories(
    expected_category: str,
    check_name: str,
    conclusion: str,
    log_text: str,
) -> None:
    res = ci_router.classify_ci_failure(log_text, check_name=check_name, conclusion=conclusion, live=False)
    assert res["category"] == expected_category
    assert res["category"] in ci_router.CI_FAILURE_CATEGORIES
    assert isinstance(res["confidence"], float)
    assert "pinpoint" in res and "remediation" in res


def test_ci_router_pinpoint_and_remediation_actions() -> None:
    py_log = (
        "Traceback (most recent call last):\n"
        '  File "scripts/jev_gates.py", line 105, in evaluate\n'
        "    assert False\n"
        "FAILED tests/test_jev.py::test_gate_eval - AssertionError\n"
    )
    py_res = ci_router.classify_ci_failure(py_log, check_name="pytest", conclusion="FAILURE")
    assert py_res["pinpoint"]["file"] == "tests/test_jev.py"
    assert py_res["pinpoint"]["line"] == 105
    assert py_res["pinpoint"]["test_id"] == "tests/test_jev.py::test_gate_eval"
    assert py_res["remediation"]["action"] == "launch_sniper"

    flake_res = ci_router.classify_ci_failure(
        "503 Service Unavailable: runner lost communication",
        check_name="pytest",
        conclusion="TIMED_OUT",
    )
    assert flake_res["category"] == "flake_runner_latency"
    assert flake_res["remediation"]["action"] == "rerun_job"

    transient_dep = ci_router.classify_ci_failure(
        "uv pip install failed: connection reset by peer (502)",
        check_name="setup",
        conclusion="FAILURE",
    )
    assert transient_dep["category"] == "dependency_env"
    assert transient_dep["remediation"]["action"] == "rerun_job"


def test_ci_router_route_wave_ci_additive_triage() -> None:
    def _mock_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 101,
                "headRefName": "feat/w19b",
                "headRefOid": "abc1234",
                "mergedAt": None,
                "state": "OPEN",
                "statusCheckRollup": [
                    {
                        "name": "pytest",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "detailsUrl": "https://github.com/org/repo/actions/runs/999/job/1",
                        "output": "FAILED tests/test_x.py::test_y - AssertionError",
                    }
                ],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="FAILED tests/test_x.py::test_y - AssertionError\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected command")

    manifest = {"wave": "w19b", "prs": [{"number": 101, "owner_l1": "l1-core", "branch": "feat/w19b"}]}
    state: dict[str, Any] = {}
    report = ci_router.route_wave_ci(manifest, state, repo="org/repo", runner=_mock_runner)

    assert len(report["l1_routes"]) == 1
    route = report["l1_routes"][0]
    assert "triage" in route
    assert route["triage"]["category"] == "python_unit_regression"
    assert route["triage"]["remediation"]["action"] == "launch_sniper"


def test_ci_router_benchmark_triage_under_5s(capsys: pytest.CaptureFixture[str]) -> None:
    t0 = time.perf_counter()
    rc = ci_router.main(["--benchmark-triage"])
    elapsed = time.perf_counter() - t0
    assert rc == 0
    assert elapsed < 5.0
    summary = json.loads(capsys.readouterr().out)
    assert summary["passed"] is True


# ---------------------------------------------------------------------------
# 3. fractalpus/cul/visual_repair.py & visual_qa_engine.py
# ---------------------------------------------------------------------------


def test_visual_repair_bounded_loop_and_clean_frame_abstention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defect_html = (
        "<!doctype html>\n"
        "<html><body>\n"
        '  <div class="card" style="overflow: hidden;">\n'
        '    <button class="cta" data-defect="clipped-overlap" '
        'style="margin-top: -18px; z-index: 1;">Upgrade Now</button>\n'
        "  </div>\n"
        "</body></html>\n"
    )
    defect_file = tmp_path / "defect.html"
    defect_file.write_text(defect_html, encoding="utf-8")

    from fractalpus.cul.visual_repair import VisualMatch, VisualPyramidResult

    calls = {"n": 0}
    pyramid = JevVisualPyramid(ask_pack_fn=_demo_ask_pack_factory())

    def _mock_inspect(img_bytes: bytes, rubric: str, **kwargs: Any) -> VisualPyramidResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return VisualPyramidResult(
                abstained=False,
                abstain_reason=None,
                matches=[
                    VisualMatch(
                        (0.1, 0.1, 0.5, 0.5),
                        0.92,
                        0.85,
                        "r0c0",
                        "high",
                        "clipped-overlap",
                    )
                ],
                tiles_total=1,
                tiles_pruned=0,
                prune_ratio=0.0,
                requests_made=1,
                latency_ms=1.0,
                estimated_cost_usd=0.0,
                answered_model="mock",
                cache_written=False,
            )
        return VisualPyramidResult(
            abstained=True,
            abstain_reason="clean_frame_no_defects",
            matches=[],
            tiles_total=1,
            tiles_pruned=0,
            prune_ratio=0.0,
            requests_made=1,
            latency_ms=1.0,
            estimated_cost_usd=0.0,
            answered_model="mock",
            cache_written=False,
        )

    monkeypatch.setattr(pyramid, "inspect_visual_defects", _mock_inspect)
    engine = VisualRepairEngine(pyramid=pyramid)
    res = engine.repair(
        defect_file,
        sandbox_dir=tmp_path / "sandbox",
        rubric="Detect clipped or overlapping button defects",
        max_iterations=2,
    )
    assert res.abstained is False
    assert res.iterations >= 1
    assert res.iterations <= 2
    assert res.sandbox_path is not None
    assert Path(res.sandbox_path).exists()

    # Clean-frame abstention: 0 iterations, no sandbox writes
    clean_engine = VisualRepairEngine(
        pyramid=JevVisualPyramid(ask_pack_fn=lambda *a, **kw: {"found": False, "confidence": 0.95, "noul": 0.9})
    )
    clean_file = tmp_path / "clean.html"
    clean_file.write_text("<!doctype html><html><body><p>Clean</p></body></html>\n", encoding="utf-8")
    clean_sandbox = tmp_path / "clean_sandbox"
    clean_res = clean_engine.repair(clean_file, sandbox_dir=clean_sandbox, max_iterations=3)
    assert clean_res.abstained is True
    assert clean_res.iterations == 0
    assert clean_res.sandbox_path is None
    assert not clean_sandbox.exists()


def test_visual_repair_kill_switch_and_blocked_origin(tmp_path: Path) -> None:
    target_file = tmp_path / "page.html"
    target_file.write_text("<html><body>hi</body></html>", encoding="utf-8")

    kill_switch = tmp_path / "KILL_SWITCH"
    kill_switch.write_text("1", encoding="utf-8")

    engine_ks = VisualRepairEngine(
        pyramid=JevVisualPyramid(ask_pack_fn=_demo_ask_pack_factory()),
        kill_switch_path=kill_switch,
    )
    with pytest.raises(KillSwitchError):
        engine_ks.repair(target_file, sandbox_dir=tmp_path / "sb_ks")

    engine_ok = VisualRepairEngine(pyramid=JevVisualPyramid(ask_pack_fn=_demo_ask_pack_factory()))
    with pytest.raises(BlockedOriginError):
        engine_ok.repair("https://example.com/index.html", sandbox_dir=tmp_path / "sb_remote")


def test_visual_qa_engine_repair_target_and_demo(tmp_path: Path) -> None:
    clean_file = tmp_path / "qa_clean.html"
    clean_file.write_text("<!doctype html><html><body><div>OK</div></body></html>\n", encoding="utf-8")

    with VisualQaEngine(db_path=tmp_path / "elements.db") as qa:
        qa_res = qa.repair_target(
            clean_file,
            sandbox_dir=tmp_path / "qa_sandbox",
            max_iterations=2,
            force_stdlib=True,
        )
        assert qa_res.iterations <= 2

    demo_out = tmp_path / "demo_out"
    demo_res = run_visual_repair_demo(demo_out, live=False)
    assert (demo_out / "before.html").exists()
    assert (demo_out / "before.png").exists()
    assert (demo_out / "repair_receipt.json").exists()
    assert "repair" in demo_res
    assert demo_res["clean_frame_abstention"]["abstained"] is True
    assert demo_res["clean_frame_abstention"]["iterations"] == 0
